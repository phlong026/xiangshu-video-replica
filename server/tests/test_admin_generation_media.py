"""生成记录成片预览端点（方案 P2-2）的真实 PG 泳道套件。

钉住管理端「查看成片」端点与记录列表 `has_preview` 的边界：记录 → 产物资产的
解析（视频任务行 / 结果版本候选池 / 人物表 result_json）、`content` 的 Range 与
审计、审计员的内容访问拒绝、列表字段，以及图片缩略图的产物归属。
"""

from __future__ import annotations

import csv
import io
import json
import os
from collections.abc import Iterator
from pathlib import Path

os.environ.setdefault(
    "VIDEO_REPLICA_ADMIN_SESSION_HMAC_KEY",
    "test-key-for-admin-gen-media-tests-minimum-48-bytes-long",
)

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pg_test_kit import (
    create_test_database,
    drop_test_database,
    require_pg_or_explicit_skip,
    upgrade_test_database_to_head,
)

from app.admin_auth_routes import AdminActor, get_admin_actor
from app.admin_generation_routes import router as admin_generation_router
from app.auth import CurrentUser
from app.control_auth import get_control_exporter, get_control_route_user
from app.control_routes import router as control_router
from app.db_pg import DATABASE_URL_ENV, close_pg_pool
from app.storage import STORAGE_ROOT_ENV

MEDIA_DB_NAME = "admin_gen_media_test"

# 清单覆盖本轮读写涉及的每张表；CASCADE 负责清掉引用它们的行。
_RESET_TABLES = (
    "audit_logs, external_call_logs, wallet_transactions, assets, versions, "
    "generation_tasks, generation_batches, first_frame_tasks, "
    "character_sheet_tasks, person_identities, projects, users"
)

_VIDEO_PAYLOAD = b"fake-mp4-bytes-for-range-tests"


def _pg_dsn() -> str:
    return os.environ.get(
        "TEST_POSTGRESQL_URL", "postgresql://testuser:testpass@localhost:5433/customer_v3_test"
    )


@pytest.fixture(scope="module")
def media_dsn() -> Iterator[str]:
    require_pg_or_explicit_skip(_pg_dsn())
    dsn = create_test_database(MEDIA_DB_NAME)
    upgrade_test_database_to_head(dsn)
    try:
        yield dsn
    finally:
        drop_test_database(MEDIA_DB_NAME)


@pytest.fixture()
def media_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """本地存储根：端点经 storage_for_asset 解析 ``local://`` URI 时读它。"""
    monkeypatch.setenv(STORAGE_ROOT_ENV, str(tmp_path))
    return tmp_path


@pytest.fixture()
def seeded(media_dsn: str) -> str:
    """清库并重建最小依赖（管理员、客户、项目、人物、视频批次）。"""
    with psycopg.connect(media_dsn, autocommit=True) as conn:
        # append-only 审计触发器拒绝 TRUNCATE；隔离夹具库内按 P1-4 先例
        # 临时关闭触发器再清。
        conn.execute("SET session_replication_role = replica")
        conn.execute(f"TRUNCATE {_RESET_TABLES} CASCADE")
        conn.execute("SET session_replication_role = DEFAULT")
        conn.execute(
            "INSERT INTO users (id, username, display_name, role) VALUES "
            "('u-1', 'u-1', 'Owner', 'user'), "
            "('admin_u', 'admin_u', 'Admin', 'admin')"
        )
        conn.execute("INSERT INTO projects (id, name, owner_user_id) VALUES ('p-1', 'P', 'u-1')")
        # 人物表任务对人物身份有外键：最小依赖链。
        conn.execute(
            "INSERT INTO person_identities ("
            " id, owner_user_id, display_name, authorization_status,"
            " source_quality_status, status, created_by"
            ") VALUES ('ident-1', 'u-1', '首帧人物', 'AUTHORIZED', 'PASSED', 'ACTIVE', 'u-1')"
        )
        conn.execute(
            "INSERT INTO generation_batches ("
            " id, project_id, created_by_user_id, idempotency_key, request_hash,"
            " request_snapshot_json, status"
            ") VALUES ('b-1', 'p-1', 'u-1', 'ik-b1', 'rh-b1', '{}', 'QUEUED')"
        )
    return media_dsn


def _write_object(root: Path, key: str, content: bytes) -> None:
    path = root / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _insert_asset(media_dsn: str, asset_id: str, storage_uri: str, *, content_type: str) -> None:
    with psycopg.connect(media_dsn, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO assets ("
            " id, project_id, kind, storage_uri, sha256, size_bytes, content_type"
            ") VALUES (%s, 'p-1', 'generated_video', %s, %s, 0, %s)",
            (asset_id, storage_uri, "a" * 64, content_type),
        )


def _insert_video_task(
    media_dsn: str, task_id: str, *, status: str, result_asset_id: str | None
) -> None:
    with psycopg.connect(media_dsn, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO generation_tasks ("
            " id, batch_id, generation_mode, provider, model, status, archive_status,"
            " quality_status, result_asset_id"
            ") VALUES (%s, 'b-1', 'I2V', 'metaso', 'MiniMax-H3', %s, 'DIRECT',"
            " 'PENDING', %s)",
            (task_id, status, result_asset_id),
        )


def _insert_first_frame_task(media_dsn: str, task_id: str, *, version_id: str) -> None:
    with psycopg.connect(media_dsn, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO versions ("
            " id, project_id, kind, version_number, payload_json, created_by_user_id"
            ") VALUES (%s, 'p-1', 'first_frame_candidates', 1, %s, 'u-1')",
            (version_id, '{"candidates": [{"asset_id": "a-ff"}]}'),
        )
        conn.execute(
            "INSERT INTO first_frame_tasks ("
            " id, created_by_user_id, project_id, idempotency_key, request_hash,"
            " request_json, status, result_version_id"
            ") VALUES (%s, 'u-1', 'p-1', %s, %s, '{}', 'SUCCEEDED', %s)",
            (task_id, f"ik-{task_id}", f"rh-{task_id}", version_id),
        )


def _insert_character_sheet_task(media_dsn: str, task_id: str, *, asset_id: str) -> None:
    with psycopg.connect(media_dsn, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO character_sheet_tasks ("
            " id, created_by_user_id, identity_id, idempotency_key, request_hash,"
            " request_json, operation, source_storage_uri, source_content_type,"
            " source_sha256, source_size_bytes, status, result_json"
            ") VALUES (%s, 'u-1', 'ident-1', %s, %s, '{}', 'CREATE',"
            " 'fake://uploads/source.png', 'image/png', %s, 9, 'SUCCEEDED', %s)",
            (
                task_id,
                f"ik-{task_id}",
                f"rh-{task_id}",
                "f" * 64,
                f'{{"contact_sheet_asset_id": "{asset_id}"}}',
            ),
        )


def _seed_video_media(media_dsn: str, root: Path) -> None:
    """一段可预览的视频记录：任务行 + 资产行 + 本地对象。"""
    _insert_asset(
        media_dsn,
        "a-media",
        "local://local-private/projects/p-1/gen/t-media.mp4",
        content_type="video/mp4",
    )
    _insert_video_task(media_dsn, "t-media", status="SUCCEEDED", result_asset_id="a-media")
    _write_object(root, "projects/p-1/gen/t-media.mp4", _VIDEO_PAYLOAD)


def _actor(role: str) -> AdminActor:
    return AdminActor(
        user_id="admin_u",
        username="admin_u",
        display_name="Admin",
        role=role,
        is_super_admin=False,
        auth_method="password",
        session_id="sess-1",
        session_expires_at="2030-01-01T00:00:00Z",
        last_activity_at="2030-01-01T00:00:00Z",
    )


def _current_user(role: str) -> CurrentUser:
    return CurrentUser(id="admin_u", username="admin_u", display_name="Admin", role=role)  # type: ignore[arg-type]


def _client(seeded: str, monkeypatch: pytest.MonkeyPatch, role: str) -> TestClient:
    close_pg_pool()
    monkeypatch.setenv(DATABASE_URL_ENV, seeded)
    app = FastAPI()
    app.include_router(admin_generation_router)
    app.include_router(control_router)
    app.dependency_overrides[get_admin_actor] = lambda: _actor(role)
    app.dependency_overrides[get_control_route_user] = lambda: _current_user(role)
    app.dependency_overrides[get_control_exporter] = lambda: _current_user(role)
    return TestClient(app)


@pytest.fixture()
def api(seeded: str, monkeypatch: pytest.MonkeyPatch, media_root: Path) -> Iterator[TestClient]:
    with _client(seeded, monkeypatch, "admin") as test_client:
        yield test_client
    close_pg_pool()


@pytest.fixture()
def api_auditor(
    seeded: str, monkeypatch: pytest.MonkeyPatch, media_root: Path
) -> Iterator[TestClient]:
    with _client(seeded, monkeypatch, "auditor") as test_client:
        yield test_client
    close_pg_pool()


def _content_url(record_type: str, record_id: str) -> str:
    return f"/api/control/generation-records/{record_type}/{record_id}/content"


def _audit_count(media_dsn: str, entity_id: str) -> int:
    with psycopg.connect(media_dsn) as conn:
        row = conn.execute(
            "SELECT count(*) FROM audit_logs"
            " WHERE action = 'generation_record.content_view' AND entity_id = %s",
            (entity_id,),
        ).fetchone()
    assert row is not None
    return int(row[0])


def test_content_streams_result_and_writes_audit(
    api: TestClient, seeded: str, media_root: Path
) -> None:
    _seed_video_media(seeded, media_root)

    response = api.get(_content_url("VIDEO", "t-media"))
    assert response.status_code == 200
    assert response.headers["content-type"] == "video/mp4"
    assert response.content == _VIDEO_PAYLOAD
    assert response.headers["content-disposition"].startswith("inline")
    # 客户内容每次查看都留痕（与 external_call.response_view 同一口径）。
    assert _audit_count(seeded, "t-media") == 1


def test_content_supports_range_requests(api: TestClient, seeded: str, media_root: Path) -> None:
    _seed_video_media(seeded, media_root)

    response = api.get(_content_url("VIDEO", "t-media"), headers={"Range": "bytes=0-3"})
    assert response.status_code == 206
    assert response.headers["content-range"] == f"bytes 0-3/{len(_VIDEO_PAYLOAD)}"
    assert response.content == _VIDEO_PAYLOAD[:4]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-disposition"].startswith("inline")
    for value in ("bytes=+1-2", "bytes=0-1,2-3", "bytes=-0", "bytes=" + "0" * 100 + "-"):
        response = api.get(_content_url("VIDEO", "t-media"), headers={"Range": value})
        assert response.status_code == 416, response.text
        assert response.json()["detail"]["code"] == "OBJECT_RANGE_INVALID"
        assert response.headers["content-range"] == f"bytes */{len(_VIDEO_PAYLOAD)}"


def _seed_direct_result(
    dsn: str, *, url: str = "https://cdn.example.test/result.mp4?signature=private"
) -> None:
    _insert_video_task(dsn, "t-direct", status="SUCCEEDED", result_asset_id=None)
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(
            "UPDATE generation_tasks SET provider_result_url=%s WHERE id='t-direct'", (url,)
        )


def test_direct_success_no_asset_uses_safe_proxy_and_range(api, seeded, monkeypatch) -> None:
    from app.admin_generation_routes import UrlFetcher

    _seed_direct_result(seeded)
    payload = b"\x00\x00\x00\x18ftypisomsynthetic-video"
    urls = []
    monkeypatch.setattr(UrlFetcher, "fetch", lambda self, url: urls.append(url) or payload)
    page = api.get("/api/control/generation-records?record_type=VIDEO").json()
    assert page["items"][0]["has_preview"] is True
    assert "signature" not in str(page)
    result = api.get(_content_url("VIDEO", "t-direct"), headers={"Range": "bytes=4-7"})
    assert result.status_code == 206 and result.content == b"ftyp"
    assert result.headers["cache-control"] == "private, no-store"
    assert "signature" not in str(result.headers)
    assert urls == ["https://cdn.example.test/result.mp4?signature=private"]
    assert _audit_count(seeded, "t-direct") == 1
    with psycopg.connect(seeded) as conn:
        assert "signature" not in str(
            conn.execute(
                "SELECT metadata_json FROM audit_logs WHERE entity_id='t-direct'"
            ).fetchall()
        )
        assert (
            conn.execute(
                "SELECT result_asset_id FROM generation_tasks WHERE id='t-direct'"
            ).fetchone()[0]
            is None
        )


def test_expired_direct_result_is_localized_and_audited(api, seeded, monkeypatch) -> None:
    from app.admin_generation_routes import UrlFetcher, ViralMediaError

    _seed_direct_result(seeded)

    def expired(self, url):
        raise ViralMediaError("private signed URL expired")

    monkeypatch.setattr(UrlFetcher, "fetch", expired)
    result = api.get(_content_url("VIDEO", "t-direct"))
    assert result.status_code == 502
    assert result.json()["detail"]["code"] == "MEDIA_DIRECT_RESULT_UNAVAILABLE"
    assert "过期" in result.json()["detail"]["message"]
    assert "private" not in result.text and "signature" not in result.text
    assert _audit_count(seeded, "t-direct") == 1


def test_direct_result_refuses_private_host_before_connection(api, seeded, monkeypatch) -> None:
    import socket

    from app.viral_media import UrlFetcher

    _seed_direct_result(seeded, url="https://127.0.0.1/private")
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))],
    )
    called = []
    monkeypatch.setattr(
        UrlFetcher, "_connection_factory", lambda *a: called.append(a), raising=False
    )
    result = api.get(_content_url("VIDEO", "t-direct"))
    assert result.status_code == 502 and called == []


def test_auditor_cannot_read_media_or_error_text_but_sees_cost(
    api_auditor, seeded, monkeypatch
) -> None:
    """T18（决策 D1）：成本对审计员可见；媒体与错误原文属客户内容，继续脱敏。"""
    from app.admin_generation_routes import UrlFetcher

    _seed_direct_result(seeded)
    with psycopg.connect(seeded, autocommit=True) as conn:
        conn.execute("UPDATE generation_tasks SET actual_cost = 1.25 WHERE id = 't-direct'")
    monkeypatch.setattr(UrlFetcher, "fetch", lambda *a: pytest.fail("auditor must not fetch media"))
    assert api_auditor.get(_content_url("VIDEO", "t-direct")).status_code == 403
    assert (
        api_auditor.get("/api/control/generation-records/VIDEO/t-direct/thumbnail").status_code
        == 403
    )
    item = api_auditor.get("/api/control/generation-records?record_type=VIDEO").json()["items"][0]
    assert item["has_preview"] is False
    # 成本不再对审计员置空（此前为 None / UNAVAILABLE）。
    assert item["provider_cost"] == 1.25 and item["provider_cost_status"] == "ESTIMATED"
    assert item["provider_message"] is None and item["error_message"] is None
    assert _audit_count(seeded, "t-direct") == 0


def test_image_record_reads_version_and_execution_with_separate_fallbacks(
    api: TestClient, seeded: str
) -> None:
    _insert_first_frame_task(seeded, "frame", version_id="image-version")
    _insert_character_sheet_task(seeded, "sheet", asset_id="sheet")
    with psycopg.connect(seeded) as conn:
        conn.execute(
            "UPDATE first_frame_tasks SET request_json=%s, result_json=%s WHERE id='frame'",
            ('{"model":"request"}', '{"execution":{"provider":"executor","model":"executed"}}'),
        )
        conn.execute(
            "UPDATE character_sheet_tasks SET result_json=%s WHERE id='sheet'",
            ('{"generation_source":"uploaded","contact_sheet_asset_id":"sheet"}',),
        )
    path = "/api/control/generation-records"
    items = {row["record_id"]: row for row in api.get(path).json()["items"]}
    assert (items["frame"]["provider"], items["frame"]["model"]) == ("executor", "executed")
    assert items["sheet"]["provider"] == "uploaded"
    assert items["sheet"]["provider_cost_status"] == "NOT_APPLICABLE"
    assert all(row["has_preview"] for row in items.values())
    with psycopg.connect(seeded) as conn:
        conn.execute("UPDATE first_frame_tasks SET result_json='[]' WHERE id='frame'")
    item = api.get(path, params={"task_ref": "frame"}).json()["items"][0]
    assert item["record_data_status"] == "CORRUPTED"
    assert item["model"] == "request"
    assert item["has_preview"]


def test_mixed_image_ledger_preserves_customer_service_and_unknown_cost(
    api_auditor: TestClient, seeded: str
) -> None:
    _insert_first_frame_task(seeded, "shared", version_id="image-version")
    _insert_character_sheet_task(seeded, "shared", asset_id="sheet")
    with psycopg.connect(seeded) as conn:
        conn.execute(
            "INSERT INTO billing_operations (id,user_id,service,module,source_id,"
            "pricing_snapshot_json,unit,budget_units,reserved_credits,charged_credits,"
            "state,completed_at) "
            "SELECT id,owner,service,service,'shared','{}','call',1,credits,credits,"
            "'SUCCEEDED',now() FROM (VALUES ('f','u-1','first_frame',2),"
            "('s','u-1','character',3),('a','u-1','analysis',4),"
            "('other','admin_u','character',19)) AS op(id,owner,service,credits)"
        )
        conn.execute(
            "INSERT INTO billing_attempts (id,operation_id,attempt_key,service,provider,"
            "unit,cost_fen,state) SELECT id,id,'first',service,'demo','call',"
            "CASE WHEN id='s' THEN NULL ELSE 30 END,"
            "CASE WHEN id='s' THEN 'UNKNOWN' ELSE 'ACTUAL' END FROM billing_operations "
            "WHERE source_id='shared'"
        )
    path = "/api/control/generation-records"
    filters = {"task_ref": "shared", "user_id": "u-1", "status_group": "succeeded"}
    page = api_auditor.get(path, params=filters).json()
    assert page["total"] == 2
    assert {row["record_type"] for row in page["items"]} == {
        "FIRST_FRAME_IMAGE",
        "CHARACTER_SHEET_IMAGE",
    }
    expected = {"FIRST_FRAME_IMAGE": (2, 0.3), "CHARACTER_SHEET_IMAGE": (3, None)}
    for row in page["items"]:
        assert (row["charged_credits"], row["provider_cost"]) == expected[row["record_type"]]
        assert not row["has_preview"]
    for offset in range(2):
        item = api_auditor.get(path, params={**filters, "limit": 1, "offset": offset}).json()[
            "items"
        ][0]
        assert (item["charged_credits"], item["provider_cost"]) == expected[item["record_type"]]
    assert api_auditor.get(path + "/summary", params=filters).json()["total"] == 2
    response = api_auditor.get(path + ".csv", params=filters)
    assert response.status_code == 200
    assert response.headers["X-Export-Total"] == "2"
    exported = csv.DictReader(io.StringIO(response.content.decode("utf-8-sig")))
    assert {row["record_type"]: (row["charged_credits"], row["cost"]) for row in exported} == {
        "FIRST_FRAME_IMAGE": ("2", "0.3"),
        "CHARACTER_SHEET_IMAGE": ("3", ""),
    }
    with psycopg.connect(seeded) as conn:
        audit = conn.execute(
            "SELECT metadata_json FROM audit_logs WHERE action='control.export'"
        ).fetchone()
        assert audit is not None
        assert json.loads(audit[0])["filters"] == filters


def test_refund_scoped_to_actor_service_and_latest_round(api: TestClient, seeded: str) -> None:
    from app.db_portable import BusinessConnection
    from app.usage_billing import accept_operation, finish_operation

    _insert_first_frame_task(seeded, "shared", version_id="image-version")
    _insert_character_sheet_task(seeded, "shared", asset_id="sheet")
    _insert_video_task(seeded, "shared", status="FAILED", result_asset_id=None)
    with psycopg.connect(seeded) as raw:
        raw.execute("UPDATE first_frame_tasks SET status='FAILED'")
        raw.execute("UPDATE character_sheet_tasks SET status='FAILED'")
        raw.execute(
            "INSERT INTO wallets(user_id,available_credits,reserved_credits) VALUES ('u-1',100,0)"
        )
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES ('first_frame',true,2,20),('character',true,3,30)"
        )
        conn = BusinessConnection.postgres(raw)
        for service, round_no in [("first_frame", 1), ("first_frame", 2), ("character", 1)]:
            operation = accept_operation(
                conn,
                user_id="u-1",
                service=service,
                source_id="shared",
                units=1,
                billing_round=round_no,
            )
            if round_no == 1:
                finish_operation(conn, operation_id=operation, units=0, succeeded=False)

    path = "/api/control/generation-records"
    expected = {"FIRST_FRAME_IMAGE": False, "CHARACTER_SHEET_IMAGE": True, "VIDEO": None}
    for diagnostics in (False, True):
        page = api.get(path, params={"task_ref": "shared", "diagnostics": diagnostics}).json()
        assert {row["record_type"]: row["credits_refunded"] for row in page["items"]} == expected
    with psycopg.connect(seeded) as raw:
        assert raw.execute("SELECT available_credits,reserved_credits FROM wallets").fetchone() == (
            98,
            2,
        )
        assert raw.execute("SELECT count(*) FROM wallet_transactions").fetchone() == (5,)


def test_cross_customer_refund_and_legacy_video_evidence(api: TestClient, seeded: str) -> None:
    _insert_first_frame_task(seeded, "shared", version_id="image-version")
    _insert_video_task(seeded, "shared", status="FAILED", result_asset_id=None)
    with psycopg.connect(seeded) as raw:
        raw.execute("UPDATE first_frame_tasks SET status='FAILED'")
        raw.execute(
            "INSERT INTO users(id,username,display_name,role) VALUES('u-2','u-2','B','user')"
        )
        raw.execute(
            "INSERT INTO billing_operations(id,user_id,service,module,source_id,"
            "pricing_snapshot_json,unit,budget_units,reserved_credits,charged_credits,state,"
            "completed_at) VALUES ('op','u-2','first_frame','replacement','shared','{}',"
            "'image',1,3,0,'FAILED',now())"
        )
        raw.execute(
            "INSERT INTO wallet_transactions(id,user_id,actor_user_id,type,available_delta,"
            "reserved_delta,billing_round,idempotency_key,billing_operation_id,task_id) VALUES "
            "('a','u-2','u-2','RESERVE',-3,3,1,'a','op',NULL),"
            "('b','u-2','u-2','RELEASE',3,-3,1,'b','op',NULL),"
            "('c','u-2','u-1','RESERVE',-2,2,1,'c',NULL,'shared'),"
            "('d','u-2','u-1','SETTLE',0,-2,1,'d',NULL,'shared'),"
            "('e','u-2',NULL,'RESERVE',-4,4,2,'e',NULL,'shared'),"
            "('f','u-2',NULL,'RELEASE',4,-4,2,'f',NULL,'shared')"
        )
    page = api.get("/api/control/generation-records", params={"task_ref": "shared"}).json()
    rows = {row["record_type"]: row for row in page["items"]}
    assert rows["FIRST_FRAME_IMAGE"]["credits_refunded"] is None
    assert rows["VIDEO"]["credits_refunded"] is False
    assert rows["VIDEO"]["charged_credits"] == 2


def _insert_colliding_tasks(seeded: str) -> None:
    _insert_character_sheet_task(seeded, "shared", asset_id="sheet")
    _insert_asset(seeded, "asset", "local://test/clip", content_type="video/mp4")
    with psycopg.connect(seeded) as raw:
        raw.execute(
            """
            UPDATE character_sheet_tasks SET status='FAILED';
            INSERT INTO character_personas(id,identity_id,name,occupation,
                appearance_constraints_json,created_by)
            VALUES ('persona','ident-1','测试角色','设计师','{}','u-1');
            INSERT INTO character_versions(id,persona_id,version_number,status,
                persona_snapshot_json)
            VALUES ('version','persona',1,'PUBLISHED','{}');
            INSERT INTO character_generation_tasks(id,character_version_id,view_type,provider,
                model,request_snapshot_json,status,idempotency_key,request_hash,candidate_number,
                attempt,max_attempts,created_by)
            VALUES ('shared','version','FRONT_FACE','demo','demo','{}','FAILED',
                'ik','rh',1,0,3,'u-1'),
                ('standalone','version','FRONT_FACE','demo','demo','{}','SUCCEEDED',
                'ik-alone','rh',2,1,3,'u-1');
            INSERT INTO analysis_tasks(id,project_id,asset_id,created_by_user_id,
                duration_seconds,status) VALUES ('shared','p-1','asset','u-1',8,'FAILED');
            INSERT INTO replica_prompt_tasks(id,project_id,asset_id,created_by_user_id,
                duration_seconds,status) VALUES ('shared','p-1','asset','u-1',8,'FAILED');
            """
        )


def test_untyped_replay_requires_a_single_owned_source(seeded: str) -> None:
    from fastapi import HTTPException

    from app.db_portable import BusinessConnection
    from app.usage_billing import accept_operation

    _insert_colliding_tasks(seeded)
    with psycopg.connect(seeded) as raw:
        conn = BusinessConnection.postgres(raw)

        def accept(kind: str | None) -> str:
            return accept_operation(
                conn,
                user_id="u-1",
                service="analysis",
                source_id="shared",
                units=1,
                source_kind=kind,
            )

        original = accept(None)
        with pytest.raises(HTTPException) as ambiguous:
            accept("analysis_task")
        assert ambiguous.value.status_code == 409
        raw.execute("DELETE FROM replica_prompt_tasks WHERE id='shared'")
        assert accept("analysis_task") == original
        with pytest.raises(HTTPException) as mismatch:
            accept("replica_prompt_task")
        assert mismatch.value.status_code == 409
        rows = raw.execute(
            "SELECT id,source_kind FROM billing_operations WHERE source_id='shared'"
        ).fetchall()
        assert [tuple(row) for row in rows] == [(original, None)]


def test_ambiguous_legacy_reservations_are_not_settled(seeded: str) -> None:
    from app.db_portable import BusinessConnection
    from app.usage_billing import accept_operation, reconcile_operations

    _insert_colliding_tasks(seeded)
    with psycopg.connect(seeded) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute(
            "INSERT INTO wallets(user_id,available_credits,reserved_credits) VALUES ('u-1',100,0)"
        )
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits) VALUES "
            "('analysis',true,3),('character',true,3) ON CONFLICT(service) "
            "DO UPDATE SET enabled=true,unit_credits=3"
        )
        for service in ("character", "analysis"):
            accept_operation(conn, user_id="u-1", service=service, source_id="shared", units=1)
        before = tuple(
            raw.execute("SELECT available_credits,reserved_credits FROM wallets").fetchone()
        )
        assert before == (94, 6)
        assert (
            raw.execute("SELECT count(*) FROM wallet_transactions WHERE type='RESERVE'").fetchone()[
                0
            ]
            == 2
        )
        assert reconcile_operations(conn) == 0
        assert (
            raw.execute("SELECT count(*) FROM billing_operations WHERE state='PENDING'").fetchone()[
                0
            ]
            == 2
        )
        assert (
            tuple(raw.execute("SELECT available_credits,reserved_credits FROM wallets").fetchone())
            == before
        )
        assert not raw.execute(
            "SELECT id FROM wallet_transactions WHERE type!='RESERVE'"
        ).fetchall()


@pytest.mark.parametrize(
    ("service", "kind", "other", "visible"),
    [
        ("analysis", "analysis_task", "replica_prompt_task", "ANALYSIS"),
        ("analysis", "replica_prompt_task", "analysis_task", None),
        ("character", "character_sheet_task", "character_generation_task", "CHARACTER_SHEET_IMAGE"),
        ("character", "character_generation_task", "character_sheet_task", "CHARACTER_VIEW_IMAGE"),
    ],
)
def test_source_identity_survives_collision(
    api: TestClient, seeded: str, service: str, kind: str, other: str, visible: str | None
) -> None:
    from fastapi import HTTPException

    from app.db_portable import BusinessConnection
    from app.usage_billing import accept_operation, finish_source, reconcile_operations

    _insert_colliding_tasks(seeded)
    with psycopg.connect(seeded) as raw:
        raw.execute(
            "INSERT INTO wallets(user_id,available_credits,reserved_credits) VALUES ('u-1',100,0)"
        )
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits) VALUES (%s,true,3) "
            "ON CONFLICT (service) DO UPDATE SET enabled=true, unit_credits=3",
            (service,),
        )
        raw.execute("UPDATE replica_prompt_tasks SET status='SUCCEEDED'")
        raw.execute("UPDATE character_generation_tasks SET status='SUCCEEDED'")
        conn = BusinessConnection.postgres(raw)

        def accept(source: str) -> str:
            return accept_operation(
                conn,
                user_id="u-1",
                service=service,
                source_id="shared",
                source_kind=source,
                units=1,
            )

        operation = accept(kind)
        assert accept(kind) == operation
        with pytest.raises(HTTPException) as conflict:
            accept(other)
        assert conflict.value.status_code == 409
        assert conflict.value.detail["code"] == "BILLING_REQUEST_CONFLICT"
        assert (
            finish_source(
                conn,
                "shared",
                service=service,
                source_kind=other,
                user_id="u-1",
                units=1,
                succeeded=True,
            )
            is None
        )
        assert (
            finish_source(
                conn,
                "shared",
                service=service,
                source_kind=kind,
                user_id="admin_u",
                units=1,
                succeeded=True,
            )
            is None
        )
        assert reconcile_operations(conn) == 1
        assert reconcile_operations(conn) == 0
        success = kind in {"replica_prompt_task", "character_generation_task"}
        assert tuple(
            raw.execute(
                "SELECT source_kind,state,charged_credits FROM billing_operations WHERE id=%s",
                (operation,),
            ).fetchone()
        ) == (kind, "SUCCEEDED" if success else "FAILED", 3 if success else 0)
        assert tuple(
            raw.execute(
                "SELECT available_credits,reserved_credits FROM wallets WHERE user_id='u-1'"
            ).fetchone()
        ) == (97 if success else 100, 0)
        assert [
            r[0]
            for r in raw.execute(
                "SELECT type FROM wallet_transactions WHERE billing_operation_id=%s ORDER BY type",
                (operation,),
            )
        ] == sorted(["RESERVE", "SETTLE" if success else "RELEASE"])
    records = api.get("/api/control/generation-records", params={"task_ref": "shared"}).json()[
        "items"
    ]
    assert {r["record_type"] for r in records} == {
        "ANALYSIS",
        "CHARACTER_SHEET_IMAGE",
        "CHARACTER_VIEW_IMAGE",
    }
    for record in records:
        matches = record["record_type"] == visible
        assert record["charged_credits"] == (3 if matches and success else 0)
        assert record["credits_refunded"] is (True if matches and not success else None)


def test_same_service_collision_has_no_attributable_task(api: TestClient, seeded: str) -> None:
    _insert_colliding_tasks(seeded)
    with psycopg.connect(seeded) as raw:
        raw.execute(
            """
            INSERT INTO billing_operations(id,user_id,service,module,source_id,
                pricing_snapshot_json,unit,budget_units,reserved_credits,charged_credits,
                state,completed_at)
            SELECT service,'u-1',service,service,'shared','{}','call',1,3,3,'SUCCEEDED',now()
            FROM (VALUES ('character'),('analysis')) t(service);
            INSERT INTO billing_operations(id,user_id,service,module,source_id,
                pricing_snapshot_json,unit,budget_units,reserved_credits,charged_credits,
                state,completed_at) VALUES ('view-op','u-1','character','character','standalone',
                '{}','image',1,2,2,'SUCCEEDED',now());
            INSERT INTO billing_attempts(id,operation_id,attempt_key,service,provider,
                unit,cost_fen,state)
            SELECT id,id,'first',service,'demo','call',30,'ACTUAL' FROM billing_operations;
            INSERT INTO wallet_transactions(id,user_id,type,available_delta,reserved_delta,
                billing_round,idempotency_key,billing_operation_id)
            SELECT id,'u-1','RELEASE',3,-3,1,id,id FROM billing_operations WHERE source_id='shared';
            """
        )
    path = "/api/control/generation-records"
    for kind in ("CHARACTER_SHEET_IMAGE", "CHARACTER_VIEW_IMAGE", "ANALYSIS"):
        item = api.get(path, params={"record_type": kind, "task_ref": "shared"}).json()["items"][0]
        assert item["charged_credits"] == 0
        assert item["provider_cost"] is None
        assert item["credits_refunded"] is None
    item = api.get(
        path, params={"record_type": "CHARACTER_VIEW_IMAGE", "task_ref": "standalone"}
    ).json()["items"][0]
    assert item["charged_credits"] == 2
    assert item["provider_cost"] == 0.3
    # 两条真实通道没有返回报价，适配器统一写 0。保留其他来源的明确成本。
    for provider, reported, expected in (
        ("apilio", 0, 0.3),
        ("metaso_h3_image", 0, 0.3),
        ("metaso_h3_image", 0.5, 0.5),
        ("demo", 0, 0),
    ):
        with psycopg.connect(seeded) as raw:
            raw.execute(
                "UPDATE character_generation_tasks SET provider=%s,cost_amount=%s "
                "WHERE id='standalone'",
                (provider, reported),
            )
        result = api.get(
            path, params={"record_type": "CHARACTER_VIEW_IMAGE", "task_ref": "standalone"}
        )
        assert result.json()["items"][0]["provider_cost"] == expected
    with psycopg.connect(seeded) as raw:
        raw.execute(
            "INSERT INTO billing_attempts(id,operation_id,attempt_key,service,provider,unit,state) "
            "VALUES ('retry','view-op','retry','character','apilio','image','UNKNOWN')"
        )
        raw.execute("UPDATE character_generation_tasks SET provider='apilio' WHERE id='standalone'")
    item = api.get(
        path, params={"record_type": "CHARACTER_VIEW_IMAGE", "task_ref": "standalone"}
    ).json()["items"][0]
    assert item["provider_cost"] is None and item["provider_cost_status"] == "UNAVAILABLE"
    assert item["charged_credits"] == 2


def test_video_charge_uses_operation_when_direct_task_column_is_missing(
    api: TestClient, seeded: str
) -> None:
    _insert_video_task(seeded, "shared", status="FAILED", result_asset_id=None)
    with psycopg.connect(seeded) as raw:
        raw.execute(
            """
            INSERT INTO billing_operations(id,user_id,service,module,source_id,
                pricing_snapshot_json,unit,budget_units,reserved_credits,charged_credits,
                state,completed_at)
            SELECT service,'u-1',service,service,'shared','{}','second',1,3,3,'SUCCEEDED',now()
            FROM (VALUES ('video_768p_long'),('analysis')) t(service);
            INSERT INTO wallet_transactions(id,user_id,type,available_delta,reserved_delta,
                billing_round,idempotency_key,billing_operation_id,task_id)
            SELECT id,'u-1','SETTLE',0,CASE WHEN service='analysis' THEN -9 ELSE -3 END,1,id,id,
                CASE WHEN service='analysis' THEN 'shared' END FROM billing_operations;
            """
        )
    page = api.get("/api/control/generation-records", params={"task_ref": "shared"}).json()
    item = page["items"][0]
    assert item["charged_credits"] == 3
    assert item["credits_refunded"] is False


def test_generation_records_csv_export_is_audited_and_hides_upstream_names(
    api_auditor, seeded
) -> None:
    """T33：导出走与列表同一条查询；审计员可导出且必留审计，不含上游服务信息。"""
    _seed_direct_result(seeded)
    with psycopg.connect(seeded, autocommit=True) as conn:
        conn.execute("UPDATE generation_tasks SET actual_cost = 1.25 WHERE id = 't-direct'")
    exported = api_auditor.get("/api/control/generation-records.csv?record_type=VIDEO")
    assert exported.status_code == 200, exported.text
    header, *lines = exported.text.lstrip("\ufeff").splitlines()
    assert "provider" not in header and "provider_reference" not in header
    assert any("t-direct" in line and "1.25" in line for line in lines)
    assert exported.headers["X-Export-Total"] == str(len(lines))
    with psycopg.connect(seeded) as conn:
        audited = conn.execute(
            "SELECT count(*) FROM audit_logs WHERE action='control.export' "
            "AND entity_id='generation_records'"
        ).fetchone()
    assert audited is not None and audited[0] == 1


def test_missing_record_and_missing_result_return_404(api: TestClient, seeded: str) -> None:
    missing = api.get(_content_url("VIDEO", "no-such-task"))
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "GENERATION_RECORD_NOT_FOUND"

    # 任务存在但没有归档产物（失败/历史记录）：与「记录不存在」区分。
    _insert_video_task(seeded, "t-plain", status="SUCCEEDED", result_asset_id=None)
    no_result = api.get(_content_url("VIDEO", "t-plain"))
    assert no_result.status_code == 404
    assert no_result.json()["detail"]["code"] == "MEDIA_RESULT_UNAVAILABLE"
    # 拒绝发生在写审计之前：不产生 content_view 留痕。
    assert _audit_count(seeded, "t-plain") == 0


def test_auditor_is_denied_media(api_auditor: TestClient, seeded: str, media_root: Path) -> None:
    """审计员能看记录列表，但不能看客户生成内容（原片拒绝）。"""
    _seed_video_media(seeded, media_root)

    content = api_auditor.get(_content_url("VIDEO", "t-media"))
    assert content.status_code == 403
    assert content.json()["detail"]["code"] == "GENERATION_RECORD_MEDIA_FORBIDDEN"
    assert _audit_count(seeded, "t-media") == 0


def test_first_frame_content_reads_candidate_pool(
    api: TestClient, seeded: str, media_root: Path
) -> None:
    _insert_asset(
        seeded,
        "a-ff",
        "local://local-private/projects/p-1/first-frames/a-ff.png",
        content_type="image/png",
    )
    _insert_first_frame_task(seeded, "ff-1", version_id="v-ff")
    _write_object(media_root, "projects/p-1/first-frames/a-ff.png", b"fake-png")

    response = api.get(_content_url("FIRST_FRAME_IMAGE", "ff-1"))
    assert response.status_code == 200
    assert response.content == b"fake-png"


def test_character_sheet_content_reads_result_json(
    api: TestClient, seeded: str, media_root: Path
) -> None:
    _insert_asset(
        seeded,
        "a-cs",
        "local://local-private/projects/p-1/characters/a-cs.png",
        content_type="image/png",
    )
    _insert_character_sheet_task(seeded, "cs-1", asset_id="a-cs")
    _write_object(media_root, "projects/p-1/characters/a-cs.png", b"fake-png")

    response = api.get(_content_url("CHARACTER_SHEET_IMAGE", "cs-1"))
    assert response.status_code == 200
    assert response.content == b"fake-png"


def test_image_thumbnails_require_the_tasks_own_result(
    api: TestClient, seeded: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import control_routes
    from app.storage import FakeStorageAdapter

    _insert_colliding_tasks(seeded)
    _insert_first_frame_task(seeded, "first", version_id="frames")
    _insert_character_sheet_task(seeded, "sheet", asset_id="a-sheet")
    with psycopg.connect(seeded) as conn:
        conn.execute("""
            UPDATE character_sheet_tasks SET result_identity_id='ident-1',
                result_version_id='version' WHERE id='sheet';
            UPDATE versions SET payload_json='{"candidates":[{"asset_id":"asset"},
                {"asset_id":"a-ff"}]}' WHERE id='frames';
            INSERT INTO assets(id,kind,project_id,created_by_user_id,storage_uri,sha256,
                size_bytes,content_type,metadata_json) VALUES
              ('a-ff','first_frame','p-1','u-1','cos://thumb-tests/first',repeat('a',64),9,
                'image/png','{"thumbnail_key":"first.thumb.jpg"}'),
              ('a-sheet','character_contact_sheet',NULL,'u-1','cos://thumb-tests/sheet',repeat('b',64),9,
                'image/png','{"identity_id":"ident-1","character_version_id":"version",
                "thumbnail_key":"sheet.thumb.jpg"}'),
              ('a-view','character_generated_image',NULL,'u-1','cos://thumb-tests/view',repeat('c',64),9,
                'image/png','{"thumbnail_key":"view.thumb.jpg"}');
            INSERT INTO character_assets(id,character_version_id,view_type,candidate_number,
                asset_id,generation_task_id)
            VALUES ('output','version','FRONT_FACE',2,'a-view','standalone');
        """)
    storage = FakeStorageAdapter(provider="cos", bucket="thumb-tests")
    monkeypatch.setattr(control_routes, "storage_for_asset", lambda conn, uri: storage)
    targets = [
        ("FIRST_FRAME_IMAGE", "first"),
        ("CHARACTER_SHEET_IMAGE", "sheet"),
        ("CHARACTER_VIEW_IMAGE", "standalone"),
    ]

    def thumbnail(kind: str, task: str) -> str | None:
        response = api.get(f"/api/control/generation-records/{kind}/{task}/thumbnail")
        assert response.status_code == 200
        url: object = response.json()["url"]
        assert url is None or isinstance(url, str)
        return url

    for kind, task in targets:
        assert thumbnail(kind, task)
        assert thumbnail(kind, "missing") is None
    with psycopg.connect(seeded) as conn:
        conn.execute("""
            UPDATE assets SET created_by_user_id='admin_u' WHERE id IN ('a-ff','a-sheet','a-view');
        """)
    for kind, task in targets:
        assert thumbnail(kind, task) is None
    with psycopg.connect(seeded) as conn:
        conn.execute("""
            UPDATE assets SET created_by_user_id='u-1' WHERE id IN ('a-ff','a-sheet','a-view');
            UPDATE projects SET owner_user_id='admin_u' WHERE id='p-1';
            UPDATE person_identities SET owner_user_id='admin_u' WHERE id='ident-1';
        """)
    for kind, task in targets:
        assert thumbnail(kind, task) is None
    with psycopg.connect(seeded) as conn:
        conn.execute("""
            UPDATE projects SET owner_user_id='u-1' WHERE id='p-1';
            UPDATE person_identities SET owner_user_id='u-1' WHERE id='ident-1';
            UPDATE assets SET project_id=NULL WHERE id='a-ff';
            UPDATE assets SET metadata_json='{"identity_id":"ident-1",
                "character_version_id":"other",
                "thumbnail_key":"sheet.thumb.jpg"}' WHERE id='a-sheet';
            UPDATE character_assets SET candidate_number=3 WHERE id='output';
        """)
    for kind, task in targets:
        assert thumbnail(kind, task) is None
    with psycopg.connect(seeded) as conn:
        conn.execute("""
            UPDATE assets SET project_id='p-1',metadata_json='{}' WHERE id='a-ff';
            UPDATE assets SET metadata_json='{"identity_id":"ident-1",
                "character_version_id":"version",
                "thumbnail_key":"another.thumb.jpg"}' WHERE id='a-sheet';
            UPDATE character_assets SET candidate_number=2 WHERE id='output';
            UPDATE assets SET metadata_json='invalid' WHERE id='a-view';
        """)
    for kind, task in targets:
        assert thumbnail(kind, task) is None
    with psycopg.connect(seeded) as conn:
        rows = conn.execute(
            "SELECT entity_id FROM audit_logs WHERE action='generation_record.thumbnail_view'"
        ).fetchall()
        assert sorted(row[0] for row in rows) == ["a-ff", "a-sheet", "a-view"]


def test_unsupported_record_type_is_rejected(api: TestClient) -> None:
    # 拆解没有媒体产物：路径参数直接拒绝，不给「碰巧 404」的模糊结果。
    response = api.get(_content_url("ANALYSIS", "an-1"))
    assert response.status_code == 422


def test_generation_records_list_exposes_has_preview(
    api: TestClient, seeded: str, media_root: Path
) -> None:
    _seed_video_media(seeded, media_root)
    _insert_video_task(seeded, "t-plain", status="SUCCEEDED", result_asset_id=None)

    response = api.get(
        "/api/control/generation-records", params={"record_type": "VIDEO", "limit": 50}
    )
    assert response.status_code == 200
    items = {item["record_id"]: item for item in response.json()["items"]}
    assert items["t-media"]["has_preview"] is True
    assert items["t-plain"]["has_preview"] is False


@pytest.mark.parametrize(
    "kind,status",
    [
        ("VIDEO", "FAILED"),
        ("VIDEO", "SUBMISSION_UNCERTAIN"),
        ("FIRST_FRAME_IMAGE", "FAILED"),
        ("FIRST_FRAME_IMAGE", "SUBMISSION_UNCERTAIN"),
        ("CHARACTER_SHEET_IMAGE", "FAILED"),
        ("CHARACTER_SHEET_IMAGE", "SUBMISSION_UNCERTAIN"),
        ("ORAL_VIDEO", "FAILED"),
        ("ORAL_VIDEO", "SUBMISSION_UNCERTAIN"),
        ("ORAL_VIDEO", "ARCHIVE_FAILED"),
        ("ORAL_VIDEO", "CANCELLED"),
    ],
)
def test_terminal_response_persistence_to_business_and_technical_display(api, seeded, kind, status):
    from app.external_calls import external_call_context, record_external_call

    task_id = "matrix-task"
    if kind == "VIDEO":
        _insert_video_task(seeded, task_id, status=status, result_asset_id=None)
        table = "generation_tasks"
    elif kind == "FIRST_FRAME_IMAGE":
        _insert_first_frame_task(seeded, task_id, version_id="matrix-version")
        table = "first_frame_tasks"
    elif kind == "CHARACTER_SHEET_IMAGE":
        _insert_character_sheet_task(seeded, task_id, asset_id="matrix-asset")
        table = "character_sheet_tasks"
    else:
        with psycopg.connect(seeded, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO oral_avatars(id,identity_id,owner_user_id,title,status,"
                "source_kind,source_asset_id) VALUES('matrix-avatar','ident-1','u-1',"
                "'测试分身','READY','VIDEO','synthetic-source')"
            )
            conn.execute(
                "INSERT INTO oral_tasks(id,owner_user_id,identity_id,avatar_id,mode,"
                "title,estimated_cost_fen,idempotency_key,status) "
                "VALUES(%s,'u-1','ident-1','matrix-avatar','TTS','测试口播',1,'matrix-ik',%s)",
                (task_id, status),
            )
        table = "oral_tasks"
    with psycopg.connect(seeded, autocommit=True) as conn:
        conn.execute(f"UPDATE {table} SET status=%s WHERE id=%s", (status, task_id))
        if kind != "ORAL_VIDEO":
            code = "PROVIDER_TERMINAL" if kind == "VIDEO" else "IMAGE_TASK_PROVIDER_FAILED"
            conn.execute(f"UPDATE {table} SET error_code=%s WHERE id=%s", (code, task_id))
    with external_call_context(kind, task_id, attempt=1):
        record_external_call(
            provider="synthetic-provider",
            endpoint="poll",
            method="GET",
            url="https://fixture.invalid/poll?token=secret-token",
            outcome="PROVIDER_ERROR",
            http_status=200,
            response_body=json.dumps(
                {
                    "status": "FAILED",
                    "error": {"code": "moderation", "message": "content policy violation"},
                    "debug": "https://fixture.invalid/result?signature=secret-sign",
                }
            ),
        )
    with psycopg.connect(seeded) as conn:
        persisted = conn.execute(
            "SELECT outcome,provider_message,response_body,created_at IS NOT NULL "
            "FROM external_call_logs WHERE task_id=%s",
            (task_id,),
        ).fetchone()
        assert persisted[0] == "PROVIDER_ERROR" and persisted[1] == "content policy violation"
        assert "secret-sign" not in persisted[2] and persisted[3] is True
    page = api.get("/api/control/generation-records", params={"record_type": kind}).json()
    item = next(row for row in page["items"] if row["record_id"] == task_id)
    assert item["provider_message"] == "content policy violation"
    assert item["failure_category"] and item["failure_owner"] and item["advice"]
    assert "secret-sign" not in str(item) and "secret-token" not in str(item)
    calls = api.get(f"/api/control/generation-records/{kind}/{task_id}/calls").json()
    assert calls["items"][0]["provider_message"] == "content policy violation"
    assert calls["items"][0]["has_response_body"] is True


def test_scoped_billing_does_not_compare_unrelated_rounds(seeded: str) -> None:
    from app.db_portable import BusinessConnection
    from app.usage_billing import accept_operation, find_operation, finish_source

    with psycopg.connect(seeded) as raw:
        raw.execute(
            "INSERT INTO users(id,username,display_name,role) VALUES('u-2','u-2','B','user')"
        )
        raw.execute(
            "INSERT INTO wallets(user_id,available_credits,reserved_credits) "
            "VALUES ('u-1',100,0),('u-2',100,0)"
        )
        conn = BusinessConnection.postgres(raw)
        for actor, service, round_no in [
            ("u-1", "rewrite", 1),
            ("u-1", "asr", 2),
            ("u-2", "rewrite", 3),
        ]:
            op = accept_operation(
                conn,
                user_id=actor,
                service=service,
                source_id="same",
                billing_round=round_no,
                units=1,
            )
            assert find_operation(conn, "same", user_id=actor, service=service) == op
        assert find_operation(conn, "same") is None
        assert find_operation(conn, "same", user_id="u-1") is None
        assert find_operation(conn, "same", service="rewrite") is None
        finish_source(conn, "same", units=1, succeeded=True)
        assert (
            raw.execute("SELECT count(*) FROM billing_operations WHERE state='PENDING'").fetchone()[
                0
            ]
            == 3
        )


def test_platform_hides_company_content_after_handover(
    api: TestClient, seeded: str, media_root: Path
) -> None:
    """旧管理角色只看原个人业务。公司成员离职后，任务、成片、诊断依然归公司。"""
    from fastapi import Response
    from test_account_diagnosis_pg import _seed_prior_report
    from test_publish_records import seed_account, seed_asset, seed_record
    from test_replica_pipeline_routes import _seed_pipeline_list_item

    from app.admin_account_diagnosis_routes import list_account_diagnosis_reports
    from app.admin_publish_reconcile_routes import list_unknown
    from app.admin_publish_stats_routes import list_publish_stats
    from app.admin_replica_pipeline_routes import list_admin_replica_pipelines
    from app.admin_search_routes import global_search
    from app.control_routes import list_global_external_calls
    from app.db_portable import BusinessConnection

    _seed_video_media(seeded, media_root)
    _seed_direct_result(seeded)
    with psycopg.connect(seeded) as raw:
        raw.execute(
            "INSERT INTO users(id,username,display_name,role) VALUES "
            "('org','org','测试公司','customer'),('legacy','legacy','旧用户','customer')"
        )
        raw.execute("INSERT INTO wallets(user_id) VALUES ('org')")
        raw.execute(
            "INSERT INTO tenants(id,slug,name,valid_until) "
            "VALUES ('org','org','测试公司',now()+interval '1 year')"
        )
        raw.execute(
            "UPDATE users SET role='customer',account_type='SUB',parent_user_id='org' "
            "WHERE id='u-1'"
        )
        raw.execute(
            "INSERT INTO users(id,username,display_name,role,account_type,parent_user_id) "
            "VALUES ('boss','boss','主管理员','customer','SUB','org')"
        )
        raw.execute(
            "INSERT INTO tenant_memberships(user_id,tenant_id,member_type,revoked_at) "
            "VALUES ('u-1','org','ADMIN',now()),('boss','org','ADMIN',NULL)"
        )
        raw.execute(
            "INSERT INTO external_call_logs"
            "(id,provider,endpoint_name,task_type,task_id,response_body) "
            "VALUES ('company-call','test','test','VIDEO','t-media','private'), "
            "('personal-call','test','test','ANALYSIS','t-media','old')"
        )
        _seed_prior_report(raw, "u-1")
        seed_record(
            raw,
            account_id=seed_account(raw, user_id="u-1"),
            video_id=seed_asset(raw, user_id="u-1"),
            user_id="u-1",
            status="published",
        )
        pending_id = seed_record(
            raw,
            account_id=seed_account(raw, user_id="u-1", platform="kuaishou"),
            video_id=seed_asset(raw, user_id="u-1", sha256="other"),
            user_id="u-1",
            status="submission_unknown",
        )
        _seed_pipeline_list_item(BusinessConnection.postgres(raw), owner="u-1", suffix="managed")
    actor = _actor("admin")
    root = "/api/control/generation-records"
    for suffix in ["", "/summary"]:
        assert api.get(root + suffix, params={"record_type": "VIDEO"}).json()["total"] == 0
    csv_file = api.get(root + ".csv", params={"record_type": "VIDEO"})
    assert csv_file.status_code == 200 and csv_file.headers["X-Export-Total"] == "0"
    for suffix in ["t-media/content", "t-direct/content", "t-media/history", "t-media/thumbnail"]:
        assert api.get(f"{root}/VIDEO/{suffix}").status_code == 404
    assert api.get(f"{root}/VIDEO/t-media/calls").json()["total"] == 0
    assert api.get("/api/control/external-calls/company-call/response").status_code == 404
    with psycopg.connect(seeded) as raw:
        calls = list_global_external_calls(
            BusinessConnection.postgres(raw), _current_user("admin"), Response()
        )
        assert [row.call.call_id for row in calls.items] == ["personal-call"]
    assert global_search(actor, "u-1")["items"] == []
    assert global_search(actor, "t-media")["items"] == []
    assert global_search(actor, "legacy")["items"]
    assert list_publish_stats(actor)["total"] == 0
    [uncertain] = list_unknown(actor)["records"]
    assert uncertain.id == pending_id and uncertain.status == "submission_unknown"
    assert uncertain.title == "公司发布任务" and not uncertain.video_asset_id
    assert uncertain.account_username is None and uncertain.account_id is None
    reports = list_account_diagnosis_reports(actor)
    assert reports["total"] == 0 and not reports["statusCounts"]
    tasks = list_admin_replica_pipelines(actor, status=None, q=None, limit=10, offset=0)
    assert tasks["total"] == 0 and not tasks["statusCounts"]
