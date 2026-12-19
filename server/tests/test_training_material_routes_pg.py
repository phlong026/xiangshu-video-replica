"""平台培训素材库（COS 唯一车道）HTTP 契约测试。

覆盖：管理端 multipart 上传（四组白名单/超限/写契约/标签必填/幂等重放/
审计员只读）、部分更新（含 tags）与软删、客户只读列表的可见性/类型与标签
筛选/标签面/分页、防盗链直链签发（下载功能已下线：purpose=download 显式
422 且计数不再递增）、上传自动封面（视频抽帧成功入库/失败降级/图片复用
原文件）与客户+管理端批量封面签发、管理端 direct-link 不计数、上传提交时
的配置指纹复核（换配置拒绝入库）、CHECK 放宽迁移的带行回滚。
存储全部走 FakeTrainingCosStorage（离线替身），不触网。
"""

from __future__ import annotations

import asyncio
import base64
import os
import secrets
import threading
import time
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
from starlette.requests import Request as StarletteRequest

from app.admin_auth_routes import (
    ADMIN_CSRF_HEADER,
    ADMIN_SESSION_HMAC_KEY_ENV,
)
from app.db_pg import DATABASE_URL_ENV, close_pg_pool
from app.storage import FakeStorageAdapter

DEFAULT_DSN = "postgresql://testuser:testpass@localhost:5433/customer_v3_test"
DB_NAME = "training_materials_test"
TEST_ADMIN_SESSION_KEY = secrets.token_urlsafe(48)
TEST_ACTIVATION_KEY = secrets.token_urlsafe(48)
ACTIVATION_CODE_HMAC_KEY_ENV = "VIDEO_REPLICA_ACTIVATION_CODE_HMAC_KEY"
FUTURE_EXPIRY = "2099-01-01T00:00:00+00:00"
IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"

# 各格式魔数开头；上传白名单按 (后缀, content-type) 成对判定。
MP4_BYTES = b"\x00\x00\x00\x18ftypisom" + b"x" * 64
PDF_BYTES = b"%PDF-1.7\n" + b"y" * 64
MP3_BYTES = b"ID3" + b"m" * 64
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"p" * 64


class FakeTrainingCosStorage(FakeStorageAdapter):
    """记录培训素材对 COS 的上传与签名，不改变真实适配器契约。"""

    def __init__(self) -> None:
        super().__init__(provider="cos", bucket="training-test", key_prefix="private")
        self.uploaded_keys: list[str] = []
        self.signed_keys: list[str] = []
        self.upload_barrier: threading.Barrier | None = None

    def put_file(self, key: str, path: Path, *, content_type: str):
        self.uploaded_keys.append(key)
        if self.upload_barrier is not None:
            self.upload_barrier.wait(timeout=5)
        return super().put_file(key, path, content_type=content_type)

    def create_download_intent(self, key: str, *, expires_in, can_read: bool):
        self.signed_keys.append(key)
        return super().create_download_intent(key, expires_in=expires_in, can_read=can_read)


def test_normalize_tags_removes_all_whitespace_variants() -> None:
    """「AI 即创」与「AI即创」归一为同一标签，避免 tag_facet 重复 chip。"""
    from app.training_material_routes import _normalize_tags

    assert _normalize_tags(["AI 即创", "AI即创", "  IP 克隆 ", "IP克隆"]) == [
        "AI即创",
        "IP克隆",
    ]


@pytest.mark.asyncio
async def test_cancelled_upload_closes_and_removes_temporary_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from app import training_material_routes

    class CancelledUpload:
        async def read(self, _size: int) -> bytes:
            raise asyncio.CancelledError

    monkeypatch.setattr(training_material_routes.tempfile, "tempdir", str(tmp_path))
    with pytest.raises(asyncio.CancelledError):
        await training_material_routes._stage_training_upload(  # noqa: SLF001
            CancelledUpload(), ".mp4"
        )
    assert list(tmp_path.iterdir()) == []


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
            "TRUNCATE training_materials, customer_session_events, "
            "customer_session_state, customer_idempotency_envelopes, "
            "device_pairing_requests, customer_devices, activation_code_events, "
            "activation_code_activations, activation_code_deliveries, "
            "activation_code_exports, activation_codes, activation_code_batches, "
            "admin_write_idempotency, admin_sessions, admin_adjustments, "
            "wallet_transactions, recharge_orders, wallets, audit_logs, users, "
            "projects, customer_fencing_write_evidence, "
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
def app_under_test(
    route_state: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[FastAPI, FakeTrainingCosStorage, dict[str, str]]]:
    from app import training_material_routes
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
    # COS 替身 + 可变配置指纹（指纹复核用例切换它）。种子 COS 行使
    # 「业务提交时读 DB 版本」与注入版本同源（与生产读真实配置一致）。
    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO provider_settings (provider, encrypted_config, "
            "updated_by_user_id, created_at, updated_at) "
            "VALUES ('cos', 'seed', 'admin_u', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) "
            "ON CONFLICT (provider) DO NOTHING"
        )
        seeded = conn.execute(
            "SELECT updated_at FROM provider_settings WHERE provider = 'cos'"
        ).fetchone()
    fake_cos = FakeTrainingCosStorage()
    version_holder: dict[str, str] = {"version": str(seeded[0])}
    monkeypatch.setattr(
        training_material_routes,
        "get_training_material_cos_storage",
        lambda _storage_uri=None: (fake_cos, version_holder["version"]),
    )
    yield app, fake_cos, version_holder
    app.dependency_overrides.clear()


@pytest.fixture()
def client(
    app_under_test: tuple[FastAPI, FakeTrainingCosStorage, dict[str, str]],
) -> Iterator[TestClient]:
    with TestClient(app_under_test[0]) as test_client:
        yield test_client


def test_cos_storage_resolver_reads_settings_and_validates_bucket(
    route_state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import HTTPException

    from app import training_material_routes
    from app.db_pg import pg_transaction
    from app.db_portable import BusinessConnection
    from app.settings import SettingsRepository

    monkeypatch.setenv(DATABASE_URL_ENV, route_state)
    monkeypatch.setenv(
        "VIDEO_REPLICA_SETTINGS_KEY",
        base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii"),
    )
    with pg_transaction() as pg:
        SettingsRepository(BusinessConnection.postgres(pg)).save_provider_config(
            "cos",
            {
                "access_key_id": "test-access-key",
                "secret_access_key": "test-secret-key",
                "bucket": "training-test",
                "region": "ap-test",
            },
            actor_user_id="admin_u",
        )

    monkeypatch.setattr(
        training_material_routes,
        "create_storage_adapter",
        lambda _config: FakeTrainingCosStorage(),
    )
    storage, version = training_material_routes.get_training_material_cos_storage(
        "cos://training-test/private/training-materials/test/file.mp4"
    )
    assert storage.bucket == "training-test"
    assert version

    with pytest.raises(HTTPException) as mismatch:
        training_material_routes.get_training_material_cos_storage(
            "cos://other-bucket/training-materials/test/file.mp4"
        )
    assert mismatch.value.status_code == 503

    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        conn.execute("DELETE FROM provider_settings WHERE provider = 'cos'")
    with pytest.raises(HTTPException) as missing:
        training_material_routes.get_training_material_cos_storage()
    assert missing.value.status_code == 503


def _admin_session(client: TestClient, actor: str = "admin_u") -> dict[str, str]:
    response = password_admin_session(client, actor)
    assert response.status_code == 201, response.text
    return {ADMIN_CSRF_HEADER: response.json()["csrf_token"]}


def _upload_material(
    client: TestClient,
    headers: dict[str, str],
    *,
    filename: str = "新手教学.mp4",
    content: bytes = MP4_BYTES,
    content_type: str = "video/mp4",
    title: str = "新手教学",
    tags: str = '["入门教程"]',
    visible: bool = True,
    idempotency_key: str | None = None,
) -> object:
    merged = dict(headers)
    merged[IDEMPOTENCY_KEY_HEADER] = idempotency_key or f"key-{uuid.uuid4()}"
    return client.post(
        "/api/control/training-materials",
        data={
            "title": title,
            "description": "平台统一提供的培训内容",
            "tags": tags,
            "sort_order": 0,
            "visible": "true" if visible else "false",
            "confirm": "true",
            "reason": "上传培训素材",
        },
        files={"file": (filename, content, content_type)},
        headers=merged,
    )


def test_training_upload_rejects_unauthorized_requests_before_multipart_parse(
    app_under_test: tuple[FastAPI, FakeTrainingCosStorage, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2 GiB 表单不得在会话、CSRF 或写权限失败后才被解析。"""
    app = app_under_test[0]
    with (
        TestClient(app) as admin_client,
        TestClient(app) as finance_client,
        TestClient(app) as anonymous_client,
    ):
        admin_headers = _admin_session(admin_client)
        finance_headers = _admin_session(finance_client, "finance_u")

        form_calls = 0
        original_form = StarletteRequest.form

        def counted_form(self: StarletteRequest, *args: object, **kwargs: object):
            nonlocal form_calls
            form_calls += 1
            return original_form(self, *args, **kwargs)

        monkeypatch.setattr(StarletteRequest, "form", counted_form)
        payload = {
            "data": {
                "title": "鉴权前置测试",
                "tags": '["入门教程"]',
                "confirm": "true",
                "reason": "验证上传鉴权顺序",
            },
            "files": {"file": ("small.mp4", MP4_BYTES, "video/mp4")},
            "headers": {IDEMPOTENCY_KEY_HEADER: "pre-body-auth"},
        }

        without_session = anonymous_client.post("/api/control/training-materials", **payload)
        assert without_session.status_code == 401
        assert form_calls == 0

        wrong_csrf_headers = dict(payload["headers"])
        wrong_csrf_headers[ADMIN_CSRF_HEADER] = "wrong-csrf"
        wrong_csrf = admin_client.post(
            "/api/control/training-materials", **{**payload, "headers": wrong_csrf_headers}
        )
        assert wrong_csrf.status_code == 403
        assert wrong_csrf.json()["detail"]["code"] == "ADMIN_CSRF_INVALID"
        assert form_calls == 0

        finance_request_headers = dict(payload["headers"])
        finance_request_headers.update(finance_headers)
        without_permission = finance_client.post(
            "/api/control/training-materials",
            **{**payload, "headers": finance_request_headers},
        )
        assert without_permission.status_code == 403
        assert without_permission.json()["detail"]["code"] == "PERMISSION_DENIED"
        assert form_calls == 0

        valid_headers = dict(payload["headers"])
        valid_headers.update(admin_headers)
        accepted = admin_client.post(
            "/api/control/training-materials", **{**payload, "headers": valid_headers}
        )
        assert accepted.status_code == 200, accepted.text
        assert form_calls == 1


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


def test_admin_upload_validation_idempotency_and_tags(
    client: TestClient,
    app_under_test: tuple[FastAPI, FakeTrainingCosStorage, dict[str, str]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    storage = app_under_test[1]
    headers = _admin_session(client)

    created = _upload_material(client, headers)
    assert created.status_code == 200, created.text
    material_id = created.json()["id"]
    listing = client.get("/api/control/training-materials", headers=headers)
    assert listing.status_code == 200, listing.text
    assert (
        next(item for item in listing.json()["items"] if item["id"] == material_id)["created_by"]
        == "admin_u"
    )
    # 新上传只写 COS，数据库保存适配器返回的真实 URI。
    assert len(storage.uploaded_keys) == 1
    assert storage.uploaded_keys[0].startswith("training-materials/")
    assert storage.uploaded_keys[0].endswith("/file.mp4")
    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        row = conn.execute(
            "SELECT storage_uri, remote_file_id, tags, kind FROM training_materials WHERE id = %s",
            (material_id,),
        ).fetchone()
        assert row[0].startswith("cos://training-test/private/training-materials/")
        assert row[1] is None
        assert list(row[2]) == ["入门教程"]
        assert row[3] == "video"

    # 四组白名单：audio/image 同样放行（kind 推导）。
    assert (
        _upload_material(
            client,
            headers,
            filename="课.mp3",
            content=MP3_BYTES,
            content_type="audio/mpeg",
            title="口播音",
            tags='["音频课"]',
        ).status_code
        == 200
    )
    assert (
        _upload_material(
            client,
            headers,
            filename="图.png",
            content=PNG_BYTES,
            content_type="image/png",
            title="封面图",
            tags='["海报"]',
        ).status_code
        == 200
    )

    # 白名单外的 (后缀, content-type) 组合 → 415；混搭同样拒绝。
    assert (
        _upload_material(
            client,
            headers,
            filename="a.exe",
            content=b"MZ...",
            content_type="application/octet-stream",
        ).status_code
        == 415
    )
    assert _upload_material(client, headers, content_type="application/pdf").status_code == 415
    # 标题缺失 / 标签缺失 / 标签超限 / 单标签过长 → 422；审计员无写权限 → 403。
    assert _upload_material(client, headers, title="  ").status_code == 422
    assert _upload_material(client, headers, tags="[]").status_code == 422
    assert (
        _upload_material(client, headers, tags='["a", "b", "c", "d", "e", "f"]').status_code == 422
    )
    assert (
        _upload_material(
            client, headers, tags='["这一条标签内容明显超过了二十个字的长度限制"]'
        ).status_code
        == 422
    )
    auditor = _admin_session(client, "auditor_u")
    assert _upload_material(client, auditor).status_code == 403
    # TestClient 的 cookie jar 已被 auditor 会话覆盖，换回管理员会话再验证契约。
    headers = _admin_session(client)
    # 缺写契约（无 confirm/reason 的裸 multipart）→ 400。
    merged = dict(headers)
    merged[IDEMPOTENCY_KEY_HEADER] = f"key-{uuid.uuid4()}"
    uploads_before = len(storage.uploaded_keys)
    assert (
        client.post(
            "/api/control/training-materials",
            data={"title": "x", "tags": '["x"]', "confirm": "false", "reason": ""},
            files={"file": ("a.mp4", MP4_BYTES, "video/mp4")},
            headers=merged,
        ).status_code
        == 400
    )
    assert len(storage.uploaded_keys) == uploads_before

    # 幂等重放在上传前命中快照，不产生第二次 COS PUT。
    replay_key = f"replay-{uuid.uuid4()}"
    first = _upload_material(client, headers, title="重放用", idempotency_key=replay_key)
    assert first.status_code == 200
    uploads_before = len(storage.uploaded_keys)
    caplog.clear()
    second = _upload_material(client, headers, title="重放用", idempotency_key=replay_key)
    assert second.status_code in (200, 201)
    assert second.headers.get("X-Idempotent-Replay") == "true"
    assert len(storage.uploaded_keys) == uploads_before
    assert "orphan" not in caplog.text
    renamed_replay = _upload_material(
        client,
        headers,
        filename=r"C:\临时目录\重命名.mp4",
        title="重放用",
        idempotency_key=replay_key,
    )
    assert renamed_replay.headers.get("X-Idempotent-Replay") == "true"
    assert len(storage.uploaded_keys) == uploads_before
    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        rows = conn.execute(
            "SELECT count(*) FROM training_materials WHERE title = '重放用'"
        ).fetchone()
        assert rows[0] == 1

    # 同键不同文件 / 同键不同标签 → 409（内容指纹与规范化标签都在契约体）。
    conflict = _upload_material(
        client,
        headers,
        title="重放用",
        content=MP4_BYTES + b"different",
        idempotency_key=replay_key,
    )
    assert conflict.status_code == 409
    assert len(storage.uploaded_keys) == uploads_before
    conflict_tags = _upload_material(
        client,
        headers,
        title="重放用",
        tags='["别的标签"]',
        idempotency_key=replay_key,
    )
    assert conflict_tags.status_code == 409
    assert len(storage.uploaded_keys) == uploads_before

    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        audit = conn.execute(
            "SELECT action FROM audit_logs "
            "WHERE entity_type = 'training_material' AND entity_id = %s",
            (material_id,),
        ).fetchall()
        assert {row[0] for row in audit} == {"training_material.create"}


def test_concurrent_same_idempotency_key_persists_once(
    app_under_test: tuple[FastAPI, FakeTrainingCosStorage, dict[str, str]],
) -> None:
    app, storage, _version_holder = app_under_test
    replay_key = f"concurrent-{uuid.uuid4()}"
    storage.upload_barrier = threading.Barrier(2)

    def upload(test_client: TestClient, headers: dict[str, str], filename: str):
        return _upload_material(
            test_client,
            headers,
            filename=filename,
            title="并发幂等",
            idempotency_key=replay_key,
        )

    try:
        with TestClient(app) as first_client, TestClient(app) as second_client:
            first_headers = _admin_session(first_client)
            second_headers = _admin_session(second_client)
            with ThreadPoolExecutor(max_workers=2) as executor:
                first_future = executor.submit(
                    upload, first_client, first_headers, "第一次命名.mp4"
                )
                second_future = executor.submit(
                    upload, second_client, second_headers, r"C:\临时目录\第二次命名.mp4"
                )
                first = first_future.result(timeout=15)
                second = second_future.result(timeout=15)
    finally:
        storage.upload_barrier = None

    assert first.status_code in (200, 201), first.text
    assert second.status_code in (200, 201), second.text
    assert first.json()["id"] == second.json()["id"]
    assert "true" in {
        first.headers.get("X-Idempotent-Replay"),
        second.headers.get("X-Idempotent-Replay"),
    }
    assert len(storage.uploaded_keys) == 2
    assert storage.uploaded_keys[0] == storage.uploaded_keys[1]
    assert storage.uploaded_keys[0].endswith("/file.mp4")

    material_id = first.json()["id"]
    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        material_count = conn.execute(
            "SELECT count(*) FROM training_materials WHERE id = %s", (material_id,)
        ).fetchone()[0]
        audit_count = conn.execute(
            "SELECT count(*) FROM audit_logs "
            "WHERE entity_type = 'training_material' AND entity_id = %s",
            (material_id,),
        ).fetchone()[0]
    assert material_count == 1
    assert audit_count == 1


def test_upload_size_limit_is_exactly_two_gibibytes(
    client: TestClient,
    app_under_test: tuple[FastAPI, FakeTrainingCosStorage, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import training_material_routes

    storage = app_under_test[1]
    headers = _admin_session(client)
    assert training_material_routes.TRAINING_MATERIAL_MAX_BYTES == 2 * 1024 * 1024 * 1024

    # 用缩小后的同一边界算法验证「等于放行、超一字节 413」，避免测试分配 2 GiB。
    monkeypatch.setattr(training_material_routes, "TRAINING_MATERIAL_MAX_BYTES", len(MP4_BYTES))
    accepted = _upload_material(client, headers, title="恰好上限")
    assert accepted.status_code == 200, accepted.text
    uploads_before = len(storage.uploaded_keys)
    rejected = _upload_material(client, headers, title="超一字节", content=MP4_BYTES + b"x")
    assert rejected.status_code == 413, rejected.text
    assert rejected.json()["detail"]["code"] == "TRAINING_MATERIAL_TOO_LARGE"
    assert len(storage.uploaded_keys) == uploads_before

    empty = _upload_material(client, headers, title="空文件", content=b"")
    assert empty.status_code == 422, empty.text
    assert empty.json()["detail"]["code"] == "TRAINING_MATERIAL_EMPTY"
    assert len(storage.uploaded_keys) == uploads_before


def test_customer_listing_tag_filter_facet_and_direct_link(
    client: TestClient,
    app_under_test: tuple[FastAPI, FakeTrainingCosStorage, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = app_under_test[1]
    headers = _admin_session(client)
    video_id = _upload_material(
        client, headers, title="封面视频", tags='["入门教程", "剪映"]'
    ).json()["id"]
    _upload_material(
        client,
        headers,
        title="讲义",
        filename="讲义.pdf",
        content=PDF_BYTES,
        content_type="application/pdf",
        tags='["结算"]',
    )
    _upload_material(
        client,
        headers,
        title="口播音",
        filename="课.mp3",
        content=MP3_BYTES,
        content_type="audio/mpeg",
        tags='["入门教程"]',
        visible=False,
    )

    token = _customer_token(client)
    auth = {"Authorization": f"Bearer {token}"}

    # 未登录不可读列表。
    assert client.get("/api/training-materials").status_code == 401
    listing = client.get("/api/training-materials", headers=auth)
    assert listing.status_code == 200, listing.text
    payload = listing.json()
    titles = {item["title"] for item in payload["items"]}
    assert titles == {"封面视频", "讲义"}
    assert payload["total"] == 2
    kinds = {item["title"]: item["kind"] for item in payload["items"]}
    assert kinds["封面视频"] == "video"
    assert kinds["讲义"] == "doc"
    # 标签面按分页前可见集合聚合（下架素材的标签不入面）。
    assert sorted(payload["tag_facet"]) == sorted(["入门教程", "剪映", "结算"])

    # 类型筛选 + 标签筛选（可叠加）+ 无效类型。
    video_only = client.get(
        "/api/training-materials", params={"kind": "video"}, headers=auth
    ).json()
    assert [item["title"] for item in video_only["items"]] == ["封面视频"]
    tagged = client.get("/api/training-materials", params={"tag": "入门教程"}, headers=auth).json()
    assert [item["title"] for item in tagged["items"]] == ["封面视频"]
    both = client.get(
        "/api/training-materials",
        params={"kind": "doc", "tag": "结算"},
        headers=auth,
    ).json()
    assert [item["title"] for item in both["items"]] == ["讲义"]
    assert (
        client.get("/api/training-materials", params={"kind": "neon"}, headers=auth).status_code
        == 422
    )

    # 直链签发：防盗链签名 URL + 到期时间；下载功能已下线（2026-12-11），
    # purpose=preview 正常签发且不再递增计数，purpose=download 显式 422。
    before_page = client.get("/api/control/training-materials", headers=headers).json()
    before = {item["title"]: item["download_count"] for item in before_page["items"]}
    address = f"/api/training-materials/{video_id}/download-url"
    preview = client.post(address, params={"purpose": "preview"}, headers=auth)
    assert preview.status_code == 200, preview.text
    assert "x-storage-provider=cos" in preview.json()["url"]
    assert int(preview.json()["expires_at"]) > int(time.time())
    # 有效期须覆盖最长一节课并留出余量：原本 30 分钟，长课看到一半直链过期、
    # 播放中断。
    remaining_seconds = int(preview.json()["expires_at"]) - int(time.time())
    assert 2 * 3600 - 60 <= remaining_seconds <= 2 * 3600 + 60
    assert len(storage.signed_keys) == 1
    assert all(key.startswith("private/training-materials/") for key in storage.signed_keys)

    def signing_failed(key: str, *, expires_in, can_read: bool):
        raise RuntimeError("offline signing fixture")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "create_download_intent", signing_failed)
        assert client.post(address, headers=auth).status_code == 503

    download = client.post(
        f"/api/training-materials/{video_id}/download-url",
        params={"purpose": "download"},
        headers=auth,
    )
    assert download.status_code == 422, download.text
    assert download.json()["detail"]["code"] == "TRAINING_MATERIAL_PURPOSE_UNSUPPORTED"
    after = client.get("/api/control/training-materials", headers=headers).json()
    after_counts = {item["title"]: item["download_count"] for item in after["items"]}
    assert after_counts["封面视频"] == before["封面视频"]

    # 管理端 direct-link：可签（AdminReader 权限）、不递增计数。
    direct = client.get(f"/api/control/training-materials/{video_id}/direct-link", headers=headers)
    assert direct.status_code == 200, direct.text
    assert "x-storage-provider=cos" in direct.json()["url"]
    final = client.get("/api/control/training-materials", headers=headers).json()
    final_counts = {item["title"]: item["download_count"] for item in final["items"]}
    assert final_counts["封面视频"] == after_counts["封面视频"]

    # 数据行仍在、对象已被移走时，两端都返回 404，下载计数不增加。
    missing_id = _upload_material(client, headers, title="对象已移走", tags='["缺文件"]').json()[
        "id"
    ]
    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        missing_uri = conn.execute(
            "SELECT storage_uri FROM training_materials WHERE id = %s", (missing_id,)
        ).fetchone()[0]
    missing_key = str(missing_uri).split("/", 3)[3]
    storage.delete_object(missing_key)
    missing_address = f"/api/training-materials/{missing_id}/download-url"
    assert client.post(missing_address, headers=auth).status_code == 404
    assert (
        client.get(
            f"/api/control/training-materials/{missing_id}/direct-link", headers=headers
        ).status_code
        == 404
    )
    missing_row = client.get("/api/control/training-materials", headers=headers).json()
    missing_count = next(
        item["download_count"] for item in missing_row["items"] if item["id"] == missing_id
    )
    assert missing_count == 0

    # 没有 COS URI 的旧行不属于全新的素材库，不进入列表、标签面或取链。
    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        conn.execute(
            "UPDATE training_materials SET storage_uri = NULL, remote_file_id = 'legacy-file' "
            "WHERE id = %s",
            (video_id,),
        )
    without_legacy = client.get("/api/training-materials", headers=auth).json()
    assert {item["title"] for item in without_legacy["items"]} == {"讲义", "对象已移走"}
    assert "入门教程" not in without_legacy["tag_facet"]
    assert client.post(address, headers=auth).status_code == 404
    assert (
        client.get(
            f"/api/control/training-materials/{video_id}/direct-link", headers=headers
        ).status_code
        == 404
    )
    admin_without_legacy = client.get("/api/control/training-materials", headers=headers).json()
    assert {item["title"] for item in admin_without_legacy["items"]} == {
        "讲义",
        "口播音",
        "对象已移走",
    }
    write_headers = dict(headers)
    write_headers[IDEMPOTENCY_KEY_HEADER] = f"key-{uuid.uuid4()}"
    legacy_patch = client.patch(
        f"/api/control/training-materials/{video_id}",
        json={"confirm": True, "reason": "不应修改旧素材", "title": "旧素材"},
        headers=write_headers,
    )
    assert legacy_patch.status_code == 404
    write_headers[IDEMPOTENCY_KEY_HEADER] = f"key-{uuid.uuid4()}"
    legacy_delete = client.request(
        "DELETE",
        f"/api/control/training-materials/{video_id}",
        json={"confirm": True, "reason": "不应删除旧素材"},
        headers=write_headers,
    )
    assert legacy_delete.status_code == 404


def test_upload_generates_cover_and_batch_signs_cover_urls(
    client: TestClient,
    app_under_test: tuple[FastAPI, FakeTrainingCosStorage, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """视频上传自动抽帧生成封面；客户/管理端按页批量签发封面直链。"""
    from app import training_material_routes

    def fake_extract(source: Path, target: Path) -> bool:
        target.write_bytes(b"\xff\xd8-fake-jpeg")
        return True

    monkeypatch.setattr(training_material_routes, "extract_video_cover", fake_extract)
    storage = app_under_test[1]
    headers = _admin_session(client)
    video_id = _upload_material(client, headers, title="封面视频").json()["id"]
    cover_keys = [key for key in storage.uploaded_keys if key.endswith("/cover.jpg")]
    assert cover_keys == [f"training-materials/{video_id}/cover.jpg"]
    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        row = conn.execute(
            "SELECT cover_uri FROM training_materials WHERE id = %s", (video_id,)
        ).fetchone()
        assert row[0] == f"cos://training-test/private/training-materials/{video_id}/cover.jpg"

    token = _customer_token(client)
    auth = {"Authorization": f"Bearer {token}"}
    listing = client.get("/api/training-materials", headers=auth).json()
    target = next(item for item in listing["items"] if item["id"] == video_id)
    assert target["has_cover"] is True

    # 客户批量签发：带封面的签出直链；无封面/未知 id 静默跳过。
    signed = client.post(
        "/api/training-materials/cover-urls",
        json={"ids": [video_id, "tm-missing", "tm-unknown"]},
        headers=auth,
    )
    assert signed.status_code == 200, signed.text
    urls = signed.json()["urls"]
    assert list(urls) == [video_id]
    assert "x-storage-provider=cos" in urls[video_id]

    # 图片素材复用原文件做封面（不额外上传对象）。
    image_id = _upload_material(
        client,
        headers,
        filename="讲义图.png",
        content=PNG_BYTES,
        content_type="image/png",
        title="讲义图",
        tags='["配图"]',
    ).json()["id"]
    assert [key for key in storage.uploaded_keys if key.endswith("/cover.jpg")] == [
        f"training-materials/{video_id}/cover.jpg"
    ]
    image_urls = client.post(
        "/api/training-materials/cover-urls",
        json={"ids": [image_id]},
        headers=auth,
    ).json()["urls"]
    assert list(image_urls) == [image_id]

    # 未登录拒绝；管理端签发不限上下架。
    assert (
        client.post("/api/training-materials/cover-urls", json={"ids": [video_id]}).status_code
        == 401
    )
    admin_signed = client.get(
        "/api/control/training-materials/cover-urls",
        params={"ids": f"{video_id},{image_id}"},
        headers=headers,
    )
    assert admin_signed.status_code == 200, admin_signed.text
    assert set(admin_signed.json()["urls"]) == {video_id, image_id}


def test_upload_cover_extraction_failure_degrades_without_blocking(
    client: TestClient,
    app_under_test: tuple[FastAPI, FakeTrainingCosStorage, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """抽帧失败/ffmpeg 缺失：上传成功但保持无封面，批量签发跳过。"""
    from app import training_material_routes

    monkeypatch.setattr(
        training_material_routes, "extract_video_cover", lambda _source, _target: False
    )
    storage = app_under_test[1]
    headers = _admin_session(client)
    video_id = _upload_material(client, headers, title="降级视频").json()["id"]
    assert [key for key in storage.uploaded_keys if key.endswith("/cover.jpg")] == []
    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        row = conn.execute(
            "SELECT cover_uri FROM training_materials WHERE id = %s", (video_id,)
        ).fetchone()
        assert row[0] is None
    token = _customer_token(client)
    auth = {"Authorization": f"Bearer {token}"}
    listing = client.get("/api/training-materials", headers=auth).json()
    target = next(item for item in listing["items"] if item["id"] == video_id)
    assert target["has_cover"] is False
    signed = client.post(
        "/api/training-materials/cover-urls",
        json={"ids": [video_id]},
        headers=auth,
    ).json()["urls"]
    assert signed == {}


def test_update_soft_delete_blocks_resign(
    client: TestClient,
    app_under_test: tuple[FastAPI, FakeTrainingCosStorage, dict[str, str]],
) -> None:
    storage = app_under_test[1]
    headers = _admin_session(client)
    material_id = _upload_material(client, headers, title="待更新").json()["id"]
    token = _customer_token(client)
    auth = {"Authorization": f"Bearer {token}"}

    # 编辑（含 tags 修改）：PATCH tags 进契约。
    merged = dict(headers)
    merged[IDEMPOTENCY_KEY_HEADER] = f"key-{uuid.uuid4()}"
    patched = client.patch(
        f"/api/control/training-materials/{material_id}",
        json={
            "confirm": True,
            "reason": "改标签",
            "tags": ["进阶课"],
            "visible": False,
        },
        headers=merged,
    )
    assert patched.status_code == 200, patched.text
    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        tags = conn.execute(
            "SELECT tags, visible FROM training_materials WHERE id = %s",
            (material_id,),
        ).fetchone()
        assert list(tags[0]) == ["进阶课"]
        assert int(tags[1]) == 0
    assert client.get("/api/training-materials", headers=auth).json()["total"] == 0
    assert (
        client.post(f"/api/training-materials/{material_id}/download-url", headers=auth).status_code
        == 404
    )

    # 重新上架后客户可签；软删后客户 404、管理端 direct-link 也拒绝。
    merged[IDEMPOTENCY_KEY_HEADER] = f"key-{uuid.uuid4()}"
    assert (
        client.patch(
            f"/api/control/training-materials/{material_id}",
            json={"confirm": True, "reason": "重新上架", "visible": True},
            headers=merged,
        ).status_code
        == 200
    )
    assert (
        client.post(f"/api/training-materials/{material_id}/download-url", headers=auth).status_code
        == 200
    )
    merged[IDEMPOTENCY_KEY_HEADER] = f"key-{uuid.uuid4()}"
    deleted = client.request(
        "DELETE",
        f"/api/control/training-materials/{material_id}",
        json={"confirm": True, "reason": "清理过期素材"},
        headers=merged,
    )
    assert deleted.status_code == 200, deleted.text
    admin_items = client.get("/api/control/training-materials", headers=headers).json()["items"]
    assert admin_items == []
    assert (
        client.post(f"/api/training-materials/{material_id}/download-url", headers=auth).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/control/training-materials/{material_id}/direct-link", headers=headers
        ).status_code
        == 404
    )
    # 软删不回收 COS 对象（可恢复口径）。
    assert storage.uploaded_keys


def test_upload_rejected_when_config_changes_in_flight(
    client: TestClient,
    app_under_test: tuple[FastAPI, FakeTrainingCosStorage, dict[str, str]],
) -> None:
    """指纹复核：上传期间配置版本变化（换号/换密钥）→ 拒绝入库 + 孤儿日志。"""
    _app, storage, version_holder = app_under_test
    headers = _admin_session(client)
    uploads_before = len(storage.uploaded_keys)

    ok = _upload_material(client, headers, title="正常入库")
    assert ok.status_code == 200, ok.text

    # 模拟上传解析发生在旧版本、业务提交前配置被保存（版本已变）。
    version_holder["version"] = "cfg-v2"
    rejected = _upload_material(client, headers, title="期间换配置")
    assert rejected.status_code == 503, rejected.text
    assert rejected.json()["detail"]["code"] == "TRAINING_MATERIAL_CONFIG_CHANGED"
    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        rows = conn.execute(
            "SELECT count(*) FROM training_materials WHERE title = '期间换配置'"
        ).fetchone()
        assert rows[0] == 0
    # COS 侧留下一个无引用对象，由孤儿日志口径运维清理。
    assert len(storage.uploaded_keys) == uploads_before + 2


def test_provider_widen_migration_downgrade_fail_fast(
    training_materials_dsn: str,
) -> None:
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
        conn.execute("TRUNCATE training_materials CASCADE")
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
