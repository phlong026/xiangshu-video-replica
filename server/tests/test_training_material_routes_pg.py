"""平台培训素材库（外链跳转 + 多级文件夹）HTTP 契约测试。

覆盖：管理端新增/编辑/软删（写契约、标签必填、网址校验、幂等重放、权限）、
多级文件夹增改删（层级上限、循环移动拒绝、同名拒绝、删除上移一级/回顶层）、
客户只读列表的可见性/标签与文件夹筛选/标签面/文件夹树计数、上架必须有网址、
真实 PG 迁移升级与有损降级拒绝。不触网、不依赖对象存储。
"""

from __future__ import annotations

import base64
import os
import secrets
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

os.environ.setdefault(
    "VIDEO_REPLICA_ADMIN_SESSION_HMAC_KEY",
    "test-key-for-training-material-tests-minimum-48-bytes-123456",
)

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pg_test_kit import password_admin_session, require_pg_or_explicit_skip

from app.admin_auth_routes import ADMIN_CSRF_HEADER, ADMIN_SESSION_HMAC_KEY_ENV
from app.db_pg import DATABASE_URL_ENV, close_pg_pool
from app.training_material_routes import UNCATEGORIZED_FOLDER

DEFAULT_DSN = "postgresql://testuser:testpass@localhost:5433/customer_v3_test"
DB_NAME = "training_materials_test"
TEST_ADMIN_SESSION_KEY = secrets.token_urlsafe(48)
TEST_ACTIVATION_KEY = secrets.token_urlsafe(48)
ACTIVATION_CODE_HMAC_KEY_ENV = "VIDEO_REPLICA_ACTIVATION_CODE_HMAC_KEY"
FUTURE_EXPIRY = "2099-01-01T00:00:00+00:00"
IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"


def test_normalize_tags_removes_all_whitespace_variants() -> None:
    """「AI 即创」与「AI即创」归一为同一标签，避免 tag_facet 重复 chip。"""
    from app.training_material_routes import _normalize_tags

    assert _normalize_tags(["AI 即创", "AI即创", "  IP 克隆 ", "IP克隆"]) == [
        "AI即创",
        "IP克隆",
    ]


def test_normalize_external_url_accepts_only_http_and_https() -> None:
    from fastapi import HTTPException

    from app.training_material_routes import _normalize_external_url

    assert _normalize_external_url("  https://example.com/a?b=1  ") == ("https://example.com/a?b=1")
    assert _normalize_external_url("http://example.com/课程") == "http://example.com/课程"
    for bad in (
        "",
        "javascript:alert(1)",
        "data:text/html,hi",
        "ftp://example.com/x",
        "example.com/x",
        "https://",
        "https:///path",
        "https://example.com/a b",
        "https://example.com/a\nb",
    ):
        with pytest.raises(HTTPException) as failure:
            _normalize_external_url(bad)
        assert failure.value.status_code == 422


def _pg_dsn() -> str:
    return os.environ.get("TEST_POSTGRESQL_URL", DEFAULT_DSN)


def _admin_dsn() -> str:
    return _pg_dsn().rsplit("/", 1)[0] + "/postgres"


def _db_dsn() -> str:
    return _pg_dsn().rsplit("/", 1)[0] + f"/{DB_NAME}"


@pytest.fixture(scope="module")
def training_materials_dsn() -> Iterator[str]:
    from alembic import command
    from alembic.config import Config

    require_pg_or_explicit_skip(_pg_dsn())
    with psycopg.connect(_admin_dsn(), autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{DB_NAME}" WITH (FORCE)')
        conn.execute(f'CREATE DATABASE "{DB_NAME}"')
    server_dir = Path(__file__).resolve().parent.parent
    config = Config(str(server_dir / "alembic.ini"))
    config.set_main_option("script_location", str(server_dir / "migrations"))
    config.set_main_option(
        "sqlalchemy.url", _db_dsn().replace("postgresql://", "postgresql+psycopg://")
    )
    command.upgrade(config, "head")
    try:
        yield _db_dsn()
    finally:
        with psycopg.connect(_admin_dsn(), autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{DB_NAME}" WITH (FORCE)')


@pytest.fixture()
def route_state(training_materials_dsn: str) -> Iterator[str]:
    close_pg_pool()
    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        conn.execute("SET session_replication_role = replica")
        conn.execute(
            "TRUNCATE training_materials, training_material_folders, "
            "customer_session_events, customer_session_state, "
            "customer_idempotency_envelopes, device_pairing_requests, "
            "customer_devices, activation_code_events, activation_code_activations, "
            "activation_code_deliveries, activation_code_exports, activation_codes, "
            "activation_code_batches, admin_write_idempotency, admin_sessions, "
            "admin_adjustments, wallet_transactions, recharge_orders, wallets, "
            "audit_logs, users, projects, customer_fencing_write_evidence, "
            "security_rate_limit_counters, security_auth_failures, "
            "runtime_settings, provider_settings, provider_runtime_state CASCADE"
        )
        conn.execute("SET session_replication_role = DEFAULT")
        conn.execute(
            "INSERT INTO users (id, username, display_name, role) VALUES "
            "('admin_u', 'admin_u', 'Admin User', 'admin'), "
            "('auditor_u', 'auditor_u', 'Auditor User', 'auditor'), "
            "('customer_u', 'customer_u', 'Customer User', 'customer')"
        )
        conn.execute(
            "INSERT INTO users (id, username, display_name, role, admin_template) "
            "VALUES ('finance_u', 'finance_u', 'Finance User', 'admin', 'finance')"
        )
        conn.execute(
            "INSERT INTO runtime_settings "
            "(id, max_generation_count_per_batch, max_concurrent_h3_tasks, "
            " internal_base_unit_price_fen, min_recharge_fen, recharge_step_fen) "
            "VALUES (1, 4, 2, 1000, 10000, 1000)"
        )
    yield training_materials_dsn
    close_pg_pool()


@pytest.fixture()
def app_under_test(route_state: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[FastAPI]:
    from app.activation_code_routes import router as activation_code_router
    from app.admin_auth_routes import router as admin_auth_router
    from app.customer_session_routes import router as customer_session_router
    from app.training_material_routes import router as training_material_router

    app = FastAPI()
    for router in (
        admin_auth_router,
        customer_session_router,
        activation_code_router,
        training_material_router,
    ):
        app.include_router(router)
    monkeypatch.setenv(DATABASE_URL_ENV, route_state)
    monkeypatch.delenv("VIDEO_REPLICA_CUSTOMER_PRODUCTION", raising=False)
    monkeypatch.setenv(ADMIN_SESSION_HMAC_KEY_ENV, TEST_ADMIN_SESSION_KEY)
    monkeypatch.setenv(ACTIVATION_CODE_HMAC_KEY_ENV, TEST_ACTIVATION_KEY)
    monkeypatch.setenv(
        "VIDEO_REPLICA_DEVICE_FINGERPRINT_HMAC_KEY",
        "training-material-device-key-0123456789abcdef",
    )
    # AEAD 密钥必须是 base64url 且解码恰 32 字节（AESGCM 要求）。
    monkeypatch.setenv(
        "VIDEO_REPLICA_CUSTOMER_IDEMPOTENCY_AEAD_KEY",
        base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("="),
    )
    # settings 密钥须能构造 Fernet（32 字节、带 padding 的 urlsafe base64）。
    monkeypatch.setenv(
        "VIDEO_REPLICA_SETTINGS_KEY",
        base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii"),
    )
    monkeypatch.delenv("VIDEO_REPLICA_AUTH_MODE", raising=False)
    monkeypatch.delenv("VIDEO_REPLICA_ALLOW_DEV_IDENTITY_HEADER", raising=False)
    yield app
    app.dependency_overrides.clear()


@pytest.fixture()
def client(app_under_test: FastAPI) -> Iterator[TestClient]:
    with TestClient(app_under_test) as test_client:
        yield test_client


def _admin_session(client: TestClient, actor: str = "admin_u") -> dict[str, str]:
    response = password_admin_session(client, actor)
    assert response.status_code == 201, response.text
    return {ADMIN_CSRF_HEADER: response.json()["csrf_token"]}


def _write_headers(
    client: TestClient,
    headers: dict[str, str] | None = None,
    *,
    key: str | None = None,
    actor: str = "admin_u",
) -> dict[str, str]:
    if headers is None:
        headers = _admin_session(client, actor)
    merged = dict(headers)
    merged[IDEMPOTENCY_KEY_HEADER] = key or f"key-{uuid.uuid4()}"
    return merged


def _create_material(
    client: TestClient,
    headers: dict[str, str],
    *,
    title: str = "新手教学",
    description: str = "平台统一提供的培训内容",
    tags: list[str] | None = None,
    external_url: str = "https://example.com/training/1",
    folder_id: str | None = None,
    sort_order: int = 0,
    visible: bool = True,
    idempotency_key: str | None = None,
) -> object:
    payload: dict[str, object] = {
        "title": title,
        "description": description,
        "tags": ["入门教程"] if tags is None else tags,
        "external_url": external_url,
        "sort_order": sort_order,
        "visible": visible,
        "confirm": True,
        "reason": "录入培训素材",
    }
    if folder_id is not None:
        payload["folder_id"] = folder_id
    return client.post(
        "/api/control/training-materials",
        json=payload,
        headers=_write_headers(client, headers, key=idempotency_key),
    )


def _create_folder(
    client: TestClient,
    headers: dict[str, str],
    *,
    title: str,
    parent_id: str | None = None,
    sort_order: int = 0,
    idempotency_key: str | None = None,
) -> object:
    payload: dict[str, object] = {
        "title": title,
        "sort_order": sort_order,
        "confirm": True,
        "reason": "整理素材文件夹",
    }
    if parent_id is not None:
        payload["parent_id"] = parent_id
    return client.post(
        "/api/control/training-materials/folders",
        json=payload,
        headers=_write_headers(client, headers, key=idempotency_key),
    )


def _customer_token(client: TestClient) -> str:
    from app.activation_code_service import compute_code_digest

    code = "XS04-TM0TEST-BBBBBBB-CCCCCCC-DDDDDDD"
    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO activation_code_batches "
            "(id, name, face_value_fen, unit_price_fen_snapshot, credits_snapshot, "
            "quantity, activation_expires_at, status, created_by_user_id) "
            "VALUES ('tm-batch', 'tm-batch', 1500, 1000, 100, 1, "
            f"'{FUTURE_EXPIRY}', 'OPEN', 'admin_u') ON CONFLICT (id) DO NOTHING"
        )
        conn.execute(
            "INSERT INTO activation_codes "
            "(id, batch_id, code_digest, digest_key_version, masked_code, "
            "status, issued_at) VALUES ('code-tm', 'tm-batch', %s, "
            "1, 'XS04-****', 'ISSUED', '2026-01-01T00:00:00+00:00') "
            "ON CONFLICT (id) DO NOTHING",
            (compute_code_digest(code, key=TEST_ACTIVATION_KEY.encode("utf-8")),),
        )
    response = client.post(
        "/api/customer/activate",
        json={
            "activation_code": code,
            "device_fingerprint": "tm-fp",
            "device_name": "TM device",
            "device_platform": "windows",
        },
        headers={"Idempotency-Key": "tm-activate"},
    )
    assert response.status_code == 201, response.text
    return str(response.json()["session_token"])


def _customer_auth(client: TestClient) -> dict[str, str]:
    return {"Authorization": f"Bearer {_customer_token(client)}"}


def test_admin_create_validation_contract_idempotency_and_permissions(
    client: TestClient, app_under_test: FastAPI
) -> None:
    headers = _admin_session(client)
    created = _create_material(client, headers, title="外链素材一")
    assert created.status_code == 201, created.text
    material_id = str(created.json()["id"])

    listing = client.get("/api/control/training-materials", headers=headers)
    assert listing.status_code == 200, listing.text
    item = next(row for row in listing.json()["items"] if row["id"] == material_id)
    assert item["title"] == "外链素材一"
    assert item["external_url"] == "https://example.com/training/1"
    assert item["created_by"] == "admin_u"
    assert item["tags"] == ["入门教程"]
    assert item["folder_id"] == ""
    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        audit = conn.execute(
            "SELECT action FROM audit_logs "
            "WHERE entity_type = 'training_material' AND entity_id = %s",
            (material_id,),
        ).fetchall()
        assert {row[0] for row in audit} == {"training_material.create"}
        row = conn.execute(
            "SELECT external_url, storage_uri, remote_file_id, object_key "
            "FROM training_materials WHERE id = %s",
            (material_id,),
        ).fetchone()
        assert row == ("https://example.com/training/1", None, None, None)

    # 校验：标题必填、标签必填/超限/超长、网址非法、排序越界、文件夹不存在。
    assert _create_material(client, headers, title="  ").status_code == 422
    assert _create_material(client, headers, tags=[]).status_code == 422
    assert _create_material(client, headers, tags=["a", "b", "c", "d", "e", "f"]).status_code == 422
    assert (
        _create_material(
            client, headers, tags=["这一条标签内容明显超过了二十个字的长度限制"]
        ).status_code
        == 422
    )
    for bad_url in ("javascript:alert(1)", "ftp://example.com/x", "not-a-url", "  "):
        failed = _create_material(client, headers, external_url=bad_url)
        assert failed.status_code == 422, failed.text
        assert failed.json()["detail"]["code"] == "TRAINING_MATERIAL_URL_INVALID"
    assert _create_material(client, headers, sort_order=2**31).status_code == 422
    missing_folder = _create_material(client, headers, folder_id="no-such-folder")
    assert missing_folder.status_code == 404
    assert missing_folder.json()["detail"]["code"] == "TRAINING_MATERIAL_FOLDER_NOT_FOUND"

    # 未登录 401；审计员/财务无写权限 403。
    payload = {
        "title": "越权",
        "description": "",
        "tags": ["越权"],
        "external_url": "https://example.com/x",
        "sort_order": 0,
        "visible": True,
        "confirm": True,
        "reason": "越权测试",
    }
    with TestClient(app_under_test) as anonymous_client:
        anonymous = anonymous_client.post(
            "/api/control/training-materials",
            json=payload,
            headers={IDEMPOTENCY_KEY_HEADER: "anon"},
        )
    assert anonymous.status_code == 401
    auditor = _admin_session(client, "auditor_u")
    assert _create_material(client, auditor).status_code == 403
    finance = _admin_session(client, "finance_u")
    assert _create_material(client, finance).status_code == 403
    # 管理员会话重新登录后再验证写契约。
    headers = _admin_session(client)

    missing_key = client.post(
        "/api/control/training-materials",
        json={**payload, "confirm": True, "reason": "缺键"},
        headers=headers,
    )
    assert missing_key.status_code == 400
    assert missing_key.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    missing_confirm = client.post(
        "/api/control/training-materials",
        json={**payload, "confirm": False, "reason": "缺确认"},
        headers=_write_headers(client, headers),
    )
    assert missing_confirm.status_code == 400
    assert missing_confirm.json()["detail"]["code"] == "CONFIRMATION_REQUIRED"
    missing_reason = client.post(
        "/api/control/training-materials",
        json={**payload, "confirm": True, "reason": "   "},
        headers=_write_headers(client, headers),
    )
    assert missing_reason.status_code == 400
    assert missing_reason.json()["detail"]["code"] == "REASON_REQUIRED"

    # 幂等重放：同键同体重放返回同一 id 且带 replay 头；同键异体 409。
    replay_key = f"replay-{uuid.uuid4()}"
    first = _create_material(client, headers, title="幂等素材", idempotency_key=replay_key)
    assert first.status_code == 201
    second = _create_material(client, headers, title="幂等素材", idempotency_key=replay_key)
    assert second.status_code == 201
    assert second.json()["id"] == first.json()["id"]
    assert second.headers.get("X-Idempotent-Replay") == "true"
    conflict = _create_material(client, headers, title="幂等素材改标题", idempotency_key=replay_key)
    assert conflict.status_code == 409
    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        count = conn.execute(
            "SELECT count(*) FROM training_materials WHERE title = '幂等素材'"
        ).fetchone()
        assert count == (1,)


def test_concurrent_same_idempotency_key_persists_once(app_under_test: FastAPI) -> None:
    replay_key = f"concurrent-{uuid.uuid4()}"
    with TestClient(app_under_test) as first_client, TestClient(app_under_test) as second_client:
        first_headers = _admin_session(first_client)
        second_headers = _admin_session(second_client)

        def create(c: TestClient, h: dict[str, str]):
            return _create_material(c, h, title="并发幂等", idempotency_key=replay_key)

        with ThreadPoolExecutor(max_workers=2) as executor:
            first_future = executor.submit(create, first_client, first_headers)
            second_future = executor.submit(create, second_client, second_headers)
            first = first_future.result(timeout=15)
            second = second_future.result(timeout=15)

    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert first.json()["id"] == second.json()["id"]
    assert "true" in {
        first.headers.get("X-Idempotent-Replay"),
        second.headers.get("X-Idempotent-Replay"),
    }
    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        rows = conn.execute(
            "SELECT count(*) FROM training_materials WHERE title = '并发幂等'"
        ).fetchone()
        assert rows == (1,)


def test_folder_crud_depth_cycle_and_delete_reparenting(client: TestClient) -> None:
    headers = _admin_session(client)

    root = _create_folder(client, headers, title="基础课程", sort_order=5)
    assert root.status_code == 201, root.text
    root_id = str(root.json()["id"])
    # 同级同名（忽略大小写/首尾空白）拒绝。
    duplicate = _create_folder(client, headers, title=" 基础课程 ")
    assert duplicate.status_code == 422
    assert duplicate.json()["detail"]["code"] == "TRAINING_MATERIAL_FOLDER_EXISTS"
    # 空名称拒绝。
    assert _create_folder(client, headers, title="  ").status_code == 422

    # 逐级建到 5 级；第 6 级拒绝。
    parent = root_id
    chain = [root_id]
    for depth in range(2, 6):
        res = _create_folder(client, headers, title=f"第{depth}级", parent_id=parent)
        assert res.status_code == 201, res.text
        parent = str(res.json()["id"])
        chain.append(parent)
    too_deep = _create_folder(client, headers, title="第6级", parent_id=parent)
    assert too_deep.status_code == 422
    assert too_deep.json()["detail"]["code"] == "TRAINING_MATERIAL_FOLDER_DEPTH"

    # 循环移动：不能移到自身或子孙下；可改名/移动/排序。
    folder_a = chain[0]
    folder_b = chain[1]
    write_headers = _write_headers(client, headers)
    self_move = client.patch(
        f"/api/control/training-materials/folders/{folder_a}",
        json={"confirm": True, "reason": "循环", "parent_id": folder_a},
        headers=write_headers,
    )
    assert self_move.status_code == 422
    write_headers = _write_headers(client, headers)
    descendant_move = client.patch(
        f"/api/control/training-materials/folders/{folder_a}",
        json={"confirm": True, "reason": "循环", "parent_id": chain[2]},
        headers=write_headers,
    )
    assert descendant_move.status_code == 422

    # 新建独立顶层文件夹，改名、移动、排序；空更新 422。
    other = _create_folder(client, headers, title="另一个", sort_order=1)
    other_id = str(other.json()["id"])
    renamed = client.patch(
        f"/api/control/training-materials/folders/{other_id}",
        json={
            "confirm": True,
            "reason": "改名并移动",
            "title": "另一个改名",
            "parent_id": folder_b,
            "sort_order": 9,
        },
        headers=_write_headers(client, headers),
    )
    assert renamed.status_code == 200, renamed.text
    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        row = conn.execute(
            "SELECT title, parent_id, sort_order FROM training_material_folders WHERE id=%s",
            (other_id,),
        ).fetchone()
        assert row == ("另一个改名", folder_b, 9)
    no_op = client.patch(
        f"/api/control/training-materials/folders/{other_id}",
        json={"confirm": True, "reason": "空更新"},
        headers=_write_headers(client, headers),
    )
    assert no_op.status_code == 422
    # 根层同名拒绝。
    same_title = client.patch(
        f"/api/control/training-materials/folders/{other_id}",
        json={"confirm": True, "reason": "同名", "parent_id": None, "title": "基础课程"},
        headers=_write_headers(client, headers),
    )
    assert same_title.status_code == 422
    assert same_title.json()["detail"]["code"] == "TRAINING_MATERIAL_FOLDER_EXISTS"

    # 素材放进各级文件夹；删除 folder_b：其子文件夹 other 与素材上移到 root。
    material_a = _create_material(
        client, headers, title="根目录素材", folder_id=folder_a, tags=["根"]
    )
    assert material_a.status_code == 201, material_a.text
    material_b = _create_material(
        client, headers, title="二级素材", folder_id=folder_b, tags=["二级"]
    )
    assert material_b.status_code == 201, material_b.text
    material_b_id = str(material_b.json()["id"])
    other_material = _create_material(
        client, headers, title="子文件夹素材", folder_id=other_id, tags=["子"]
    )
    assert other_material.status_code == 201
    other_material_id = str(other_material.json()["id"])

    deleted = client.request(
        "DELETE",
        f"/api/control/training-materials/folders/{folder_b}",
        json={"confirm": True, "reason": "删除二级目录"},
        headers=_write_headers(client, headers),
    )
    assert deleted.status_code == 200, deleted.text
    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        assert conn.execute(
            "SELECT parent_id FROM training_material_folders WHERE id = %s", (other_id,)
        ).fetchone() == (folder_a,)
        folders_of_materials = conn.execute(
            "SELECT id, folder_id FROM training_materials WHERE id IN (%s, %s) ORDER BY id",
            (material_b_id, other_material_id),
        ).fetchall()
        assert dict(folders_of_materials) == {
            material_b_id: folder_a,
            other_material_id: other_id,
        }
        audit = conn.execute(
            "SELECT action FROM audit_logs WHERE entity_type = 'training_material_folder' "
            "AND entity_id = %s",
            (folder_b,),
        ).fetchall()
        assert {row[0] for row in audit} == {
            "training_material.folder.create",
            "training_material.folder.delete",
        }

    # 删除顶层 root：其下素材与子文件夹回到未分类/顶层。
    top_delete = client.request(
        "DELETE",
        f"/api/control/training-materials/folders/{folder_a}",
        json={"confirm": True, "reason": "删除顶级目录"},
        headers=_write_headers(client, headers),
    )
    assert top_delete.status_code == 200, top_delete.text
    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        assert conn.execute(
            "SELECT parent_id FROM training_material_folders WHERE id = %s", (other_id,)
        ).fetchone() == (None,)
        folder_values = {
            row[0]
            for row in conn.execute(
                "SELECT folder_id FROM training_materials WHERE id IN "
                "(SELECT id FROM training_materials WHERE title IN "
                "('根目录素材','二级素材'))"
            ).fetchall()
        }
        assert folder_values == {None}
    # 删除不存在/重复删除 → 404；无权限 403。
    gone = client.request(
        "DELETE",
        f"/api/control/training-materials/folders/{folder_a}",
        json={"confirm": True, "reason": "重复删除"},
        headers=_write_headers(client, headers),
    )
    assert gone.status_code == 404
    auditor = _admin_session(client, "auditor_u")
    assert _create_folder(client, auditor, title="越权目录").status_code == 403


def test_customer_listing_filters_facets_and_folder_tree(client: TestClient) -> None:
    auth = _customer_auth(client)
    assert client.get("/api/control/training-materials", headers=auth).status_code == 401
    headers = _admin_session(client)
    root = _create_folder(client, headers, title="入门", sort_order=10)
    root_id = str(root.json()["id"])
    child = _create_folder(client, headers, title="第一章", parent_id=root_id)
    child_id = str(child.json()["id"])

    first = _create_material(
        client,
        headers,
        title="封面视频",
        tags=["入门教程", "剪映"],
        external_url="https://example.com/video",
        folder_id=root_id,
    )
    assert first.status_code == 201
    _create_material(
        client,
        headers,
        title="讲义",
        tags=["结算"],
        external_url="https://example.com/pdf",
        folder_id=child_id,
    )
    _create_material(
        client,
        headers,
        title="下架素材",
        tags=["隐藏标签"],
        external_url="https://example.com/hidden",
        folder_id=root_id,
        visible=False,
    )
    _create_material(
        client,
        headers,
        title="未分类素材",
        tags=["入门教程"],
        external_url="https://example.com/none",
    )
    # 存量未填网址的行（历史存储行）：即使列表可见也必须对客户隐藏。
    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO training_materials "
            "(id,title,description,kind,object_key,remote_file_id,content_type,file_suffix,"
            "size_bytes,sha256,tags,visible,created_by_user_id) VALUES "
            "('legacy-pending','存量待补网址','','doc','training-materials/legacy/guide.pdf',"
            "'12345','application/pdf','.pdf',12,%s,'[\"旧标签\"]'::jsonb,0,'admin_u')",
            ("1" * 64,),
        )

    assert client.get("/api/training-materials").status_code == 401
    listing = client.get("/api/training-materials", headers=auth)
    assert listing.status_code == 200, listing.text
    payload = listing.json()
    assert {item["title"] for item in payload["items"]} == {
        "封面视频",
        "讲义",
        "未分类素材",
    }
    assert payload["total"] == 3
    assert sorted(payload["tag_facet"]) == sorted(["入门教程", "剪映", "结算"])
    assert "旧标签" not in payload["tag_facet"]
    assert "隐藏标签" not in payload["tag_facet"]

    # 文件夹树：子树计数；隐藏素材不计入客户计数。
    folders = {folder["id"]: folder for folder in payload["folders"]}
    assert folders[root_id]["title"] == "入门"
    assert folders[root_id]["parent_id"] == ""
    assert folders[root_id]["material_count"] == 2
    assert folders[child_id]["parent_id"] == root_id
    assert folders[child_id]["material_count"] == 1

    # 标签筛选 + 文件夹筛选（直接归属；未分类）。
    tagged = client.get("/api/training-materials", params={"tag": "入门教程"}, headers=auth).json()
    assert {item["title"] for item in tagged["items"]} == {"封面视频", "未分类素材"}
    in_root = client.get(
        "/api/training-materials", params={"folder_id": root_id}, headers=auth
    ).json()
    assert [item["title"] for item in in_root["items"]] == ["封面视频"]
    in_child = client.get(
        "/api/training-materials", params={"folder_id": child_id}, headers=auth
    ).json()
    assert [item["title"] for item in in_child["items"]] == ["讲义"]
    uncategorized = client.get(
        "/api/training-materials",
        params={"folder_id": UNCATEGORIZED_FOLDER},
        headers=auth,
    ).json()
    assert [item["title"] for item in uncategorized["items"]] == ["未分类素材"]

    # 管理端能看到隐藏/待补网址行；客户列表看不到。
    admin_list = client.get("/api/control/training-materials", headers=headers).json()
    admin_titles = {item["title"] for item in admin_list["items"]}
    assert {"下架素材", "存量待补网址"} <= admin_titles
    pending = next(item for item in admin_list["items"] if item["title"] == "存量待补网址")
    assert pending["external_url"] == ""
    assert pending["visible"] is False
    assert pending["folder_id"] == ""

    customer = client.get(
        "/api/training-materials",
        headers=auth,
        params={"tag": " 入门教程, 剪映, ", "page": 1, "page_size": 1},
    ).json()
    assert customer["items"] == [item for item in payload["items"] if item["title"] == "封面视频"]
    assert customer["items"][0]["created_by"] == ""
    assert (customer["page"], customer["page_size"], customer["total"]) == (1, 1, 1)
    assert customer["tag_facet"] == payload["tag_facet"]
    assert customer["folders"] == payload["folders"]
    paged = client.get(
        "/api/training-materials", headers=auth, params={"page": 2, "page_size": 1}
    ).json()
    assert paged["items"] == payload["items"][1:2]
    assert paged["total"] == 3

    filtered = client.get(
        "/api/control/training-materials",
        headers=headers,
        params={"include_hidden": False, "folder_id": root_id, "search": " 封面 ", "limit": 1},
    ).json()
    assert [item["title"] for item in filtered["items"]] == ["封面视频"]
    assert filtered["items"][0]["created_by"] == "admin_u"
    assert (filtered["limit"], filtered["offset"], filtered["total"]) == (1, 0, 1)
    assert filtered["folders"] == admin_list["folders"]
    assert filtered["tag_facet"] == admin_list["tag_facet"]
    assert {"隐藏标签", "旧标签"} <= set(filtered["tag_facet"])
    assert (
        client.get(
            "/api/control/training-materials", headers=headers, params={"tag": "入门教程,剪映"}
        ).json()["total"]
        == 0
    )

    # 运营给存量素材补网址并上架 → 客户可见。
    patched = client.patch(
        "/api/control/training-materials/legacy-pending",
        json={
            "confirm": True,
            "reason": "补齐跳转网址",
            "external_url": "https://example.com/legacy",
            "visible": True,
            "folder_id": root_id,
        },
        headers=_write_headers(client, headers),
    )
    assert patched.status_code == 200, patched.text
    after = client.get("/api/training-materials", headers=auth).json()
    assert "存量待补网址" in {item["title"] for item in after["items"]}
    assert "旧标签" in after["tag_facet"]

    # 管理端搜索/标签筛选。
    search = client.get(
        "/api/control/training-materials", params={"search": "待补"}, headers=headers
    )
    assert search.status_code == 200
    assert [item["title"] for item in search.json()["items"]] == ["存量待补网址"]
    assert (
        client.get(
            "/api/control/training-materials", params={"tag": "旧标签"}, headers=headers
        ).json()["total"]
        == 1
    )


def test_material_update_visibility_url_rule_and_soft_delete(client: TestClient) -> None:
    headers = _admin_session(client)
    created = _create_material(
        client, headers, title="待更新", external_url="https://example.com/a"
    )
    assert created.status_code == 201
    material_id = str(created.json()["id"])
    auth = _customer_auth(client)

    # 编辑标题/标签/收藏夹/网址/排序/上下架。
    patched = client.patch(
        f"/api/control/training-materials/{material_id}",
        json={
            "confirm": True,
            "reason": "改信息",
            "title": "已更新",
            "tags": ["进阶课"],
            "external_url": "https://example.com/b",
            "sort_order": 3,
            "visible": False,
        },
        headers=_write_headers(client, headers),
    )
    assert patched.status_code == 200, patched.text
    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        row = conn.execute(
            "SELECT title, tags, external_url, sort_order, visible "
            "FROM training_materials WHERE id = %s",
            (material_id,),
        ).fetchone()
        assert row == ("已更新", ["进阶课"], "https://example.com/b", 3, 0)
    assert client.get("/api/training-materials", headers=auth).json()["total"] == 0

    # 无网址不能重新上架；清空网址也要求当前已下架。
    no_url_visible = client.patch(
        f"/api/control/training-materials/{material_id}",
        json={"confirm": True, "reason": "无网址上架", "visible": True, "external_url": None},
        headers=_write_headers(client, headers),
    )
    assert no_url_visible.status_code == 422
    assert no_url_visible.json()["detail"]["code"] == "TRAINING_MATERIAL_URL_REQUIRED"
    cleared = client.patch(
        f"/api/control/training-materials/{material_id}",
        json={"confirm": True, "reason": "清空网址", "external_url": None},
        headers=_write_headers(client, headers),
    )
    assert cleared.status_code == 200, cleared.text
    republish = client.patch(
        f"/api/control/training-materials/{material_id}",
        json={"confirm": True, "reason": "重新上架", "visible": True},
        headers=_write_headers(client, headers),
    )
    assert republish.status_code == 422
    # 同时给网址并上架 → 允许。
    both = client.patch(
        f"/api/control/training-materials/{material_id}",
        json={
            "confirm": True,
            "reason": "补网址并上架",
            "external_url": "https://example.com/c",
            "visible": True,
        },
        headers=_write_headers(client, headers),
    )
    assert both.status_code == 200, both.text
    assert client.get("/api/training-materials", headers=auth).json()["total"] == 1
    # 空更新 422；不存在的素材 404。
    assert (
        client.patch(
            f"/api/control/training-materials/{material_id}",
            json={"confirm": True, "reason": "空更新"},
            headers=_write_headers(client, headers),
        ).status_code
        == 422
    )
    assert (
        client.patch(
            "/api/control/training-materials/no-such",
            json={"confirm": True, "reason": "不存在", "title": "x"},
            headers=_write_headers(client, headers),
        ).status_code
        == 404
    )

    # 软删：管理端列表不可见；客户不可见；再次更新/删除 404。
    deleted = client.request(
        "DELETE",
        f"/api/control/training-materials/{material_id}",
        json={"confirm": True, "reason": "清理"},
        headers=_write_headers(client, headers),
    )
    assert deleted.status_code == 200, deleted.text
    assert client.get("/api/control/training-materials", headers=headers).json()["total"] == 0
    assert client.get("/api/training-materials", headers=auth).json()["total"] == 0
    assert (
        client.patch(
            f"/api/control/training-materials/{material_id}",
            json={"confirm": True, "reason": "已删", "title": "x"},
            headers=_write_headers(client, headers),
        ).status_code
        == 404
    )
    assert (
        client.request(
            "DELETE",
            f"/api/control/training-materials/{material_id}",
            json={"confirm": True, "reason": "重复删除"},
            headers=_write_headers(client, headers),
        ).status_code
        == 404
    )


def test_removed_storage_endpoints_are_gone(client: TestClient) -> None:
    """云存储取链与旧上传入口下线：请求旧路径不再返回 200。"""
    headers = _admin_session(client)
    auth = _customer_auth(client)
    assert client.post("/api/training-materials/any/download-url", headers=auth).status_code in (
        404,
        405,
    )
    assert client.post(
        "/api/training-materials/cover-urls", json={"ids": ["x"]}, headers=auth
    ).status_code in (404, 405)
    assert client.get(
        "/api/control/training-materials/any/direct-link", headers=headers
    ).status_code in (404, 405)
    assert client.get(
        "/api/control/training-materials/cover-urls", headers=headers
    ).status_code in (404, 405)


def test_provider_widen_migration_downgrade_fail_fast(training_materials_dsn: str) -> None:
    """CHECK 放宽迁移回滚契约：pan123 行被清理；旧白名单外行（yuanbao）
    存在时 downgrade 显式失败并给清理步骤，清掉后才能成功（方案 §3.5）。"""
    from alembic import command
    from alembic.config import Config

    server_dir = Path(__file__).resolve().parent.parent
    config = Config(str(server_dir / "alembic.ini"))
    config.set_main_option("script_location", str(server_dir / "migrations"))
    config.set_main_option(
        "sqlalchemy.url", training_materials_dsn.replace("postgresql://", "postgresql+psycopg://")
    )
    target = "20261102T0900_customer_session_last_seen"
    with psycopg.connect(training_materials_dsn, autocommit=True) as conn:
        conn.execute("TRUNCATE training_materials, training_material_folders CASCADE")
        conn.execute(
            "INSERT INTO provider_settings (provider, encrypted_config, updated_by_user_id) "
            "VALUES ('yuanbao', 'x', 'admin_u'), ('pan123', 'x', 'admin_u') "
            "ON CONFLICT (provider) DO NOTHING"
        )
    # yuanbao 行存在 → 退到 CHECK 放宽迁移本身必须失败（fail-fast）。
    with pytest.raises(Exception, match="受控清理|旧白名单"):
        command.downgrade(config, target)
    with psycopg.connect(training_materials_dsn, autocommit=True) as conn:
        conn.execute("DELETE FROM provider_settings WHERE provider = 'yuanbao'")
    # 清理 yuanbao 后 downgrade 成功（pan123 行由迁移自身删除），再升回 head。
    command.downgrade(config, target)
    with psycopg.connect(training_materials_dsn, autocommit=True) as conn:
        names = {
            row[0] for row in conn.execute("SELECT provider FROM provider_settings").fetchall()
        }
        assert "pan123" not in names
        constraint = conn.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conname = 'ck_provider_settings_supported_provider'"
        ).fetchone()
        assert "pan123" not in constraint[0]
    command.upgrade(config, "head")
