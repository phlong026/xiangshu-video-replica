"""一次总价复刻的隔离 PostgreSQL HTTP 验收。

这个用例的保护对象是客户只确认一次总价后，后续编排不再弹出第二次成片确认。
它刻意从公开 HTTP 路由取报价并发起任务，而不是直接调用报价/受理服务：接口字段、
同一幂等键绑定和事务边界都属于客户契约。媒体与模型输出在后续 worker 验收中使用
本地夹具，不访问真实供应商或生产环境。
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pg_test_kit import (
    create_test_database,
    drop_test_database,
    require_pg_or_explicit_skip,
    upgrade_test_database_to_head,
)
from PIL import Image, ImageDraw
from starlette.types import Message, Receive, Scope, Send

from app.account_diagnosis_contract import DiagnosisFinding, DiagnosisTopic
from app.account_diagnosis_creation import (
    CreationBinding,
    CreationReference,
    CreationSelection,
    cancel_creation,
    confirm_topic_creation,
    get_creation_binding_reader,
    prepare_creation,
)
from app.analysis_routes import router as analysis_router
from app.auth import CurrentUser, get_current_user_short_tx, get_read_database
from app.character_identity import REQUIRED_CHARACTER_VIEW_TYPES, encode_json
from app.customer_fence import get_business_db
from app.db_pg import DATABASE_URL_ENV, close_pg_pool
from app.db_portable import BusinessConnection
from app.first_frames import ApilioImageProvider, FakeFirstFrameQualityInspector, GeneratedImage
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
    from app.replica_pipeline_routes import router

    app = FastAPI()
    app.include_router(router)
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


def _seed_published_character(conn: BusinessConnection, *, character_version_id: str) -> None:
    """播种真实可选的人物发布图，不绕过受理端的人物授权校验。"""
    key = character_version_id
    identity_id = f"identity-{key}"
    persona_id = f"persona-{key}"
    persona_snapshot = {
        "name": "隔离验收人物",
        "usage_scope_json": ["internal-short-video"],
    }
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


def test_diagnosis_draft_confirm_uses_project_analysis_and_one_wallet_reservation(
    dsn: str,
    client: TestClient,
    actor: CurrentUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id, asset_id, _ = _seed_uploaded_source(
        dsn, duration_seconds=12, source_content=b"controlled analysis upload"
    )
    selection = CreationSelection(
        reportId="controlled-report",
        snapshotVersion=3,
        kind="reference",
        itemId="peer-frame-1",
        materialIds=(f"asset:{asset_id}",),
    )
    binding: CreationBinding | None = CreationBinding(
        snapshotId="controlled-snapshot",
        taskId="controlled-task",
        actorId=actor.id,
        accountId="controlled-own-account",
        walletOwnerId=actor.id,
        authorizationVersion="controlled-grant-v1",
        reference=CreationReference(
            evidenceId=selection.itemId,
            platform="douyin",
            purpose="creative_breakdown",
            accountId="controlled-peer-account",
            videoId="1000000000000000001",
            originalId="controlled-original",
            projectId=project_id,
            assetId=asset_id,
        ),
    )
    monkeypatch.setenv(
        "VIDEO_REPLICA_CUSTOMER_IDEMPOTENCY_AEAD_KEY", Fernet.generate_key().decode("ascii")
    )

    def read_binding(
        _conn: BusinessConnection, requester: CurrentUser, selected: CreationSelection
    ) -> CreationBinding | None:
        if requester.id == actor.id and (
            selected.reportId,
            selected.snapshotVersion,
            selected.itemId,
        ) == (selection.reportId, selection.snapshotVersion, selection.itemId):
            return binding
        return None

    client.app.include_router(analysis_router)
    client.app.dependency_overrides[get_creation_binding_reader] = lambda: read_binding
    path = f"/api/projects/{project_id}/analysis-tasks"

    def prepare() -> UUID:
        draft_id = uuid4()
        with psycopg.connect(dsn) as raw:
            draft = prepare_creation(
                BusinessConnection.postgres(raw),
                actor=actor,
                selection=selection,
                draft_id=draft_id,
                read_binding=read_binding,
            )
        return draft.draftId

    def confirm(draft_id: UUID, source: str = asset_id):
        return client.post(
            path,
            headers={"Idempotency-Key": f"diagnosis-creation:{draft_id}"},
            json={"asset_id": source, "reuse_existing": True},
        )

    def effects() -> tuple[int, int, int]:
        with psycopg.connect(dsn) as raw:
            row = raw.execute(
                "SELECT (SELECT count(*) FROM analysis_tasks WHERE project_id=%s), "
                "(SELECT count(*) FROM billing_operations "
                "WHERE user_id=%s AND service='analysis'), "
                "(SELECT count(*) FROM publish_records WHERE user_id=%s)",
                (project_id, actor.id, actor.id),
            ).fetchone()
        assert row is not None
        return row

    baseline = effects()
    initial_wallet = _wallet(dsn)
    canceled = prepare()
    with psycopg.connect(dsn) as raw:
        cancel_creation(BusinessConnection.postgres(raw), actor=actor, draft_id=canceled)
    response = confirm(canceled)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "DIAGNOSIS_CREATION_CANCELED"

    expired = prepare()
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "UPDATE customer_idempotency_envelopes "
            "SET created_at='2000-01-01', recovery_expires_at='2000-01-02' "
            "WHERE scope=%s AND operation='account_diagnosis_creation' "
            "AND key_digest=%s",
            (actor.id, hashlib.sha256(expired.bytes).hexdigest()),
        )
    response = confirm(expired)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "DIAGNOSIS_CREATION_EXPIRED"

    draft_id = prepare()
    assert confirm(draft_id, "cross-account-source").status_code == 404
    previous_binding = binding
    assert previous_binding is not None
    client.app.dependency_overrides.pop(get_creation_binding_reader)
    assert confirm(draft_id).status_code == 404
    client.app.dependency_overrides[get_creation_binding_reader] = lambda: read_binding
    binding = previous_binding.model_copy(update={"snapshotId": "new-snapshot"})
    response = confirm(draft_id)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "DIAGNOSIS_CREATION_DRAFT_CHANGED"
    binding = None
    assert confirm(draft_id).status_code == 404
    binding = previous_binding
    outsider_id = "diagnosis-other-customer"
    other_material = "diagnosis-other-material"
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "INSERT INTO users (id, username, display_name, role) "
            "VALUES (%s,%s,'另一个账号','customer')",
            (outsider_id, outsider_id),
        )
        raw.execute(
            "INSERT INTO assets (id, kind, storage_uri, sha256, size_bytes, content_type, "
            "metadata_json, created_by_user_id) VALUES "
            "(%s,'material_image','local://fixture/other.png',%s,4,'image/png','{}',%s)",
            (other_material, hashlib.sha256(b"fake").hexdigest(), outsider_id),
        )
        forbidden = selection.model_copy(update={"materialIds": (f"asset:{other_material}",)})
        with pytest.raises(HTTPException) as denied:
            prepare_creation(
                BusinessConnection.postgres(raw),
                actor=actor,
                selection=forbidden,
                draft_id=uuid4(),
                read_binding=read_binding,
            )
        assert denied.value.detail["code"] == "DIAGNOSIS_CREATION_MATERIAL_UNAVAILABLE"
    outsider = CurrentUser(
        id=outsider_id, username=outsider_id, display_name="另一个账号", role="customer"
    )
    client.app.dependency_overrides[get_business_db] = lambda: _RouteDb(dsn, outsider)
    assert confirm(draft_id).status_code == 404
    client.app.dependency_overrides[get_business_db] = lambda: _RouteDb(dsn, actor)
    with psycopg.connect(dsn) as raw:
        raw.execute("UPDATE projects SET owner_user_id=%s WHERE id=%s", (outsider_id, project_id))
    try:
        assert confirm(draft_id).status_code == 404
    finally:
        with psycopg.connect(dsn) as raw:
            raw.execute("UPDATE projects SET owner_user_id=%s WHERE id=%s", (actor.id, project_id))
    assert effects() == baseline
    assert _wallet(dsn) == initial_wallet

    def fail_receipt_write(*_args: object, **_kwargs: object) -> None:
        raise HTTPException(503, detail={"code": "CONTROLLED_RECEIPT_WRITE_FAILURE"})

    with monkeypatch.context() as receipt_failure:
        receipt_failure.setattr("app.account_diagnosis_creation._store", fail_receipt_write)
        assert confirm(draft_id).status_code == 503
    assert effects() == baseline
    assert _wallet(dsn) == initial_wallet

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(confirm, [draft_id, draft_id]))
    accepted_ids = {entry.json()["id"] for entry in responses if entry.status_code == 202}
    try:
        assert [entry.status_code for entry in responses] == [202, 202], [
            entry.text for entry in responses
        ]
        (task_id,) = accepted_ids
        assert confirm(draft_id).json()["id"] == task_id
        assert effects() == (baseline[0] + 1, baseline[1] + 1, baseline[2])
        assert _wallet(dsn) == (initial_wallet[0] - 3, initial_wallet[1] + 3)

        binding = None
        assert confirm(draft_id).status_code == 404
        assert effects() == (baseline[0] + 1, baseline[1] + 1, baseline[2])
    finally:
        # 此套件后续会启动 worker，先用正常入口释放本用例的预留并取消任务。
        for task_id in accepted_ids:
            response = client.post(f"/api/analysis-tasks/{task_id}/cancel")
            assert response.status_code == 200, response.text
            assert response.json()["error_code"] == "ANALYSIS_TASK_CANCELLED"
    assert _wallet(dsn) == initial_wallet

    binding = previous_binding
    old_receipt = confirm(draft_id)
    assert old_receipt.status_code == 202, old_receipt.text
    assert old_receipt.json()["id"] == task_id
    assert old_receipt.json()["error_code"] == "ANALYSIS_TASK_CANCELLED"
    fresh_draft = prepare()
    assert _wallet(dsn) == initial_wallet
    fresh = confirm(fresh_draft)
    assert fresh.status_code == 202, fresh.text
    fresh_id = fresh.json()["id"]
    try:
        assert fresh_id != task_id, fresh.text
        assert fresh.json()["status"] == "PENDING", fresh.text
        assert confirm(fresh_draft).json()["id"] == fresh_id
        assert effects() == (baseline[0] + 2, baseline[1] + 2, baseline[2])
        assert _wallet(dsn) == (initial_wallet[0] - 3, initial_wallet[1] + 3)
    finally:
        if fresh_id != task_id:
            assert client.post(f"/api/analysis-tasks/{fresh_id}/cancel").status_code == 200
    assert _wallet(dsn) == initial_wallet

    with psycopg.connect(dsn) as raw:
        raw.execute(
            "INSERT INTO versions "
            "(id,project_id,asset_id,kind,version_number,payload_json,created_by_user_id) "
            "VALUES ('controlled-version',%s,%s,'analysis',1,'{}',%s)",
            (project_id, asset_id, actor.id),
        )
        raw.execute(
            "INSERT INTO analysis_tasks "
            "(id,project_id,asset_id,created_by_user_id,duration_seconds,status,result_version_id) "
            "VALUES ('controlled-succeeded',%s,%s,%s,12,'SUCCEEDED','controlled-version')",
            (project_id, asset_id, actor.id),
        )
    finished_effects = effects()
    reused = confirm(prepare())
    regular = client.post(path, json={"asset_id": asset_id, "reuse_existing": True})
    for response in (reused, regular):
        assert response.status_code == 202, response.text
        assert response.json()["id"] == "controlled-succeeded"
        assert response.json()["result_version_id"] == "controlled-version"
    assert effects() == finished_effects
    assert _wallet(dsn) == initial_wallet


def test_diagnosis_restore_reads_shots_for_the_selected_analysis(
    dsn: str, client: TestClient, actor: CurrentUser
) -> None:
    project_id, asset_a, _ = _seed_uploaded_source(
        dsn, duration_seconds=22, source_content=b"controlled restore input a"
    )
    asset_b = "controlled-restore-asset-b"
    other_project = "controlled-other-restore-project"
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "INSERT INTO assets "
            "(id, project_id, kind, storage_uri, sha256, size_bytes, "
            "content_type, created_by_user_id) "
            "VALUES (%s,%s,'reference_video','local://b.mp4','b',1,'video/mp4',%s)",
            (asset_b, project_id, actor.id),
        )
        raw.execute(
            "INSERT INTO projects (id, owner_user_id, name) VALUES (%s,%s,'另一个测试项目')",
            (other_project, actor.id),
        )
        for version_id, scope_project, asset_id, number in (
            ("restore-analysis-a", project_id, asset_a, 1),
            ("restore-analysis-b", project_id, asset_b, 2),
            ("restore-analysis-other", other_project, None, 1),
        ):
            raw.execute(
                "INSERT INTO versions "
                "(id,project_id,asset_id,kind,version_number,payload_json,created_by_user_id) "
                "VALUES (%s,%s,%s,'analysis',%s,'{}',%s)",
                (version_id, scope_project, asset_id, number, actor.id),
            )
        for task_id, asset_id, task_status, result in (
            ("restore-task-a", asset_a, "SUCCEEDED", "restore-analysis-a"),
            ("restore-task-b", asset_b, "SUCCEEDED", "restore-analysis-b"),
            ("restore-task-a-next", asset_a, "RUNNING", None),
        ):
            raw.execute(
                "INSERT INTO analysis_tasks "
                "(id,project_id,asset_id,created_by_user_id,duration_seconds,"
                "status,result_version_id) "
                "VALUES (%s,%s,%s,%s,22,%s,%s)",
                (task_id, project_id, asset_id, actor.id, task_status, result),
            )
        for version_id, asset_id, number, source in (
            ("restore-shots-a", asset_a, 1, "restore-analysis-a"),
            ("restore-shots-a-edited", asset_a, 2, "restore-analysis-a"),
            ("restore-shots-b", asset_b, 3, "restore-analysis-b"),
            ("restore-shots-wrong-asset", asset_b, 4, "restore-analysis-a"),
        ):
            raw.execute(
                "INSERT INTO versions "
                "(id,project_id,asset_id,kind,version_number,payload_json,created_by_user_id) "
                "VALUES (%s,%s,%s,'shot_card',%s,%s,%s)",
                (
                    version_id,
                    project_id,
                    asset_id,
                    number,
                    json.dumps({"source_analysis_version_id": source}),
                    actor.id,
                ),
            )

    def effects() -> tuple[Any, ...] | None:
        with psycopg.connect(dsn) as raw:
            return raw.execute(
                "SELECT (SELECT count(*) FROM analysis_tasks WHERE project_id = %s), "
                "(SELECT count(*) FROM billing_operations WHERE user_id = %s), "
                "(SELECT count(*) FROM publish_records WHERE user_id = %s)",
                (project_id, actor.id, actor.id),
            ).fetchone()

    client.app.include_router(analysis_router)
    baseline = effects()
    wallet = _wallet(dsn)
    path = f"/api/projects/{project_id}/shot-cards/latest"
    a_task_path = "/api/analysis-tasks/restore-task-a"
    pending_path = "/api/analysis-tasks/restore-task-a-next"
    regular = client.get(path)
    assert regular.status_code == 200, regular.text
    assert regular.json()["asset_id"] == asset_b
    assert regular.json()["id"] == "restore-shots-b"
    task = client.get(a_task_path).json()
    assert (task["id"], task["project_id"], task["asset_id"], task["result_version_id"]) == (
        "restore-task-a",
        project_id,
        asset_a,
        "restore-analysis-a",
    )
    assert client.get("/api/analysis/restore-analysis-a").json()["asset_id"] == asset_a
    selected = client.get(path, params={"analysis_id": task["result_version_id"]})
    assert selected.status_code == 200, selected.text
    assert selected.json()["id"] == "restore-shots-a-edited"
    assert selected.json()["asset_id"] == asset_a
    assert client.get(path, params={"analysis_id": "restore-analysis-other"}).status_code == 404
    assert client.get(path, params={"analysis_id": "restore-analysis-missing"}).status_code == 404

    pending = client.get(pending_path).json()
    assert pending["status"] == "RUNNING"
    assert pending["result_version_id"] is None
    assert client.get(path, params={"analysis_id": "restore-analysis-b"}).json()["id"] == (
        "restore-shots-b"
    )
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "INSERT INTO versions "
            "(id,project_id,asset_id,kind,version_number,payload_json,created_by_user_id) "
            "VALUES ('restore-analysis-a-next',%s,%s,'analysis',3,'{}',%s)",
            (project_id, asset_a, actor.id),
        )
        raw.execute(
            "UPDATE analysis_tasks SET status='SUCCEEDED', result_version_id=%s WHERE id=%s",
            ("restore-analysis-a-next", pending["id"]),
        )
    finished = client.get(pending_path).json()
    assert (finished["status"], finished["asset_id"], finished["result_version_id"]) == (
        "SUCCEEDED",
        asset_a,
        "restore-analysis-a-next",
    )
    assert client.get("/api/analysis/restore-analysis-a-next").json()["asset_id"] == asset_a
    absent = client.get(path, params={"analysis_id": finished["result_version_id"]})
    assert absent.status_code == 200, absent.text
    assert absent.json() is None
    assert client.get(path).json()["id"] == "restore-shots-b"
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "INSERT INTO versions "
            "(id,project_id,asset_id,kind,version_number,payload_json,created_by_user_id) "
            "VALUES ('restore-shots-a-next',%s,%s,'shot_card',5,%s,%s)",
            (
                project_id,
                asset_a,
                json.dumps({"source_analysis_version_id": finished["result_version_id"]}),
                actor.id,
            ),
        )
    saved = client.get(path, params={"analysis_id": finished["result_version_id"]}).json()
    assert (saved["id"], saved["asset_id"]) == ("restore-shots-a-next", asset_a)
    client.app.dependency_overrides[get_current_user_short_tx] = lambda: replace(
        actor, id="different-restore-actor"
    )
    assert client.get(path).status_code == 404
    assert client.get(f"/api/projects/{project_id}/analysis/latest").status_code == 404
    assert (
        client.get(path, params={"analysis_id": finished["result_version_id"]}).status_code == 404
    )
    assert effects() == baseline
    assert _wallet(dsn) == wallet


def _exercise_paid_regeneration_receipts(
    dsn: str,
    client: TestClient,
    actor: CurrentUser,
    outsider: CurrentUser,
    new_source: Callable[..., dict[str, Any]],
) -> None:
    from app.generation import PaidRegenerationRequest, paid_regeneration_request_hash

    def count_effects():
        with psycopg.connect(dsn) as raw:
            return raw.execute(
                "SELECT (SELECT count(*) FROM generation_batches),"
                " (SELECT count(*) FROM generation_tasks),"
                " (SELECT count(*) FROM billing_operations),"
                " (SELECT count(*) FROM wallet_transactions)"
            ).fetchone(), _wallet(dsn)

    def request_for(root: str) -> dict[str, Any]:
        quote = client.get(f"{root}/regeneration-quote")
        assert quote.status_code == 200, quote.text
        return {
            "idempotency_key": str(uuid4()),
            "generation_reason": "用户明确确认重新生成",
            "quote_token": quote.json()["quote_token"],
            "max_credits": quote.json()["max_credits"],
        }

    diagnosed = {}
    ordinary = {}
    for kind, api_resource in (
        ("task", "/api/generation-tasks"),
        ("batch", "/api/generation-batches"),
    ):
        original = new_source(diagnosed=True)
        legacy = new_source(diagnosed=False)
        diagnosed_id = original["tasks"][0]["id"] if kind == "task" else original["id"]
        legacy_id = legacy["tasks"][0]["id"] if kind == "task" else legacy["id"]
        diagnosed_root = f"{api_resource}/{diagnosed_id}"
        ordinary_root = f"{api_resource}/{legacy_id}"
        diagnosed[kind] = original, diagnosed_root, request_for(diagnosed_root)
        ordinary[kind] = ordinary_root, request_for(ordinary_root)

    before = count_effects()
    denials = {}
    messages = []
    for kind, (_, root, request) in diagnosed.items():
        with pytest.MonkeyPatch.context() as foreign:
            foreign.setitem(
                client.app.dependency_overrides, get_business_db, lambda: _RouteDb(dsn, outsider)
            )
            response = client.post(f"{root}/regenerate", json=request)
            assert response.status_code == 404, response.text
        response = client.post(f"{root}/regenerate", json=request)
        detail = response.json().get("detail", {})
        denials[kind] = (response.status_code, detail.get("code"))
        messages.append(detail.get("message", ""))
    after = count_effects()
    assert denials == {
        "task": (409, "DIAGNOSIS_VIDEO_RECONFIRM_REQUIRED"),
        "batch": (409, "DIAGNOSIS_VIDEO_RECONFIRM_REQUIRED"),
    }, {"responses": denials, "before": before, "after": after}
    assert all("重新确认生成" in message for message in messages)
    assert after == before

    for kind, (original, root, request) in diagnosed.items():
        source_batch, source_task = original["id"], original["tasks"][0]["id"]
        historical_batch, historical_task = str(uuid4()), str(uuid4())
        # 冻结头允许复制回执。保留一次这种历史受理的结构，复验同键回放。
        with psycopg.connect(dsn) as raw:
            snapshot = raw.execute(
                "SELECT request_snapshot_json FROM generation_batches WHERE id=%s", (source_batch,)
            ).fetchone()[0]
            prompt_snapshot = raw.execute(
                "SELECT prompt_snapshot_json FROM generation_tasks WHERE id=%s", (source_task,)
            ).fetchone()[0]
            request_hash = paid_regeneration_request_hash(
                PaidRegenerationRequest.model_validate(request),
                operation_kind="TASK_PAID_REGENERATE"
                if kind == "task"
                else "MANUAL_BATCH_REGENERATE",
                source_batch_id=source_batch,
                source_task_ids=[source_task],
                request_snapshot=snapshot,
                prompt_snapshots=[prompt_snapshot],
            )
            raw.execute(
                "INSERT INTO generation_batches (id,created_by_user_id,idempotency_key,"
                "request_hash,request_snapshot_json,creation_kind,status,source_batch_id,"
                "source_task_id,generation_reason) "
                "VALUES (%s,%s,%s,%s,%s,'independent','QUEUED',%s,%s,%s)",
                (
                    historical_batch,
                    actor.id,
                    request["idempotency_key"],
                    request_hash,
                    snapshot,
                    source_batch,
                    source_task if kind == "task" else None,
                    request["generation_reason"],
                ),
            )
            raw.execute(
                "INSERT INTO generation_tasks (id,batch_id,generation_mode,provider,model,"
                "status,archive_status,quality_status,prompt_snapshot_json,retry_of_task_id) "
                "SELECT %s,%s,generation_mode,provider,model,'PENDING','PENDING','PENDING',"
                "prompt_snapshot_json,id FROM generation_tasks WHERE id=%s",
                (historical_task, historical_batch, source_task),
            )
            raw.execute(
                "UPDATE generation_tasks SET superseded_by_task_id=%s,superseded_at=now() "
                "WHERE id=%s",
                (historical_task, source_task),
            )
        before = count_effects()
        retry = {key: request[key] for key in ("idempotency_key", "generation_reason")}
        replay = client.post(f"{root}/regenerate", json=retry)
        assert replay.status_code == 200, replay.text
        assert replay.json()["id"] == historical_batch
        with pytest.MonkeyPatch.context() as foreign:
            foreign.setitem(
                client.app.dependency_overrides, get_business_db, lambda: _RouteDb(dsn, outsider)
            )
            assert client.post(f"{root}/regenerate", json=retry).status_code == 404
        conflict = client.post(
            f"{root}/regenerate", json={**retry, "generation_reason": "另一个付费请求"}
        )
        assert conflict.json()["detail"]["code"] == "IDEMPOTENCY_CONFLICT"
        fresh = client.post(f"{root}/regenerate", json={**request, "idempotency_key": str(uuid4())})
        assert fresh.status_code == 409
        assert fresh.json()["detail"]["code"] == "DIAGNOSIS_VIDEO_RECONFIRM_REQUIRED"
        assert count_effects() == before

    for root, request in ordinary.values():
        wallet = _wallet(dsn)
        response = client.post(f"{root}/regenerate", json=request)
        assert response.status_code == 200, response.text
        replacement = response.json()["id"]
        assert client.post(f"{root}/regenerate", json=request).json()["id"] == replacement
        with psycopg.connect(dsn) as raw:
            assert raw.execute(
                "SELECT count(*) FROM wallet_transactions w JOIN generation_tasks t "
                "ON t.id=w.task_id WHERE t.batch_id=%s AND w.type='RESERVE'",
                (replacement,),
            ).fetchone() == (1,)
        canceled = client.post(f"/api/generation-batches/{replacement}/cancel")
        assert canceled.status_code == 200, canceled.text
        assert _wallet(dsn) == wallet


def _exercise_diagnosis_video_receipt(
    dsn: str,
    client: TestClient,
    actor: CurrentUser,
    storage: FakeStorageAdapter,
    monkeypatch: pytest.MonkeyPatch,
    *,
    project_id: str,
    source_id: str,
    analysis_id: str,
    wrong_asset_id: str,
    wrong_prompt_id: str,
    prompt: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, str]]:
    from app import account_diagnosis_creation, account_diagnosis_video_receipt
    from app.generation import (
        FakeH3Provider,
        GenerationTaskSupersededError,
        ProviderRequestContractError,
        acquire_generation_task_lease,
        prepare_generation_submission,
    )
    from app.generation_worker import _run_pg_generation_step
    from app.independent_routes import router as independent_router
    from app.studio_draft_routes import router as draft_router

    client.app.include_router(independent_router)
    client.app.include_router(draft_router)
    report_id, job_id, snapshot_id, next_snapshot = [str(uuid4()) for _ in range(4)]
    selection = CreationSelection(
        reportId=report_id, snapshotVersion=1, kind="reference", itemId="controlled-action"
    )
    reference = CreationReference(
        evidenceId=selection.itemId,
        platform="douyin",
        purpose="creative_breakdown",
        accountId="controlled-peer",
        videoId="controlled-video",
        originalId="controlled-original",
        projectId=project_id,
        assetId=source_id,
    )
    origin = CreationBinding(
        snapshotId=snapshot_id,
        taskId=job_id,
        actorId=actor.id,
        accountId="controlled-account",
        walletOwnerId=actor.id,
        authorizationVersion="controlled-breakdown-v1",
        reference=reference,
    )
    outsider = replace(actor, id="diagnosis-receipt-outsider")
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "UPDATE analysis_tasks SET created_at=clock_timestamp() WHERE result_version_id=%s",
            (analysis_id,),
        )
        raw.execute(
            "INSERT INTO users (id,username,display_name,role) VALUES (%s,%s,%s,'customer')",
            (outsider.id, outsider.id, outsider.id),
        )
        raw.execute(
            "INSERT INTO account_diagnosis_jobs "
            "(id,report_id,actor_id,wallet_owner_id,platform,schema_version,config_version,"
            "options_hash,request_options,target_key,status,deadline,is_free,quoted_credits) "
            "VALUES (%s,%s,%s,%s,'douyin',2,'fixture','fixture','{}','fixture','QUEUED',"
            "now(),true,0)",
            (job_id, report_id, actor.id, actor.id),
        )
        raw.execute(
            "INSERT INTO account_diagnosis_job_reports "
            "(id,source_task_id,version,kind,report_json) "
            "VALUES (%s,%s,1,'basic','{}'),(%s,%s,2,'final','{}')",
            (snapshot_id, job_id, next_snapshot, job_id),
        )
        raw.execute(
            "UPDATE account_diagnosis_jobs SET status='PARTIAL',completed_at=now(),"
            "report_snapshot_id=%s WHERE id=%s",
            (snapshot_id, job_id),
        )
    grant = "controlled-video-v1"

    def read_origin(_conn, requester, selected):
        return origin if (requester.id, selected) == (actor.id, selection) else None

    def read_use(_conn, requester, asset):
        return grant if (requester.id, asset) == (actor.id, reference) else None

    monkeypatch.setenv(
        "VIDEO_REPLICA_CUSTOMER_IDEMPOTENCY_AEAD_KEY", Fernet.generate_key().decode("ascii")
    )
    monkeypatch.setattr(
        account_diagnosis_creation, "get_creation_binding_reader", lambda: read_origin
    )
    client.app.dependency_overrides[get_creation_binding_reader] = lambda: read_origin
    with psycopg.connect(dsn) as raw:
        draft_id = uuid4()
        prepare_creation(
            BusinessConnection.postgres(raw),
            actor=actor,
            selection=selection,
            draft_id=draft_id,
            read_binding=read_origin,
        )

    baseline = _wallet(dsn)
    quote = client.get(
        "/api/generation/price-quote",
        params={"duration_seconds": 8, "resolution": "768P", "quantity": 1},
    )
    assert quote.status_code == 200, quote.text
    payload = prompt["payload"]
    video = {
        "first_frame_asset_id": payload["first_frame_asset_id"],
        "mode": "i2v",
        "prompt_text": payload["prompt_text"],
        "output_duration_seconds": payload["output_duration_seconds"],
        "resolution": payload["resolution"],
        "ratio": payload["ratio"],
        "quantity": 1,
        "idempotency_key": str(uuid4()),
        "quote_token": quote.json()["quote_token"],
        "max_credits": quote.json()["max_credits"],
    }
    quote_credits = video["max_credits"]
    assert quote_credits > 0
    request = {
        "confirmation_draft_id": str(draft_id),
        "prompt_version_id": prompt["id"],
        "video": video,
    }

    def mint(body=request):
        return client.post("/api/independent/video-confirmation-receipts", json=body)

    def submit(body=video, headers=None):
        return client.post("/api/independent/video-tasks", json=body, headers=headers)

    assert mint().status_code == 409
    confirmed = client.post(
        f"/api/projects/{project_id}/analysis-tasks",
        headers={"Idempotency-Key": f"diagnosis-creation:{draft_id}"},
        json={"asset_id": source_id, "reuse_existing": True},
    )
    assert confirmed.status_code in {200, 202}, confirmed.text
    assert confirmed.json()["result_version_id"] == analysis_id
    assert mint().status_code == 404
    monkeypatch.setattr(account_diagnosis_video_receipt, "get_video_use_reader", lambda: read_use)
    assert mint({**request, "prompt_version_id": wrong_prompt_id}).status_code == 409
    assert (
        mint({**request, "video": {**video, "first_frame_asset_id": wrong_asset_id}}).status_code
        == 409
    )

    # 更改已签报价的密文，保持费率与规格表面完全相同。
    signature = video["quote_token"]
    altered_signature = signature[:12] + ("A" if signature[12] != "A" else "B") + signature[13:]
    forged = {**request, "video": {**video, "quote_token": altered_signature}}
    assert mint(forged).json()["detail"]["code"] == "QUOTE_INVALID"
    receipt = mint()
    assert receipt.status_code == 201, receipt.text
    assert mint().json() == receipt.json()
    receipt_id = receipt.json()["receipt_id"]
    headers = {"Idempotency-Key": f"diagnosis-video:{receipt_id}"}
    assert _wallet(dsn) == baseline
    assert submit().json()["detail"]["code"] == "DIAGNOSIS_VIDEO_RECEIPT_REQUIRED"
    assert submit(video, {"Idempotency-Key": "diagnosis-video:invalid"}).status_code == 422
    assert submit({**video, "ratio": "1:1"}, headers).status_code == 409
    assert submit({**video, "idempotency_key": str(uuid4())}, headers).status_code == 409

    client.app.dependency_overrides[get_business_db] = lambda: _RouteDb(dsn, outsider)
    assert submit(video, headers).status_code == 404
    client.app.dependency_overrides[get_business_db] = lambda: _RouteDb(dsn, actor)
    with psycopg.connect(dsn) as raw:
        raw.execute("UPDATE projects SET owner_user_id=%s WHERE id=%s", (outsider.id, project_id))
    assert submit(video, headers).status_code == 404
    with psycopg.connect(dsn) as raw:
        raw.execute("UPDATE projects SET owner_user_id=%s WHERE id=%s", (actor.id, project_id))
        raw.execute(
            "UPDATE account_diagnosis_jobs SET report_snapshot_id=%s WHERE id=%s",
            (next_snapshot, job_id),
        )
    assert submit(video, headers).status_code == 409
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "UPDATE account_diagnosis_jobs SET report_snapshot_id=%s WHERE id=%s",
            (snapshot_id, job_id),
        )
    grant = "controlled-video-v2"
    assert submit(video, headers).status_code == 409
    grant = "controlled-video-v1"
    assert _wallet(dsn) == baseline
    with psycopg.connect(dsn) as raw:
        # 同一素材 ID 与对象地址的内容身份变化也必须让旧确认失效。
        row = raw.execute(
            "SELECT sha256 FROM assets WHERE id=%s", (video["first_frame_asset_id"],)
        ).fetchone()
        assert row is not None
        raw.execute(
            "UPDATE assets SET sha256=%s WHERE id=%s",
            ("a" * 64, video["first_frame_asset_id"]),
        )
    assert submit(video, headers).status_code == 409
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "UPDATE assets SET sha256=%s WHERE id=%s",
            (row[0], video["first_frame_asset_id"]),
        )
        raw.execute("UPDATE wallets SET available_credits=0 WHERE user_id=%s", (actor.id,))
    assert submit(video, headers).json()["detail"]["code"] == "INSUFFICIENT_CREDITS"
    with psycopg.connect(dsn) as raw:
        assert (
            raw.execute(
                "SELECT id FROM generation_batches WHERE idempotency_key=%s",
                (video["idempotency_key"],),
            ).fetchone()
            is None
        )
        raw.execute(
            "UPDATE wallets SET available_credits=%s WHERE user_id=%s", (baseline[0], actor.id)
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        submissions = list(executor.map(lambda _: submit(video, headers), range(2)))
    assert all(item.status_code == 201 for item in submissions), [item.text for item in submissions]
    batch = submissions[0].json()
    assert batch["id"] == submissions[1].json()["id"]
    task_id = batch["tasks"][0]["id"]
    assert _wallet(dsn) == (baseline[0] - quote_credits, baseline[1] + quote_credits)
    with psycopg.connect(dsn) as raw:
        frozen = raw.execute(
            "SELECT request_snapshot_json FROM generation_batches WHERE id=%s", (batch["id"],)
        ).fetchone()
        assert frozen is not None
        recorded = json.loads(frozen[0])["diagnosis_video_receipt"]
        assert recorded["receipt_id"] == receipt_id
        assert recorded["binding"]["origin"]["actorId"] == actor.id
        assert recorded["binding"]["analysis_version_id"] == analysis_id
        assert recorded["binding"]["prompt_version_id"] == prompt["id"]
        assert video["quote_token"] not in frozen[0]
        # 受理后 Worker 从批次复核，短时凭证的清理不影响正常回放。
        raw.execute(
            "UPDATE customer_idempotency_envelopes "
            "SET created_at='2000-01-01', recovery_expires_at='2000-01-02' "
            "WHERE id=%s",
            (recorded["receipt_id"],),
        )
    assert submit(video, headers).json()["id"] == batch["id"]

    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        lease = acquire_generation_task_lease(conn, worker_id="receipt")
        assert lease is not None and lease["id"] == task_id
        with pytest.raises(ProviderRequestContractError):
            prepare_generation_submission(
                conn,
                lease={**lease, "request_hash": "different-batch"},
                first_frame_storage=storage,
            )
        work = prepare_generation_submission(conn, lease=lease, first_frame_storage=storage)
        assert work.provider_request["duration"] == video["output_duration_seconds"]
        assert work.provider_request["ratio"] == video["ratio"]
    grant = ""
    monkeypatch.setenv(DATABASE_URL_ENV, dsn)
    close_pg_pool()
    try:
        with monkeypatch.context() as deny_calls:

            def unexpected_call(*args, **kwargs):
                pytest.fail("撤权任务及重试受理阶段不得读素材或调用生成提供方。")

            deny_calls.setattr(storage, "create_download_intent", unexpected_call)
            deny_calls.setattr(FakeH3Provider, "create_image_to_video", unexpected_call)
            _run_pg_generation_step(
                lease=lease,
                storage=storage,
                first_frame_storage=storage,
                provider_override=FakeH3Provider(),
            )
            with pytest.raises(GenerationTaskSupersededError):
                _run_pg_generation_step(
                    lease=lease,
                    storage=storage,
                    first_frame_storage=storage,
                    provider_override=FakeH3Provider(),
                )
    finally:
        close_pg_pool()
    with psycopg.connect(dsn) as raw:
        assert raw.execute(
            "SELECT status,provider_task_id FROM generation_tasks WHERE id=%s", (task_id,)
        ).fetchone() == ("FAILED", None)
        assert raw.execute(
            "SELECT type,available_delta FROM wallet_transactions WHERE task_id=%s ORDER BY type",
            (task_id,),
        ).fetchall() == [("RELEASE", quote_credits), ("RESERVE", -quote_credits)]
    assert _wallet(dsn) == baseline
    assert submit(video, headers).json()["id"] == batch["id"]
    retry_url = f"/api/generation-tasks/{task_id}/retry"
    retry_body = {"idempotency_key": str(uuid4()), "retry_reason": "安全重试"}

    with monkeypatch.context() as no_retry_use:
        no_retry_use.setattr(storage, "create_download_intent", unexpected_call)
        no_retry_use.setattr(storage, "get_object", unexpected_call)
        no_retry_use.setattr(FakeH3Provider, "create_image_to_video", unexpected_call)

        def assert_retry_requires_confirmation() -> None:
            response = client.post(retry_url, json=retry_body)
            assert response.status_code == 409, response.text
            assert response.json()["detail"]["code"] == "DIAGNOSIS_VIDEO_RECONFIRM_REQUIRED"
            assert _wallet(dsn) == baseline

        assert_retry_requires_confirmation()
        grant = "controlled-video-v1"
        with psycopg.connect(dsn) as raw:
            raw.execute(
                "UPDATE account_diagnosis_jobs SET report_snapshot_id=%s WHERE id=%s",
                (next_snapshot, job_id),
            )
        assert_retry_requires_confirmation()
        with psycopg.connect(dsn) as raw:
            raw.execute(
                "UPDATE account_diagnosis_jobs SET report_snapshot_id=%s WHERE id=%s",
                (snapshot_id, job_id),
            )
            assert raw.execute(
                "SELECT status,error_code FROM generation_tasks WHERE id=%s", (task_id,)
            ).fetchone() == ("FAILED", "PROVIDER_REQUEST_CONTRACT")
            assert raw.execute(
                "SELECT type,count(*) FROM wallet_transactions WHERE task_id=%s "
                "GROUP BY type ORDER BY type",
                (task_id,),
            ).fetchall() == [("RELEASE", 1), ("RESERVE", 1)]
            # 用同一已释放的轮次模拟可安全重试的签名故障。
            raw.execute(
                "UPDATE generation_tasks SET error_code='FIRST_FRAME_URL_SIGN_FAILED' WHERE id=%s",
                (task_id,),
            )
        with monkeypatch.context() as foreign:
            foreign.setitem(
                client.app.dependency_overrides, get_business_db, lambda: _RouteDb(dsn, outsider)
            )
            assert client.post(retry_url, json=retry_body).status_code == 404
        retried = client.post(retry_url, json=retry_body)
        assert retried.status_code == 200, retried.text
        assert retried.json()["id"] == task_id and retried.json()["status"] == "PENDING"
        assert _wallet(dsn) == (baseline[0] - quote_credits, baseline[1] + quote_credits)
        grant = ""
        replay = client.post(retry_url, json=retry_body)
        assert replay.status_code == 200, replay.text
        assert replay.json()["id"] == task_id
        assert _wallet(dsn) == (baseline[0] - quote_credits, baseline[1] + quote_credits)
        canceled = client.post(f"/api/generation-batches/{batch['id']}/cancel")
        assert canceled.status_code == 200, canceled.text
        assert _wallet(dsn) == baseline
        with psycopg.connect(dsn) as raw:
            assert raw.execute(
                "SELECT type,count(*) FROM wallet_transactions WHERE task_id=%s "
                "GROUP BY type ORDER BY type",
                (task_id,),
            ).fetchall() == [("RELEASE", 2), ("RESERVE", 2)]

    grant = "controlled-video-v1"

    def confirm_new_scope():
        new_draft_id = uuid4()
        with psycopg.connect(dsn) as raw:
            prepare_creation(
                BusinessConnection.postgres(raw),
                actor=actor,
                selection=selection,
                draft_id=new_draft_id,
                read_binding=read_origin,
            )
        analysis_confirmation = client.post(
            f"/api/projects/{project_id}/analysis-tasks",
            headers={"Idempotency-Key": f"diagnosis-creation:{new_draft_id}"},
            json={"asset_id": source_id, "reuse_existing": True},
        )
        assert analysis_confirmation.status_code == 202, analysis_confirmation.text
        return {"confirmation_draft_id": str(new_draft_id), "prompt_version_id": prompt["id"]}

    recovery_scope = confirm_new_scope()
    recovery_path = "/api/independent/video-confirmation-receipts/recovery"
    copy_path = "/api/studio/drafts/copy"
    cloud = {
        "projectId": project_id,
        "diagnosisAnalysis": {"confirmationDraftId": recovery_scope["confirmation_draft_id"]},
        "finalSnapshot": {"versionId": prompt["id"]},
    }
    assert client.put(copy_path, json={"payload": cloud}).status_code == 200
    assert client.get(recovery_path, params=recovery_scope).json()["status"] == "empty"

    def recoverable_video(name):
        return {**video, "display_name": name, "idempotency_key": str(uuid4())}

    def register_recovery(body):
        return mint({**recovery_scope, "video": body, "recoverable": True})

    def act_on_recovery(receipt_id, action):
        return client.post(
            recovery_path,
            json={**recovery_scope, "receipt_id": receipt_id, "action": action},
        )

    not_sent = recoverable_video("明确未受理")
    unsubmitted = register_recovery(not_sent)
    assert unsubmitted.status_code == 201, unsubmitted.text
    old_id = unsubmitted.json()["receipt_id"]
    old_headers = {"Idempotency-Key": f"diagnosis-video:{old_id}"}
    with psycopg.connect(dsn) as raw:
        later_envelope = raw.execute(
            "SELECT ciphertext, key_version, recovery_expires_at "
            "FROM customer_idempotency_envelopes WHERE id=%s",
            (old_id,),
        ).fetchone()
        assert later_envelope is not None
    pending = client.get(recovery_path, params=recovery_scope).json()
    assert pending["status"] == "pending" and pending["max_credits"] == quote_credits
    assert pending["spec"] == {
        "output_duration_seconds": video["output_duration_seconds"],
        "resolution": video["resolution"],
        "ratio": video["ratio"],
        "quantity": video["quantity"],
    }
    assert video["quote_token"] not in json.dumps(pending)
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "UPDATE customer_idempotency_envelopes SET result_ref=%s WHERE id=%s",
            (str(uuid4()), old_id),
        )
    assert client.get(recovery_path, params=recovery_scope).status_code == 409
    assert (
        submit(not_sent, old_headers).json()["detail"]["code"]
        == "DIAGNOSIS_VIDEO_RECOVERY_REQUIRED"
    )
    assert _wallet(dsn) == baseline
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "UPDATE customer_idempotency_envelopes SET result_ref=NULL WHERE id=%s", (old_id,)
        )
    assert act_on_recovery(old_id, "discard").json()["status"] == "empty"
    assert submit(not_sent, old_headers).status_code == 409
    assert _wallet(dsn) == baseline

    # 两个窗口均先读到空态，只有一个能登记此诊断确认。
    candidates = [recoverable_video("完整视频名称") for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as executor:
        registrations = list(executor.map(register_recovery, candidates))
    assert sorted(item.status_code for item in registrations) == [201, 409]
    winner = next(
        index for index, response in enumerate(registrations) if response.status_code == 201
    )
    recovery_id = registrations[winner].json()["receipt_id"]
    recovered_video = candidates[winner]
    recovery_headers = {"Idempotency-Key": f"diagnosis-video:{recovery_id}"}
    with psycopg.connect(dsn) as raw:
        raw.execute("UPDATE wallets SET available_credits=0 WHERE user_id=%s", (actor.id,))
    failed_retry = act_on_recovery(recovery_id, "retry")
    assert failed_retry.json()["detail"]["code"] == "INSUFFICIENT_CREDITS"
    assert client.get(recovery_path, params=recovery_scope).json()["status"] == "pending"
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "UPDATE wallets SET available_credits=%s WHERE user_id=%s", (baseline[0], actor.id)
        )
    assert _wallet(dsn) == baseline

    async def drop_admission_response(scope: Scope, receive: Receive, send: Send) -> None:
        async def withhold_success(message: Message) -> None:
            if message["type"] == "http.response.start" and message["status"] == 201:
                raise ConnectionResetError("受理响应未到达客户端")
            await send(message)

        await client.app(scope, receive, withhold_success)

    # 真受理路由已提交事务，响应在传输层被丢弃。刷新只使用云稿的非凭证字段。
    with TestClient(drop_admission_response) as first_window:
        with pytest.raises(ConnectionResetError, match="受理响应未到达客户端"):
            first_window.post(
                "/api/independent/video-tasks", json=recovered_video, headers=recovery_headers
            )
    for _ in range(2):
        with TestClient(client.app) as refreshed:
            restored = refreshed.get(copy_path)
            assert restored.status_code == 200, restored.text
            restored_payload = restored.json()["payload"]
            assert restored_payload == cloud
            status = refreshed.get(
                recovery_path,
                params={
                    "confirmation_draft_id": restored_payload["diagnosisAnalysis"][
                        "confirmationDraftId"
                    ],
                    "prompt_version_id": restored_payload["finalSnapshot"]["versionId"],
                },
            )
            assert status.status_code == 200, status.text
            history = status.json()
            assert history["status"] == "accepted"
            assert history["max_credits"] == quote_credits
            assert history["display_name"] == "完整视频名称"
    assert register_recovery(recoverable_video("重复确认")).status_code == 409
    assert act_on_recovery(recovery_id, "discard").json()["batch_id"] == history["batch_id"]
    with ThreadPoolExecutor(max_workers=2) as executor:
        attempts = list(executor.map(lambda _: act_on_recovery(recovery_id, "retry"), range(2)))
    assert all(item.json()["batch_id"] == history["batch_id"] for item in attempts)
    assert _wallet(dsn) == (baseline[0] - quote_credits, baseline[1] + quote_credits)
    with psycopg.connect(dsn) as raw:
        from app.customer_idempotency import purge_expired_envelopes

        raw.execute(
            "UPDATE customer_idempotency_envelopes "
            "SET created_at='2000-01-01', recovery_expires_at='2000-01-02' WHERE id=%s",
            (recovery_id,),
        )
        assert purge_expired_envelopes(raw, now=datetime.now(UTC)) >= 1
    assert client.get(recovery_path, params=recovery_scope).json() == history

    def assert_private_recovery(status_code):
        denied = client.get(recovery_path, params=recovery_scope)
        assert denied.status_code == status_code, denied.text
        assert history["batch_id"] not in denied.text
        assert act_on_recovery(recovery_id, "retry").status_code == status_code

    with monkeypatch.context() as other_actor:
        other_actor.setitem(
            client.app.dependency_overrides, get_business_db, lambda: _RouteDb(dsn, outsider)
        )
        assert_private_recovery(404)
    grant = ""
    assert_private_recovery(404)
    grant = "controlled-video-v2"
    assert_private_recovery(409)
    grant = "controlled-video-v1"
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "UPDATE account_diagnosis_jobs SET report_snapshot_id=%s WHERE id=%s",
            (next_snapshot, job_id),
        )
    assert_private_recovery(409)
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "UPDATE account_diagnosis_jobs SET report_snapshot_id=%s WHERE id=%s",
            (snapshot_id, job_id),
        )
    wrong_recovery = client.get(
        recovery_path, params={**recovery_scope, "prompt_version_id": wrong_prompt_id}
    )
    assert wrong_recovery.status_code in {404, 409}
    assert history["batch_id"] not in wrong_recovery.text
    with psycopg.connect(dsn) as raw:
        written = raw.execute(
            "SELECT request_snapshot_json FROM generation_batches WHERE idempotency_key=%s",
            (recovered_video["idempotency_key"],),
        ).fetchall()
        assert len(written) == 1 and video["quote_token"] not in written[0][0]
        assert raw.execute(
            "SELECT count(*) FROM wallet_transactions w JOIN generation_tasks t ON t.id=w.task_id "
            "WHERE t.batch_id=%s AND w.type='RESERVE'",
            (history["batch_id"],),
        ).fetchone() == (1,)
    assert client.post(f"/api/generation-batches/{history['batch_id']}/cancel").status_code == 200
    assert _wallet(dsn) == baseline

    # 旧版批次先成立，随后 e2556 登记的回执占据旧索引，但这笔登记没有受理。
    with psycopg.connect(dsn) as raw:
        assert (
            raw.execute(
                "UPDATE customer_idempotency_envelopes SET request_hash=key_digest, result_ref=%s "
                "WHERE operation='account_diagnosis_video_recovery' AND scope=%s AND result_ref=%s",
                (old_id, actor.id, recovery_id),
            ).rowcount
            == 1
        )
        raw.execute(
            "UPDATE customer_idempotency_envelopes SET result_ref=NULL WHERE id=%s", (recovery_id,)
        )
        raw.execute(
            "UPDATE customer_idempotency_envelopes SET ciphertext=%s, key_version=%s, "
            "recovery_expires_at=%s, purged_at=NULL WHERE id=%s",
            (*later_envelope, old_id),
        )
    assert client.get(copy_path).json()["payload"] == cloud
    assert client.get(recovery_path, params=recovery_scope).json() == history
    assert act_on_recovery(old_id, "retry").json() == history
    assert act_on_recovery(old_id, "discard").json() == history
    assert act_on_recovery(str(uuid4()), "discard").status_code == 409
    assert (
        register_recovery(not_sent).json()["detail"]["code"] == "DIAGNOSIS_VIDEO_RECOVERY_REQUIRED"
    )
    assert (
        submit(not_sent, old_headers).json()["detail"]["code"]
        == "DIAGNOSIS_VIDEO_RECOVERY_REQUIRED"
    )
    assert register_recovery(recoverable_video("不得用新键登记")).status_code == 409
    assert client.get(recovery_path, params=recovery_scope).json() == history
    assert _wallet(dsn) == baseline

    with psycopg.connect(dsn) as raw:
        # 先前放弃或过期清理留下的旧索引也不遮挡原批。
        raw.execute(
            "UPDATE customer_idempotency_envelopes SET ciphertext=NULL, key_version=NULL, "
            "recovery_expires_at=NULL, purged_at=clock_timestamp()::text WHERE id=%s",
            (old_id,),
        )
    assert client.get(recovery_path, params=recovery_scope).json() == history
    assert act_on_recovery(old_id, "discard").json() == history
    assert register_recovery(recoverable_video("清理后也不得再次确认")).status_code == 409
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "DELETE FROM customer_idempotency_envelopes "
            "WHERE operation='account_diagnosis_video_recovery' AND scope=%s AND result_ref=%s",
            (actor.id, old_id),
        )
    assert client.get(copy_path).json()["payload"] == cloud
    assert client.get(recovery_path, params=recovery_scope).json() == history
    assert (
        client.get(f"/api/generation-batches/{history['batch_id']}").json()["id"]
        == history["batch_id"]
    )
    assert act_on_recovery(recovery_id, "retry").json() == history
    assert act_on_recovery(recovery_id, "discard").json() == history
    assert register_recovery(recoverable_video("不能再次确认")).status_code == 409
    with monkeypatch.context() as other_actor:
        other_actor.setitem(
            client.app.dependency_overrides, get_business_db, lambda: _RouteDb(dsn, outsider)
        )
        assert_private_recovery(404)
    grant = ""
    assert_private_recovery(404)
    grant = "controlled-video-v1"

    # 无索引且无可靠批次时，即使原拆解确认重放，也不能误认为从未提交。
    with monkeypatch.context() as historical:
        historical.setattr(
            account_diagnosis_video_receipt,
            "track_new_reference_confirmation",
            lambda *args, **kwargs: None,
        )
        unknown_scope = confirm_new_scope()
    assert (
        client.post(
            f"/api/projects/{project_id}/analysis-tasks",
            headers={
                "Idempotency-Key": f"diagnosis-creation:{unknown_scope['confirmation_draft_id']}"
            },
            json={"asset_id": source_id, "reuse_existing": True},
        ).status_code
        == 202
    )
    unknown = client.get(recovery_path, params=unknown_scope)
    assert (
        unknown.status_code == 409
        and unknown.json()["detail"]["code"] == "DIAGNOSIS_VIDEO_HISTORY_UNCERTAIN"
    )
    for use_index in (True, False):
        assert (
            mint(
                {
                    **unknown_scope,
                    "video": recoverable_video("历史仍未知"),
                    "recoverable": use_index,
                }
            ).json()["detail"]["code"]
            == "DIAGNOSIS_VIDEO_HISTORY_UNCERTAIN"
        )
    # e2556 的原键登记重放可能留下旧占位，仍不能当作新确认。
    with psycopg.connect(dsn) as raw:
        from app.customer_idempotency import insert_envelope

        unknown_key = hashlib.sha256(unknown_scope["confirmation_draft_id"].encode()).hexdigest()
        assert insert_envelope(
            raw,
            operation="account_diagnosis_video_recovery",
            scope=actor.id,
            key_digest=unknown_key,
            request_hash=unknown_key,
        )
    assert client.get(recovery_path, params=unknown_scope).json() == unknown.json()
    assert _wallet(dsn) == baseline
    with psycopg.connect(dsn) as raw:
        assert raw.execute(
            "SELECT count(*) FROM wallet_transactions w JOIN generation_tasks t ON t.id=w.task_id "
            "WHERE t.batch_id=%s AND w.type='RESERVE'",
            (history["batch_id"],),
        ).fetchone() == (1,)

    def new_regeneration_source(*, diagnosed: bool) -> dict[str, Any]:
        body = {**video, "idempotency_key": str(uuid4())}
        if diagnosed:
            fresh = confirm_new_scope()
            assert client.get(recovery_path, params=fresh).json()["status"] == "empty"
            result = mint({**fresh, "video": body})
            assert result.status_code == 201, result.text
            supplied_headers = {"Idempotency-Key": f"diagnosis-video:{result.json()['receipt_id']}"}
        else:
            supplied_headers = {}
        created = submit(body, supplied_headers)
        assert created.status_code == 201, created.text
        original = created.json()
        canceled = client.post(f"/api/generation-batches/{original['id']}/cancel")
        assert canceled.status_code == 200, canceled.text
        # 模拟历史上曾提交的失败任务，以通过既有终态门禁。
        with psycopg.connect(dsn) as raw:
            raw.execute(
                "UPDATE generation_tasks SET status='FAILED',submitted_at=now() WHERE id=%s",
                (original["tasks"][0]["id"],),
            )
        return original

    with monkeypatch.context() as no_regeneration_use:

        def unexpected_use(*args, **kwargs):
            pytest.fail("重生成受理和历史回放阶段不得读取素材或调用生成提供方。")

        no_regeneration_use.setattr(storage, "create_download_intent", unexpected_use)
        no_regeneration_use.setattr(storage, "get_object", unexpected_use)
        no_regeneration_use.setattr(FakeH3Provider, "create_image_to_video", unexpected_use)
        _exercise_paid_regeneration_receipts(dsn, client, actor, outsider, new_regeneration_source)

    stale_video = {**video, "idempotency_key": str(uuid4())}
    stale_receipt = mint({**confirm_new_scope(), "video": stale_video})
    assert stale_receipt.status_code == 201, stale_receipt.text
    return stale_video, {"Idempotency-Key": f"diagnosis-video:{stale_receipt.json()['receipt_id']}"}


def test_diagnosis_continuation_scopes_source_first_frame_and_prompt(
    dsn: str,
    client: TestClient,
    actor: CurrentUser,
    storage: FakeStorageAdapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.analysis import default_replica_storyboard_payload
    from app.character_reference_routes import router as references
    from app.character_routes import router as characters
    from app.first_frame_routes import router as first_frames
    from app.first_frames import FakeImageProvider
    from app.generation_routes import router as generation
    from app.image_tasks import (
        acquire_first_frame_task,
        complete_first_frame_task,
        prepare_first_frame_task,
        run_first_frame_task_outside_transaction,
    )
    from app.rbac_routes import router as projects
    from app.source_frame_routes import router as source_frames

    for router in (
        analysis_router,
        references,
        characters,
        first_frames,
        generation,
        source_frames,
        projects,
    ):
        client.app.include_router(router)
    project_id, asset_a, character = _seed_uploaded_source(
        dsn, duration_seconds=8, source_content=b"e2172 approved fixture A"
    )
    asset_b = "continuation-source-b"
    analysis_a = "continuation-analysis-a1"
    later_analysis = "continuation-analysis-a2"
    analysis_b = "continuation-analysis-b"
    root = f"/api/projects/{project_id}"
    body = default_replica_storyboard_payload(8)
    body["summary"] = "隔离验收摘要"
    body["duration_seconds"] = 8
    body["original_script"] = "测试口播一句。"
    frame = _group_picture(count=1, replace_lead=False)
    for view in REQUIRED_CHARACTER_VIEW_TYPES:
        storage.put_object(
            f"characters/{character}/{view.lower()}.png", frame, content_type="image/png"
        )
    frame_uri = storage.put_object("continuation/source-a.png", frame, content_type="image/png").uri

    def seed_asset(raw: Any, name: str, kind: str, uri: str, mime: str) -> None:
        raw.execute(
            "INSERT INTO assets (id,project_id,kind,storage_uri,sha256,size_bytes,"
            "content_type,created_by_user_id) VALUES (%s,%s,%s,%s,%s,16,%s,%s)",
            (
                name,
                project_id,
                kind,
                uri,
                hashlib.sha256(name.encode()).hexdigest(),
                mime,
                actor.id,
            ),
        )

    def seed_version(
        raw: Any, name: str, asset: str, kind: str, number: int, payload: dict[str, Any]
    ) -> None:
        raw.execute(
            "INSERT INTO versions "
            "(id,project_id,asset_id,kind,version_number,payload_json,created_by_user_id) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (name, project_id, asset, kind, number, json.dumps(payload), actor.id),
        )

    def response_data(response: Any, expected_status: int = 200) -> Any:
        assert response.status_code == expected_status, response.text
        return response.json()

    with psycopg.connect(dsn) as raw:
        seed_asset(raw, asset_b, "reference_video", "cos://single-confirmation/b.mp4", "video/mp4")
        seed_asset(raw, "continuation-frame-b", "source_frame", frame_uri, "image/png")
        seed_version(
            raw,
            "continuation-candidates-b",
            asset_b,
            "source_frame_candidates",
            1,
            {
                "source_asset_id": asset_b,
                "candidates": [{"asset_id": "continuation-frame-b", "timestamp_seconds": 0}],
            },
        )
        for version_id, source_id, number in (
            (analysis_a, asset_a, 1),
            (later_analysis, asset_a, 2),
            (analysis_b, asset_b, 3),
        ):
            seed_version(raw, version_id, source_id, "analysis", number, {"analysis": body})
            raw.execute(
                "INSERT INTO analysis_tasks "
                "(id,project_id,asset_id,created_by_user_id,duration_seconds,status,result_version_id)"
                " VALUES (%s,%s,%s,%s,8,'SUCCEEDED',%s)",
                (f"{version_id}-task", project_id, source_id, actor.id, version_id),
            )
        seed_version(
            raw,
            "continuation-shots-a2",
            asset_a,
            "shot_card",
            1,
            {
                "source_analysis_version_id": later_analysis,
                "duration_seconds": 8,
                "shots": body["shots"],
            },
        )

    wallet = _wallet(dsn)
    source = {"asset_id": asset_a}
    assert response_data(client.get(f"{root}/source-frames/latest"))["asset_id"] == asset_b
    assert response_data(client.get(f"{root}/source-frames/latest", params=source)) is None
    assert response_data(client.get(f"{root}/source-frame-tasks/latest", params=source)) is None
    assert (
        response_data(client.get(f"{root}/shot-cards/latest", params={"analysis_id": analysis_a}))
        is None
    )
    a_shot = response_data(
        client.put(f"/api/analysis/{analysis_a}/shots", json={"shots": body["shots"]})
    )
    assert a_shot["asset_id"] == asset_a
    assert a_shot["payload"]["source_analysis_version_id"] == analysis_a

    source_task = response_data(
        client.post(
            f"{root}/source-frames/extract",
            json={**source, "timestamps_seconds": [0]},
        ),
        202,
    )
    assert source_task["asset_id"] == asset_a
    with psycopg.connect(dsn) as raw:
        # 替身只归档已知帧，HTTP 受理、授权和确认继续使用生产实现。
        seed_asset(raw, "continuation-frame-a", "source_frame", frame_uri, "image/png")
        for number, source_id, suffix in ((2, asset_a, "a"), (3, asset_b, "b-new")):
            seed_version(
                raw,
                f"continuation-candidates-{suffix}",
                source_id,
                "source_frame_candidates",
                number,
                {
                    "source_asset_id": source_id,
                    "candidates": [
                        {
                            "asset_id": "continuation-frame-a"
                            if suffix == "a"
                            else "continuation-frame-b",
                            "timestamp_seconds": 0,
                        }
                    ],
                },
            )
        raw.execute(
            "UPDATE source_frame_tasks SET status='SUCCEEDED', result_version_id=%s WHERE id=%s",
            ("continuation-candidates-a", source_task["id"]),
        )
    assert response_data(client.get(f"{root}/source-frames/latest", params=source))["id"] == (
        "continuation-candidates-a"
    )
    assert (
        response_data(client.get(f"{root}/source-frame-tasks/latest", params=source))["id"]
        == source_task["id"]
    )
    confirm_source = {
        "source_asset_id": asset_a,
        "source_frame_candidates_version_id": "continuation-candidates-a",
        "source_frame_asset_id": "continuation-frame-a",
        "character_features": {
            "orientation": "FRONT",
            "shot_size": "FULL_BODY",
            "face_visible": True,
            "body_completeness": "FULL_BODY",
        },
    }
    assert (
        client.post(
            f"{root}/source-frames/confirm",
            json={
                **confirm_source,
                "source_frame_asset_id": "continuation-frame-b",
            },
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"{root}/source-frames/confirm",
            json={
                **confirm_source,
                "source_frame_candidates_version_id": "continuation-candidates-b",
            },
        ).status_code
        == 409
    )
    selected = response_data(client.post(f"{root}/source-frames/confirm", json=confirm_source))
    assert selected["asset_id"] == "continuation-frame-a"
    b_selection = response_data(
        client.post(
            f"{root}/source-frames/confirm",
            json={
                "source_frame_asset_id": "continuation-frame-b",
            },
        )
    )
    assert (
        response_data(client.get(f"{root}/source-frames/selection/latest", params=source))["id"]
        == selected["id"]
    )
    response_data(client.put(f"{root}/main-character", json={"character_version_id": character}))
    source_scope = {"source_frame_selection_version_id": selected["id"]}
    reference = response_data(
        client.post(
            f"{root}/character-reference-selection",
            json={
                **source_scope,
                "source_asset_id": asset_a,
                "character_version_id": character,
            },
        ),
        201,
    )
    assert reference["source_frame_version_id"] == selected["id"]
    first_scope = {"analysis_id": analysis_a, **source_scope}
    first_data = {
        **first_scope,
        "shot_card_version_id": a_shot["id"],
        "quantity": 2,
        "character_version_id": character,
        "character_reference_selection_id": reference["id"],
        "idempotency_key": "continuation-a1-first-frame",
    }
    assert (
        response_data(client.get(f"{root}/first-frame-tasks/active-or-latest", params=first_scope))
        is None
    )
    assert _wallet(dsn) == wallet
    assert (
        client.post(
            f"{root}/first-frame-tasks",
            json={
                **first_data,
                "shot_card_version_id": "continuation-shots-a2",
            },
        ).status_code
        == 409
    )
    assert _wallet(dsn) == wallet
    first_task = response_data(client.post(f"{root}/first-frame-tasks", json=first_data), 202)
    replay = response_data(client.post(f"{root}/first-frame-tasks", json=first_data), 202)
    assert first_task["id"] == replay["id"]
    assert _wallet(dsn) == (wallet[0] - 4, wallet[1] + 4)
    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        lease = acquire_first_frame_task(conn, worker_id="controlled-continuation")
        assert lease is not None and lease.id == first_task["id"]
        prepared = prepare_first_frame_task(
            conn,
            lease=lease,
            provider=FakeImageProvider(),
            quality_inspector=FakeFirstFrameQualityInspector(),
        )
        assert prepared.plan.source_frame_asset_id == "continuation-frame-a"
        assert prepared.plan.project_appearance.source_analysis_version_id == analysis_a
        assert prepared.plan.project_appearance.shot_card_version_id == a_shot["id"]
    work, stored = run_first_frame_task_outside_transaction(prepared, storage=storage)
    with psycopg.connect(dsn) as raw:
        complete_first_frame_task(
            BusinessConnection.postgres(raw),
            prepared=prepared,
            work=work,
            stored=stored,
        )
    candidate = response_data(client.get(f"{root}/first-frames/latest", params=first_scope))
    image, next_image = candidate["payload"]["candidates"]
    select_first = {
        **first_scope,
        "first_frame_candidates_version_id": candidate["id"],
        "first_frame_asset_id": image["asset_id"],
    }
    assert (
        client.post(
            f"{root}/first-frames/confirm",
            json={
                **select_first,
                "analysis_id": later_analysis,
            },
        ).status_code
        == 409
    )
    first = response_data(client.post(f"{root}/first-frames/confirm", json=select_first))
    assert (
        response_data(client.get(f"{root}/first-frames/selection/latest", params=first_scope))["id"]
        == first["id"]
    )
    final_scope = {
        "analysis_id": analysis_a,
        "shot_card_version_id": a_shot["id"],
        "first_frame_selection_version_id": first["id"],
    }
    with psycopg.connect(dsn) as raw:
        seed_version(
            raw,
            "continuation-prompt-a2",
            image["asset_id"],
            "h3_prompt",
            1,
            {
                "final_composition": True,
                "shot_card_version_id": "continuation-shots-a2",
                "first_frame_asset_id": image["asset_id"],
                "first_frame_selection_version_id": first["id"],
                "source_analysis_version_id": later_analysis,
            },
        )
    assert response_data(client.get(f"{root}/prompts/latest")) == {
        "version": None,
        "stale": False,
        "stale_reasons": [],
    }
    assert (
        response_data(client.get(f"{root}/prompts/latest", params=final_scope))["version"] is None
    )
    script = response_data(
        client.post(
            f"{root}/scripts",
            json={
                "analysis_id": analysis_a,
                "shot_card_version_id": a_shot["id"],
                "source": "custom",
                "text": "测试口播一句。",
            },
        )
    )
    final_payload = {
        **final_scope,
        "script_version_id": script["id"],
        "first_frame_asset_id": image["asset_id"],
        "resolution": "768P",
        "ratio": "adaptive",
        "output_duration_seconds": 8,
    }
    assert (
        client.post(
            f"{root}/prompts/compile",
            json={
                **final_payload,
                "analysis_id": later_analysis,
            },
        ).status_code
        == 409
    )
    final = response_data(client.post(f"{root}/prompts/compile", json=final_payload))
    assert final["payload"]["source_analysis_version_id"] == analysis_a
    assert final["payload"]["first_frame_asset_id"] == image["asset_id"]
    assert final["payload"]["shot_card_version_id"] == a_shot["id"]
    restored = response_data(client.get(f"{root}/prompts/latest", params=final_scope))
    assert not restored["stale"] and restored["version"]["id"] == final["id"]
    assert response_data(client.get(f"{root}/scripts/latest")) == {
        "version": None,
        "stale": False,
        "stale_reasons": [],
    }
    stale_video, stale_headers = _exercise_diagnosis_video_receipt(
        dsn,
        client,
        actor,
        storage,
        monkeypatch,
        project_id=project_id,
        source_id=asset_a,
        analysis_id=analysis_a,
        wrong_asset_id=next_image["asset_id"],
        wrong_prompt_id="continuation-prompt-a2",
        prompt=final,
    )

    a2_scope = {**first_scope, "analysis_id": later_analysis}
    with psycopg.connect(dsn) as raw:
        seed_version(
            raw,
            "a2-frame-candidates",
            candidate["asset_id"],
            "first_frame_candidates",
            candidate["version_number"] + 1,
            {
                **candidate["payload"],
                "project_appearance": {"source_analysis_version_id": later_analysis},
            },
        )
    a2_first = response_data(
        client.post(
            f"{root}/first-frames/confirm",
            json={
                **select_first,
                **a2_scope,
                "first_frame_candidates_version_id": "a2-frame-candidates",
            },
        )
    )
    assert not response_data(client.get(f"{root}/prompts/latest", params=final_scope))["stale"]
    replaced = response_data(
        client.post(
            f"{root}/first-frames/confirm",
            json={
                **select_first,
                "first_frame_asset_id": next_image["asset_id"],
            },
        )
    )
    assert (
        response_data(client.get(f"{root}/first-frames/selection/latest", params=a2_scope))["id"]
        == a2_first["id"]
    )
    old = client.get(f"{root}/prompts/latest", params=final_scope)
    assert old.status_code == 409
    assert old.json()["detail"]["code"] == "FIRST_FRAME_SELECTION_SUPERSEDED"
    stale_submit = client.post(
        "/api/independent/video-tasks", json=stale_video, headers=stale_headers
    )
    assert stale_submit.status_code == 409
    assert stale_submit.json()["detail"]["code"] == "FIRST_FRAME_SELECTION_SUPERSEDED"
    assert client.post(f"{root}/prompts/compile", json=final_payload).status_code == 409
    next_scope = {**final_scope, "first_frame_selection_version_id": replaced["id"]}
    assert response_data(client.get(f"{root}/prompts/latest", params=next_scope))["version"] is None
    new_final = response_data(
        client.post(
            f"{root}/prompts/compile",
            json={
                **final_payload,
                **next_scope,
                "first_frame_asset_id": next_image["asset_id"],
            },
        )
    )
    assert (
        response_data(client.get(f"{root}/prompts/latest", params=next_scope))["version"]["id"]
        == new_final["id"]
    )

    # A 重取帧产生项目最新候选，普通链路仍按当前参考 B 读取和确认。
    with psycopg.connect(dsn) as raw:
        raw.execute("UPDATE assets SET created_at='2030-01-01' WHERE id=%s", (asset_b,))
        seed_version(
            raw,
            "continuation-candidates-a-next",
            asset_a,
            "source_frame_candidates",
            4,
            {
                "source_asset_id": asset_a,
                "candidates": [
                    {"asset_id": "continuation-frame-a", "timestamp_seconds": 0},
                ],
            },
        )
    assert response_data(client.get(root))["reference_asset_id"] == asset_b
    assert client.get(f"{root}/prompts/latest", params=next_scope).status_code == 409
    assert (
        response_data(client.get(f"{root}/source-frames/latest", params=source))["id"]
        == "continuation-candidates-a-next"
    )
    assert response_data(client.get(f"{root}/source-frames/latest"))["asset_id"] == asset_b
    assert (
        response_data(client.get(f"{root}/source-frames/selection/latest"))["id"]
        == b_selection["id"]
    )
    assert (
        client.post(
            f"{root}/source-frames/confirm",
            json={
                "source_frame_asset_id": "continuation-frame-a",
            },
        ).status_code
        == 422
    )
    ordinary_b = response_data(
        client.post(
            f"{root}/source-frames/confirm",
            json={
                "source_frame_asset_id": "continuation-frame-b",
            },
        )
    )
    b_reference = response_data(
        client.post(
            f"{root}/character-reference-selection",
            json={
                "source_frame_selection_version_id": ordinary_b["id"],
                "character_version_id": character,
            },
        ),
        201,
    )
    assert b_reference["source_frame_version_id"] == ordinary_b["id"]
    assert response_data(client.get(f"{root}/first-frames/latest")) is None
    assert response_data(client.get(f"{root}/first-frames/history")) == []
    assert response_data(client.get(f"{root}/first-frames/selection/latest")) is None
    assert response_data(client.get(f"{root}/first-frame-tasks/active-or-latest")) is None
    assert (
        client.post(
            f"{root}/first-frames/confirm",
            json={
                "first_frame_candidates_version_id": candidate["id"],
                "first_frame_asset_id": image["asset_id"],
            },
        ).status_code
        == 409
    )

    b_shots = response_data(
        client.put(f"/api/analysis/{analysis_b}/shots", json={"shots": body["shots"]})
    )
    b_main = response_data(client.get(f"{root}/main-character"))
    with psycopg.connect(dsn) as raw:
        seed_asset(raw, "first-frame-b", "first_frame", frame_uri, "image/png")
        seed_version(
            raw,
            "b-frame-candidates",
            ordinary_b["asset_id"],
            "first_frame_candidates",
            candidate["version_number"] + 2,
            {
                "source_frame_selection_version_id": ordinary_b["id"],
                "main_character_version_id": b_main["version_id"],
                "character_reference_selection_id": b_reference["id"],
                "character_version_id": character,
                "candidates": [{"asset_id": "first-frame-b", "quality": {"passed": True}}],
            },
        )
    assert response_data(client.get(f"{root}/first-frames/latest"))["id"] == "b-frame-candidates"
    b_first = response_data(
        client.post(
            f"{root}/first-frames/confirm",
            json={
                "first_frame_asset_id": "first-frame-b",
            },
        )
    )
    assert response_data(client.get(f"{root}/first-frames/selection/latest"))["id"] == b_first["id"]
    b_script = response_data(
        client.post(
            f"{root}/scripts",
            json={
                "shot_card_version_id": b_shots["id"],
                "source": "custom",
                "text": "测试口播一句。",
            },
        )
    )
    b_final = response_data(
        client.post(
            f"{root}/prompts/compile",
            json={
                "shot_card_version_id": b_shots["id"],
                "script_version_id": b_script["id"],
                "first_frame_asset_id": "first-frame-b",
                "output_duration_seconds": 8,
            },
        )
    )
    ordinary_prompt = response_data(client.get(f"{root}/prompts/latest"))
    assert not ordinary_prompt["stale"] and ordinary_prompt["version"]["id"] == b_final["id"]
    assert response_data(client.get(f"{root}/shot-cards/latest"))["id"] == b_shots["id"]
    with psycopg.connect(dsn) as raw:
        generation_counts_before = raw.execute(
            "SELECT (SELECT count(*) FROM generation_batches),"
            " (SELECT count(*) FROM generation_tasks),"
            " (SELECT count(*) FROM wallet_transactions)"
        ).fetchone()

    # 显式 A 在普通 B 之后保存，项目当前参考素材仍是 B。
    selected_again = response_data(
        client.post(
            f"{root}/source-frames/confirm",
            json={
                **confirm_source,
                "source_frame_candidates_version_id": "continuation-candidates-a-next",
            },
        )
    )
    assert selected_again["id"] != selected["id"]
    new_first_scope = {
        **first_scope,
        "source_frame_selection_version_id": selected_again["id"],
    }
    with psycopg.connect(dsn) as raw:
        seed_version(
            raw,
            "a1-after-b-first-candidates",
            candidate["asset_id"],
            "first_frame_candidates",
            candidate["version_number"] + 3,
            {
                **candidate["payload"],
                "source_frame_selection_version_id": selected_again["id"],
            },
        )
    next_a_reference = response_data(
        client.post(
            f"{root}/character-reference-selection",
            json={
                "source_frame_selection_version_id": selected_again["id"],
                "source_asset_id": asset_a,
                "character_version_id": character,
            },
        ),
        201,
    )
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "UPDATE versions SET payload_json=jsonb_set(payload_json::jsonb,"
            " '{character_reference_selection_id}', to_jsonb(%s::text))::text WHERE id=%s",
            (next_a_reference["id"], "a1-after-b-first-candidates"),
        )
    next_a_first = response_data(
        client.post(
            f"{root}/first-frames/confirm",
            json={
                **select_first,
                **new_first_scope,
                "first_frame_candidates_version_id": "a1-after-b-first-candidates",
            },
        )
    )
    next_a_scope = {
        **final_scope,
        "first_frame_selection_version_id": next_a_first["id"],
    }
    next_a_script = response_data(
        client.post(
            f"{root}/scripts",
            json={
                "analysis_id": analysis_a,
                "shot_card_version_id": a_shot["id"],
                "source": "custom",
                "text": "显式 A 再次确认的口播。",
            },
        )
    )
    next_a_final = response_data(
        client.post(
            f"{root}/prompts/compile",
            json={**final_payload, **next_a_scope, "script_version_id": next_a_script["id"]},
        )
    )
    assert response_data(client.get(root))["reference_asset_id"] == asset_b
    a_state = response_data(client.get(f"{root}/prompts/latest", params=next_a_scope))
    assert a_state["version"]["id"] == next_a_final["id"]
    assert a_state["version"]["payload"]["script_version_id"] == next_a_script["id"]
    assert not a_state["stale"]
    late_a_shot = response_data(
        client.put(f"/api/analysis/{analysis_a}/shots", json={"shots": body["shots"]})
    )
    assert late_a_shot["id"] != a_shot["id"]
    with psycopg.connect(dsn) as raw:
        seed_version(raw, "continuation-analysis-a3", asset_a, "analysis", 4, {"analysis": body})
    assert response_data(client.get(f"{root}/analysis/latest"))["id"] == analysis_b
    restored_b_shots = response_data(client.get(f"{root}/shot-cards/latest"))
    assert restored_b_shots["id"] == b_shots["id"]
    assert restored_b_shots["asset_id"] == asset_b
    assert (
        response_data(client.get(f"{root}/shot-cards/latest", params={"analysis_id": analysis_a}))[
            "id"
        ]
        == late_a_shot["id"]
    )
    assert response_data(client.get(f"{root}/first-frames/selection/latest"))["id"] == b_first["id"]
    b_script_state = response_data(client.get(f"{root}/scripts/latest"))
    assert b_script_state["version"]["id"] == b_script["id"]
    assert not b_script_state["stale"]
    ordinary_after_a = response_data(client.get(f"{root}/prompts/latest"))
    with psycopg.connect(dsn) as raw:
        assert raw.execute(
            "SELECT count(*) FROM generation_batches WHERE project_id = %s", (project_id,)
        ).fetchone() == (0,)
        assert raw.execute(
            "SELECT count(*) FROM publish_records WHERE user_id = %s", (actor.id,)
        ).fetchone() == (0,)
    assert _wallet(dsn) == (wallet[0] - 4, wallet[1])
    assert ordinary_after_a["version"]["id"] == b_final["id"], {
        "returned_asset": ordinary_after_a["version"]["asset_id"],
        "expected_asset": "first-frame-b",
        "returned_is_latest_a": ordinary_after_a["version"]["id"] == next_a_final["id"],
        "stale": ordinary_after_a["stale"],
        "reasons": ordinary_after_a["stale_reasons"],
    }
    assert not ordinary_after_a["stale"]
    assert (
        client.post(
            f"{root}/scripts",
            json={
                "shot_card_version_id": late_a_shot["id"],
                "source": "custom",
                "text": "错误来源",
            },
        ).json()["detail"]["code"]
        == "SHOT_CARD_STALE"
    )

    revised_b_script = response_data(
        client.post(
            f"{root}/scripts",
            json={
                "shot_card_version_id": restored_b_shots["id"],
                "source": "custom",
                "text": "普通 B 更新后的口播。",
            },
        )
    )
    stale_b = response_data(client.get(f"{root}/prompts/latest"))
    assert stale_b["version"]["id"] == b_final["id"]
    assert stale_b["stale_reasons"] == ["SCRIPT_SUPERSEDED"]
    final_b_again = response_data(
        client.post(
            f"{root}/prompts/compile",
            json={
                "shot_card_version_id": b_shots["id"],
                "script_version_id": revised_b_script["id"],
                "first_frame_asset_id": "first-frame-b",
                "output_duration_seconds": 8,
            },
        )
    )
    restored_b = response_data(client.get(f"{root}/prompts/latest"))
    assert restored_b["version"]["id"] == final_b_again["id"] and not restored_b["stale"]
    assert (
        b_final["version_number"] < next_a_final["version_number"] < final_b_again["version_number"]
    )
    assert final_b_again["payload"]["shot_card_version_id"] == restored_b_shots["id"]
    assert final_b_again["payload"]["confirmed_script_text"] == "普通 B 更新后的口播。"
    with psycopg.connect(dsn) as raw:
        assert (
            raw.execute(
                "SELECT (SELECT count(*) FROM generation_batches),"
                " (SELECT count(*) FROM generation_tasks),"
                " (SELECT count(*) FROM wallet_transactions)"
            ).fetchone()
            == generation_counts_before
        )
    a_state = client.get(f"{root}/prompts/latest", params=next_a_scope)
    assert a_state.status_code == 409 and a_state.json()["detail"]["code"] == "SHOT_CARD_STALE"
    with psycopg.connect(dsn) as raw:
        seed_version(
            raw,
            "continuation-candidates-b-next",
            asset_b,
            "source_frame_candidates",
            20,
            {
                "source_asset_id": asset_b,
                "candidates": [{"asset_id": "continuation-frame-b", "timestamp_seconds": 1}],
            },
        )
        seed_version(
            raw,
            "continuation-shots-b-next",
            asset_b,
            "shot_card",
            20,
            {"source_analysis_version_id": analysis_b, "shots": body["shots"]},
        )
    stale_b = response_data(client.get(f"{root}/prompts/latest"))
    assert stale_b["version"]["id"] == final_b_again["id"]
    assert set(stale_b["stale_reasons"]) == {
        "SCRIPT_SUPERSEDED",
        "SHOT_CARD_SUPERSEDED",
        "FIRST_FRAME_SUPERSEDED",
    }
    b_script_state = response_data(client.get(f"{root}/scripts/latest"))
    assert b_script_state["version"]["id"] == revised_b_script["id"]
    assert b_script_state["stale"] and b_script_state["stale_reasons"] == ["SHOT_CARD_SUPERSEDED"]
    assert (
        response_data(client.get(f"{root}/shot-cards/latest"))["id"] == "continuation-shots-b-next"
    )
    assert (
        client.post(
            f"{root}/scripts",
            json={"shot_card_version_id": b_shots["id"], "source": "custom", "text": "旧分镜"},
        ).json()["detail"]["code"]
        == "SHOT_CARD_STALE"
    )
    with psycopg.connect(dsn) as raw:
        seed_version(
            raw, "continuation-analysis-b-next", asset_b, "analysis", 5, {"analysis": body}
        )
    assert (
        response_data(client.get(f"{root}/analysis/latest"))["id"] == "continuation-analysis-b-next"
    )
    assert response_data(client.get(f"{root}/shot-cards/latest")) is None

    with psycopg.connect(dsn) as raw:
        seed_asset(
            raw,
            "current-without-frames",
            "reference_video",
            "cos://single-confirmation/new.mp4",
            "video/mp4",
        )
        raw.execute("UPDATE assets SET created_at='2031-01-01' WHERE id='current-without-frames'")
    assert response_data(client.get(f"{root}/source-frames/latest")) is None
    assert response_data(client.get(f"{root}/source-frames/selection/latest")) is None
    assert client.get(f"{root}/analysis/latest").status_code == 404
    assert response_data(client.get(f"{root}/shot-cards/latest")) is None
    assert response_data(client.get(f"{root}/prompts/latest")) == {
        "version": None,
        "stale": False,
        "stale_reasons": [],
    }
    assert response_data(client.get(f"{root}/scripts/latest")) == {
        "version": None,
        "stale": False,
        "stale_reasons": [],
    }
    assert (
        client.post(
            f"{root}/source-frames/confirm",
            json={
                "source_frame_asset_id": "continuation-frame-b",
            },
        ).status_code
        == 409
    )
    assert (
        response_data(client.get(f"{root}/source-frames/latest", params=source))["asset_id"]
        == asset_a
    )
    with psycopg.connect(dsn) as raw:
        assert raw.execute(
            "SELECT count(*) FROM analysis_tasks WHERE project_id = %s", (project_id,)
        ).fetchone() == (3,)
        assert raw.execute(
            "SELECT count(*) FROM generation_batches WHERE project_id = %s", (project_id,)
        ).fetchone() == (0,)
        assert raw.execute(
            "SELECT count(*) FROM publish_records WHERE user_id = %s", (actor.id,)
        ).fetchone() == (0,)
    assert _wallet(dsn) == (wallet[0] - 4, wallet[1])


def test_ordinary_prompt_restores_legacy_project_without_current_reference(
    dsn: str, client: TestClient, actor: CurrentUser
) -> None:
    from app.analysis import default_replica_storyboard_payload
    from app.generation_routes import router as generation

    client.app.include_router(generation)
    client.app.include_router(analysis_router)
    project_id = "legacy-unscoped-prompt-project"
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "INSERT INTO users (id,username,display_name,role) VALUES (%s,%s,%s,'customer') "
            "ON CONFLICT (id) DO NOTHING",
            (actor.id, actor.id, actor.id),
        )
        raw.execute(
            "INSERT INTO projects (id,owner_user_id,name) VALUES (%s,%s,'旧普通项目')",
            (project_id, actor.id),
        )
        for version_id, kind, payload in (
            (
                "legacy-prompt-candidates",
                "first_frame_candidates",
                {"candidates": [{"asset_id": "legacy-frame", "quality": {"passed": True}}]},
            ),
            (
                "legacy-prompt-first",
                "first_frame_selection",
                {
                    "first_frame_asset_id": "legacy-frame",
                    "first_frame_candidates_version_id": "legacy-prompt-candidates",
                },
            ),
            (
                "legacy-final-prompt",
                "h3_prompt",
                {"first_frame_asset_id": "legacy-frame", "prompt_text": "已保存的旧项目终稿"},
            ),
            ("legacy-analysis", "analysis", {"analysis": default_replica_storyboard_payload(8)}),
            (
                "legacy-shot-card",
                "shot_card",
                {
                    "source_analysis_version_id": "legacy-analysis",
                    "shots": default_replica_storyboard_payload(8)["shots"],
                },
            ),
            (
                "legacy-script",
                "script",
                {"shot_card_version_id": "legacy-shot-card", "full_text": "已保存的旧项目口播"},
            ),
        ):
            raw.execute(
                "INSERT INTO versions (id,project_id,kind,version_number,payload_json) "
                "VALUES (%s,%s,%s,1,%s)",
                (version_id, project_id, kind, json.dumps(payload)),
            )
    response = client.get(f"/api/projects/{project_id}/prompts/latest")
    assert response.status_code == 200, response.text
    assert response.json()["version"]["id"] == "legacy-final-prompt"
    assert not response.json()["stale"]
    script = client.get(f"/api/projects/{project_id}/scripts/latest")
    assert script.status_code == 200, script.text
    assert script.json()["version"]["id"] == "legacy-script"
    assert not script.json()["stale"]
    assert (
        client.get(f"/api/projects/{project_id}/analysis/latest").json()["id"] == "legacy-analysis"
    )
    assert (
        client.get(f"/api/projects/{project_id}/shot-cards/latest").json()["id"]
        == "legacy-shot-card"
    )
    saved = client.post(
        f"/api/projects/{project_id}/scripts",
        json={"shot_card_version_id": "legacy-shot-card", "source": "custom", "text": "旧项目续写"},
    )
    assert saved.status_code == 200, saved.text


def test_diagnosis_topic_confirmation_hands_off_only_the_authorized_brief(
    dsn: str,
    actor: CurrentUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VIDEO_REPLICA_SETTINGS_KEY", SETTINGS_KEY)
    _seed_case(dsn, duration_seconds=13, case_kind="topic-handoff")
    monkeypatch.setenv(
        "VIDEO_REPLICA_CUSTOMER_IDEMPOTENCY_AEAD_KEY", Fernet.generate_key().decode("ascii")
    )
    brief = DiagnosisTopic(
        topicId="villa-budget-1",
        actionIds=["topic-pool"],
        titleCandidates=["读预算", "看范围", "查单位"],
        opening="展示已获授权的脱敏清单。",
        format="清单解读",
        durationSeconds=35,
        materials=["缺项，请补充：可公开的预算清单"],
        rationale=DiagnosisFinding(
            kind="inferred", text="回应同版选题行动", evidenceRefs=["own-topic"]
        ),
        evidenceRefs=["own-topic"],
    )
    selection = CreationSelection(
        reportId="controlled-topic-report",
        snapshotVersion=2,
        kind="topic",
        itemId=brief.topicId,
    )
    binding = CreationBinding(
        snapshotId="controlled-topic-snapshot",
        taskId="controlled-topic-task",
        actorId=actor.id,
        accountId="controlled-own-account",
        walletOwnerId=actor.id,
        authorizationVersion="controlled-topic-version",
        topic=brief,
    )

    def read_binding(
        _conn: BusinessConnection, requester: CurrentUser, selected: CreationSelection
    ) -> CreationBinding | None:
        return binding if requester.id == actor.id and selected == selection else None

    draft_id = uuid4()
    initial_wallet = _wallet(dsn)
    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        first = prepare_creation(
            conn, actor=actor, selection=selection, draft_id=draft_id, read_binding=read_binding
        )
        repeated = prepare_creation(
            conn, actor=actor, selection=selection, draft_id=draft_id, read_binding=read_binding
        )
        assert first == repeated
    for _ in range(2):
        with psycopg.connect(dsn) as raw:
            confirmed = confirm_topic_creation(
                BusinessConnection.postgres(raw),
                actor=actor,
                draft_id=draft_id,
                read_binding=read_binding,
            )
            assert confirmed.reportId == selection.reportId
            assert confirmed.snapshotVersion == selection.snapshotVersion
            assert confirmed.actorId == actor.id
            assert confirmed.model_dump(exclude={"reportId", "snapshotVersion", "actorId"}) == (
                brief.model_dump()
            )
    assert _wallet(dsn) == initial_wallet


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
    picture = Image.new("RGB", (320, 568), "#20364a")
    pen = ImageDraw.Draw(picture)
    for index, shirt in enumerate(
        ("#3988e0" if replace_lead else "#e24444", "#65a262", "#cf9944", "#886ab0")[:count]
    ):
        x = 40 + index * 80
        pen.ellipse((x - 13, 250, x + 13, 276), fill="#f2ccaa")
        pen.rectangle((x - 15, 278, x + 15, 340), fill=shirt)
    encoded = io.BytesIO()
    picture.save(encoded, format="PNG")
    return encoded.getvalue()


def _picture_people(content: bytes) -> int:
    with Image.open(io.BytesIO(content)) as image:
        pixels = image.convert("RGB")
        return sum(pixels.getpixel((40 + index * 80, 263))[0] > 190 for index in range(4))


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


class _GroupQualityInspector(FakeFirstFrameQualityInspector):
    def inspect_source_frame_candidates(self, frames: list[Any]) -> Any:
        result = super().inspect_source_frame_candidates(frames)
        for frame, assessment in zip(frames, result.candidates, strict=True):
            assessment.person_count = _picture_people(frame.image)
        return result

    def inspect_candidate(self, **kwargs: Any) -> Any:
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

    def __init__(self, picture: bytes, *, interrupt_polling: bool) -> None:
        self.picture = picture
        self.calls = 0
        self.interrupt_polling = interrupt_polling

    @property
    def account_fingerprint(self) -> str:
        return hashlib.sha256(b"isolated-image-account").hexdigest()

    def submit_edit(self, **kwargs: Any) -> str:
        self.calls += 1
        assert _picture_people(kwargs["source_image"].content) == 4
        return "isolated-original-receipt"

    def poll_edit(self, task_id: str, *, output_count: int) -> list[GeneratedImage]:
        assert task_id == "isolated-original-receipt"
        if self.interrupt_polling:
            raise OSError("隔离夹具模拟回执暂时无法读取")
        return [
            GeneratedImage(content=self.picture, content_type="image/png")
            for _ in range(output_count)
        ]


def _fake_video_frames(_content: bytes) -> list[Any]:
    from app.first_frames import ImageInput

    return [
        ImageInput(
            content=b"local-video-frame",
            content_type="image/png",
            filename=f"frame-{index}.png",
        )
        for index in range(5)
    ]


@pytest.mark.parametrize(
    ("source_kind", "duration_seconds", "candidate_people"),
    [
        ("upload", 15, 4),
        ("upload", 24, 4),
        ("catalog", 15, 4),
        ("catalog", 24, 4),
        ("catalog", 15, 3),
    ],
)
def test_single_total_confirmation_pipeline_reaches_delivered_with_readable_mp4(
    dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    client: TestClient,
    source_kind: str,
    duration_seconds: int,
    candidate_people: int,
    storage: FakeStorageAdapter,
) -> None:
    """同一总价授权的 pipeline 自动出片；仅媒体/模型边界使用隔离 Fake。"""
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
    exercise_recovery = source_kind == "upload" and duration_seconds == 24
    image_provider = _GroupImageProvider(candidate, interrupt_polling=exercise_recovery)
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
            dsn, duration_seconds=duration_seconds, case_kind=f"catalog-{candidate_people}"
        )
        project_id = None
        source_asset_id = None
        _seed_catalog_cache(
            dsn, video_id=video_id, storage=storage, source_content=reference_content
        )
    for view in REQUIRED_CHARACTER_VIEW_TYPES:
        storage.put_object(
            f"characters/{character_version_id}/{view.lower()}.png",
            b"\x89PNG\r\n\x1a\ncharacter-reference",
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
        "total_quote_token": quote.json()["quoteToken"],
        "max_total_credits": total,
    }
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

    monkeypatch.setenv(DATABASE_URL_ENV, dsn)
    monkeypatch.delenv("VIDEO_REPLICA_CUSTOMER_PRODUCTION", raising=False)
    close_pg_pool()
    saw_uncertain = False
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
                video_frame_extractor=_fake_video_frames,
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
                if candidate_people != 4 and status == "FAILED":
                    assert row[1]["failureCode"] == "FIRST_FRAME_QUALITY_REJECTED"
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
    assert image_provider.calls == 1
    response = client.get(f"/api/viral/replica-pipelines/{pipeline_id}")
    assert response.status_code == 200, response.text
    detail = response.json()
    assert detail["title"] == final_item["title"]
    assert detail["status"] == final_item["status"]
    if candidate_people != 4:
        assert detail["feeSummary"]["settledCredits"] == 3 + 6
        assert detail["feeSummary"]["reservedCredits"] == 0
        assert all(
            "PERSON_COUNT_INVALID" in item["issueCodes"]
            for item in detail["firstFrame"]["candidates"]
        )
        assert final_item["status"] == "FAILED" and not final_item.get("batchId")
        assert final_item["firstFrame"]["checkedCount"] == 3
        assert final_item["firstFrame"]["passedCount"] == 0
        assert _wallet(dsn) == (10000 - 3 - 6, 0)
        with psycopg.connect(dsn) as raw:
            assert raw.execute(
                "SELECT count(*) FROM generation_batches WHERE project_id=%s",
                (final_item["projectId"],),
            ).fetchone() == (0,)
        return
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
            "SELECT id, status, archive_status, provider, provider_result_url "
            "FROM generation_tasks "
            "WHERE batch_id = %s",
            (str(pipeline[1]),),
        ).fetchone()
        assert task_row is not None
        assert task_row[1:4] == ("SUCCEEDED", "DIRECT", "metaso")
        generation_intent = raw.execute(
            "SELECT count(*) FROM replica_pipeline_submit_intents "
            "WHERE pipeline_id = %s AND sub_task_id = %s AND domain = 'generation'",
            (pipeline_id, str(task_row[0])),
        ).fetchone()
        assert generation_intent is not None and int(generation_intent[0]) == 1
        wallet = raw.execute(
            "SELECT available_credits, reserved_credits FROM wallets WHERE user_id = %s",
            (ACTOR_ID,),
        ).fetchone()
        assert wallet == (10000 - total, 0)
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
