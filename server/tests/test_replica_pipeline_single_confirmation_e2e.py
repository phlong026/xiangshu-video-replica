"""一次总价复刻的隔离 PostgreSQL HTTP 验收。

这个用例的保护对象是客户只确认一次总价后，后续编排不再弹出第二次成片确认。
它刻意从公开 HTTP 路由取报价并发起任务，而不是直接调用报价/受理服务：接口字段、
同一幂等键绑定和事务边界都属于客户契约。媒体与模型输出在后续 worker 验收中使用
本地夹具，不访问真实供应商或生产环境。
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import psycopg
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pg_test_kit import (
    create_test_database,
    drop_test_database,
    require_pg_or_explicit_skip,
    upgrade_test_database_to_head,
)

from app.auth import CurrentUser, get_current_user_short_tx, get_read_database
from app.character_identity import REQUIRED_CHARACTER_VIEW_TYPES, encode_json
from app.customer_fence import get_business_db
from app.db_pg import DATABASE_URL_ENV, close_pg_pool
from app.db_portable import BusinessConnection
from app.first_frames import (
    ApilioImageProvider,
    FakeFirstFrameQualityInspector,
    GeneratedImage,
    RetryableImageProviderFailed,
)
from app.storage import FakeStorageAdapter

DATABASE = "replica_single_confirmation_e2e_test"
ACTOR_ID = "single-confirmation-customer"
# 同一临时库内参数化案例会复用 provider_settings；密钥需在本 pytest 进程稳定，
# 不能把上一案例的 synthetic 配置误判为不可解密。
SETTINGS_KEY = Fernet.generate_key().decode("ascii")


class _RouteDb:
    """测试路由的事务入口，保留生产 BusinessDb.write 的提交边界。"""

    def __init__(self, dsn: str, actor: CurrentUser) -> None:
        self._dsn = dsn
        self._actor = actor

    @contextmanager
    def write(self) -> Iterator[tuple[BusinessConnection, CurrentUser]]:
        with psycopg.connect(self._dsn) as raw:
            yield BusinessConnection.postgres(raw), self._actor


@pytest.fixture(scope="module", autouse=True)
def _require_pg() -> None:
    require_pg_or_explicit_skip()


@pytest.fixture(scope="module")
def dsn() -> Iterator[str]:
    value = create_test_database(DATABASE)
    upgrade_test_database_to_head(value)
    try:
        yield value
    finally:
        drop_test_database(DATABASE)


@pytest.fixture()
def actor() -> CurrentUser:
    return CurrentUser(
        id=ACTOR_ID,
        username=ACTOR_ID,
        display_name="一次授权验收用户",
        role="customer",
    )


@pytest.fixture()
def client(dsn: str, actor: CurrentUser, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    # 只挂本次验收涉及的真实路由。认证与 fenced DB 注入换成测试专用、同样
    # 事务化的实现，业务处理函数、SQL、报价和钱包逻辑仍走生产代码。
    from app.first_frame_routes import router as first_frame_router
    from app.replica_pipeline_routes import router

    app = FastAPI()
    app.include_router(router)
    # 候选全部未通过时，用户经这条真实路由从候选池人工选图。
    app.include_router(first_frame_router)
    monkeypatch.setenv("VIDEO_REPLICA_SETTINGS_KEY", SETTINGS_KEY)
    app.dependency_overrides[get_current_user_short_tx] = lambda: actor
    app.dependency_overrides[get_business_db] = lambda: _RouteDb(dsn, actor)

    def read_test_database() -> Iterator[BusinessConnection]:
        with psycopg.connect(dsn) as raw:
            yield BusinessConnection.postgres(raw)

    app.dependency_overrides[get_read_database] = read_test_database
    with TestClient(app) as test_client:
        yield test_client


def _seed_case(dsn: str, *, duration_seconds: int, case_kind: str = "quote") -> tuple[str, str]:
    """准备报价所需的真实数据库记录和可扣测试余额。

    余额只存在于此临时库；总报价读取不得移动 available/reserved 两个余额字段。
    """
    video_id = f"single-confirmation-{case_kind}-{duration_seconds}s"
    character_version_id = f"single-confirmation-character-{case_kind}-{duration_seconds}s"
    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        # 两个时长参数共享同一隔离库；只移走本验收用户上个案例留下的父编排，
        # 避免并发上限把下一条独立案例误判为竞争发起。
        conn.execute("DELETE FROM replica_pipeline_tasks WHERE owner_user_id = %s", (ACTOR_ID,))
        conn.execute(
            "INSERT INTO users (id, username, display_name, role) VALUES (%s, %s, %s, 'customer') "
            "ON CONFLICT (id) DO NOTHING",
            (ACTOR_ID, ACTOR_ID, "一次授权验收用户"),
        )
        conn.execute(
            "INSERT INTO wallets (user_id, available_credits, reserved_credits) "
            "VALUES (%s, 10000, 0) "
            "ON CONFLICT (user_id) DO UPDATE SET available_credits = EXCLUDED.available_credits, "
            "reserved_credits = EXCLUDED.reserved_credits",
            (ACTOR_ID,),
        )
        conn.execute(
            "INSERT INTO runtime_settings "
            "(id, replica_pipeline_enabled, max_generation_count_per_batch) "
            "VALUES (1, true, 3) ON CONFLICT (id) DO UPDATE SET "
            "replica_pipeline_enabled = EXCLUDED.replica_pipeline_enabled, "
            "max_generation_count_per_batch = EXCLUDED.max_generation_count_per_batch",
        )
        conn.execute(
            "INSERT INTO viral_videos (platform, video_id, title, duration_ms) "
            "VALUES ('douyin', %s, '一次授权验收素材', %s)",
            (video_id, duration_seconds * 1000),
        )
        for service, credits in (
            ("analysis", 3),
            ("first_frame", 2),
            ("video_768p", 1),
            ("video_768p_long", 2),
        ):
            conn.execute(
                "INSERT INTO billing_tariffs (service, enabled, unit_credits, unit_rounding) "
                "VALUES (%s, true, %s, 'ceil') ON CONFLICT (service) DO UPDATE SET "
                "enabled = EXCLUDED.enabled, unit_credits = EXCLUDED.unit_credits, "
                "unit_rounding = EXCLUDED.unit_rounding",
                (service, credits),
            )
        # 自动确认仍执行生产的 provider 配置预检。这里仅在临时数据库写入
        # 无效域名上的 synthetic key；真正的调用由后面的 FakeH3Provider 截获。
        from app.settings import SettingsRepository

        SettingsRepository(conn).save_provider_config(
            "metaso",
            {"api_key": "single-confirmation-test-token", "base_url": "https://test.invalid"},
            actor_user_id=ACTOR_ID,
        )
        SettingsRepository(conn).save_provider_config(
            "cos",
            {
                "bucket": "single-confirmation",
                "access_key_id": "single-confirmation-test-key",
                "secret_access_key": "single-confirmation-test-secret",
                "region": "ap-test",
            },
            actor_user_id=ACTOR_ID,
        )
        _seed_published_character(conn, character_version_id=character_version_id)
    return video_id, character_version_id


def _seed_published_character(
    conn: BusinessConnection, *, character_version_id: str, scene: bool = True
) -> None:
    """播种真实可选的人物发布图，不绕过受理端的人物授权校验。"""
    key = character_version_id
    identity_id = f"identity-{key}"
    persona_id = f"persona-{key}"
    persona_snapshot: dict[str, object] = {
        "name": "工地讲解" if scene else "基础版",
        "usage_scope_json": ["internal-short-video"],
    }
    if scene:
        persona_snapshot.update(
            appearance_constraints_json={"appearance_type": "scene"},
            scene_description="施工现场",
            costume_description="身穿黄色马甲",
        )
    persona_snapshot_json = encode_json(persona_snapshot)
    template_hash = hashlib.sha256(f"template-{key}".encode()).hexdigest()
    assets_by_view: dict[str, dict[str, object]] = {}
    rows: list[tuple[str, str, str, str]] = []
    for view in REQUIRED_CHARACTER_VIEW_TYPES:
        asset_id = f"character-image-{key}-{view.lower()}"
        character_asset_id = f"character-asset-{key}-{view.lower()}"
        storage_uri = f"cos://single-confirmation/characters/{key}/{view.lower()}.png"
        sha256 = hashlib.sha256(asset_id.encode()).hexdigest()
        rows.append((asset_id, character_asset_id, view, sha256))
        assets_by_view[view] = {
            "approved_asset_id": asset_id,
            "character_asset_id": character_asset_id,
            "storage_uri": storage_uri,
            "sha256": sha256,
            "size_bytes": 16,
            "content_type": "image/png",
        }
    publication = {
        "schema_version": "character-publication.v1",
        "character_version_id": character_version_id,
        "persona_snapshot_hash": hashlib.sha256(persona_snapshot_json.encode()).hexdigest(),
        "published_at": "2030-01-01T00:00:00+00:00",
        "required_view_types": list(REQUIRED_CHARACTER_VIEW_TYPES),
        "assets_by_view": assets_by_view,
        "template_version": "single-confirmation-test-v1",
        "template_hash": template_hash,
    }
    publication_json = encode_json(publication)
    for asset_id, _character_asset_id, view, sha256 in rows:
        conn.execute(
            "INSERT INTO assets (id, project_id, kind, storage_uri, sha256, size_bytes, "
            "content_type, created_by_user_id) VALUES (%s, NULL, 'character_approved_image', "
            "%s, %s, 16, 'image/png', %s)",
            (
                asset_id,
                f"cos://single-confirmation/characters/{key}/{view.lower()}.png",
                sha256,
                ACTOR_ID,
            ),
        )
    for purpose, content_type in (("authorization", "application/pdf"), ("source", "image/png")):
        asset_id = f"character-{purpose}-{key}"
        conn.execute(
            "INSERT INTO assets (id, project_id, kind, storage_uri, sha256, size_bytes, "
            "content_type, created_by_user_id) VALUES (%s, NULL, %s, %s, %s, 16, %s, %s)",
            (
                asset_id,
                f"character_{purpose}",
                f"fake://single-confirmation/characters/{key}/{purpose}",
                hashlib.sha256(asset_id.encode()).hexdigest(),
                content_type,
                ACTOR_ID,
            ),
        )
    conn.execute(
        "INSERT INTO person_identities (id, owner_user_id, display_name, authorization_status, "
        "authorization_asset_id, authorization_scope, source_asset_id, source_quality_status, "
        "status, created_by) VALUES (%s, %s, '隔离验收人物', 'AUTHORIZED', %s, %s, %s, "
        "'PASSED', 'ACTIVE', %s)",
        (
            identity_id,
            ACTOR_ID,
            f"character-authorization-{key}",
            json.dumps(["internal-short-video"]),
            f"character-source-{key}",
            ACTOR_ID,
        ),
    )
    conn.execute(
        "INSERT INTO character_personas (id, identity_id, name, usage_scope_json, created_by) "
        "VALUES (%s, %s, '隔离验收人物', %s, %s)",
        (persona_id, identity_id, json.dumps(["internal-short-video"]), ACTOR_ID),
    )
    conn.execute(
        "INSERT INTO character_versions (id, persona_id, version_number, status, "
        "persona_snapshot_json, provider, model, generation_params_json, template_version, "
        "template_hash, required_view_types_json, published_by, published_at, "
        "publication_snapshot_json, publication_hash, created_by) "
        "VALUES (%s, %s, 1, 'PUBLISHED', %s, 'fake_character', 'fake-v1', '{}', %s, %s, %s, "
        "%s, '2030-01-01T00:00:00+00:00', %s, %s, %s)",
        (
            character_version_id,
            persona_id,
            persona_snapshot_json,
            "single-confirmation-test-v1",
            template_hash,
            json.dumps(list(REQUIRED_CHARACTER_VIEW_TYPES)),
            ACTOR_ID,
            publication_json,
            hashlib.sha256(publication_json.encode()).hexdigest(),
            ACTOR_ID,
        ),
    )
    for asset_id, character_asset_id, view, _sha256 in rows:
        conn.execute(
            "INSERT INTO character_assets (id, character_version_id, asset_id, view_type, "
            "candidate_number, review_status, is_published_selection) "
            "VALUES (%s, %s, %s, %s, 1, 'APPROVED', 1)",
            (character_asset_id, character_version_id, asset_id, view),
        )


def _wallet(dsn: str) -> tuple[int, int]:
    with psycopg.connect(dsn) as raw:
        row = raw.execute(
            "SELECT available_credits, reserved_credits FROM wallets WHERE user_id = %s",
            (ACTOR_ID,),
        ).fetchone()
    assert row is not None
    return int(row[0]), int(row[1])


def test_replica_scene_defaults_are_unique_per_identity(dsn: str, client: TestClient) -> None:
    _, scene = _seed_case(dsn, duration_seconds=15, case_kind="scene-list")
    base, other, second = "old-base", "unrelated-base", "another-scene"

    def choices() -> dict[str, Any]:
        response = client.get("/api/viral/replica-pipelines/characters")
        assert response.status_code == 200, response.text
        return {item["characterVersionId"]: item for item in response.json()["characters"]}

    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        for key in (base, other):
            _seed_published_character(conn, character_version_id=key, scene=False)
        raw.execute(
            "UPDATE character_personas SET identity_id=%s WHERE id=%s",
            (f"identity-{scene}", f"persona-{base}"),
        )
    available = choices()
    assert base not in available and other not in available
    assert available[scene]["appearanceType"] == "scene"
    assert "工地讲解" in available[scene]["name"]
    assert available[scene]["baseCharacterVersionIds"] == [base]
    with psycopg.connect(dsn) as raw:
        _seed_published_character(BusinessConnection.postgres(raw), character_version_id=second)
        raw.execute(
            "UPDATE character_personas SET identity_id=%s WHERE id=%s",
            (f"identity-{scene}", f"persona-{second}"),
        )
    available = choices()
    assert available[scene]["baseCharacterVersionIds"] == []
    assert available[second]["baseCharacterVersionIds"] == []


def test_replica_scene_list_respects_upload_project_scope(dsn: str, client: TestClient) -> None:
    _, scene = _seed_case(dsn, duration_seconds=15, case_kind="project-scope")
    project_id = "scene-scope-project"
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "INSERT INTO projects (id, owner_user_id, name) VALUES (%s, %s, '场景范围')",
            (project_id, ACTOR_ID),
        )
        raw.execute(
            "UPDATE person_identities SET authorization_scope=%s WHERE id=%s",
            (json.dumps([project_id]), f"identity-{scene}"),
        )
    url = "/api/viral/replica-pipelines/characters"
    assert client.get(url, params={"project_id": "unavailable"}).status_code == 404
    catalog = client.get(url).json()["characters"]
    upload = client.get(url, params={"project_id": project_id}).json()["characters"]
    assert scene not in {item["characterVersionId"] for item in catalog}
    assert scene in {item["characterVersionId"] for item in upload}


@pytest.mark.parametrize(
    "case", ["base", "missing-front", "changed-after-quote", "changed-persona"]
)
def test_replica_blocks_invalid_look_without_spending(
    dsn: str, client: TestClient, case: str
) -> None:
    video_id, scene = _seed_case(dsn, duration_seconds=15, case_kind=case)
    before = _wallet(dsn)
    request = {
        "platform": "douyin",
        "video_id": video_id,
        "character_version_id": scene,
        "idempotency_key": f"scene-check-{case}",
    }
    start: dict[str, Any] = {"preprocess_acknowledged": True}
    if case == "changed-after-quote":
        response = client.post("/api/viral/replica-total-quote", json=request)
        assert response.status_code == 200, response.text
        quote = response.json()
        start.update(total_quote_token=quote["quoteToken"], max_total_credits=quote["totalCredits"])
    with psycopg.connect(dsn) as raw:
        if case == "base":
            request["character_version_id"] = "base-only"
            _seed_published_character(
                BusinessConnection.postgres(raw), character_version_id="base-only", scene=False
            )
        elif case == "changed-persona":
            raw.execute(
                "UPDATE character_versions SET persona_snapshot_json=jsonb_set("
                "persona_snapshot_json::jsonb, '{costume_description}', "
                "to_jsonb('黑色西装'::text))::text WHERE id=%s",
                (scene,),
            )
        else:
            raw.execute(
                "UPDATE character_assets SET is_published_selection=0 "
                "WHERE character_version_id=%s AND view_type='FRONT_FULL'",
                (scene,),
            )
    quoted = client.post("/api/viral/replica-total-quote", json=request)
    assert quoted.status_code == 422
    started = client.post("/api/viral/replica-pipelines", json={**request, **start})
    assert started.status_code == 422, started.text
    assert (
        quoted.json()["detail"]["code"]
        == started.json()["detail"]["code"]
        == "REPLICA_CHARACTER_NOT_FOUND"
    )
    assert _wallet(dsn) == before
    with psycopg.connect(dsn) as raw:
        assert (
            raw.execute(
                "SELECT id FROM replica_pipeline_tasks WHERE owner_user_id=%s", (ACTOR_ID,)
            ).fetchall()
            == []
        )


@pytest.mark.parametrize(
    ("duration_seconds", "expected_generation_credits"),
    [(15, 15), (24, 48)],
)
def test_total_quote_then_same_key_initiation_reserves_one_total_authorization(
    dsn: str,
    client: TestClient,
    duration_seconds: int,
    expected_generation_credits: int,
) -> None:
    """防止报价扣费、长档误价，或重试同键创建第二个自动复刻任务。"""
    video_id, character_version_id = _seed_case(dsn, duration_seconds=duration_seconds)
    idempotency_key = f"single-total-{duration_seconds}-seconds"
    before_quote = _wallet(dsn)

    quoted = client.post(
        "/api/viral/replica-total-quote",
        json={
            "platform": "douyin",
            "video_id": video_id,
            "character_version_id": character_version_id,
            "idempotency_key": idempotency_key,
        },
    )
    assert quoted.status_code == 200, quoted.text
    quote: dict[str, Any] = quoted.json()
    assert quote["durationSeconds"] == duration_seconds
    assert quote["generationCredits"] == expected_generation_credits
    assert quote["totalCredits"] == (24 if duration_seconds == 15 else 57)
    assert quote["totalCredits"] == (
        quote["analysisCredits"] + quote["firstFrameCredits"] + quote["generationCredits"]
    )
    assert isinstance(quote["quoteToken"], str) and quote["quoteToken"]
    # 取价必须无资金副作用，真正的预占发生在用户确认后的发起请求中。
    assert _wallet(dsn) == before_quote

    payload = {
        "platform": "douyin",
        "video_id": video_id,
        "character_version_id": character_version_id,
        "idempotency_key": idempotency_key,
        "preprocess_acknowledged": True,
        "total_quote_token": quote["quoteToken"],
        "max_total_credits": quote["totalCredits"],
    }
    started = client.post("/api/viral/replica-pipelines", json=payload)
    assert started.status_code == 202, started.text
    replay = client.post("/api/viral/replica-pipelines", json=payload)
    assert replay.status_code == 202, replay.text
    assert replay.json()["id"] == started.json()["id"]

    with psycopg.connect(dsn) as raw:
        count = raw.execute(
            "SELECT count(*) FROM replica_pipeline_tasks WHERE owner_user_id = %s",
            (ACTOR_ID,),
        ).fetchone()
    assert count is not None and int(count[0]) == 1


def _group_picture(*, count: int, replace_lead: bool) -> bytes:
    """四个固定站位便于隔离质检器从实际解码帧读取人数，第一位是目标主角。"""
    picture = np.full((568, 320, 3), (74, 54, 32), np.uint8)
    for index, shirt in enumerate(
        (
            (224, 136, 57) if replace_lead else (68, 68, 226),
            (98, 162, 101),
            (68, 153, 207),
            (176, 106, 136),
        )[:count]
    ):
        x = 40 + index * 80
        cv2.circle(picture, (x, 263), 13, (170, 204, 242), -1)
        cv2.rectangle(picture, (x - 15, 278), (x + 15, 340), shirt, -1)
    ok, encoded = cv2.imencode(".png", picture)
    assert ok
    return encoded.tobytes()


def _decode_picture(content: bytes) -> np.ndarray:
    picture = cv2.imdecode(np.frombuffer(content, np.uint8), cv2.IMREAD_COLOR)
    assert picture is not None
    return picture


def _picture_people(content: bytes) -> int:
    pixels = _decode_picture(content)
    return sum(int(pixels[263, 40 + index * 80, 2]) > 190 for index in range(4))


def _write_opening_clip(tmp_path: Path, fps: int) -> Path:
    """1 秒的测试片：0.26 秒之前纯红，之后整幅变蓝，用来区分开场与靠后的画面。"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("本地抽帧验收需要 ffmpeg")
    clip = tmp_path / "opening.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c=red:s=160x96:r={fps}:d=1",
            "-vf",
            "drawbox=c=blue:t=fill:enable='gte(t,0.26)'",
            "-vcodec",
            "mpeg4",
            str(clip),
        ],
        check=True,
        timeout=15,
    )
    return clip


@pytest.mark.parametrize("fps", [7, 24, 30])
def test_opening_frames_keep_decoded_time_and_exclude_late_duplicates(
    tmp_path: Path, fps: int
) -> None:
    from app.source_frames import REPLICA_OPENING_TIMESTAMPS, FFmpegSourceFrameExtractor

    clip = _write_opening_clip(tmp_path, fps)
    frames = FFmpegSourceFrameExtractor().extract(
        clip.read_bytes(), filename=clip.name, timestamps_seconds=REPLICA_OPENING_TIMESTAMPS
    )
    times = [frame.timestamp_seconds for frame in frames]
    assert 2 <= len(times) <= 5
    assert times == sorted(set(times))
    assert times[0] == 0
    assert all(0 <= t <= 0.25 for t in times)
    for frame in frames:
        t = frame.timestamp_seconds
        assert abs(t - round(t * fps) / fps) < 0.000001
        blue, _, red = _decode_picture(frame.image)[10, 10]
        assert red > blue


@pytest.mark.parametrize("fps", [7, 24, 30])
def test_later_opening_frames_keep_decoded_time_within_one_second(tmp_path: Path, fps: int) -> None:
    """补抽的 0.3–0.9 秒画面：解码时间落在这段里，取到的确实是 0.26 秒之后变蓝的画面。"""
    from app.source_frames import REPLICA_OPENING_FALLBACK_TIMESTAMPS, FFmpegSourceFrameExtractor

    clip = _write_opening_clip(tmp_path, fps)
    frames = FFmpegSourceFrameExtractor().extract(
        clip.read_bytes(),
        filename=clip.name,
        timestamps_seconds=REPLICA_OPENING_FALLBACK_TIMESTAMPS,
    )
    times = [frame.timestamp_seconds for frame in frames]
    assert 2 <= len(times) <= 5
    assert times == sorted(set(times))
    assert all(0.25 < t <= 0.91 for t in times)
    for frame in frames:
        t = frame.timestamp_seconds
        assert abs(t - round(t * fps) / fps) < 0.000001
        blue, _, red = _decode_picture(frame.image)[10, 10]
        assert blue > red


def _write_mp4_fixture(path: Path, *, duration_seconds: int, tone_hz: int, picture: bytes) -> bytes:
    """只生成本地可播放夹具，供应商响应内容不来自网络。"""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("ffmpeg is required to validate the local MP4 fixture")
    frame_path = path.with_suffix(".png")
    frame_path.write_bytes(picture)
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-loop",
            "1",
            "-framerate",
            "24",
            "-i",
            str(frame_path),
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={tone_hz}:sample_rate=48000",
            "-t",
            str(duration_seconds),
            "-shortest",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            str(path),
        ],
        check=True,
    )
    content = path.read_bytes()
    assert content[4:8] == b"ftyp"
    return content


def _mp4_duration_seconds(path: Path) -> float:
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        pytest.skip("ffprobe is required to verify the local MP4 fixture")
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return float(result.stdout.strip())


@pytest.fixture(scope="module")
def storage() -> FakeStorageAdapter:
    # 数据库跨案例复用同一素材哈希，模拟对象库也应保留先前写入的字节。
    return FakeStorageAdapter(provider="cos", bucket="single-confirmation")


def _seed_uploaded_source(
    dsn: str, *, duration_seconds: int, source_content: bytes
) -> tuple[str, str, str]:
    """上传来源既是报价输入，也是同一条 pipeline 后续分析的真实素材。"""
    _video_id, character_version_id = _seed_case(
        dsn, duration_seconds=duration_seconds, case_kind="upload"
    )
    project_id = f"single-confirmation-project-{duration_seconds}s"
    asset_id = f"single-confirmation-source-{duration_seconds}s"
    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        conn.execute(
            "INSERT INTO projects (id, owner_user_id, name) VALUES (%s, %s, '终态 MP4 验收')",
            (project_id, ACTOR_ID),
        )
        conn.execute(
            "INSERT INTO assets (id, project_id, kind, storage_uri, sha256, size_bytes, "
            "content_type, "
            "metadata_json, created_by_user_id) VALUES (%s, %s, 'reference_video', %s, %s, %s, "
            "'video/mp4', %s, %s)",
            (
                asset_id,
                project_id,
                f"cos://single-confirmation/reference-{duration_seconds}s.mp4",
                hashlib.sha256(source_content).hexdigest(),
                len(source_content),
                json.dumps(
                    {
                        "duration_seconds": duration_seconds,
                        "original_filename": f"四人看乡墅-{duration_seconds}秒.mp4",
                    }
                ),
                ACTOR_ID,
            ),
        )
    return project_id, asset_id, character_version_id


def _seed_catalog_cache(
    dsn: str,
    *,
    video_id: str,
    storage: Any,
    source_content: bytes,
) -> None:
    """把隔离下载得到的媒体放入真实目录导入仅读的共享缓存。"""
    from app.viral_media_preparation import MEDIA_PROCESSING_VERSION

    media_id = f"single-confirmation-catalog-media-{video_id}"
    scope = hashlib.sha256(
        f"{storage.cache_namespace}|{MEDIA_PROCESSING_VERSION}".encode()
    ).hexdigest()
    key = f"viral/prepared/{scope}/{hashlib.sha256(media_id.encode()).hexdigest()}/0.mp4"
    stored = storage.put_object(key, source_content, content_type="video/mp4")
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "UPDATE viral_videos SET collection_published = 1, pushed_at = now() "
            "WHERE platform = 'douyin' AND video_id = %s",
            (video_id,),
        )
        raw.execute(
            "INSERT INTO viral_content_sources "
            "(batch_id, source_kind, platform, video_id, keyword) "
            "VALUES (%s, 'admin_upload', 'douyin', %s, '')",
            (f"single-confirmation-catalog-batch-{video_id}", video_id),
        )
        raw.execute(
            "INSERT INTO viral_media_preparations "
            "(id, platform, video_id, media_kind, status, attempt, cache_scope, storage_uri) "
            "VALUES (%s, 'douyin', %s, 'video', 'SUCCEEDED', 0, %s, %s)",
            (media_id, video_id, scope, stored.uri),
        )
        raw.commit()


def _view_image(view: str) -> bytes:
    # 每个视角都用不同的有效图片，避免链路只对齐了元数据却传错图。
    color = 30 * (1 + REQUIRED_CHARACTER_VIEW_TYPES.index(view))
    ok, encoded = cv2.imencode(".png", np.full((64, 64, 3), color, np.uint8))
    assert ok
    return encoded.tobytes()


class _GroupQualityInspector(FakeFirstFrameQualityInspector):
    def inspect_source_frame_candidates(self, frames: list[Any]) -> Any:
        result = super().inspect_source_frame_candidates(frames)
        for frame, assessment in zip(frames, result.candidates, strict=True):
            assessment.person_count = _picture_people(frame.image)
        return result

    def inspect_candidate(self, **kwargs: Any) -> Any:
        assert [image.content for image in kwargs["character_reference_images"]] == [
            _view_image("FRONT_FULL")
        ]
        assert kwargs["expected_person_count"] == 4
        assert "讲解者" in kwargs["expected_subject"]
        result = super().inspect_candidate(**kwargs)
        return result.model_copy(
            update={
                "person_count": _picture_people(kwargs["candidate"].content),
                "other_people_preserved": True,
            }
        )


class _GroupImageProvider(ApilioImageProvider):
    """本地模拟异步生图，只接受已知回执；重复 POST 能由调用次数查出。"""

    def __init__(self, picture: bytes, *, frame_case: str) -> None:
        self.picture = picture
        self.calls = 0
        self.frame_case = frame_case
        self.interrupt_polling = frame_case == "receipt"

    @property
    def account_fingerprint(self) -> str:
        return hashlib.sha256(b"isolated-image-account").hexdigest()

    def submit_edit(self, **kwargs: Any) -> str:
        self.calls += 1
        assert [image.content for image in kwargs["character_reference_images"]] == [
            _view_image("FRONT_FULL")
        ]
        assert _picture_people(kwargs["source_image"].content) == 4
        if self.calls == 1 and self.frame_case == "unknown":
            raise RetryableImageProviderFailed("提交后连接中断")
        if self.calls == 1 and self.frame_case in {"rate-limit", "changed"}:
            if self.frame_case == "changed":
                self.provider_name = "other-image-service"
            raise RetryableImageProviderFailed("HTTP 429", rate_limited=True)
        return "isolated-original-receipt"

    def poll_edit(self, task_id: str, *, output_count: int) -> list[GeneratedImage]:
        assert task_id == "isolated-original-receipt"
        if self.interrupt_polling:
            raise OSError("隔离夹具模拟回执暂时无法读取")
        return [
            GeneratedImage(content=self.picture, content_type="image/png")
            for _ in range(output_count)
        ]


@pytest.mark.parametrize(
    ("source_kind", "duration_seconds", "candidate_people", "frame_case"),
    [
        ("upload", 15, 4, "normal"),
        ("upload", 24, 4, "receipt"),
        ("catalog", 15, 4, "normal"),
        ("catalog", 15, 4, "missed-wake"),
        ("catalog", 24, 4, "normal"),
        ("catalog", 15, 3, "normal"),
        ("catalog", 15, 4, "insufficient-total"),
        ("catalog", 15, 4, "insufficient-generation"),
        ("catalog", 15, 4, "insufficient-legacy"),
        ("catalog", 15, 4, "rate-limit"),
        ("catalog", 15, 4, "changed"),
        ("catalog", 15, 4, "unknown"),
    ],
)
def test_replica_pipeline_delivers_readable_mp4_or_stops_at_first_frame(
    dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    client: TestClient,
    source_kind: str,
    duration_seconds: int,
    candidate_people: int,
    frame_case: str,
    storage: FakeStorageAdapter,
) -> None:
    """真实编排验证成片、质检拒绝和首帧费用准入，仅媒体与模型边界使用隔离 Fake。"""
    from app.analysis import FakeGemini
    from app.generation import FakeH3Provider
    from app.generation_worker import run_pg_worker_once
    from app.source_frames import FFmpegSourceFrameExtractor

    storyboard = json.loads(
        FakeGemini().analyze(video_uri="fixture.mp4", duration_seconds=duration_seconds).text
    )
    for shot in storyboard["shots"]:
        shot.update(
            person_count=4, subject="最左侧穿红衣的讲解者", composition="四人同框，主讲人居左"
        )
    candidate = _group_picture(count=candidate_people, replace_lead=True)
    exercise_recovery = frame_case == "receipt"
    insufficient_balance = frame_case.startswith("insufficient-")
    image_provider = _GroupImageProvider(candidate, frame_case=frame_case)
    if frame_case == "missed-wake":

        def fail_wake(*args: object, **kwargs: object) -> None:
            raise psycopg.OperationalError("simulated wake failure")

        monkeypatch.setattr("app.replica_pipeline.wake_for_completed_task", fail_wake)
    monkeypatch.setattr("app.generation_worker._sleep_rate_limit_backoff", lambda *_args: None)
    recovered = False
    inspector = _GroupQualityInspector()
    reference_content = _write_mp4_fixture(
        tmp_path / f"reference-{duration_seconds}s.mp4",
        duration_seconds=duration_seconds,
        tone_hz=440,
        picture=_group_picture(count=4, replace_lead=False),
    )
    simulated_result = _write_mp4_fixture(
        tmp_path / f"simulated-result-{duration_seconds}s.mp4",
        duration_seconds=duration_seconds,
        tone_hz=880,
        picture=candidate,
    )
    if source_kind == "upload":
        project_id, source_asset_id, character_version_id = _seed_uploaded_source(
            dsn, duration_seconds=duration_seconds, source_content=reference_content
        )
        storage.put_object(
            f"reference-{duration_seconds}s.mp4", reference_content, content_type="video/mp4"
        )
        video_id = source_asset_id
    else:
        video_id, character_version_id = _seed_case(
            dsn,
            duration_seconds=duration_seconds,
            case_kind=f"catalog-{candidate_people}-{frame_case}",
        )
        project_id = None
        source_asset_id = None
        _seed_catalog_cache(
            dsn, video_id=video_id, storage=storage, source_content=reference_content
        )
    for view in REQUIRED_CHARACTER_VIEW_TYPES:
        storage.put_object(
            f"characters/{character_version_id}/{view.lower()}.png",
            _view_image(view),
            content_type="image/png",
        )
    provider = FakeH3Provider(result_content=simulated_result)
    idempotency_key = f"single-total-{source_kind}-{duration_seconds}-{candidate_people}"
    quote = client.post(
        "/api/viral/replica-total-quote",
        json={
            "platform": source_kind if source_kind == "upload" else "douyin",
            "video_id": video_id,
            **({"project_id": project_id} if project_id is not None else {}),
            "character_version_id": character_version_id,
            "idempotency_key": idempotency_key,
        },
    )
    assert quote.status_code == 200, quote.text
    total = 24 if duration_seconds == 15 else 57
    assert quote.json()["totalCredits"] == total
    start_payload: dict[str, Any] = {
        "character_version_id": character_version_id,
        "idempotency_key": idempotency_key,
        "preprocess_acknowledged": True,
    }
    if frame_case != "insufficient-legacy":
        start_payload.update(total_quote_token=quote.json()["quoteToken"], max_total_credits=total)
    if source_kind == "upload":
        start_path = "/api/viral/replica-pipelines/upload"
        start_payload.update(project_id=project_id, source_asset_id=source_asset_id)
    else:
        start_path = "/api/viral/replica-pipelines"
        start_payload.update(platform="douyin", video_id=video_id)
    started = client.post(start_path, json=start_payload)
    assert started.status_code == 202, started.text
    pipeline_id = str(started.json()["id"])

    def listed_task() -> dict[str, Any]:
        response = client.get("/api/viral/replica-pipelines")
        assert response.status_code == 200, response.text
        [item] = [item for item in response.json()["items"] if item["id"] == pipeline_id]
        return item

    initial = listed_task()
    assert initial["title"] == (
        f"四人看乡墅-{duration_seconds}秒" if source_kind == "upload" else "一次授权验收素材"
    )
    assert initial["status"] == "ENQUEUED" and not initial.get("batchId")
    replay = client.post(start_path, json=start_payload)
    assert replay.status_code == 202 and replay.json()["id"] == pipeline_id
    wait_after = {"insufficient-total": 3, "insufficient-generation": 5}.get(frame_case)
    resumed = False
    if insufficient_balance:
        # 另一笔消费用掉余额，授权任务只能暂停未开工阶段，旧客户端保留原失败出口。
        with psycopg.connect(dsn) as raw:
            raw.execute(
                "UPDATE wallets SET available_credits = %s WHERE user_id = %s",
                (wait_after or quote.json()["analysisCredits"], ACTOR_ID),
            )

    monkeypatch.setenv(DATABASE_URL_ENV, dsn)
    monkeypatch.delenv("VIDEO_REPLICA_CUSTOMER_PRODUCTION", raising=False)
    close_pg_pool()
    saw_uncertain = False
    # 全部候选未通过时，用户从候选池人工选定的那张（与客户端选图卡片同一请求）。
    human_choice: str | None = None
    observed_statuses: list[str] = []
    try:
        for turn in range(48):
            run_pg_worker_once(
                worker_id=f"single-confirmation-worker-{duration_seconds}-{turn}",
                storage=storage,
                first_frame_storage=storage,
                analysis_provider=FakeGemini(
                    analysis_json=json.dumps(storyboard, ensure_ascii=False)
                ),
                image_provider=image_provider,
                first_frame_quality_inspector=inspector,
                source_frame_extractor=FFmpegSourceFrameExtractor(),
                source_frame_quality_inspector=inspector,
                generation_provider=provider,
                # 一轮同时让该 pipeline 的子任务出队，避免父任务轮询优先级
                # 在单任务预算下饿死刚入队的分析/首帧/成片 worker。
                max_tasks=None,
            )
            with psycopg.connect(dsn) as raw:
                row = raw.execute(
                    "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s",
                    (pipeline_id,),
                ).fetchone()
                assert row is not None
                status = str(row[0])
                observed_statuses.append(status)
                if source_kind == "upload" and frame_case == "normal":
                    # 同一 Worker 处理完子任务后应能继续推进，不能依赖下方手动拨快轮询时钟。
                    assert turn == 0 and status == "DELIVERED"
                if frame_case == "missed-wake" and turn == 0:
                    # 通知丢失只影响时延。下方模拟原轮询到期，交付、调用次数与扣费断言共用。
                    assert status == "FIRST_FRAMING"
                if exercise_recovery and not recovered:
                    child = raw.execute(
                        "SELECT f.id, f.status, b.state FROM first_frame_tasks f "
                        "JOIN replica_pipeline_tasks p ON p.first_frame_task_id=f.id "
                        "JOIN billing_operations b ON b.source_id=f.id "
                        "AND b.service='first_frame' WHERE p.id=%s",
                        (pipeline_id,),
                    ).fetchone()
                    # 先让父任务完整观察一次未知结果，再核对并恢复它。
                    if child and child[1] == "SUBMISSION_UNCERTAIN" and saw_uncertain:
                        from app.image_tasks import (
                            apply_first_frame_reconcile,
                            first_frame_reconcile_decision,
                            prepare_first_frame_reconcile,
                        )

                        assert status == "FIRST_FRAMING" and child[2] == "PENDING"
                        image_provider.interrupt_polling = False
                        plan = prepare_first_frame_reconcile(
                            BusinessConnection.postgres(raw), task_id=child[0]
                        )
                        raw.commit()
                        decision, code = first_frame_reconcile_decision(plan, image_provider)
                        assert decision == "RESUME"
                        apply_first_frame_reconcile(
                            BusinessConnection.postgres(raw),
                            task_id=child[0],
                            decision=decision,
                            detail_code=code,
                            actor=CurrentUser(
                                id=ACTOR_ID,
                                username=ACTOR_ID,
                                display_name="测试运维",
                                role="employee",
                            ),
                        )
                        recovered = True
                    elif child and child[1] == "SUBMISSION_UNCERTAIN":
                        from app.usage_billing import reconcile_operations

                        reconcile_operations(BusinessConnection.postgres(raw))
                        saw_uncertain = True
                if status == "FIRST_FRAMING":
                    assert listed_task()["status"] == "FIRST_FRAMING"
                    if frame_case == "unknown" and image_provider.calls:
                        assert listed_task()["firstFrame"]["reviewState"] == "submission_uncertain"
                        if saw_uncertain:
                            break
                        saw_uncertain = True
                review = (row[1].get("firstFrame") or {}).get("review")
                if candidate_people != 4 and review and human_choice is None:
                    # 付费三张 + 平台承担三张全部未通过：不判失败、不多收钱，
                    # 转人工从候选池选图。
                    assert status == "FIRST_FRAMING" and image_provider.calls == 6
                    assert _wallet(dsn) == (10000 - 3 - 6, 0)
                    human_choice = review["assetIds"][-1]
                    chosen = client.post(
                        f"/api/projects/{listed_task()['projectId']}/first-frames/confirm",
                        json={
                            "first_frame_asset_id": human_choice,
                            "allow_unverified": True,
                            "first_frame_candidates_version_id": review["candidatesVersionId"],
                        },
                    )
                    assert chosen.status_code == 200, chosen.text
                if frame_case == "changed" and status == "FAILED":
                    assert row[1]["failureCode"] == "IMAGE_TASK_PROVIDER_CHANGED"
                    break
                if wait_after and row[1].get("balanceWait"):
                    assert not resumed and status == (
                        "FIRST_FRAMING" if wait_after == 3 else "COMPOSING"
                    )
                    assert image_provider.calls == (0 if wait_after == 3 else 1)
                    assert _wallet(dsn) == (0, 0)
                    assert "充值" in listed_task()["progress"]["label"]
                    assert raw.execute(
                        "SELECT count(*) FROM generation_batches WHERE project_id=%s",
                        (initial["projectId"],),
                    ).fetchone() == (0,)
                    raw.execute(
                        "UPDATE wallets SET available_credits=%s WHERE user_id=%s",
                        (10000 - wait_after, ACTOR_ID),
                    )
                    resumed = True
                if frame_case == "insufficient-legacy" and status == "FAILED":
                    assert row[1]["failureCode"] == "INSUFFICIENT_CREDITS"
                    break
                if status == "DELIVERED":
                    break
                assert status not in {"FAILED", "CANCELLED", "AWAIT_CONFIRM"}, json.dumps(
                    row[1], ensure_ascii=False
                )
                raw.execute(
                    "UPDATE replica_pipeline_tasks SET next_poll_at = now(), "
                    "locked_by = NULL, locked_until = NULL WHERE id = %s",
                    (pipeline_id,),
                )
                raw.commit()
        else:
            pytest.fail(
                f"pipeline did not reach DELIVERED through the normal worker: {observed_statuses}"
            )
    finally:
        close_pg_pool()

    assert recovered == exercise_recovery
    final_item = listed_task()
    assert final_item["title"] == initial["title"]
    assert resumed == bool(wait_after)
    if frame_case == "insufficient-legacy":
        assert "积分不足" in final_item["failure"]["message"]
        assert final_item["status"] == "FAILED" and not final_item.get("batchId")
        assert _wallet(dsn) == (0, 0)
        with psycopg.connect(dsn) as raw:
            assert raw.execute(
                "SELECT count(*) FROM first_frame_tasks WHERE project_id = %s",
                (final_item["projectId"],),
            ).fetchone() == (0,)
        assert image_provider.calls == 0
        return
    # 首张通过即停只出 1 张；全部未通过时付费 3 张 + 平台承担 3 张；
    # 首张被明确限流后由同一任务续做，多一次上游调用。
    all_rejected = candidate_people != 4
    assert image_provider.calls == (6 if all_rejected else (2 if frame_case == "rate-limit" else 1))
    if frame_case in {"changed", "unknown"}:
        assert not final_item.get("batchId")
        if frame_case == "unknown":
            # 总价授权下逐张入队：回执不明的那一张预占 2 积分，保留待核对、不重发。
            assert _wallet(dsn) == (10000 - 3 - 2, 2)
        else:
            assert _wallet(dsn) == (9997, 0)
        return
    if frame_case == "rate-limit":
        with psycopg.connect(dsn) as raw:
            assert raw.execute(
                "SELECT f.attempt, b.state FROM first_frame_tasks f "
                "LEFT JOIN billing_operations b ON b.source_id=f.id AND b.service='first_frame' "
                "WHERE f.project_id = %s",
                (final_item["projectId"],),
            ).fetchall() == [(2, "SUCCEEDED")]
    response = client.get(f"/api/viral/replica-pipelines/{pipeline_id}")
    assert response.status_code == 200, response.text
    detail = response.json()
    assert detail["title"] == final_item["title"]
    assert detail["status"] == final_item["status"]
    assert detail["feeSummary"]["totalAuthorization"] == {
        "maxCredits": total,
        "settledCredits": total if all_rejected else total - 4,
        "reservedCredits": 0,
        "newCredits": 0,
    }
    if all_rejected:
        assert human_choice is not None
        assert detail["feeSummary"]["settledCredits"] == 3 + 6
        assert detail["feeSummary"]["reservedCredits"] == 0
        assert all(
            "PERSON_COUNT_INVALID" in item["issueCodes"]
            for item in detail["firstFrame"]["candidates"]
        )
        assert detail["firstFrame"]["checkedCount"] == 6
        assert detail["firstFrame"]["passedCount"] == 0
    assert final_item["status"] == "DELIVERED" and final_item["batchId"]
    with psycopg.connect(dsn) as raw:
        pipeline = raw.execute(
            "SELECT status, batch_id, awaiting_since, project_id, import_task_id "
            "FROM replica_pipeline_tasks WHERE id = %s",
            (pipeline_id,),
        ).fetchone()
        assert pipeline is not None and pipeline[0] == "DELIVERED" and pipeline[1]
        # 总报价后的发起就是唯一人工确认；全程不应落回旧的首帧确认状态。
        assert "AWAIT_CONFIRM" not in observed_statuses
        assert pipeline[2] is None
        if source_kind == "catalog":
            import_task = raw.execute(
                "SELECT status, source_asset_id FROM viral_import_tasks WHERE id = %s",
                (str(pipeline[4]),),
            ).fetchone()
            assert import_task is not None and import_task[0] == "SUCCEEDED" and import_task[1]
        batch_count = raw.execute(
            "SELECT count(*) FROM generation_batches WHERE project_id = %s", (str(pipeline[3]),)
        ).fetchone()
        assert batch_count is not None and int(batch_count[0]) == 1
        task_row = raw.execute(
            "SELECT id, status, archive_status, provider, provider_result_url, "
            "quality_status, prompt_snapshot_json "
            "FROM generation_tasks "
            "WHERE batch_id = %s",
            (str(pipeline[1]),),
        ).fetchone()
        assert task_row is not None
        assert task_row[1:4] == ("SUCCEEDED", "DIRECT", "metaso")
        # 成片自动核对已停掉：直接交付并落「无需质检」，状态接口也不带复核标记。
        assert task_row[5] == "NOT_REQUIRED"
        assert "reviewRequired" not in detail
        snapshot = json.loads(task_row[6])
        binding = raw.execute(
            "SELECT p.character_version_id, p.stage_detail->'firstFrame', "
            "f.request_json::jsonb, v.payload_json::jsonb, s.character_version_id "
            "FROM replica_pipeline_tasks p JOIN first_frame_tasks f ON f.id=p.first_frame_task_id "
            "JOIN versions v ON v.id=p.stage_detail#>>'{firstFrame,candidatesVersionId}' "
            "JOIN character_reference_selections s "
            "ON s.id=p.stage_detail#>>'{firstFrame,characterReferenceSelectionId}' "
            "WHERE p.id=%s",
            (pipeline_id,),
        ).fetchone()
        assert binding is not None
        selected, frame, request, candidates, reference_version = binding
        assert selected == reference_version == frame["characterVersionId"] == character_version_id
        assert request["character_version_id"] == selected
        assert request["character_reference_selection_id"] == frame["characterReferenceSelectionId"]
        assert candidates["project_appearance"]["scene_look_version_id"] == selected
        assert candidates["character_reference_asset_roles"] == ["scene_image"]
        assert candidates["character_reference_asset_ids"] == [
            f"character-image-{character_version_id}-front_full"
        ]
        assert snapshot["first_frame_asset_id"] == frame["firstFrameAssetId"]
        assert snapshot["character_version_id"] == selected
        assert (
            snapshot["character_reference_selection_id"] == frame["characterReferenceSelectionId"]
        )
        assert snapshot["template_version"] == "h3.replica.final.v8"
        assert snapshot["context_ir_enabled"] is False
        assert snapshot["replica_guard_hash"]
        generation_intent = raw.execute(
            "SELECT count(*) FROM replica_pipeline_submit_intents "
            "WHERE pipeline_id = %s AND sub_task_id = %s AND domain = 'generation'",
            (pipeline_id, str(task_row[0])),
        ).fetchone()
        assert generation_intent is not None and int(generation_intent[0]) == 1
        # 付费候选都有账单并已按张结算；平台承担的候选没有账单。
        operations = raw.execute(
            "SELECT t.status, b.state, count(*) FROM first_frame_tasks t "
            "LEFT JOIN billing_operations b ON b.source_id = t.id "
            "AND b.service='first_frame' "
            "WHERE t.request_json::jsonb->>'pipeline_id' = %s GROUP BY 1, 2 ORDER BY 3",
            (pipeline_id,),
        ).fetchall()
        assert operations == (
            [("SUCCEEDED", "SUCCEEDED", 3), ("SUCCEEDED", None, 3)]
            if all_rejected
            else [("SUCCEEDED", "SUCCEEDED", 1)]
        )
        wallet = raw.execute(
            "SELECT available_credits, reserved_credits FROM wallets WHERE user_id = %s",
            (ACTOR_ID,),
        ).fetchone()
        # 首帧按实际生成张数结算：报价里的首帧 3 张是预算上限，不是固定收费。
        first_frame_charged = 6 if all_rejected else 2
        assert wallet == (10000 - total + 6 - first_frame_charged, 0)
    delivered = tmp_path / f"delivered-{duration_seconds}s.mp4"
    delivered.write_bytes(provider.download_result(str(task_row[4] or "")))
    assert delivered.read_bytes()[4:8] == b"ftyp"
    assert (
        hashlib.sha256(delivered.read_bytes()).digest() == hashlib.sha256(simulated_result).digest()
    )
    assert (
        hashlib.sha256(delivered.read_bytes()).digest()
        != hashlib.sha256(reference_content).digest()
    )
    assert _mp4_duration_seconds(delivered) == pytest.approx(duration_seconds, abs=0.05)
    if source_kind == "catalog" and duration_seconds == 15 and frame_case == "normal":
        calls_before_reuse = image_provider.calls
        _check_reanalysis_reuse(dsn, client, str(pipeline[3]), character_version_id)
        # 复用已付费的首帧：二次拆解后不得再触发生图。
        assert image_provider.calls == calls_before_reuse


def _check_reanalysis_reuse(
    dsn: str, client: TestClient, project_id: str, character_version_id: str
) -> None:
    """用真实编排已付费的首帧复现二次拆解，复核后应能直接编译且不再扣费。"""
    from fastapi import HTTPException

    from app.analysis import insert_version
    from app.first_frames import confirm_first_frame
    from app.generation import (
        PromptCompileRequest,
        ScriptRequest,
        compile_prompt_version,
        create_script_version,
        require_confirmed_first_frame,
    )
    from app.source_frames import latest_version

    base = f"/api/projects/{project_id}/first-frames"
    previous = client.get(f"{base}/latest").json()
    asset_id = client.get(f"{base}/selection/latest").json()["payload"]["first_frame_asset_id"]
    original = {
        "first_frame_asset_id": asset_id,
        "first_frame_candidates_version_id": previous["id"],
    }
    assert client.post(f"{base}/confirm", json=original).status_code == 200

    def balances_and_counts():
        with psycopg.connect(dsn) as raw:
            return _wallet(dsn), raw.execute(
                """SELECT (SELECT count(*) FROM first_frame_tasks),
                          (SELECT count(*) FROM assets),
                          (SELECT count(*) FROM versions WHERE kind='first_frame_candidates'),
                          (SELECT count(*) FROM wallet_transactions),
                          (SELECT count(*) FROM billing_operations)"""
            ).fetchone()

    before = balances_and_counts()
    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        analysis = latest_version(conn, project_id, "analysis")
        shot = latest_version(conn, project_id, "shot_card")
        assert analysis and shot
        analysis_payload = json.loads(str(analysis["payload_json"]))
        shot_payload = json.loads(str(shot["payload_json"]))
        for data in (analysis_payload["analysis"], shot_payload):
            data["shots"][0]["subject"] = "左侧正在讲解的人物"
        updated = insert_version(
            conn,
            project_id=project_id,
            asset_id=analysis["asset_id"],
            kind="analysis",
            created_by_user_id=ACTOR_ID,
            payload=analysis_payload,
        )
        shot_payload["source_analysis_version_id"] = updated["id"]
        card = insert_version(
            conn,
            project_id=project_id,
            asset_id=analysis["asset_id"],
            kind="shot_card",
            created_by_user_id=ACTOR_ID,
            payload=shot_payload,
        )
        with pytest.raises(HTTPException) as stale:
            require_confirmed_first_frame(
                conn, project_id=project_id, first_frame_asset_id=asset_id
            )
        assert stale.value.detail["code"] == "FIRST_FRAME_CONFIRMATION_REQUIRED"

    latest = client.get(f"{base}/latest")
    assert latest.status_code == 409
    assert latest.json()["detail"]["code"] == "FIRST_FRAME_CANDIDATES_STALE"
    target = {
        "analysis_version_id": updated["id"],
        "shot_card_version_id": card["id"],
        "candidates_version_id": previous["id"],
    }
    assert latest.json()["detail"]["reuse"] == target
    request = {
        **original,
        "reuse_analysis_version_id": updated["id"],
        "reuse_shot_card_version_id": card["id"],
    }
    assert client.post(f"{base}/confirm", json=original).status_code == 409
    for key in (
        "reuse_analysis_version_id",
        "reuse_shot_card_version_id",
        "first_frame_candidates_version_id",
    ):
        assert client.post(f"{base}/confirm", json={**request, key: "expired"}).status_code == 409
        partial = {k: v for k, v in request.items() if k != key}
        assert client.post(f"{base}/confirm", json=partial).status_code == 422
    wrong_asset = {**request, "first_frame_asset_id": "not-in-set"}
    assert client.post(f"{base}/confirm", json=wrong_asset).status_code == 422
    selected = client.post(f"{base}/confirm", json=request)
    assert selected.status_code == 200, selected.text
    assert selected.json()["payload"]["reuse"] == target
    assert selected.json()["payload"]["review_mode"] == "HUMAN_CONFIRMATION"
    assert client.post(f"{base}/confirm", json=request).json()["id"] == selected.json()["id"]
    assert client.get(f"{base}/latest").json()["id"] == previous["id"]

    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        user = CurrentUser(id=ACTOR_ID, username=ACTOR_ID, display_name="用户", role="customer")
        text = shot_payload["original_script"]
        script = create_script_version(
            conn,
            project_id=project_id,
            actor=user,
            request=ScriptRequest(
                source="original" if text else "no_narration",
                text=text,
                shot_card_version_id=card["id"],
            ),
        )
        prompt = compile_prompt_version(
            conn,
            project_id=project_id,
            actor=user,
            request=PromptCompileRequest(
                script_version_id=script["id"],
                shot_card_version_id=card["id"],
                first_frame_asset_id=asset_id,
                output_duration_seconds=15,
            ),
        )
        compiled = json.loads(str(prompt["payload_json"]))
        assert compiled["first_frame_shot_card_version_id"] == card["id"]
        assert compiled["first_frame_asset_id"] == asset_id

        # 模拟另一个窗口换片、重选画面、生成新候选或再次保存分镜。
        # 每次回滚到同一已确认状态，旧请求不能降级成历史图确认。
        for kind in ("source_frame_selection", "first_frame_candidates", "shot_card"):
            with raw.transaction(force_rollback=True):
                previous_version = latest_version(conn, project_id, kind)
                assert previous_version is not None
                insert_version(
                    conn,
                    project_id=project_id,
                    kind=kind,
                    created_by_user_id=ACTOR_ID,
                    asset_id=previous_version["asset_id"],
                    payload=json.loads(str(previous_version["payload_json"])),
                    commit=False,
                )
                with pytest.raises(HTTPException) as stale:
                    confirm_first_frame(conn, project_id=project_id, actor=user, **request)
                assert stale.value.detail["code"] == "FIRST_FRAME_CANDIDATES_STALE"
                with pytest.raises(HTTPException) as blocked:
                    require_confirmed_first_frame(
                        conn, project_id=project_id, first_frame_asset_id=asset_id
                    )
                assert blocked.value.detail["code"] == "FIRST_FRAME_CONFIRMATION_REQUIRED"
        with raw.transaction(force_rollback=True):
            raw.execute(
                """INSERT INTO assets (id, project_id, kind, storage_uri, sha256, size_bytes,
                    content_type, created_by_user_id) VALUES ('other-video', %s, 'reference_video',
                    'fake://other.mp4', %s, 1024, 'video/mp4', %s)""",
                (project_id, "a" * 64, ACTOR_ID),
            )
            with pytest.raises(HTTPException) as replaced:
                confirm_first_frame(conn, project_id=project_id, actor=user, **request)
            assert replaced.value.detail["code"] == "FIRST_FRAME_CANDIDATES_STALE"
            # 原片按东八区写入，换片按 UTC 写入。新片晚一微秒，日期文本却小一天。
            raw.execute(
                """UPDATE assets SET created_at = CASE WHEN id = 'other-video'
                       THEN '2026-12-29 16:00:00.000001+00' ELSE '2026-12-30 00:00:00+08' END
                   WHERE project_id = %s AND id IN (%s, 'other-video')""",
                (project_id, analysis["asset_id"]),
            )
            with pytest.raises(HTTPException) as mixed_zone:
                confirm_first_frame(conn, project_id=project_id, actor=user, **request)
            assert mixed_zone.value.detail["code"] == "FIRST_FRAME_CANDIDATES_STALE"
            with pytest.raises(HTTPException) as blocked:
                require_confirmed_first_frame(
                    conn, project_id=project_id, first_frame_asset_id=asset_id
                )
            assert blocked.value.detail["code"] == "FIRST_FRAME_CONFIRMATION_REQUIRED"
            # 同为午夜，东九区比东八区早一小时，原片仍为最新时应能复用。
            raw.execute(
                "UPDATE assets SET created_at = '2026-12-30 00:00:00+09' WHERE id = 'other-video'"
            )
            reused = confirm_first_frame(conn, project_id=project_id, actor=user, **request)
            assert reused["id"] == selected.json()["id"]
            require_confirmed_first_frame(
                conn, project_id=project_id, first_frame_asset_id=asset_id
            )
        with raw.transaction(force_rollback=True):
            raw.execute(
                """INSERT INTO analysis_tasks (id, project_id, asset_id, created_by_user_id,
                   duration_seconds, status) VALUES ('refresh', %s, %s, %s, 15, 'RUNNING')""",
                (project_id, analysis["asset_id"], ACTOR_ID),
            )
            with pytest.raises(HTTPException) as busy:
                confirm_first_frame(conn, project_id=project_id, actor=user, **request)
            assert busy.value.detail["code"] == "FIRST_FRAME_INPUTS_UPDATING"
        raw.execute(
            "UPDATE character_versions SET status='ARCHIVED' WHERE id=%s", (character_version_id,)
        )
    unavailable = client.get(f"{base}/latest")
    assert unavailable.status_code == 409 and "reuse" not in unavailable.json()["detail"]
    assert client.post(f"{base}/confirm", json=request).status_code == 409
    assert balances_and_counts() == before


def _seed_failed_pipeline_for_list(dsn: str, *, suffix: str) -> str:
    """直接落一条已失败的一键记录，供列表接口的查询串契约用例使用。"""
    project_id = f"wire-project-{suffix}"
    pipeline_id = f"wire-pipeline-{suffix}"
    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        conn.execute(
            "INSERT INTO users (id, username, display_name, role) VALUES (%s, %s, %s, 'customer') "
            "ON CONFLICT (id) DO NOTHING",
            (ACTOR_ID, ACTOR_ID, ACTOR_ID),
        )
        conn.execute(
            "INSERT INTO projects (id, owner_user_id, name) VALUES (%s, %s, %s)",
            (project_id, ACTOR_ID, "按项目过滤契约"),
        )
        conn.execute(
            """
            INSERT INTO replica_pipeline_tasks (
                id, owner_user_id, project_id, platform, video_id, request_hash,
                status, stage, character_version_id, project_fingerprint,
                idempotency_key, next_poll_at, stage_detail
            ) VALUES (%s, %s, %s, 'wechat_channels', %s, %s, 'FAILED', 'first_frame:failed',
                'character', %s, %s, now(), '{}')
            """,
            (
                pipeline_id,
                ACTOR_ID,
                project_id,
                f"catalog-{suffix}",
                f"hash-{suffix}",
                f"fingerprint-{suffix}",
                f"{ACTOR_ID}:key-{suffix}",
            ),
        )
    return pipeline_id


def test_pipeline_list_reads_project_id_filter_from_the_query_string(
    client: TestClient, dsn: str
) -> None:
    """按项目过滤走真实查询串，参数名两端必须是同一个.

    直调路由函数的用例绕开了查询串：客户端发 projectId、服务端读 project_id 时，
    过滤被静默忽略，会把别的项目一键选的角色沿用到当前项目（2026-12-20 评审）。
    """
    first = _seed_failed_pipeline_for_list(dsn, suffix="a")
    _seed_failed_pipeline_for_list(dsn, suffix="b")

    response = client.get(
        "/api/viral/replica-pipelines",
        params={"limit": 1, "project_id": "wire-project-a"},
    )

    assert response.status_code == 200
    assert [item["id"] for item in response.json()["items"]] == [first]
    assert response.json()["total"] == 1
