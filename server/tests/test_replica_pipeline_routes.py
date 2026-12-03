"""M7 全自动复刻路由：端点注册、总开关与人物预检（真库单测）.

路由是薄壳（参数校验 → 核心服务 → HTTP 映射）：核心状态机/资金闸门已在
test_replica_pipeline_* 套件覆盖。本套件验证三层：
- 六个端点已挂载到主应用（POST 发起 / GET 状态 / confirm / cancel /
  regenerate / accept-partial）；
- 总开关（runtime_settings.replica_pipeline_enabled，默认关）门禁新发起；
- 人物预检：归属链校验失败在**收费拆解之前**拒绝（方案 §0 拍板）。
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from pg_test_kit import (
    create_test_database,
    drop_test_database,
    require_pg_or_explicit_skip,
    upgrade_test_database_to_head,
)

from app import replica_pipeline as rp
from app.db_portable import BusinessConnection

DATABASE = "rplc_pipeline_routes_test"


def _seed_user(conn: BusinessConnection, user_id: str) -> None:
    conn.execute(
        "INSERT INTO users (id, username, display_name, role) VALUES (%s, %s, %s, 'customer') "
        "ON CONFLICT (id) DO NOTHING",
        (user_id, user_id, user_id),
    )


@pytest.fixture(scope="module", autouse=True)
def _require_pg() -> None:
    require_pg_or_explicit_skip()


@pytest.fixture(scope="module")
def dsn() -> Iterator[str]:
    dsn = create_test_database(DATABASE)
    upgrade_test_database_to_head(dsn)
    try:
        yield dsn
    finally:
        drop_test_database(DATABASE)


@pytest.fixture()
def biz(dsn: str) -> Iterator[BusinessConnection]:
    with psycopg.connect(dsn) as raw:
        yield BusinessConnection.postgres(raw)


def test_routes_registered_on_main_app() -> None:
    """六个端点挂在主应用上（方法+路径契约）.

    主应用的 include_router 是 lazy wrapper（_IncludedRouter），直接遍历
    app.routes 看不到子路由——用 OpenAPI schema 断言注册结果。
    """
    from app.main import app

    paths = app.openapi()["paths"]
    assert "post" in paths["/api/viral/replica-total-quote"]
    assert "post" in paths["/api/viral/replica-guide/seen"]
    assert "post" in paths["/api/viral/replica-pipelines"]
    assert "post" in paths["/api/viral/replica-pipelines/upload"]
    assert "get" in paths["/api/viral/replica-pipelines/active"]
    assert "get" in paths["/api/viral/replica-pipelines/{pipeline_id}"]
    for suffix in ("confirm", "cancel", "regenerate", "accept-partial"):
        entry = paths[f"/api/viral/replica-pipelines/{{pipeline_id}}/{suffix}"]
        assert "post" in entry


def test_replica_guide_is_claimed_once_per_account_and_preserves_preferences(
    biz: BusinessConnection,
) -> None:
    from contextlib import contextmanager
    from types import SimpleNamespace

    from app.replica_pipeline_routes import ReplicaGuideSeenRequest, mark_replica_guide_seen

    _seed_user(biz, "guide-new")
    _seed_user(biz, "guide-legacy")
    biz.execute(
        "INSERT INTO studio_notification_preferences (user_id, prefs_json) VALUES (%s, %s)",
        ("guide-new", json.dumps({"enabled": False, "receipts": {"task": "saved"}})),
    )

    @contextmanager
    def write(user_id: str):
        yield biz, SimpleNamespace(id=user_id)

    new = SimpleNamespace(write=lambda: write("guide-new"))
    legacy = SimpleNamespace(write=lambda: write("guide-legacy"))
    assert mark_replica_guide_seen(ReplicaGuideSeenRequest(), new) == {"show": True}
    assert mark_replica_guide_seen(ReplicaGuideSeenRequest(), new) == {"show": False}
    assert mark_replica_guide_seen(ReplicaGuideSeenRequest(previously_seen=True), legacy) == {
        "show": False
    }
    assert mark_replica_guide_seen(ReplicaGuideSeenRequest(), legacy) == {"show": False}
    prefs = biz.execute(
        "SELECT prefs_json FROM studio_notification_preferences WHERE user_id = %s",
        ("guide-new",),
    ).fetchone()
    assert prefs is not None
    assert json.loads(str(prefs["prefs_json"])) == {
        "enabled": False,
        "receipts": {"task": "saved"},
        "replica_guide_seen": True,
    }


def test_switch_defaults_off_and_gates_new_initiation(biz: BusinessConnection) -> None:
    """总开关默认关闭：require_pipeline_enabled 拒绝新发起（方案 §6/§8）."""
    # 迁移默认 false；确保测试库单行存在。
    biz.execute("INSERT INTO runtime_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING")
    biz.execute("UPDATE runtime_settings SET replica_pipeline_enabled = false WHERE id = 1")
    assert rp.pipeline_enabled(biz) is False
    with pytest.raises(rp.ReplicaPipelineError) as excinfo:
        rp.require_pipeline_enabled(biz)
    assert excinfo.value.code == "REPLICA_PIPELINE_DISABLED"
    biz.execute("UPDATE runtime_settings SET replica_pipeline_enabled = true WHERE id = 1")
    assert rp.pipeline_enabled(biz) is True
    rp.require_pipeline_enabled(biz)  # 不抛
    biz.execute("UPDATE runtime_settings SET replica_pipeline_enabled = false WHERE id = 1")


def _seed_character_chain(
    conn: BusinessConnection,
    *,
    owner: str,
    character_version_id: str,
    identity_status: str = "ACTIVE",
) -> None:
    """造归属链：character_versions → character_personas → person_identities."""
    _seed_user(conn, owner)
    conn.execute(
        "INSERT INTO person_identities (id, owner_user_id, display_name, status, "
        "authorization_status, authorization_scope, created_by) "
        "VALUES (%s, %s, 't', %s, 'AUTHORIZED', 'replica', %s) ON CONFLICT (id) DO NOTHING",
        (f"pi-{character_version_id}", owner, identity_status, owner),
    )
    conn.execute(
        "INSERT INTO character_personas (id, identity_id, name) VALUES (%s, %s, 'p') "
        "ON CONFLICT (id) DO NOTHING",
        (f"persona-{character_version_id}", f"pi-{character_version_id}"),
    )
    conn.execute(
        "INSERT INTO characters (id, name, is_active, created_by_user_id) "
        "VALUES (%s, 'c', 1, %s) ON CONFLICT (id) DO NOTHING",
        (f"char-{character_version_id}", owner),
    )
    conn.execute(
        "INSERT INTO character_versions (id, persona_id, version_number, status, "
        "persona_snapshot_json, published_at, publication_snapshot_json, publication_hash) "
        "VALUES (%s, %s, 1, 'PUBLISHED', '{\"name\": \"x\"}', '2026-11-01T00:00:00Z', "
        "'{}', '" + "a" * 64 + "') ON CONFLICT (id) DO NOTHING",
        (character_version_id, f"persona-{character_version_id}"),
    )


def test_suspension_resume_restores_pickability(biz: BusinessConnection) -> None:
    """关闭→挂起→重开→恢复（评审 B-r1#2）：挂起行原设计不被领取，
    重开后必须由恢复扫描清屏障并重新可领."""
    from app import replica_pipeline_confirm as confirm_module

    _seed_user(biz, "u-sus")
    biz.execute(
        "INSERT INTO projects (id, owner_user_id, name) VALUES ('p-sus','u-sus','t') "
        "ON CONFLICT (id) DO NOTHING"
    )
    biz.execute(
        "INSERT INTO replica_pipeline_tasks (id, owner_user_id, project_id, platform, "
        "video_id, request_hash, status, stage, character_version_id, project_fingerprint, "
        "idempotency_key, next_poll_at) "
        "VALUES ('rplc-sus','u-sus','p-sus','douyin','v1','h','ENQUEUED','initiated',"
        "'char-1','fp','idem-sus', now() - interval '1 minute') ON CONFLICT (id) DO NOTHING"
    )
    # 模拟关闭后的挂起（drive 的挂起分支）。
    biz.execute("UPDATE replica_pipeline_tasks SET suspended_at = now() WHERE id = 'rplc-sus'")
    assert rp.acquire_replica_pipeline(biz, worker_id="w1") is None  # 挂起行不可领
    # 重开：恢复扫描清屏障并累计挂起时长。
    resumed = confirm_module.resume_suspended_pipelines(biz)
    assert resumed == 1
    row = biz.execute(
        "SELECT suspended_at, suspended_seconds_total FROM replica_pipeline_tasks "
        "WHERE id = 'rplc-sus'"
    ).fetchone()
    assert row is not None
    assert row["suspended_at"] is None and int(row["suspended_seconds_total"]) >= 0
    lease = rp.acquire_replica_pipeline(biz, worker_id="w2")  # 恢复后可领
    assert lease is not None and lease.id == "rplc-sus"


def test_worker_sweep_resumes_only_when_switch_on(biz: BusinessConnection) -> None:
    """worker 维护扫描（评审 B-r2#2）：开关关闭只过期不恢复；开启才唤醒挂起行.

    sweep 的自建事务连接注入为 biz（同一事务可见），worker 真实调用点由
    源码断言钉死（run_pg_worker_once 每轮维护段调用）。
    """
    import inspect

    from app import generation_worker as worker_module

    source = inspect.getsource(worker_module.run_pg_worker_once)
    assert "sweep_replica_pipelines(" in source
    _seed_user(biz, "u-sweep")
    biz.execute(
        "INSERT INTO projects (id, owner_user_id, name) VALUES ('p-sweep','u-sweep','t') "
        "ON CONFLICT (id) DO NOTHING"
    )
    biz.execute(
        "INSERT INTO replica_pipeline_tasks (id, owner_user_id, project_id, platform, "
        "video_id, request_hash, status, stage, character_version_id, "
        "project_fingerprint, idempotency_key, next_poll_at, suspended_at) "
        "VALUES ('rplc-sweep','u-sweep','p-sweep','douyin','v1','h','ENQUEUED',"
        "'initiated','char-1','fp','idem-sweep', now(), now()) "
        "ON CONFLICT (id) DO NOTHING"
    )
    biz.execute("INSERT INTO runtime_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING")
    biz.execute("UPDATE runtime_settings SET replica_pipeline_enabled = false WHERE id = 1")
    worker_module._last_replica_pipeline_sweep_at = 0.0
    result = worker_module.sweep_replica_pipelines(storage=None, conn=biz)  # type: ignore[arg-type]
    assert result.get("resumed", 0) == 0
    biz.execute("UPDATE runtime_settings SET replica_pipeline_enabled = true WHERE id = 1")
    worker_module._last_replica_pipeline_sweep_at = 0.0
    result = worker_module.sweep_replica_pipelines(storage=None, conn=biz)  # type: ignore[arg-type]
    assert result.get("resumed", 0) == 1
    row = biz.execute(
        "SELECT suspended_at FROM replica_pipeline_tasks WHERE id = 'rplc-sweep'"
    ).fetchone()
    assert row is not None and row["suspended_at"] is None
    worker_module._last_replica_pipeline_sweep_at = 0.0


def test_initiate_wires_authoritative_character_check() -> None:
    """发起路由复用人物域权威可用性校验（评审 B-r3#1），并在收费前执行.

    自造 SQL 预检已删除——生产路径是 enqueue 后同事务调用
    list_available_project_character_versions（发布快照/参考图/授权由域内判定，
    失败整体回滚）。路由为薄壳，域判定由人物域自己的套件覆盖。
    """
    import inspect

    from app import replica_pipeline_routes as routes_module

    source = inspect.getsource(routes_module.initiate_replica_pipeline)
    assert "list_available_project_character_versions" in source
    # 开关检查必须在异常映射内（422 而非 500，评审 B-r2#3/B-r3#3）。
    enabled_block = source.split("require_pipeline_enabled", 1)[0]
    assert enabled_block.count("try:") >= 1


def test_active_lookup_is_owner_and_video_scoped(biz: BusinessConnection) -> None:
    """重进页面只找回本账号本视频在途任务，不暴露他人任务或重放旧终态。"""
    from app.auth import CurrentUser
    from app.replica_pipeline_routes import find_active_replica_pipeline

    for owner, video, key in [("lookup-owner", "v1", "a"), ("lookup-other", "v1", "b")]:
        _seed_user(biz, owner)
        rp.enqueue_replica_pipeline(
            biz,
            owner_user_id=owner,
            platform="douyin",
            video_id=video,
            character_version_id="cv",
            idempotency_key=f"lookup-key-{key}",
            request_hash=key,
            pipeline_id=f"lookup-{owner}",
        )
    actor = CurrentUser(
        id="lookup-owner", username="lookup-owner", display_name="测试", role="customer"
    )
    found = find_active_replica_pipeline("douyin", "v1", biz, actor)
    assert found["pipelineId"] == "lookup-lookup-owner"
    for platform, video_id in (("xiaohongshu", "v1"), ("douyin", "v2")):
        assert find_active_replica_pipeline(platform, video_id, biz, actor) == {
            "pipelineId": None,
            "blockingPipelineId": found["pipelineId"],
        }
    biz.execute(
        "UPDATE replica_pipeline_tasks SET status = 'FAILED' WHERE owner_user_id = %s", (actor.id,)
    )
    assert find_active_replica_pipeline("douyin", "v1", biz, actor) == {"pipelineId": None}


def test_initiation_checks_thirty_second_price_before_work_and_preserves_replay(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实受理/事务与价目；不访问人物素材、生成供应商或真实钱包。"""
    from contextlib import contextmanager
    from typing import cast

    from cryptography.fernet import Fernet
    from fastapi import HTTPException

    from app.auth import CurrentUser
    from app.customer_fence import BusinessDb
    from app.replica_pipeline_routes import (
        ReplicaPipelineInitiateRequest,
        initiate_replica_pipeline,
    )

    owner = "u-range"
    actor = CurrentUser(id=owner, username=owner, display_name="测试", role="customer")

    class RouteDb:
        @contextmanager
        def write(self) -> Iterator[tuple[BusinessConnection, CurrentUser]]:
            with psycopg.connect(dsn) as raw:
                yield BusinessConnection.postgres(raw), actor

    monkeypatch.setattr(
        "app.project_character_selection.list_available_project_character_versions",
        lambda *args, **kwargs: [object()],
    )
    test_cipher = Fernet(Fernet.generate_key())
    monkeypatch.setattr("app.quote_contracts._cipher", lambda: test_cipher)

    def seed(enabled: bool) -> None:
        with psycopg.connect(dsn) as raw:
            conn = BusinessConnection.postgres(raw)
            _seed_user(conn, owner)
            conn.execute(
                "INSERT INTO runtime_settings (id, replica_pipeline_enabled) VALUES (1, true) "
                "ON CONFLICT (id) DO UPDATE SET replica_pipeline_enabled = true"
            )
            conn.execute(
                "INSERT INTO billing_tariffs (service, enabled, unit_credits, unit_rounding) "
                "VALUES ('video_768p_long', %s, 2, 'ceil') "
                "ON CONFLICT (service) DO UPDATE SET enabled = EXCLUDED.enabled",
                (enabled,),
            )
            for video_id, duration_ms in [
                ("zero", 0),
                ("short", 3999),
                ("fraction-tier", 15001),
                ("fraction-161", 16100),
                ("fraction-165", 16500),
                ("fraction-294", 29400),
                ("edge", 30000),
                ("long", 30001),
            ]:
                conn.execute(
                    "INSERT INTO viral_videos (platform, video_id, title, duration_ms) "
                    "VALUES ('douyin', %s, '测试视频', %s) ON CONFLICT DO NOTHING",
                    (video_id, duration_ms),
                )

    def start(video_id: str) -> dict[str, object]:
        return initiate_replica_pipeline(
            ReplicaPipelineInitiateRequest(
                platform="douyin",
                video_id=video_id,
                character_version_id="test-person",
                idempotency_key=f"range-{video_id}-001",
                preprocess_acknowledged=True,
            ),
            cast(BusinessDb, RouteDb()),
        )

    seed(False)
    for video_id, code in [
        ("unknown", "SOURCE_TOO_SHORT_FOR_GENERATION"),
        ("zero", "SOURCE_TOO_SHORT_FOR_GENERATION"),
        ("short", "SOURCE_TOO_SHORT_FOR_GENERATION"),
        ("long", "SOURCE_TOO_LONG_FOR_GENERATION"),
        ("fraction-tier", "LONG_DURATION_TIER_DISABLED"),
        ("fraction-161", "LONG_DURATION_TIER_DISABLED"),
        ("fraction-165", "LONG_DURATION_TIER_DISABLED"),
        ("fraction-294", "LONG_DURATION_TIER_DISABLED"),
        ("edge", "LONG_DURATION_TIER_DISABLED"),
    ]:
        with pytest.raises(HTTPException) as rejected:
            start(video_id)
        assert rejected.value.status_code == 422 and rejected.value.detail["code"] == code
    with psycopg.connect(dsn) as raw:
        assert (
            raw.execute("SELECT id FROM projects WHERE owner_user_id = %s", (owner,)).fetchall()
            == []
        )

    seed(True)
    original = start("edge")
    assert original["status"] == rp.STATUS_ENQUEUED and original["replay"] is False
    seed(False)
    with psycopg.connect(dsn) as raw:
        raw.execute("DELETE FROM viral_videos WHERE platform = 'douyin' AND video_id = 'edge'")
    replay = start("edge")
    assert replay["replay"] is True and replay["id"] == original["id"]


@pytest.mark.parametrize(
    ("shared_duration_ms", "personal_duration_ms", "expected_code"),
    [
        (0, 6000, None),
        (6000, 20000, "LONG_DURATION_TIER_DISABLED"),
        (6000, 31000, "SOURCE_TOO_LONG_FOR_GENERATION"),
        (6000, None, None),
    ],
)
def test_personal_resolution_controls_pipeline_preflight_without_changing_catalog(
    dsn: str,
    monkeypatch: pytest.MonkeyPatch,
    shared_duration_ms: int,
    personal_duration_ms: int | None,
    expected_code: str | None,
) -> None:
    from contextlib import contextmanager
    from typing import cast

    from fastapi import HTTPException

    from app.auth import CurrentUser
    from app.customer_fence import BusinessDb
    from app.replica_pipeline_routes import (
        ReplicaPipelineInitiateRequest,
        initiate_replica_pipeline,
    )

    suffix = uuid4().hex[:12]
    owner, other, video_id = f"owner-{suffix}", f"other-{suffix}", f"video-{suffix}"
    actor = CurrentUser(id=owner, username=owner, display_name="本人", role="customer")

    class RouteDb:
        @contextmanager
        def write(self) -> Iterator[tuple[BusinessConnection, CurrentUser]]:
            with psycopg.connect(dsn) as raw:
                yield BusinessConnection.postgres(raw), actor

    monkeypatch.setattr(
        "app.project_character_selection.list_available_project_character_versions",
        lambda *args, **kwargs: [object()],
    )
    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        _seed_user(conn, owner)
        _seed_user(conn, other)
        conn.execute(
            "INSERT INTO runtime_settings (id, replica_pipeline_enabled) VALUES (1, true) "
            "ON CONFLICT (id) DO UPDATE SET replica_pipeline_enabled = true"
        )
        conn.execute(
            "INSERT INTO billing_tariffs (service, enabled, unit_credits, unit_rounding) "
            "VALUES ('video_768p_long', false, 2, 'ceil') "
            "ON CONFLICT (service) DO UPDATE SET enabled = false"
        )
        conn.execute(
            "INSERT INTO viral_videos (platform, video_id, title, duration_ms) "
            "VALUES ('douyin', %s, '运营标题', %s)",
            (video_id, shared_duration_ms),
        )
        receipts = [
            (other, "SUCCEEDED", "douyin", video_id, 31000),
            (owner, "FAILED_SAFE", "douyin", video_id, 31000),
            (owner, "SUCCEEDED", "xiaohongshu", video_id, 31000),
            (owner, "SUCCEEDED", "douyin", f"other-{video_id}", 31000),
        ]
        if personal_duration_ms is not None:
            receipts.insert(0, (owner, "SUCCEEDED", "douyin", video_id, personal_duration_ms))
        for index, (user_id, status, platform, receipt_video_id, duration) in enumerate(receipts):
            receipt_id = f"receipt-{suffix}-{index}"
            conn.execute(
                "INSERT INTO viral_link_resolution_receipts (id, owner_user_id, "
                "idempotency_key, normalized_url, purpose, request_hash, status, "
                "lease_owner, lease_expires_at, response_json, updated_at) "
                "VALUES (%s, %s, %s, 'https://example.com/video', 'replica', 'hash', "
                "%s, 'test', now(), %s, now() + %s * interval '1 second')",
                (
                    receipt_id,
                    user_id,
                    receipt_id,
                    status,
                    json.dumps(
                        {
                            "item": {
                                "platform": platform,
                                "videoId": receipt_video_id,
                                "title": "本次解析标题",
                                "durationMs": duration,
                            }
                        }
                    ),
                    index,
                ),
            )
    request = ReplicaPipelineInitiateRequest(
        platform="douyin",
        video_id=video_id,
        character_version_id="test-person",
        idempotency_key=f"start-{suffix}",
        preprocess_acknowledged=True,
    )
    if expected_code is None:
        result = initiate_replica_pipeline(request, cast(BusinessDb, RouteDb()))
        assert result["status"] == rp.STATUS_ENQUEUED
    else:
        with pytest.raises(HTTPException) as rejected:
            initiate_replica_pipeline(request, cast(BusinessDb, RouteDb()))
        assert rejected.value.status_code == 422
        assert rejected.value.detail["code"] == expected_code
    with psycopg.connect(dsn) as raw:
        assert raw.execute(
            "SELECT title, duration_ms FROM viral_videos WHERE platform='douyin' AND video_id=%s",
            (video_id,),
        ).fetchone() == ("运营标题", shared_duration_ms)
        count = raw.execute(
            "SELECT count(*) FROM replica_pipeline_tasks WHERE owner_user_id=%s", (owner,)
        ).fetchone()[0]
        assert count == (1 if expected_code is None else 0)


@pytest.fixture
def uploaded_source(dsn: str, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    from cryptography.fernet import Fernet

    suffix = uuid4().hex[:12]
    source = {
        "owner": f"upload-owner-{suffix}",
        "project": f"upload-project-{suffix}",
        "asset": f"upload-asset-{suffix}",
    }
    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        _seed_user(conn, source["owner"])
        conn.execute(
            "INSERT INTO projects (id, owner_user_id, name, status) "
            "VALUES (%s, %s, '原上传项目', 'REFERENCE_READY')",
            (source["project"], source["owner"]),
        )
        conn.execute(
            "INSERT INTO assets (id, project_id, kind, storage_uri, sha256, size_bytes, "
            "content_type, metadata_json, created_by_user_id) "
            "VALUES (%s, %s, 'reference_video', %s, 'test-hash', 100, 'video/mp4', %s, %s)",
            (
                source["asset"],
                source["project"],
                f"local://test/{source['asset']}.mp4",
                json.dumps({"duration_seconds": 8, "upload_status": "COMPLETE"}),
                source["owner"],
            ),
        )
        conn.execute(
            "INSERT INTO runtime_settings (id, replica_pipeline_enabled) VALUES (1, true) "
            "ON CONFLICT (id) DO UPDATE SET replica_pipeline_enabled = true"
        )
        conn.execute(
            "INSERT INTO billing_tariffs (service, enabled, unit_credits, unit_rounding) "
            "VALUES ('video_768p_long', true, 2, 'ceil') ON CONFLICT (service) "
            "DO UPDATE SET enabled = true, unit_credits = 2"
        )
    monkeypatch.setattr(
        "app.project_character_selection.list_available_project_character_versions",
        lambda *args, **kwargs: [object()],
    )
    cipher = Fernet(Fernet.generate_key())
    monkeypatch.setattr("app.quote_contracts._cipher", lambda: cipher)
    return source


def _start_uploaded_pipeline(dsn: str, source: dict[str, str], **changes: Any) -> dict[str, object]:
    from contextlib import contextmanager
    from typing import cast

    from app.auth import CurrentUser
    from app.customer_fence import BusinessDb
    from app.replica_pipeline_routes import (
        UploadedReplicaPipelineRequest,
        initiate_uploaded_replica_pipeline,
    )

    actor = CurrentUser(
        id=source["owner"], username=source["owner"], display_name="测试", role="customer"
    )

    class RouteDb:
        @contextmanager
        def write(self) -> Iterator[tuple[BusinessConnection, CurrentUser]]:
            with psycopg.connect(dsn) as raw:
                yield BusinessConnection.postgres(raw), actor

    payload = {
        "project_id": source["project"],
        "source_asset_id": source["asset"],
        "character_version_id": "test-person",
        "idempotency_key": "upload-request-one",
        "preprocess_acknowledged": True,
        **changes,
    }
    return initiate_uploaded_replica_pipeline(
        UploadedReplicaPipelineRequest.model_validate(payload), cast(BusinessDb, RouteDb())
    )


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("foreign-project", "PROJECT_NOT_FOUND"),
        ("foreign-asset", "ASSET_NOT_FOUND"),
        ("other-own-project", "ASSET_PROJECT_MISMATCH"),
        ("pending", "REFERENCE_VIDEO_NOT_READY"),
        ("audio", "ANALYSIS_ASSET_NOT_REFERENCE_VIDEO"),
        ("unknown", "ANALYSIS_DURATION_UNAVAILABLE"),
        ("short", "SOURCE_TOO_SHORT_FOR_GENERATION"),
        ("zero", "SOURCE_TOO_SHORT_FOR_GENERATION"),
        ("long", "SOURCE_TOO_LONG_FOR_GENERATION"),
        ("long-tier-disabled", "LONG_DURATION_TIER_DISABLED"),
        ("unacknowledged", "REPLICA_PREPROCESS_NOT_ACKNOWLEDGED"),
        ("character-unavailable", "REPLICA_CHARACTER_NOT_FOUND"),
    ],
)
def test_uploaded_pipeline_rejects_invalid_source_without_side_effects(
    dsn: str,
    uploaded_source: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    code: str,
) -> None:
    from fastapi import HTTPException

    changes: dict[str, Any] = {}
    source = uploaded_source
    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        if case in {"foreign-project", "foreign-asset", "other-own-project"}:
            other_owner = source["owner"] + "-other"
            _seed_user(conn, other_owner)
            other_project = source["project"] + "-other"
            conn.execute(
                "INSERT INTO projects (id, owner_user_id, name) VALUES (%s, %s, '其他项目')",
                (
                    other_project,
                    source["owner"] if case == "other-own-project" else other_owner,
                ),
            )
            if case == "foreign-asset":
                conn.execute(
                    "UPDATE assets SET project_id = %s WHERE id = %s",
                    (other_project, source["asset"]),
                )
            else:
                changes["project_id"] = other_project
        elif case == "pending":
            conn.execute(
                "UPDATE assets SET sha256 = '', size_bytes = 0 WHERE id = %s", (source["asset"],)
            )
        elif case == "audio":
            conn.execute(
                "UPDATE assets SET kind = 'reference_audio', content_type = 'audio/mpeg' "
                "WHERE id = %s",
                (source["asset"],),
            )
        elif case in {"unknown", "short", "zero", "long", "long-tier-disabled"}:
            durations = {"short": 3.9995, "zero": 0, "long": 30.001, "long-tier-disabled": 15.001}
            metadata = {} if case == "unknown" else {"duration_seconds": durations[case]}
            conn.execute(
                "UPDATE assets SET metadata_json = %s WHERE id = %s",
                (json.dumps(metadata), source["asset"]),
            )
            if case == "long-tier-disabled":
                conn.execute(
                    "UPDATE billing_tariffs SET enabled = false WHERE service = 'video_768p_long'"
                )
        elif case == "unacknowledged":
            changes["preprocess_acknowledged"] = False
        elif case == "character-unavailable":
            monkeypatch.setattr(
                "app.project_character_selection.list_available_project_character_versions",
                lambda *args, **kwargs: [],
            )
    with pytest.raises(HTTPException) as rejected:
        _start_uploaded_pipeline(dsn, source, **changes)
    assert rejected.value.detail["code"] == code
    with psycopg.connect(dsn) as raw:
        for table, owner_column in (
            ("replica_pipeline_tasks", "owner_user_id"),
            ("analysis_tasks", "created_by_user_id"),
            ("viral_import_tasks", "owner_user_id"),
        ):
            assert (
                raw.execute(
                    f"SELECT count(*) FROM {table} WHERE {owner_column} = %s", (source["owner"],)
                ).fetchone()[0]
                == 0
            )
        assert (
            raw.execute("SELECT name FROM projects WHERE id = %s", (source["project"],)).fetchone()[
                0
            ]
            == "原上传项目"
        )
        assert raw.execute("SELECT id FROM assets WHERE id = %s", (source["asset"],)).fetchone()


@pytest.mark.parametrize("seconds", [4.0, 16.1, 30.0])
def test_uploaded_pipeline_reuses_source_and_replays_without_new_work(
    dsn: str,
    uploaded_source: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    seconds: float,
) -> None:
    from app.auth import CurrentUser
    from app.replica_pipeline_routes import find_active_replica_pipeline

    source = uploaded_source
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "UPDATE assets SET metadata_json = %s WHERE id = %s",
            (json.dumps({"duration_seconds": seconds}), source["asset"]),
        )
    original = _start_uploaded_pipeline(dsn, source)
    assert original["projectId"] == source["project"] and original["replay"] is False
    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        row = conn.execute(
            "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (original["id"],)
        ).fetchone()
        assert row is not None
        assert row["stage_detail"]["sourceAssetId"] == source["asset"]
        assert row["stage_detail"]["sourceDurationMs"] == seconds * 1000
        actor = CurrentUser(id=source["owner"], username="u", display_name="u", role="customer")
        assert find_active_replica_pipeline("upload", source["asset"], conn, actor) == {
            "pipelineId": original["id"]
        }
        conn.execute("UPDATE runtime_settings SET replica_pipeline_enabled = false WHERE id = 1")
        conn.execute("UPDATE billing_tariffs SET enabled = false WHERE service = 'video_768p_long'")
        conn.execute("UPDATE assets SET metadata_json = '{}' WHERE id = %s", (source["asset"],))

    def do_not_revalidate(*args: Any, **kwargs: Any) -> None:
        pytest.fail("同键重放不得重新检查已经受理的人物")

    monkeypatch.setattr(
        "app.project_character_selection.list_available_project_character_versions",
        do_not_revalidate,
    )
    replay = _start_uploaded_pipeline(dsn, source)
    assert replay["replay"] is True and replay["id"] == original["id"]
    with psycopg.connect(dsn) as raw:
        assert (
            raw.execute(
                "SELECT count(*) FROM projects WHERE owner_user_id = %s", (source["owner"],)
            ).fetchone()[0]
            == 1
        )
        assert (
            raw.execute(
                "SELECT count(*) FROM replica_pipeline_tasks WHERE owner_user_id = %s",
                (source["owner"],),
            ).fetchone()[0]
            == 1
        )
        assert (
            raw.execute(
                "SELECT count(*) FROM analysis_tasks WHERE created_by_user_id = %s",
                (source["owner"],),
            ).fetchone()[0]
            == 0
        )


@pytest.mark.parametrize(
    ("change", "error_code"),
    [
        ("key", "QUOTE_MISMATCH"),
        ("character", "QUOTE_MISMATCH"),
        ("cap", "QUOTE_LIMIT_EXCEEDED"),
        ("expiry", "QUOTE_EXPIRED"),
        ("tariff", "QUOTE_MISMATCH"),
        ("funds", "INSUFFICIENT_CREDITS"),
        ("token", "QUOTE_INVALID"),
        ("payer", "QUOTE_MISMATCH"),
        ("quota", "SUB_ACCOUNT_QUOTA_EXCEEDED"),
        ("success", None),
    ],
)
def test_single_total_upload_contract(
    dsn: str,
    uploaded_source: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    change: str,
    error_code: str | None,
) -> None:
    from contextlib import contextmanager
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.auth import CurrentUser
    from app.replica_pipeline_routes import (
        ReplicaTotalQuoteRequest,
        quote_replica_total,
        read_replica_pipeline,
    )

    source = uploaded_source
    actor = CurrentUser(id=source["owner"], username="u", display_name="测试", role="customer")

    @contextmanager
    def write():
        with psycopg.connect(dsn) as raw:
            yield BusinessConnection.postgres(raw), actor

    with write() as (conn, _):
        conn.execute(
            "INSERT INTO billing_tariffs (service, enabled, unit_credits, unit_rounding) "
            "VALUES ('analysis', true, 3, 'ceil') ON CONFLICT (service) "
            "DO UPDATE SET enabled = true, unit_credits = 3"
        )
        conn.execute(
            "INSERT INTO wallets (user_id, available_credits) VALUES (%s, 1000) "
            "ON CONFLICT (user_id) DO UPDATE SET available_credits = 1000",
            (actor.id,),
        )
        if change == "quota":
            parent = actor.id + "-payer"
            _seed_user(conn, parent)
            conn.execute(
                "UPDATE users SET parent_user_id=%s, account_type='SUB' WHERE id=%s",
                (parent, actor.id),
            )
            conn.execute(
                "INSERT INTO sub_account_quotas (user_id, monthly_credits) VALUES (%s,1)",
                (actor.id,),
            )
    key = "total-attempt-key"
    quote = quote_replica_total(
        ReplicaTotalQuoteRequest(
            platform="upload",
            project_id=source["project"],
            video_id=source["asset"],
            character_version_id="test-person",
            idempotency_key=key,
        ),
        SimpleNamespace(write=write),
    )
    total = quote["totalCredits"]
    assert quote["firstFrameQuantity"] == 3 and total >= 3
    assert total == sum(
        quote[k] for k in ["analysisCredits", "firstFrameCredits", "generationCredits"]
    )
    with write() as (conn, _):
        assert (
            conn.execute(
                "SELECT count(*) FROM replica_pipeline_tasks WHERE owner_user_id=%s", (actor.id,)
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT available_credits FROM wallets WHERE user_id=%s", (actor.id,)
            ).fetchone()[0]
            == 1000
        )
        if change == "funds":
            conn.execute("UPDATE wallets SET available_credits=0 WHERE user_id=%s", (actor.id,))
        if change == "tariff":
            conn.execute("UPDATE billing_tariffs SET unit_credits=4 WHERE service='analysis'")
        if change == "payer":
            parent = actor.id + "-payer"
            _seed_user(conn, parent)
            conn.execute(
                "UPDATE users SET parent_user_id=%s, account_type='SUB' WHERE id=%s",
                (parent, actor.id),
            )
    options = dict(
        total_quote_token=quote["quoteToken"], max_total_credits=total, idempotency_key=key
    )
    if change == "key":
        options["idempotency_key"] += "-other"
    if change == "character":
        options["character_version_id"] = "different"
    if change == "token":
        options["total_quote_token"] = "invalid"
    if change == "cap":
        options["max_total_credits"] += 1
    if change == "expiry":
        monkeypatch.setattr("app.quote_contracts._now", lambda _: quote["quoteExpiresAt"] + 1)
    if change != "success":
        with pytest.raises(HTTPException) as exc:
            _start_uploaded_pipeline(dsn, source, **options)
        assert exc.value.detail["code"] == error_code
        with write() as (conn, _):
            assert (
                conn.execute(
                    "SELECT count(*) FROM replica_pipeline_tasks WHERE owner_user_id=%s",
                    (actor.id,),
                ).fetchone()[0]
                == 0
            )
        return
    result = _start_uploaded_pipeline(dsn, source, **options)
    monkeypatch.setattr("app.quote_contracts._now", lambda _: quote["quoteExpiresAt"] + 1)
    replay = _start_uploaded_pipeline(dsn, source, **options)
    assert replay["replay"] and replay["id"] == result["id"]
    with pytest.raises(HTTPException) as conflict:
        _start_uploaded_pipeline(dsn, source, idempotency_key=key)
    assert conflict.value.detail["code"] == "REPLICA_PIPELINE_IDEMPOTENCY_CONFLICT"
    with write() as (conn, _):
        status = read_replica_pipeline(result["id"], conn, actor)
        assert status["totalQuoteConfirmed"] and "totalAuthorization" not in status["stageDetail"]
        from app.replica_pipeline_routes import find_active_replica_pipeline

        conn.execute(
            "UPDATE replica_pipeline_tasks SET status='DELIVERED' WHERE id=%s", (result["id"],)
        )
        attempt = find_active_replica_pipeline(
            "upload", source["asset"], conn, actor, attempt_key=key
        )
        assert attempt["pipelineId"] == result["id"]
        assert status["acceptedAttempt"] == {"key": key, "characterVersionId": "test-person"}
        assert (
            conn.execute(
                "SELECT available_credits FROM wallets WHERE user_id=%s", (actor.id,)
            ).fetchone()[0]
            == 1000
        )
