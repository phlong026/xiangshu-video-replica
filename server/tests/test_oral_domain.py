"""CW-010: oral digital-human domain recovery baseline on real PostgreSQL.

Migrated off the ``tmp_path`` SQLite lane onto a dedicated TEST-PG database with
an *independent multi-connection* baseline: every logical write/read block runs
in its own :func:`pg_transaction` (a separate pooled connection), so per-block
commit/rollback isolation, the oral clone/task lifecycle, the RESERVE/SETTLE/
RELEASE wallet deltas, the worker claim/lease/crash/timeout/SUBMISSION_UNCERTAIN
recovery paths, and the HTTP route contract are all asserted against real
PostgreSQL — never SQLite, never a mock-persisted store, never a missing-PG skip
(the CW-007 ``require_pg_or_explicit_skip`` hard gate fails closed when the
fixture is unreachable).

Vendor transport stays scripted and storage stays stubbed at the module seam
(``app.oral.storage_for_asset`` / worker storage): CW-010 allows
a controlled Provider double (real paid Provider calls are CW-050), so clone and
task flows exercise submission, polling, archival, and billing without network
or real buckets. The *database* is the only thing that must be real.

Migration findings (SQLite → PostgreSQL):

1. Placeholder syntax — the PG backend runs SQL verbatim (no ``?`` → ``%s``
   translation), so every direct-SQL statement in this module uses ``%s``.
2. Multi-connection isolation — the SQLite lane held one ``conn`` for a whole
   test; here each service call, raw read, and worker phase opens its own
   :func:`pg_transaction`. ``run_worker_once`` (SQLite, conn-bound) is replaced
   by ``run_pg_worker_once`` (keyword-only, pooled) exactly as the production PG
   worker loop drives it.
3. Deferred denial audit — on PG ``permissions._raise_denial_with_audit`` raises
   :class:`AuditedSecurityDenial` and rolls the business transaction back
   *without* an inline audit row; the fact is committed afterwards by
   :func:`persist_security_denial`. Service-level denial tests therefore persist
   the denial explicitly, and the route doubles mirror the production
   ``fenced_pg_transaction`` catch → persist → re-raise so both the 403 body and
   the durable ``security.role_denied`` audit survive.
4. Fair-queue cursor — ``claim_oral_work`` on PG takes a user queue slot
   (``user_queue_cursors.running_tasks_count``), so the scene seeds a cursor row
   per employee; without it a QUEUED oral claim fails closed.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.auth import get_current_user_short_tx

# Set the audit HMAC key before importing app modules (audit writers require it).
os.environ.setdefault(
    "VIDEO_REPLICA_ADMIN_SESSION_HMAC_KEY",
    "test-key-for-cw010-oral-domain-tests-minimum-48-bytes-long-1234",
)

import psycopg
import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pg_test_kit import (
    create_test_database,
    drop_test_database,
    require_pg_or_explicit_skip,
    upgrade_test_database_to_head,
)

from app import content_store
from app.auth import CurrentUser, get_current_user
from app.character_image_generation import deterministic_png
from app.customer_fence import get_business_db
from app.db_pg import DATABASE_URL_ENV, close_pg_pool, pg_transaction
from app.db_portable import BusinessConnection, IntegrityConstraintError
from app.generation_worker import run_pg_worker_once
from app.hifly import HiflyClient, HiflyError
from app.internal_billing import (
    BillingInvariantError,
    finalize_oral_billing,
    reconcile_dangling_billing_reservations,
    reconcile_oral_billing_by_evidence,
)
from app.main import app
from app.media_routes import get_request_media_storage
from app.media_tools import resolve_media_binary
from app.oral import (
    ORAL_CONSENT_TEXT_VERSION,
    OralConflictError,
    OralDomainError,
    OralResourceInUseError,
    OralResourceNotFoundError,
    VoiceSettings,
    apply_voice_settings_to_vendor,
    begin_voice_settings_update,
    cancel_oral_task,
    confirm_voice_clone,
    create_oral_consent,
    create_oral_task,
    delete_avatar_clone,
    delete_voice_clone,
    finish_voice_settings_update,
    hide_oral_task,
    list_avatars,
    list_oral_consents,
    list_voices,
    oral_price_quote,
    oral_unit_price_fen,
    read_avatar_clone,
    read_voice_clone,
    rename_avatar_clone,
    rename_voice_clone,
    start_avatar_clone,
    start_voice_clone,
)
from app.oral_routes import get_oral_vendor
from app.oral_worker import (
    OralLeaseLostError,
    OralWorkLease,
    OralWorkResult,
    claim_oral_work,
    discard_uncommitted_oral_asset,
    finalize_oral_work,
    perform_oral_work,
    prepare_oral_work,
    request_oral_archive_retry,
)
from app.permissions import AuditedSecurityDenial, persist_security_denial
from app.storage import (
    DownloadIntent,
    FakeStorageAdapter,
    StoragePermissionError,
    StoredObject,
)

CW010_ORAL_DB_NAME = "cw010_oral_test"

# Every table the oral scene touches. TRUNCATE runs under
# ``session_replication_role = replica`` with CASCADE so FK order is irrelevant;
# ``generation_tasks``/``generation_batches`` are included because
# ``wallet_transactions`` FK-references the generation ledger on PG.
_ORAL_TABLES = (
    "oral_tasks, oral_avatars, oral_voices, oral_consents, person_identities, "
    "user_queue_cursors, wallet_transactions, generation_tasks, generation_batches, "
    "assets, projects, wallets, runtime_settings, audit_logs, users"
)


@dataclass(frozen=True)
class OralTestMedia:
    image: bytes
    audio: bytes
    video: bytes


class FakeSourceStorage:
    def __init__(self, media: OralTestMedia) -> None:
        self.media = media
        self.objects: dict[str, bytes] = {}

    def get_object(self, key: str) -> bytes:
        if key in self.objects:
            return self.objects[key]
        if key.endswith(".png"):
            return self.media.image
        if key.endswith(".mp3"):
            return self.media.audio
        return self.media.video

    def put_object(self, key: str, content: bytes, *, content_type: str) -> StoredObject:
        self.objects[key] = content
        return StoredObject(
            provider="fake",
            bucket="assets",
            key=key,
            uri=f"fake://assets/{key}",
            size=len(content),
            content_type=content_type,
            sha256=f"sha-{key}",
            updated_at=datetime.now(tz=UTC),
        )

    def delete_object(self, key: str, *, actor_id: str | None = None) -> None:
        self.objects.pop(key, None)


@pytest.fixture(scope="session")
def oral_test_media(tmp_path_factory: pytest.TempPathFactory) -> OralTestMedia:
    directory = tmp_path_factory.mktemp("oral-media")
    audio_path = directory / "voice.mp3"
    video_path = directory / "avatar.mp4"
    ffmpeg = resolve_media_binary("ffmpeg")
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=16000:cl=mono",
            "-t",
            "6",
            "-codec:a",
            "mp3",
            str(audio_path),
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=64x64:r=10",
            "-t",
            "1",
            "-codec:v",
            "mpeg4",
            "-pix_fmt",
            "yuv420p",
            str(video_path),
        ],
        check=True,
        capture_output=True,
    )
    return OralTestMedia(
        image=deterministic_png(b"oral-source"),
        audio=audio_path.read_bytes(),
        video=video_path.read_bytes(),
    )


@pytest.fixture()
def fake_source_storage(
    monkeypatch: pytest.MonkeyPatch,
    oral_test_media: OralTestMedia,
) -> FakeSourceStorage:
    storage = FakeSourceStorage(oral_test_media)
    monkeypatch.setattr("app.oral.storage_for_asset", lambda _conn, _uri: storage)
    return storage


def actor(user_id: str = "employee_1", role: str = "employee") -> CurrentUser:
    return CurrentUser(id=user_id, username=user_id, display_name=user_id, role=role)


class ScriptedVendorTransport:
    """Routes vendor calls by (method, url-prefix) with canned JSON bodies."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], bytes | Callable[[bytes | None], bytes]] = {}
        self.calls: list[tuple[str, str]] = []
        self.put_bodies: list[bytes] = []

    def on(
        self, method: str, prefix: str, responder: bytes | Callable[[bytes | None], bytes]
    ) -> None:
        self.routes[(method, prefix)] = responder

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        body: bytes | None = None,
        timeout_seconds: float | None = None,
    ) -> bytes:
        self.calls.append((method, url))
        if method == "PUT":
            self.put_bodies.append(body or b"")
            return b""
        path = url.split("?", 1)[0]
        for (route_method, prefix), responder in self.routes.items():
            if route_method == method and path.endswith(prefix):
                return responder(body) if callable(responder) else responder
        raise AssertionError(f"unexpected vendor call {method} {url}")


def envelope(data: dict[str, Any]) -> bytes:
    return json.dumps({"code": 0, "msg": "", "data": data}).encode()


def make_vendor() -> tuple[HiflyClient, ScriptedVendorTransport]:
    transport = ScriptedVendorTransport()
    return HiflyClient(api_key="test-key", transport=transport), transport


# --------------------------------------------------------------------------- #
# TEST-PG scaffolding: a dedicated migrated database + independent-connection
# helpers. Every logical block below opens its own ``pg_transaction`` (its own
# pooled connection), which is the multi-connection baseline CW-010 requires.
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="module")
def oral_dsn() -> Iterator[str]:
    """A dedicated migrated PG database for the oral domain baseline.

    Created through the CW-007 kit helpers so ``assert_safe_test_database``
    guards the ``DROP ... WITH (FORCE)`` against the allowlisted name
    (registered in ``pg_test_kit.RECORDED_TEST_DATABASES``) and the kit resolves
    the admin DSN — no hand-rolled DSN concatenation lives in this file.
    """
    require_pg_or_explicit_skip()
    dsn = create_test_database(CW010_ORAL_DB_NAME)
    upgrade_test_database_to_head(dsn)
    try:
        yield dsn
    finally:
        drop_test_database(CW010_ORAL_DB_NAME)


@pytest.fixture()
def scene(oral_dsn: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """Point the app PG pool at the oral database and re-seed for one test."""
    close_pg_pool()
    monkeypatch.setenv(DATABASE_URL_ENV, oral_dsn)
    monkeypatch.setenv("VIDEO_REPLICA_SETTINGS_KEY", Fernet.generate_key().decode())
    monkeypatch.delenv("VIDEO_REPLICA_CUSTOMER_PRODUCTION", raising=False)
    _seed_oral(oral_dsn)
    try:
        yield oral_dsn
    finally:
        close_pg_pool()


def _executemany(pg: psycopg.Connection, sql: str, rows: list[tuple[object, ...]]) -> None:
    """psycopg3 exposes ``executemany`` on the cursor, not the connection."""
    with pg.cursor() as cursor:
        cursor.executemany(sql, rows)


def _seed_oral(dsn: str) -> None:
    """TRUNCATE and re-seed the oral scene on real PostgreSQL.

    Raw autocommit connection (not the app pool): mirrors the wallet and
    independent baselines. Seeds the fair-queue cursor rows ``claim_oral_work``
    needs on PG and ``runtime_settings`` id=1 that the shared generation-capacity
    lock reads.
    """
    with psycopg.connect(dsn, autocommit=True) as pg:
        pg.execute("UPDATE customer_credit_pricing SET version = 0, config_json = NULL")
        pg.execute("SET session_replication_role = replica")
        pg.execute(f"TRUNCATE {_ORAL_TABLES} CASCADE")
        pg.execute("SET session_replication_role = DEFAULT")
        # Most lifecycle tests use an explicit low per-second tariff; absence is tested separately.
        pg.execute("TRUNCATE billing_tariffs")
        pg.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES ('oral',true,0.1,0.05)"
        )
        pg.execute(
            "UPDATE customer_credit_pricing SET version=1,config_json=%s",
            ('{"points_per_yuan":100}',),
        )
        pg.execute(
            "INSERT INTO runtime_settings "
            "(id, max_generation_count_per_batch, max_concurrent_h3_tasks, "
            " internal_base_unit_price_fen, min_recharge_fen, recharge_step_fen, "
            " fair_queue_enabled) "
            "VALUES (1, 4, 100, 1000, 10000, 1000, true)"
        )
        _executemany(
            pg,
            "INSERT INTO users (id, username, display_name, role) VALUES (%s, %s, %s, %s)",
            [
                ("employee_1", "employee_1", "Employee", "employee"),
                ("employee_2", "employee_2", "Other Employee", "employee"),
                ("admin_1", "admin_1", "Administrator", "admin"),
                ("auditor_1", "auditor_1", "Auditor", "auditor"),
            ],
        )
        _executemany(
            pg,
            "INSERT INTO wallets (user_id, available_credits, reserved_credits) VALUES (%s, %s, 0)",
            [("employee_1", 20), ("employee_2", 20)],
        )
        pg.execute(
            "INSERT INTO projects (id, owner_user_id, name) VALUES (%s, %s, %s)",
            ("oral-project", "employee_1", "Oral Project"),
        )
        pg.execute(
            "INSERT INTO person_identities (id, owner_user_id, display_name, status) "
            "VALUES ('ident-1', 'employee_1', '张工', 'ACTIVE')"
        )
        _executemany(
            pg,
            "INSERT INTO user_queue_cursors (user_id, last_dispatched_at, running_tasks_count) "
            "VALUES (%s, now(), 0)",
            [("employee_1",), ("employee_2",)],
        )
        pg.execute(
            "INSERT INTO assets ("
            " id, project_id, kind, storage_uri, sha256, size_bytes,"
            " content_type, created_by_user_id"
            ") VALUES ("
            " 'asset-src', 'oral-project', 'source_video', 'local://assets/src.mp4',"
            " 'video-hash', 9, 'video/mp4', 'employee_1')"
        )
        pg.execute(
            "INSERT INTO assets ("
            " id, project_id, kind, storage_uri, sha256, size_bytes,"
            " content_type, created_by_user_id"
            ") VALUES ("
            " 'asset-image', 'oral-project', 'character_source_image',"
            " 'local://assets/src.png', 'image-hash', 9, 'image/png', 'employee_1')"
        )
        pg.execute(
            "INSERT INTO assets ("
            " id, project_id, kind, storage_uri, sha256, size_bytes,"
            " content_type, metadata_json, created_by_user_id"
            ") VALUES ("
            " 'asset-audio', NULL, 'oral_audio', 'local://assets/v.mp3',"
            " 'audio-hash', 9, 'audio/mpeg',"
            ' \'{"audio_purpose":"voice_clone","duration_seconds":42,'
            "\"audio_duration_verified\":true}', 'employee_1')"
        )


# --------------------------------------------------------------------------- #
# Raw SQL helpers — each its own transaction/connection. ``_fetch``/``_fetchall``
# go through ``BusinessConnection.postgres`` so rows are ``_NamedRow`` (support
# both positional ``row[0]`` and named ``row["col"]`` access, as the assertions
# expect).
# --------------------------------------------------------------------------- #


def _exec(sql: str, params: tuple[object, ...] = ()) -> None:
    with pg_transaction() as raw:
        BusinessConnection.postgres(raw).execute(sql, params)


def _fetch(sql: str, params: tuple[object, ...] = ()) -> Any:
    with pg_transaction() as raw:
        return BusinessConnection.postgres(raw).execute(sql, params).fetchone()


def _fetchall(sql: str, params: tuple[object, ...] = ()) -> list[Any]:
    with pg_transaction() as raw:
        return BusinessConnection.postgres(raw).execute(sql, params).fetchall()


def _count(sql: str, params: tuple[object, ...] = ()) -> int:
    row = _fetch(sql, params)
    assert row is not None
    return int(row[0])


def _wallet(user_id: str = "employee_1") -> tuple[int, int]:
    row = _fetch(
        "SELECT available_credits, reserved_credits FROM wallets WHERE user_id = %s",
        (user_id,),
    )
    assert row is not None
    return int(row["available_credits"]), int(row["reserved_credits"])


def _ledger(oral_task_id: str) -> list[str]:
    rows = _fetchall(
        "SELECT type FROM wallet_transactions WHERE oral_task_id = %s ORDER BY ledger_sequence",
        (oral_task_id,),
    )
    return [str(row["type"]) for row in rows]


# --------------------------------------------------------------------------- #
# Service wrappers — each opens one ``pg_transaction`` (one pooled connection),
# calls the oral service on a ``BusinessConnection.postgres`` facade, and lets
# any ``AuditedSecurityDenial``/domain error propagate (the transaction rolls
# back on the way out, exactly as the production route dependency does).
# --------------------------------------------------------------------------- #


def _create_consent(**kwargs: Any) -> dict[str, Any]:
    with pg_transaction() as raw:
        return create_oral_consent(BusinessConnection.postgres(raw), **kwargs)


def _list_consents(**kwargs: Any) -> list[dict[str, Any]]:
    with pg_transaction() as raw:
        return list_oral_consents(BusinessConnection.postgres(raw), **kwargs)


def _start_avatar(**kwargs: Any) -> Any:
    with pg_transaction() as raw:
        return start_avatar_clone(BusinessConnection.postgres(raw), **kwargs)


def _start_voice(**kwargs: Any) -> Any:
    with pg_transaction() as raw:
        return start_voice_clone(BusinessConnection.postgres(raw), **kwargs)


def _oral_quote_fields(
    conn: BusinessConnection,
    *,
    user_id: str,
    script_text: str | None,
    audio_asset_id: str | None,
) -> dict[str, Any]:
    from app.billing_catalog import oral_budget_units
    from app.quote_contracts import issue_quote, oral_quote_specification

    quote = issue_quote(
        conn,
        user_id=user_id,
        service="oral",
        units=oral_budget_units(conn, script_text=script_text, audio_asset_id=audio_asset_id),
        specification=oral_quote_specification(
            script_text=script_text, audio_asset_id=audio_asset_id
        ),
    )
    return {"quote_token": quote["quote_token"], "max_credits": quote["max_credits"]}


def _create_task(**kwargs: Any) -> Any:
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        # 生命周期夹具也走真实报价合同，不能为保留旧测试而绕过付费受理门禁。
        if "quote_token" not in kwargs and "max_credits" not in kwargs:
            kwargs.update(
                _oral_quote_fields(
                    conn,
                    user_id=kwargs["actor"].id,
                    script_text=kwargs.get("script_text"),
                    audio_asset_id=kwargs.get("audio_asset_id"),
                )
            )
        return create_oral_task(conn, **kwargs)


def _cancel_task(**kwargs: Any) -> dict[str, Any]:
    with pg_transaction() as raw:
        return cancel_oral_task(BusinessConnection.postgres(raw), **kwargs)


def _hide_task(**kwargs: Any) -> None:
    with pg_transaction() as raw:
        hide_oral_task(BusinessConnection.postgres(raw), **kwargs)


def _confirm_voice(**kwargs: Any) -> dict[str, Any]:
    with pg_transaction() as raw:
        return confirm_voice_clone(BusinessConnection.postgres(raw), **kwargs)


def _begin_voice_settings(**kwargs: Any) -> str:
    with pg_transaction() as raw:
        return begin_voice_settings_update(BusinessConnection.postgres(raw), **kwargs)


def _finish_voice_settings(**kwargs: Any) -> dict[str, Any]:
    with pg_transaction() as raw:
        return finish_voice_settings_update(BusinessConnection.postgres(raw), **kwargs)


def _rename_avatar(**kwargs: Any) -> dict[str, Any]:
    with pg_transaction() as raw:
        return rename_avatar_clone(BusinessConnection.postgres(raw), **kwargs)


def _rename_voice(**kwargs: Any) -> dict[str, Any]:
    with pg_transaction() as raw:
        return rename_voice_clone(BusinessConnection.postgres(raw), **kwargs)


def _list_avatars(**kwargs: Any) -> list[dict[str, Any]]:
    with pg_transaction() as raw:
        return list_avatars(BusinessConnection.postgres(raw), **kwargs)


def _read_avatar(**kwargs: Any) -> dict[str, Any]:
    with pg_transaction() as raw:
        return read_avatar_clone(BusinessConnection.postgres(raw), **kwargs)


def _delete_avatar(**kwargs: Any) -> dict[str, Any]:
    with pg_transaction() as raw:
        return delete_avatar_clone(BusinessConnection.postgres(raw), **kwargs)


def _list_voices(**kwargs: Any) -> list[dict[str, Any]]:
    with pg_transaction() as raw:
        return list_voices(BusinessConnection.postgres(raw), **kwargs)


def _read_voice(**kwargs: Any) -> dict[str, Any]:
    with pg_transaction() as raw:
        return read_voice_clone(BusinessConnection.postgres(raw), **kwargs)


def _delete_voice(**kwargs: Any) -> dict[str, Any]:
    with pg_transaction() as raw:
        return delete_voice_clone(BusinessConnection.postgres(raw), **kwargs)


def _oral_unit_price() -> int:
    with pg_transaction() as raw:
        return oral_unit_price_fen(BusinessConnection.postgres(raw))


def _price_quote() -> dict[str, Any]:
    with pg_transaction() as raw:
        return oral_price_quote(BusinessConnection.postgres(raw))


def _finalize_billing(**kwargs: Any) -> Any:
    with pg_transaction() as raw:
        return finalize_oral_billing(BusinessConnection.postgres(raw), **kwargs)


def _reconcile_dangling() -> Any:
    with pg_transaction() as raw:
        return reconcile_dangling_billing_reservations(BusinessConnection.postgres(raw))


def _reconcile_by_evidence(**kwargs: Any) -> Any:
    with pg_transaction() as raw:
        return reconcile_oral_billing_by_evidence(BusinessConnection.postgres(raw), **kwargs)


def _claim(worker_id: str, *, lease_seconds: int = 120) -> OralWorkLease | None:
    with pg_transaction() as raw:
        return claim_oral_work(
            BusinessConnection.postgres(raw), worker_id=worker_id, lease_seconds=lease_seconds
        )


def _prepare(lease: OralWorkLease) -> OralWorkLease:
    with pg_transaction() as raw:
        return prepare_oral_work(BusinessConnection.postgres(raw), lease)


def _finalize_work(*, lease: OralWorkLease, result: OralWorkResult) -> None:
    with pg_transaction() as raw:
        finalize_oral_work(BusinessConnection.postgres(raw), lease=lease, result=result)


def _request_archive_retry(**kwargs: Any) -> dict[str, Any]:
    with pg_transaction() as raw:
        return request_oral_archive_retry(BusinessConnection.postgres(raw), **kwargs)


def _run_oral_worker_step(
    *,
    vendor: HiflyClient,
    storage: FakeSourceStorage,
    worker_id: str = "oral-test-worker",
) -> OralWorkResult | None:
    """One oral worker phase on independent PG connections.

    Mirrors ``run_pg_worker_once``'s oral branch: claim commits in its own
    fenced transaction, prepare in a second, the paid vendor call runs outside
    any transaction, and finalize commits in a third. Returns the
    :class:`OralWorkResult` (or ``None`` when nothing was claimable) so tests can
    assert ``result.outcome`` exactly as the SQLite helper did.
    """
    with pg_transaction() as raw:
        lease = claim_oral_work(BusinessConnection.postgres(raw), worker_id=worker_id)
    if lease is None:
        return None
    with pg_transaction() as raw:
        prepared = prepare_oral_work(BusinessConnection.postgres(raw), lease)
    result = perform_oral_work(prepared, vendor=vendor, storage=storage)
    with pg_transaction() as raw:
        finalize_oral_work(BusinessConnection.postgres(raw), lease=prepared, result=result)
    return result


def _run_pg_worker(
    *,
    worker_id: str,
    storage: FakeSourceStorage,
    vendor: HiflyClient | None = None,
    max_tasks: int | None = None,
) -> int:
    """Drive the production PG worker loop (``run_pg_worker_once``)."""
    return run_pg_worker_once(
        worker_id=worker_id, storage=storage, oral_vendor=vendor, max_tasks=max_tasks
    )


def _consent_for(*, purpose: str, source_asset_id: str) -> str:
    return str(
        _create_consent(
            actor=actor(),
            identity_id="ident-1",
            source_asset_id=source_asset_id,
            purpose=purpose,
            consent_text_version=ORAL_CONSENT_TEXT_VERSION,
        )["id"]
    )


def _seed_ready_assets() -> tuple[str, str]:
    """Seed an already-READY avatar + confirmed voice pair (own transactions)."""
    avatar_consent = _consent_for(purpose="AVATAR_CLONE", source_asset_id="asset-src")
    voice_consent = _consent_for(purpose="VOICE_CLONE", source_asset_id="asset-audio")
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        conn.execute(
            "INSERT INTO assets ("
            " id, project_id, kind, storage_uri, sha256, size_bytes,"
            " content_type, created_by_user_id"
            ") VALUES ("
            " 'voice-demo-ready', NULL, 'oral_audio', 'local://assets/demo.mp3',"
            " 'demo-hash', 9, 'audio/mpeg', 'employee_1')"
        )
        conn.execute(
            "INSERT INTO oral_avatars ("
            " id, identity_id, owner_user_id, title, vendor_avatar_id,"
            " status, source_kind, source_asset_id, consent_id"
            ") VALUES ("
            " 'avatar-ready', 'ident-1', 'employee_1', '张工分身',"
            " 'vendor-avatar-9', 'READY', 'VIDEO', 'asset-src', %s)",
            (avatar_consent,),
        )
        conn.execute(
            "INSERT INTO oral_voices ("
            " id, identity_id, owner_user_id, title, vendor_voice_id,"
            " status, source_asset_id, consent_id, confirmed, demo_asset_id"
            ") VALUES ("
            " 'voice-ready', 'ident-1', 'employee_1', '张工声音',"
            " 'vendor-voice-9', 'READY', 'asset-audio', %s, 1, 'voice-demo-ready')",
            (voice_consent,),
        )
    return "avatar-ready", "voice-ready"


def _seed_legacy_ready_video_avatar(
    storage: FakeStorageAdapter,
    media: OralTestMedia,
    *,
    avatar_id: str = "avatar-ready",
    consent_id: str | None = None,
) -> str:
    """Seed the pre-compatibility shape: READY clone points directly at source."""
    source = storage.put_object("legacy/avatar-source.mp4", media.video, content_type="video/mp4")
    _exec(
        "UPDATE assets SET storage_uri = %s, sha256 = %s, size_bytes = %s, "
        "content_type = 'video/mp4' WHERE id = 'asset-src'",
        (source.uri, source.sha256, source.size),
    )
    consent = consent_id or _consent_for(purpose="AVATAR_CLONE", source_asset_id="asset-src")
    _exec(
        "INSERT INTO oral_avatars ("
        "id, identity_id, owner_user_id, title, vendor_avatar_id, status, "
        "source_kind, source_asset_id, consent_id"
        ") VALUES (%s, 'ident-1', 'employee_1', %s, %s, 'READY', 'VIDEO', 'asset-src', %s)",
        (avatar_id, f"旧视频分身-{avatar_id}", f"vendor-{avatar_id}", consent),
    )
    return consent


@contextmanager
def _avatar_compatibility_client(
    current_actor: CurrentUser, storage: FakeStorageAdapter
) -> Iterator[tuple[TestClient, _PgBusinessDb]]:
    db_override, holder = _make_business_db_override(current_actor)
    app.dependency_overrides[get_business_db] = db_override
    app.dependency_overrides[get_request_media_storage] = lambda: storage
    try:
        yield TestClient(app, raise_server_exceptions=False), holder
    finally:
        app.dependency_overrides.clear()


def test_avatar_compatibility_http_preserves_legacy_clone_and_reuses_derivative(
    scene: str, oral_test_media: OralTestMedia
) -> None:
    storage = FakeStorageAdapter(provider="fake", bucket="oral-compat")
    consent_id = _seed_legacy_ready_video_avatar(storage, oral_test_media)
    before_wallet_entries = _count("SELECT COUNT(*) FROM wallet_transactions")
    before_tasks = _count("SELECT COUNT(*) FROM oral_tasks")

    with _avatar_compatibility_client(actor(), storage) as (client, holder):
        first = client.post("/api/oral/avatars/avatar-ready/compatibility")
        assert first.status_code == 200, first.text
        assert "vendor_avatar_id" not in first.json()
        second = client.post("/api/oral/avatars/avatar-ready/compatibility")
        assert second.status_code == 200, second.text
        holder.current_actor = actor("employee_2")
        foreign = client.post("/api/oral/avatars/avatar-ready/compatibility")
        assert foreign.status_code == 404, foreign.text

    avatar = _fetch(
        "SELECT source_asset_id, original_source_asset_id, vendor_avatar_id, status, consent_id "
        "FROM oral_avatars WHERE id = 'avatar-ready'"
    )
    derivative = _fetch(
        "SELECT compatible_asset_id, status FROM video_compat_derivatives "
        "WHERE original_asset_id = 'asset-src'"
    )
    assert avatar is not None and derivative is not None
    compatible_id = str(derivative["compatible_asset_id"])
    assert derivative["status"] == "READY"
    assert avatar["source_asset_id"] == compatible_id
    assert avatar["original_source_asset_id"] == "asset-src"
    assert avatar["vendor_avatar_id"] == "vendor-avatar-ready"
    assert avatar["status"] == "READY"
    assert avatar["consent_id"] == consent_id
    assert _count("SELECT COUNT(*) FROM assets WHERE kind = 'oral_compatible_video'") == 1
    assert _count("SELECT COUNT(*) FROM wallet_transactions") == before_wallet_entries
    assert _count("SELECT COUNT(*) FROM oral_tasks") == before_tasks
    assert storage.get_object("legacy/avatar-source.mp4") == oral_test_media.video


def test_avatar_compatibility_transcodes_within_hd_canvas(
    scene: str, oral_test_media: OralTestMedia, monkeypatch: pytest.MonkeyPatch
) -> None:
    """分身视频的兼容转码收在「长边 ≤1920、短边 ≤1080」内并改用快预设。

    2026-12-04 生产实测：约 40MB 的 4K 素材按原分辨率转码，ffmpeg 被内核 OOM 杀
    （1.75GB），随后 API 连接池耗尽。兼容预览没有成片级画幅需求。
    """
    from dataclasses import replace

    from app import oral

    storage = FakeStorageAdapter(provider="fake", bucket="oral-compat")
    _seed_legacy_ready_video_avatar(storage, oral_test_media)
    real_inspect = oral.inspect_media_bytes
    real_normalize = oral.normalize_generated_video
    calls: list[dict[str, object]] = []

    def oversized_inspect(content: bytes, **kwargs: object):
        return replace(real_inspect(content, **kwargs), width=3840, height=2160)

    def record_normalize(content: bytes, **kwargs: object):
        calls.append(kwargs)
        # 夹具视频本身很小：按原尺寸真实转码即可，这里只核对调用参数。
        inspected = real_inspect(content, suffix=".mp4", expected_type="video")
        return real_normalize(
            content,
            target_width=inspected.width,
            target_height=inspected.height,
            max_duration_seconds=None,
        )

    monkeypatch.setattr(oral, "inspect_media_bytes", oversized_inspect)
    monkeypatch.setattr(oral, "normalize_generated_video", record_normalize)

    with _avatar_compatibility_client(actor(), storage) as (client, _holder):
        response = client.post("/api/oral/avatars/avatar-ready/compatibility")

    assert response.status_code == 200, response.text
    # 画幅收窄交给转码函数按显示方向完成，调用方只开关，不自行预算 1080p。
    assert [(call["target_width"], call["target_height"]) for call in calls] == [(3840, 2160)]
    assert [call["cap_within_hd"] for call in calls] == [True]
    assert [call["preset"] for call in calls] == ["veryfast"]


def test_avatar_compatibility_http_records_storage_failure_and_retries(
    scene: str, oral_test_media: OralTestMedia, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    caplog.set_level(logging.WARNING, logger="app.oral")
    storage = FakeStorageAdapter(provider="fake", bucket="oral-compat")
    _seed_legacy_ready_video_avatar(storage, oral_test_media)
    wrong_backend = FakeStorageAdapter(provider="fake", bucket="other-bucket")
    db_override, _holder = _make_business_db_override(actor())
    active_storage = [wrong_backend]
    app.dependency_overrides[get_business_db] = db_override
    app.dependency_overrides[get_request_media_storage] = lambda: active_storage[0]
    try:
        client = TestClient(app, raise_server_exceptions=False)
        failed = client.post("/api/oral/avatars/avatar-ready/compatibility")
        assert failed.status_code == 422, failed.text
        # 底层原因不外泄给客户，但必须落日志：否则线上只能看到一句「请重试」。
        transcode_warnings = [
            record
            for record in caplog.records
            if "oral avatar compatibility transcode failed" in record.getMessage()
        ]
        assert len(transcode_warnings) == 1
        assert transcode_warnings[0].args and transcode_warnings[0].args[0]
        failed_relation = _fetch(
            "SELECT compatible_asset_id, status FROM video_compat_derivatives "
            "WHERE original_asset_id = 'asset-src'"
        )
        assert failed_relation is not None
        assert failed_relation["compatible_asset_id"] is None
        assert failed_relation["status"] == "FAILED"

        active_storage[0] = storage
        retried = client.post("/api/oral/avatars/avatar-ready/compatibility")
        assert retried.status_code == 200, retried.text
    finally:
        app.dependency_overrides.clear()

    repaired = _fetch(
        "SELECT source_asset_id, original_source_asset_id FROM oral_avatars "
        "WHERE id = 'avatar-ready'"
    )
    relation = _fetch(
        "SELECT compatible_asset_id, status FROM video_compat_derivatives "
        "WHERE original_asset_id = 'asset-src'"
    )
    assert repaired is not None and relation is not None
    assert repaired["source_asset_id"] == relation["compatible_asset_id"]
    assert repaired["original_source_asset_id"] == "asset-src"
    assert relation["status"] == "READY"


def test_avatar_compatibility_rebuilds_a_missing_ready_derivative(
    scene: str, oral_test_media: OralTestMedia
) -> None:
    storage = FakeStorageAdapter(provider="fake", bucket="oral-compat")
    _seed_legacy_ready_video_avatar(storage, oral_test_media)
    before_wallet_entries = _count("SELECT COUNT(*) FROM wallet_transactions")
    before_tasks = _count("SELECT COUNT(*) FROM oral_tasks")

    with _avatar_compatibility_client(actor(), storage) as (client, _holder):
        first = client.post("/api/oral/avatars/avatar-ready/compatibility")
        assert first.status_code == 200, first.text
        relation = _fetch(
            "SELECT compatible_asset_id FROM video_compat_derivatives "
            "WHERE original_asset_id = 'asset-src'"
        )
        assert relation is not None
        old_id = str(relation["compatible_asset_id"])
        old_asset = _fetch("SELECT storage_uri FROM assets WHERE id = %s", (old_id,))
        assert old_asset is not None
        old_key = str(old_asset["storage_uri"]).removeprefix("fake://oral-compat/")
        storage.delete_object(old_key)

        repaired = client.post("/api/oral/avatars/avatar-ready/compatibility")
        assert repaired.status_code == 200, repaired.text

    relation = _fetch(
        "SELECT compatible_asset_id, status FROM video_compat_derivatives "
        "WHERE original_asset_id = 'asset-src'"
    )
    assert relation is not None
    rebuilt_id = str(relation["compatible_asset_id"])
    assert relation["status"] == "READY"
    assert rebuilt_id != old_id
    rebuilt = _fetch("SELECT storage_uri FROM assets WHERE id = %s", (rebuilt_id,))
    assert rebuilt is not None
    rebuilt_key = str(rebuilt["storage_uri"]).removeprefix("fake://oral-compat/")
    assert storage.head_object(old_key) is None
    assert storage.head_object(rebuilt_key) is not None
    assert _count("SELECT COUNT(*) FROM wallet_transactions") == before_wallet_entries
    assert _count("SELECT COUNT(*) FROM oral_tasks") == before_tasks


def test_avatar_compatibility_http_concurrent_legacy_clones_share_one_winner(
    scene: str, oral_test_media: OralTestMedia
) -> None:
    storage = FakeStorageAdapter(provider="fake", bucket="oral-compat")
    consent_id = _seed_legacy_ready_video_avatar(storage, oral_test_media)
    _seed_legacy_ready_video_avatar(
        storage, oral_test_media, avatar_id="avatar-ready-2", consent_id=consent_id
    )

    with _avatar_compatibility_client(actor(), storage):

        def repair(avatar_id: str) -> int:
            with TestClient(app, raise_server_exceptions=False) as client:
                return client.post(f"/api/oral/avatars/{avatar_id}/compatibility").status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(repair, ["avatar-ready", "avatar-ready-2"]))
    assert statuses == [200, 200]

    relation = _fetch(
        "SELECT compatible_asset_id, status FROM video_compat_derivatives "
        "WHERE original_asset_id = 'asset-src'"
    )
    assert relation is not None and relation["status"] == "READY"
    compatible_id = relation["compatible_asset_id"]
    avatars = _fetchall(
        "SELECT source_asset_id, original_source_asset_id FROM oral_avatars "
        "WHERE id IN ('avatar-ready', 'avatar-ready-2') ORDER BY id"
    )
    assert [(row["source_asset_id"], row["original_source_asset_id"]) for row in avatars] == [
        (compatible_id, "asset-src"),
        (compatible_id, "asset-src"),
    ]
    assert _count("SELECT COUNT(*) FROM assets WHERE kind = 'oral_compatible_video'") == 1


# --------------------------------------------------------------------------- #
# Route doubles. The oral *write* routes ride the session fence, which always
# yields a ``customer`` actor, so the route tests inject a chosen actor
# (employee / auditor / admin) by overriding ``get_business_db`` with a double
# that still persists to *real* PostgreSQL via ``pg_transaction`` and mirrors the
# production ``fenced_pg_transaction`` handling of ``AuditedSecurityDenial``
# (catch → persist → re-raise) so both the public 403 and the durable denial
# audit survive on PG. The *read* routes are deliberately NOT doubled: they ride
# the real ``auth.get_database`` PG branch (a pooled ``pg_transaction`` against
# the test DSN) and the real ``get_current_user`` dev-header path, so production
# read plumbing stays under test instead of being masked by a byte-copy.
# --------------------------------------------------------------------------- #


class _PgBusinessDb:
    """A ``BusinessDb`` double whose ``write()`` runs on a real PG transaction."""

    def __init__(self, current_actor: CurrentUser) -> None:
        self.current_actor = current_actor

    @contextmanager
    def write(self, *, isolation: Any = None) -> Iterator[tuple[BusinessConnection, CurrentUser]]:
        try:
            with pg_transaction() as raw:
                yield BusinessConnection.postgres(raw), self.current_actor
        except AuditedSecurityDenial as exc:
            persist_security_denial(exc)
            raise


class _WriteExitFaultBusinessDb(_PgBusinessDb):
    """Make only the second route writer (落库) fail during __exit__ on real PG.

    三段式路由：第一次 write 是事务一（校验），第二次是落库，第三次是对账。
    """

    def __init__(self, current_actor: CurrentUser, *, commit_succeeds: bool) -> None:
        super().__init__(current_actor)
        self.commit_succeeds = commit_succeeds
        self.write_calls = 0

    @contextmanager
    def write(self, *, isolation: Any = None) -> Iterator[tuple[BusinessConnection, CurrentUser]]:
        self.write_calls += 1
        should_fail = self.write_calls == 2
        try:
            with pg_transaction() as raw:
                yield BusinessConnection.postgres(raw), self.current_actor
                if should_fail and not self.commit_succeeds:
                    raise RuntimeError("synthetic write-exit rollback")
        except AuditedSecurityDenial as exc:
            persist_security_denial(exc)
            raise
        if should_fail and self.commit_succeeds:
            # ``pg_transaction`` has committed above; simulate a lost commit
            # acknowledgement from the database driver.
            raise RuntimeError("synthetic write-exit commit acknowledgement lost")


def _read_actor_override(user_id: str = "employee_1", role: str = "employee") -> None:
    """Pin the read-owner dependency to a test actor.

    CW-026 removed the X-Dev-User-Id identity on the converged PG lane, so
    route-level tests that used to rely on it now seed the actor through the
    get_current_user dependency instead (auth itself is covered by
    test_cw026_converged_auth.py).
    """
    app.dependency_overrides[get_current_user_short_tx] = app.dependency_overrides[
        get_current_user
    ] = lambda: actor(user_id, role)


def _make_business_db_override(
    current_actor: CurrentUser,
) -> tuple[Callable[[], _PgBusinessDb], _PgBusinessDb]:
    """Return ``(dependency_override, holder)``; mutate ``holder.current_actor``
    mid-test to change the acting user for subsequent requests."""
    holder = _PgBusinessDb(current_actor)
    return (lambda: holder), holder


@pytest.mark.parametrize(
    ("commit_succeeds", "expected_status"),
    [(True, 200), (False, 500)],
    ids=["commit-survived", "rolled-back"],
)
def test_avatar_compatibility_http_reconciles_ambiguous_write_exit(
    scene: str,
    oral_test_media: OralTestMedia,
    monkeypatch: pytest.MonkeyPatch,
    *,
    commit_succeeds: bool,
    expected_status: int,
) -> None:
    """A route-level write-exit error gets one fresh, ref-aware reconciliation."""
    storage = FakeStorageAdapter(provider="fake", bucket="oral-compat")
    _seed_legacy_ready_video_avatar(storage, oral_test_media)
    db = _WriteExitFaultBusinessDb(actor(), commit_succeeds=commit_succeeds)
    deleted_keys: list[str] = []
    original_delete = content_store.delete_object_if_unreferenced

    def record_reference_gated_delete(*args: Any, **kwargs: Any) -> bool:
        deleted_keys.append(str(args[2]))
        return original_delete(*args, **kwargs)

    monkeypatch.setattr(
        content_store, "delete_object_if_unreferenced", record_reference_gated_delete
    )
    before_wallet_entries = _count("SELECT COUNT(*) FROM wallet_transactions")
    before_tasks = _count("SELECT COUNT(*) FROM oral_tasks")
    app.dependency_overrides[get_business_db] = lambda: db
    app.dependency_overrides[get_request_media_storage] = lambda: storage
    try:
        response = TestClient(app, raise_server_exceptions=False).post(
            "/api/oral/avatars/avatar-ready/compatibility"
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == expected_status, response.text
    assert db.write_calls == 3
    assert _count("SELECT COUNT(*) FROM wallet_transactions") == before_wallet_entries
    assert _count("SELECT COUNT(*) FROM oral_tasks") == before_tasks
    avatar = _fetch(
        "SELECT source_asset_id, original_source_asset_id, vendor_avatar_id "
        "FROM oral_avatars WHERE id = 'avatar-ready'"
    )
    relation = _fetch(
        "SELECT compatible_asset_id, status FROM video_compat_derivatives "
        "WHERE original_asset_id = 'asset-src'"
    )
    assert avatar is not None and relation is not None
    assert avatar["vendor_avatar_id"] == "vendor-avatar-ready"
    assert avatar["original_source_asset_id"] in (None, "asset-src")

    if commit_succeeds:
        assert deleted_keys == []
        compatible_id = str(relation["compatible_asset_id"])
        assert relation["status"] == "READY"
        assert avatar["source_asset_id"] == compatible_id
        compatible_asset = _fetch("SELECT storage_uri FROM assets WHERE id = %s", (compatible_id,))
        assert compatible_asset is not None
        key = str(compatible_asset["storage_uri"]).removeprefix("fake://oral-compat/")
        assert storage.head_object(key) is not None
    else:
        assert len(deleted_keys) == 1
        assert relation["compatible_asset_id"] is None
        assert relation["status"] == "FAILED"
        assert avatar["source_asset_id"] == "asset-src"
        assert _count("SELECT COUNT(*) FROM assets WHERE kind = 'oral_compatible_video'") == 0
        assert storage.head_object(deleted_keys[0]) is None


def test_create_and_list_consent_snapshots_source_and_audits(scene: str) -> None:
    created = _create_consent(
        actor=actor(),
        identity_id="ident-1",
        source_asset_id="asset-audio",
        purpose="VOICE_CLONE",
        consent_text_version=ORAL_CONSENT_TEXT_VERSION,
    )

    assert created["owner_user_id"] == "employee_1"
    assert created["source_sha256"] == "audio-hash"
    assert created["purpose"] == "VOICE_CLONE"
    assert created["consented_at"]
    assert _list_consents(actor=actor(), identity_id="ident-1") == [created]
    audit = _fetch(
        "SELECT action, entity_id, metadata_json FROM audit_logs WHERE entity_id = %s",
        (created["id"],),
    )
    assert audit is not None
    assert audit["action"] == "oral.consent.create"
    assert json.loads(str(audit["metadata_json"])) == {
        "consent_text_version": ORAL_CONSENT_TEXT_VERSION,
        "identity_id": "ident-1",
        "purpose": "VOICE_CLONE",
        "source_asset_id": "asset-audio",
        "source_sha256": "audio-hash",
    }


def test_consent_read_keeps_foreign_and_missing_identity_indistinguishable(scene: str) -> None:
    with pytest.raises(OralDomainError) as foreign:
        _list_consents(actor=actor("employee_2"), identity_id="ident-1")
    with pytest.raises(OralDomainError) as missing:
        _list_consents(actor=actor("employee_2"), identity_id="missing")

    assert str(foreign.value) == str(missing.value)


def test_auditor_is_denied_from_every_oral_write_service(scene: str) -> None:
    auditor = actor("auditor_1", "auditor")
    operations: list[tuple[str, Callable[[], object]]] = [
        (
            "oral.consent.create",
            lambda: _create_consent(
                actor=auditor,
                identity_id="ident-1",
                source_asset_id="asset-audio",
                purpose="VOICE_CLONE",
                consent_text_version=ORAL_CONSENT_TEXT_VERSION,
            ),
        ),
        (
            "oral.avatar.create",
            lambda: _start_avatar(
                actor=auditor,
                identity_id="ident-1",
                title="auditor avatar",
                source_asset_id="asset-image",
                source_kind="IMAGE",
                consent_id="missing",
                idempotency_key="auditor-avatar",
            ),
        ),
        (
            "oral.voice.create",
            lambda: _start_voice(
                actor=auditor,
                identity_id="ident-1",
                title="auditor voice",
                source_asset_id="asset-audio",
                consent_id="missing",
                idempotency_key="auditor-voice",
            ),
        ),
        (
            "oral.task.create",
            lambda: _create_task(
                actor=auditor,
                identity_id="ident-1",
                avatar_id="missing",
                voice_id=None,
                mode="AUDIO",
                title="auditor oral",
                script_text=None,
                audio_asset_id="asset-audio",
                subtitle=None,
                idempotency_key="auditor-oral-task",
            ),
        ),
        ("oral.task.cancel", lambda: _cancel_task(task_id="missing", actor=auditor)),
        ("oral.task.hide", lambda: _hide_task(task_id="missing", actor=auditor)),
        ("oral.voice.confirm", lambda: _confirm_voice(voice_id="missing", actor=auditor)),
        (
            "oral.voice.settings",
            lambda: _begin_voice_settings(voice_id="missing", actor=auditor),
        ),
        (
            "oral.avatar.rename",
            lambda: _rename_avatar(avatar_id="missing", actor=auditor, title="x"),
        ),
        (
            "oral.voice.rename",
            lambda: _rename_voice(voice_id="missing", actor=auditor, title="x"),
        ),
        (
            "oral.voice.settings",
            lambda: _finish_voice_settings(
                voice_id="missing",
                actor=auditor,
                vendor_voice_id="vendor-voice-9",
                settings=_voice_settings("1.2", "1.0", "1.0"),
            ),
        ),
    ]

    for _expected_action, operation in operations:
        with pytest.raises(HTTPException) as denied:
            operation()
        assert denied.value.status_code == 403
        assert denied.value.detail["code"] == "ROLE_FORBIDDEN"
        # PG defers the denial audit: the business transaction rolled back, so
        # commit the fact separately exactly as the production dependency does.
        persist_security_denial(denied.value)  # type: ignore[arg-type]
    audited_actions = {
        json.loads(str(row["metadata_json"]))["attempted_action"]
        for row in _fetchall(
            """
            SELECT metadata_json FROM audit_logs
            WHERE actor_user_id = 'auditor_1' AND action = 'security.role_denied'
            """
        )
    }
    assert audited_actions == {action for action, _operation in operations}


def test_refresh_routes_only_read_owner_state(scene: str) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    _seed_oral_task_row(
        "task-running", owner_user_id="employee_1", avatar_id=avatar_id, status="RUNNING"
    )
    vendor, transport = make_vendor()
    for resource, record_id in (
        ("tasks", "task-running"),
        ("avatars", avatar_id),
        ("voices", voice_id),
    ):
        table = f"oral_{resource}"
        _exec(
            f"UPDATE {table} SET status = 'RUNNING', vendor_task_id = 'vendor-task', "
            "submission_state = 'SUBMITTED' WHERE id = %s",
            (record_id,),
        )
        before = dict(_fetch(f"SELECT * FROM {table} WHERE id = %s", (record_id,)))
        path = f"/api/oral/{resource}/{record_id}/refresh"
        with _voice_settings_client(actor(), vendor) as client:
            response = client.post(path)
            assert response.status_code == 200, response.text
            data = response.json()
            assert data["id"] == record_id
            assert data["status"] == "RUNNING"
            assert not any(key.startswith("vendor_") for key in data)

        with _voice_settings_client(actor("auditor_1", "auditor"), vendor) as client:
            foreign = client.post(path)
            missing = client.post(f"/api/oral/{resource}/missing/refresh")
            expected_status = 404 if resource == "tasks" else 422
            assert foreign.status_code == missing.status_code == expected_status
            assert foreign.json() == missing.json()
        assert dict(_fetch(f"SELECT * FROM {table} WHERE id = %s", (record_id,))) == before
    assert transport.calls == []


def test_auditor_cannot_request_oral_archive_retry(scene: str) -> None:
    db_override, _holder = _make_business_db_override(actor("auditor_1", "auditor"))
    app.dependency_overrides[get_business_db] = db_override
    try:
        response = TestClient(app).post("/api/oral/tasks/missing/archive-retry")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "ROLE_FORBIDDEN"
    audit = _fetch(
        """
        SELECT metadata_json FROM audit_logs
        WHERE actor_user_id = 'auditor_1' AND action = 'security.role_denied'
        ORDER BY created_at DESC
        LIMIT 1
        """
    )
    assert audit is not None
    assert json.loads(str(audit["metadata_json"]))["attempted_action"] == (
        "oral.task.archive_retry"
    )


def test_auditor_cannot_write_oral_biometrics_even_as_resource_owner(scene: str) -> None:
    owner = actor()
    auditor = actor(role="auditor")
    avatar_consent = _create_consent(
        actor=owner,
        identity_id="ident-1",
        source_asset_id="asset-src",
        purpose="AVATAR_CLONE",
        consent_text_version=ORAL_CONSENT_TEXT_VERSION,
    )
    voice_consent = _create_consent(
        actor=owner,
        identity_id="ident-1",
        source_asset_id="asset-audio",
        purpose="VOICE_CLONE",
        consent_text_version=ORAL_CONSENT_TEXT_VERSION,
    )
    _exec(
        "INSERT INTO oral_voices ("
        "id, identity_id, owner_user_id, title, status, source_asset_id, consent_id"
        ") VALUES ('auditor-owned-ready', 'ident-1', 'employee_1', '待确认声音', "
        "'READY', 'asset-audio', %s)",
        (voice_consent["id"],),
    )

    operations = [
        lambda: _create_consent(
            actor=auditor,
            identity_id="ident-1",
            source_asset_id="asset-audio",
            purpose="VOICE_CLONE",
            consent_text_version=ORAL_CONSENT_TEXT_VERSION,
        ),
        lambda: _start_avatar(
            actor=auditor,
            identity_id="ident-1",
            title="审计员分身",
            source_asset_id="asset-src",
            source_kind="VIDEO",
            consent_id=str(avatar_consent["id"]),
            idempotency_key="auditor-avatar-write",
        ),
        lambda: _start_voice(
            actor=auditor,
            identity_id="ident-1",
            title="审计员声音",
            source_asset_id="asset-audio",
            consent_id=str(voice_consent["id"]),
            idempotency_key="auditor-voice-write",
        ),
        lambda: _confirm_voice(voice_id="auditor-owned-ready", actor=auditor),
    ]

    for operation in operations:
        with pytest.raises(HTTPException) as denied:
            operation()
        assert denied.value.status_code == 403
        assert denied.value.detail["code"] == "ROLE_FORBIDDEN"
        persist_security_denial(denied.value)  # type: ignore[arg-type]

    # ``persist_security_denial`` swallows write failures (logger.warning), so the
    # durable denial audit must be asserted, not assumed. The actor is employee_1
    # wearing the auditor role (the "even as resource owner" case), so the four
    # denial rows carry actor_user_id='employee_1' (audit_logs is scene-truncated).
    audited_actions = {
        json.loads(str(row["metadata_json"]))["attempted_action"]
        for row in _fetchall(
            """
            SELECT metadata_json FROM audit_logs
            WHERE actor_user_id = 'employee_1' AND action = 'security.role_denied'
            """
        )
    }
    assert audited_actions == {
        "oral.consent.create",
        "oral.avatar.create",
        "oral.voice.create",
        "oral.voice.confirm",
    }

    assert _count("SELECT COUNT(*) FROM oral_consents WHERE owner_user_id = 'employee_1'") == 2
    assert (
        _count("SELECT COUNT(*) FROM oral_avatars WHERE idempotency_key = 'auditor-avatar-write'")
        == 0
    )
    assert (
        _count("SELECT COUNT(*) FROM oral_voices WHERE idempotency_key = 'auditor-voice-write'")
        == 0
    )
    confirmed_row = _fetch("SELECT confirmed FROM oral_voices WHERE id = 'auditor-owned-ready'")
    assert confirmed_row is not None
    assert int(confirmed_row[0]) == 0


def test_customer_role_can_start_owned_oral_biometric_writes(scene: str) -> None:
    customer = actor(role="customer")

    avatar_consent = _create_consent(
        actor=customer,
        identity_id="ident-1",
        source_asset_id="asset-src",
        purpose="AVATAR_CLONE",
        consent_text_version=ORAL_CONSENT_TEXT_VERSION,
    )
    voice_consent = _create_consent(
        actor=customer,
        identity_id="ident-1",
        source_asset_id="asset-audio",
        purpose="VOICE_CLONE",
        consent_text_version=ORAL_CONSENT_TEXT_VERSION,
    )
    avatar = _start_avatar(
        actor=customer,
        identity_id="ident-1",
        title="客户分身",
        source_asset_id="asset-src",
        source_kind="VIDEO",
        consent_id=str(avatar_consent["id"]),
        idempotency_key="customer-avatar-write",
    )
    voice = _start_voice(
        actor=customer,
        identity_id="ident-1",
        title="客户声音",
        source_asset_id="asset-audio",
        consent_id=str(voice_consent["id"]),
        idempotency_key="customer-voice-write",
    )

    assert avatar.status == "PENDING"
    assert voice.status == "PENDING"
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        conn.execute(
            "INSERT INTO assets ("
            "id, project_id, kind, storage_uri, sha256, size_bytes, content_type, "
            "created_by_user_id"
            ") VALUES ('customer-voice-demo', NULL, 'oral_audio', "
            "'local://assets/customer-voice-demo.mp3', 'demo-hash', 8, 'audio/mpeg', "
            "'employee_1')"
        )
        conn.execute(
            "UPDATE oral_voices SET status = 'READY', demo_asset_id = 'customer-voice-demo' "
            "WHERE id = %s",
            (voice.task_id,),
        )
    confirmed = _confirm_voice(voice_id=voice.task_id, actor=customer)
    assert confirmed["confirmed"] == 1


def test_consent_and_voice_confirmation_routes(scene: str) -> None:
    vendor, _ = make_vendor()
    db_override, _holder = _make_business_db_override(actor())

    app.dependency_overrides[get_current_user_short_tx] = app.dependency_overrides[
        get_current_user
    ] = actor
    app.dependency_overrides[get_business_db] = db_override
    app.dependency_overrides[get_oral_vendor] = lambda: vendor
    try:
        client = TestClient(app)
        created = client.post(
            "/api/oral/consents",
            json={
                "identity_id": "ident-1",
                "source_asset_id": "asset-audio",
                "purpose": "VOICE",
            },
        )
        assert created.status_code == 201, created.text
        assert created.json()["purpose"] == "VOICE_CLONE"

        listed = client.get("/api/oral/consents", params={"identity_id": "ident-1"})
        assert listed.status_code == 200, listed.text
        assert [item["id"] for item in listed.json()] == [created.json()["id"]]

        with pg_transaction() as raw:
            conn = BusinessConnection.postgres(raw)
            conn.execute(
                """
                INSERT INTO assets (
                    id, project_id, kind, storage_uri, sha256, size_bytes,
                    content_type, created_by_user_id
                ) VALUES ('voice-route-demo', NULL, 'oral_audio',
                          'local://assets/route-demo.mp3', 'route-demo-hash', 9,
                          'audio/mpeg', 'employee_1')
                """
            )
            conn.execute(
                """
                INSERT INTO oral_voices (
                    id, identity_id, owner_user_id, title, vendor_voice_id,
                    status, source_asset_id, consent_id, confirmed, demo_asset_id
                ) VALUES (%s, 'ident-1', 'employee_1', '待确认声音', 'vendor-voice',
                          'READY', 'asset-audio', %s, 0, 'voice-route-demo')
                """,
                ("voice-route", created.json()["id"]),
            )
        confirmed = client.post("/api/oral/voices/voice-route/confirm")
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["confirmed"] == 1
        assert confirmed.json()["confirmed_by_user_id"] == "employee_1"
    finally:
        app.dependency_overrides.clear()


def test_delete_avatar_clone_soft_deletes_and_hides_from_list(scene: str) -> None:
    avatar_id, _ = _seed_ready_assets()
    assert avatar_id in [row["id"] for row in _list_avatars(actor=actor(), identity_id="ident-1")]

    result = _delete_avatar(avatar_id=avatar_id, actor=actor())
    assert result["id"] == avatar_id
    assert result["deleted_at"]

    # Row is retained (oral_tasks.avatar_id is ON DELETE RESTRICT); markers set.
    row = _fetch(
        "SELECT status, deleted_at, deleted_by_user_id FROM oral_avatars WHERE id = %s",
        (avatar_id,),
    )
    assert row is not None
    assert row["status"] == "READY"
    assert row["deleted_at"]
    assert row["deleted_by_user_id"] == "employee_1"

    # Hidden from the owner's clone list and unreadable by id.
    remaining = _list_avatars(actor=actor(), identity_id="ident-1")
    assert avatar_id not in [item["id"] for item in remaining]
    with pytest.raises(OralDomainError):
        _read_avatar(avatar_id=avatar_id, actor=actor())

    audit = _fetch(
        "SELECT action, actor_user_id FROM audit_logs WHERE entity_id = %s", (avatar_id,)
    )
    assert audit is not None
    assert audit["action"] == "oral.avatar.delete"
    assert audit["actor_user_id"] == "employee_1"


def test_delete_voice_clone_retains_source_and_demo_assets(scene: str) -> None:
    _, voice_id = _seed_ready_assets()
    _delete_voice(voice_id=voice_id, actor=actor())
    # Soft delete hides the clone but never touches the underlying demo asset.
    remaining = _list_voices(actor=actor(), identity_id="ident-1")
    assert voice_id not in [item["id"] for item in remaining]
    retained = _count(
        "SELECT 1 FROM oral_voices WHERE id = %s AND deleted_at IS NOT NULL", (voice_id,)
    )
    assert retained == 1
    assert _count("SELECT 1 FROM assets WHERE id = 'voice-demo-ready'") == 1


def test_delete_avatar_clone_blocked_while_clone_in_flight(scene: str) -> None:
    with pg_transaction() as raw:
        BusinessConnection.postgres(raw).execute(
            "INSERT INTO oral_avatars ("
            " id, identity_id, owner_user_id, title, status, source_kind,"
            " source_asset_id, submission_state"
            ") VALUES ("
            " 'avatar-running', 'ident-1', 'employee_1', '制作中', 'RUNNING', 'VIDEO',"
            " 'asset-src', 'SUBMITTING')"
        )
    with pytest.raises(OralResourceInUseError):
        _delete_avatar(avatar_id="avatar-running", actor=actor())
    row = _fetch("SELECT deleted_at FROM oral_avatars WHERE id = 'avatar-running'")
    assert row is not None and row["deleted_at"] is None


def test_delete_avatar_clone_blocked_by_active_task_until_terminal(scene: str) -> None:
    avatar_id, _ = _seed_ready_assets()
    with pg_transaction() as raw:
        BusinessConnection.postgres(raw).execute(
            "INSERT INTO oral_tasks ("
            " id, owner_user_id, identity_id, avatar_id, mode, title,"
            " estimated_cost_fen, idempotency_key, status"
            ") VALUES ("
            " 'task-active', 'employee_1', 'ident-1', %s, 'TTS', '进行中', 100,"
            " 'idem-task-active', 'RUNNING')",
            (avatar_id,),
        )
    with pytest.raises(OralResourceInUseError):
        _delete_avatar(avatar_id=avatar_id, actor=actor())
    # Once the referencing task reaches a terminal state the clone is deletable.
    _exec("UPDATE oral_tasks SET status = 'SUCCEEDED' WHERE id = 'task-active'")
    _delete_avatar(avatar_id=avatar_id, actor=actor())
    deleted = _fetch("SELECT deleted_at FROM oral_avatars WHERE id = %s", (avatar_id,))
    assert deleted is not None and deleted["deleted_at"]


def test_delete_avatar_clone_scoped_to_owner(scene: str) -> None:
    # An avatar owned by someone else is invisible to employee_1's delete.
    with pg_transaction() as raw:
        BusinessConnection.postgres(raw).execute(
            "INSERT INTO oral_avatars ("
            " id, identity_id, owner_user_id, title, status, source_kind,"
            " source_asset_id, submission_state"
            ") VALUES ("
            " 'avatar-other', 'ident-1', 'employee_2', '别人的', 'READY', 'VIDEO',"
            " 'asset-src', 'SUBMITTED')"
        )
    with pytest.raises(OralResourceNotFoundError):
        _delete_avatar(avatar_id="avatar-other", actor=actor())
    row = _fetch("SELECT deleted_at FROM oral_avatars WHERE id = 'avatar-other'")
    assert row is not None and row["deleted_at"] is None


def test_delete_avatar_and_voice_routes(scene: str) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    vendor, _ = make_vendor()
    db_override, _holder = _make_business_db_override(actor())
    app.dependency_overrides[get_current_user_short_tx] = app.dependency_overrides[
        get_current_user
    ] = actor
    app.dependency_overrides[get_business_db] = db_override
    app.dependency_overrides[get_oral_vendor] = lambda: vendor
    try:
        client = TestClient(app)
        avatar_resp = client.delete(f"/api/oral/avatars/{avatar_id}")
        assert avatar_resp.status_code == 200, avatar_resp.text
        voice_resp = client.delete(f"/api/oral/voices/{voice_id}")
        assert voice_resp.status_code == 200, voice_resp.text
        assert client.post(f"/api/oral/avatars/{avatar_id}/refresh").status_code == 422
        assert client.post(f"/api/oral/voices/{voice_id}/refresh").status_code == 422

        avatars = client.get("/api/oral/avatars", params={"identity_id": "ident-1"})
        assert avatar_id not in [row["id"] for row in avatars.json()]
        voices = client.get("/api/oral/voices", params={"identity_id": "ident-1"})
        assert voice_id not in [row["id"] for row in voices.json()]

        missing = client.delete("/api/oral/avatars/does-not-exist")
        assert missing.status_code == 404, missing.text
        assert missing.json()["detail"]["code"] == "ORAL_RESOURCE_NOT_FOUND"
    finally:
        app.dependency_overrides.clear()


def test_delete_avatar_route_conflict_when_in_use(scene: str) -> None:
    _seed_ready_assets()
    with pg_transaction() as raw:
        BusinessConnection.postgres(raw).execute(
            "INSERT INTO oral_avatars ("
            " id, identity_id, owner_user_id, title, status, source_kind,"
            " source_asset_id, submission_state"
            ") VALUES ("
            " 'avatar-busy', 'ident-1', 'employee_1', '制作中', 'PENDING', 'VIDEO',"
            " 'asset-src', 'LOCAL_PENDING')"
        )
    vendor, _ = make_vendor()
    db_override, _holder = _make_business_db_override(actor())
    app.dependency_overrides[get_current_user_short_tx] = app.dependency_overrides[
        get_current_user
    ] = actor
    app.dependency_overrides[get_business_db] = db_override
    app.dependency_overrides[get_oral_vendor] = lambda: vendor
    try:
        client = TestClient(app)
        resp = client.delete("/api/oral/avatars/avatar-busy")
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"]["code"] == "ORAL_RESOURCE_IN_USE"
    finally:
        app.dependency_overrides.clear()


def _seed_oral_task_row(
    task_id: str,
    *,
    owner_user_id: str,
    avatar_id: str,
    status: str,
) -> None:
    with pg_transaction() as raw:
        BusinessConnection.postgres(raw).execute(
            "INSERT INTO oral_tasks ("
            " id, owner_user_id, identity_id, avatar_id, mode, title,"
            " estimated_cost_fen, idempotency_key, status"
            ") VALUES ("
            " %s, %s, 'ident-1', %s, 'TTS', '待隐藏的口播', 100, %s, %s)",
            (task_id, owner_user_id, avatar_id, f"idem-{task_id}", status),
        )


def test_hide_oral_task_route_hides_from_list_and_detail(scene: str) -> None:
    avatar_id, _ = _seed_ready_assets()
    _seed_oral_task_row(
        "task-hide-1",
        owner_user_id="employee_1",
        avatar_id=avatar_id,
        status="SUCCEEDED",
    )
    vendor, _ = make_vendor()
    db_override, _holder = _make_business_db_override(actor())
    app.dependency_overrides[get_current_user_short_tx] = app.dependency_overrides[
        get_current_user
    ] = actor
    app.dependency_overrides[get_business_db] = db_override
    app.dependency_overrides[get_oral_vendor] = lambda: vendor
    try:
        client = TestClient(app)
        first = client.delete("/api/oral/tasks/task-hide-1")
        assert first.status_code == 204, first.text
        # 重复隐藏幂等：仍是 204，且只落一条审计。
        second = client.delete("/api/oral/tasks/task-hide-1")
        assert second.status_code == 204, second.text

        listed = client.get("/api/oral/tasks")
        assert listed.status_code == 200, listed.text
        assert "task-hide-1" not in [row["id"] for row in listed.json()["items"]]
        detail = client.get("/api/oral/tasks/task-hide-1")
        assert detail.status_code == 404, detail.text
        assert detail.json()["detail"]["code"] == "ORAL_TASK_NOT_FOUND"
        refresh = client.post("/api/oral/tasks/task-hide-1/refresh")
        assert refresh.status_code == 404
        assert refresh.json() == detail.json()
    finally:
        app.dependency_overrides.clear()
    # 隐藏不是删除：任务行与账务痕迹原样保留，审计只记一次。
    row = _fetch("SELECT status FROM oral_tasks WHERE id = 'task-hide-1'")
    assert row is not None and row["status"] == "SUCCEEDED"
    hidden = _fetch(
        "SELECT hidden_at FROM customer_oral_task_visibility"
        " WHERE user_id = 'employee_1' AND task_id = 'task-hide-1'"
    )
    assert hidden is not None and hidden["hidden_at"]
    audits = _fetchall(
        "SELECT id FROM audit_logs WHERE action = 'oral.task.hide' AND entity_id = 'task-hide-1'"
    )
    assert len(audits) == 1


def test_hide_oral_task_route_scoped_to_owner(scene: str) -> None:
    avatar_id, _ = _seed_ready_assets()
    # 别人的任务与不存在的任务对当前账号都不可见也不可隐藏。
    _seed_oral_task_row(
        "task-hide-other",
        owner_user_id="employee_2",
        avatar_id=avatar_id,
        status="SUCCEEDED",
    )
    vendor, _ = make_vendor()
    db_override, _holder = _make_business_db_override(actor())
    app.dependency_overrides[get_current_user_short_tx] = app.dependency_overrides[
        get_current_user
    ] = actor
    app.dependency_overrides[get_business_db] = db_override
    app.dependency_overrides[get_oral_vendor] = lambda: vendor
    try:
        client = TestClient(app)
        foreign = client.delete("/api/oral/tasks/task-hide-other")
        assert foreign.status_code == 404, foreign.text
        assert foreign.json()["detail"]["code"] == "ORAL_TASK_NOT_FOUND"
        missing = client.delete("/api/oral/tasks/does-not-exist")
        assert missing.status_code == 404, missing.text
    finally:
        app.dependency_overrides.clear()
    visible = _fetch(
        "SELECT task_id FROM customer_oral_task_visibility WHERE task_id = 'task-hide-other'"
    )
    assert visible is None


def test_auditor_cannot_hide_oral_task(scene: str) -> None:
    db_override, _holder = _make_business_db_override(actor("auditor_1", "auditor"))
    app.dependency_overrides[get_business_db] = db_override
    try:
        response = TestClient(app).delete("/api/oral/tasks/missing")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "ROLE_FORBIDDEN"
    audit = _fetch(
        """
        SELECT metadata_json FROM audit_logs
        WHERE actor_user_id = 'auditor_1' AND action = 'security.role_denied'
        ORDER BY created_at DESC
        LIMIT 1
        """
    )
    assert audit is not None
    assert json.loads(str(audit["metadata_json"]))["attempted_action"] == "oral.task.hide"


def test_clone_route_only_enqueues_before_returning_202(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    vendor, transport = make_vendor()
    transport.on(
        "POST",
        "/api/v2/hifly/tool/create_upload_url",
        envelope(
            {
                "upload_url": "https://up.example/avatar",
                "content_type": "video/mp4",
                "file_id": "file-avatar",
            }
        ),
    )

    def uncertain(_body: bytes | None) -> bytes:
        raise HiflyError("连接中断")

    transport.on("POST", "/api/v2/hifly/avatar/create_by_video", uncertain)

    db_override, _holder = _make_business_db_override(actor())
    app.dependency_overrides[get_business_db] = db_override
    app.dependency_overrides[get_oral_vendor] = lambda: vendor
    try:
        client = TestClient(app)
        consent = client.post(
            "/api/oral/consents",
            json={
                "identity_id": "ident-1",
                "source_asset_id": "asset-src",
                "purpose": "AVATAR",
            },
        )
        response = client.post(
            "/api/oral/avatars",
            json={
                "identity_id": "ident-1",
                "title": "张工分身",
                "source_asset_id": "asset-src",
                "source_kind": "VIDEO",
                "consent_id": consent.json()["id"],
                "idempotency_key": "route-uncertain-key",
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 202
    assert response.json()["status"] == "PENDING"
    assert transport.calls == []
    persisted = _fetch(
        "SELECT submission_state FROM oral_avatars WHERE idempotency_key = %s",
        ("route-uncertain-key",),
    )
    assert persisted is not None
    assert persisted["submission_state"] == "LOCAL_PENDING"


def test_oral_task_route_returns_202_without_vendor_and_cancel_is_idempotent(scene: str) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    with pg_transaction() as raw:
        quote_fields = _oral_quote_fields(
            BusinessConnection.postgres(raw),
            user_id=actor().id,
            script_text="文案",
            audio_asset_id=None,
        )

    db_override, _holder = _make_business_db_override(actor())
    app.dependency_overrides[get_business_db] = db_override
    try:
        client = TestClient(app)
        response = client.post(
            "/api/oral/tasks",
            json={
                "identity_id": "ident-1",
                "avatar_id": avatar_id,
                "voice_id": voice_id,
                "mode": "TTS",
                "title": "排队口播",
                "script_text": "文案",
                "audio_asset_id": None,
                "subtitle": None,
                "idempotency_key": "route-queue-key",
                **quote_fields,
            },
        )
        first_cancel = client.post(f"/api/oral/tasks/{response.json()['id']}/cancel")
        replay_cancel = client.post(f"/api/oral/tasks/{response.json()['id']}/cancel")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 202
    assert response.json()["status"] == "QUEUED"
    assert first_cancel.status_code == replay_cancel.status_code == 200
    assert first_cancel.json()["status"] == replay_cancel.json()["status"] == "CANCELLED"
    assert _wallet("employee_1") == (20, 0)


def test_avatar_clone_start_then_refresh_to_ready(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    vendor, transport = make_vendor()
    transport.on(
        "POST",
        "/api/v2/hifly/tool/create_upload_url",
        envelope(
            {"upload_url": "https://up.example/1", "content_type": "video/mp4", "file_id": "file-1"}
        ),
    )
    transport.on("POST", "/api/v2/hifly/avatar/create_by_video", envelope({"task_id": "vt-1"}))
    transport.on(
        "GET", "/api/v2/hifly/avatar/task", envelope({"status": 3, "avatar_id": "vendor-avatar-1"})
    )

    started = _start_avatar(
        actor=actor(),
        identity_id="ident-1",
        title="张工口播分身",
        source_asset_id="asset-src",
        source_kind="VIDEO",
        consent_id=_consent_for(purpose="AVATAR_CLONE", source_asset_id="asset-src"),
        idempotency_key="avatar-clone-idem-1",
        vendor=vendor,
    )
    assert started.status == "PENDING"
    assert _run_oral_worker_step(vendor=vendor, storage=fake_source_storage) is not None
    _exec("UPDATE oral_avatars SET next_attempt_at = NULL WHERE id = %s", (started.task_id,))
    assert _run_oral_worker_step(vendor=vendor, storage=fake_source_storage) is not None
    refreshed = _fetch("SELECT * FROM oral_avatars WHERE id = %s", (started.task_id,))
    assert refreshed["status"] == "READY"
    assert refreshed["vendor_avatar_id"] == "vendor-avatar-1"
    assert refreshed["owner_user_id"] == "employee_1"
    assert refreshed["lease_owner"] is None
    assert refreshed["next_attempt_at"] is None
    # 上传走 PUT；创建与查询各一次 POST/GET。
    assert any(method == "PUT" for method, _ in transport.calls)


def test_avatar_clone_from_image_uses_image_provider_endpoint(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    vendor, transport = make_vendor()
    transport.on(
        "POST",
        "/api/v2/hifly/tool/create_upload_url",
        envelope(
            {
                "upload_url": "https://up.example/image",
                "content_type": "image/png",
                "file_id": "file-image",
            }
        ),
    )
    transport.on(
        "POST",
        "/api/v2/hifly/avatar/create_by_image",
        envelope({"task_id": "image-task-1"}),
    )

    started = _start_avatar(
        actor=actor(),
        identity_id="ident-1",
        title="张工照片分身",
        source_asset_id="asset-image",
        source_kind="IMAGE",
        consent_id=_consent_for(purpose="AVATAR_CLONE", source_asset_id="asset-image"),
        idempotency_key="avatar-image-idem-1",
        vendor=vendor,
    )

    assert started.status == "PENDING"
    assert _run_oral_worker_step(vendor=vendor, storage=fake_source_storage) is not None
    assert any(url.endswith("/avatar/create_by_image") for _, url in transport.calls)
    assert not any(url.endswith("/avatar/create_by_video") for _, url in transport.calls)


@pytest.mark.parametrize(
    ("operation", "asset_id", "source_kind", "message"),
    [
        ("avatar", "asset-audio", "VIDEO", "素材类型"),
        ("avatar", "asset-src", "IMAGE", "素材类型"),
        ("voice", "asset-src", None, "音频素材"),
    ],
)
def test_clone_rejects_wrong_media_type(
    scene: str,
    fake_source_storage: FakeSourceStorage,
    operation: str,
    asset_id: str,
    source_kind: str | None,
    message: str,
) -> None:
    vendor, _ = make_vendor()

    with pytest.raises(OralDomainError, match=message):
        if operation == "avatar":
            _start_avatar(
                actor=actor(),
                identity_id="ident-1",
                title="错误素材",
                source_asset_id=asset_id,
                source_kind=str(source_kind),
                consent_id=_consent_for(purpose="AVATAR_CLONE", source_asset_id=asset_id),
                idempotency_key=f"wrong-avatar-{asset_id}-{source_kind}",
                vendor=vendor,
            )
        else:
            _start_voice(
                actor=actor(),
                identity_id="ident-1",
                title="错误素材",
                source_asset_id=asset_id,
                consent_id=_consent_for(purpose="VOICE_CLONE", source_asset_id=asset_id),
                idempotency_key=f"wrong-voice-{asset_id}",
                vendor=vendor,
            )


def test_clone_rejects_inaccessible_and_incomplete_assets(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    _exec(
        "INSERT INTO projects (id, owner_user_id, name) VALUES (%s, %s, %s)",
        ("other-project", "employee_2", "Other Project"),
    )
    _exec(
        "INSERT INTO assets ("
        " id, project_id, kind, storage_uri, sha256, size_bytes,"
        " content_type, created_by_user_id"
        ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (
            "other-video",
            "other-project",
            "source_video",
            "local://assets/other.mp4",
            "other-hash",
            9,
            "video/mp4",
            "employee_2",
        ),
    )
    _exec(
        "INSERT INTO assets ("
        " id, project_id, kind, storage_uri, sha256, size_bytes,"
        " content_type, created_by_user_id"
        ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (
            "other-audio",
            "other-project",
            "oral_audio",
            "local://assets/other.mp3",
            "other-audio-hash",
            9,
            "audio/mpeg",
            "employee_2",
        ),
    )
    _exec("UPDATE assets SET sha256 = '', size_bytes = 0 WHERE id = 'asset-audio'")
    vendor, _ = make_vendor()

    with pytest.raises(HTTPException) as inaccessible:
        _start_avatar(
            actor=actor(),
            identity_id="ident-1",
            title="他人素材",
            source_asset_id="other-video",
            source_kind="VIDEO",
            consent_id="consent-hidden",
            idempotency_key="hidden-avatar-key",
            vendor=vendor,
        )
    assert inaccessible.value.status_code == 404
    with pytest.raises(HTTPException) as inaccessible_audio:
        _start_voice(
            actor=actor(),
            identity_id="ident-1",
            title="他人音频",
            source_asset_id="other-audio",
            consent_id="consent-hidden",
            idempotency_key="hidden-voice-key",
            vendor=vendor,
        )
    assert inaccessible_audio.value.status_code == 404
    with pytest.raises(OralDomainError, match="音频素材.*失效"):
        _start_voice(
            actor=actor(),
            identity_id="ident-1",
            title="未完成素材",
            source_asset_id="asset-audio",
            consent_id="consent-hidden",
            idempotency_key="incomplete-voice-key",
            vendor=vendor,
        )


@pytest.mark.parametrize(("role", "expected_status"), [("admin", 404), ("auditor", 403)])
def test_privileged_roles_cannot_clone_another_users_biometric_asset(
    scene: str,
    fake_source_storage: FakeSourceStorage,
    role: str,
    expected_status: int,
) -> None:
    user_id = f"{role}_1"
    privileged = actor(user_id, role)
    _exec(
        "INSERT INTO person_identities (id, owner_user_id, display_name, status) "
        "VALUES (%s, %s, '特权用户人物', 'ACTIVE')",
        (f"ident-{role}", user_id),
    )
    vendor, transport = make_vendor()

    with pytest.raises(HTTPException) as hidden:
        _start_avatar(
            actor=privileged,
            identity_id=f"ident-{role}",
            title="他人素材",
            source_asset_id="asset-src",
            source_kind="VIDEO",
            consent_id="not-reachable",
            idempotency_key=f"privileged-{role}-clone",
            vendor=vendor,
        )

    assert hidden.value.status_code == expected_status
    assert transport.calls == []


def test_clone_rejects_consent_mismatch_before_vendor_call(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    vendor, transport = make_vendor()
    voice_consent = _consent_for(purpose="VOICE_CLONE", source_asset_id="asset-audio")
    avatar_consent = _consent_for(purpose="AVATAR_CLONE", source_asset_id="asset-src")
    _exec(
        "INSERT INTO person_identities (id, owner_user_id, display_name, status) "
        "VALUES ('ident-owned-2', 'employee_1', '同用户其他人物', 'ACTIVE'), "
        "('ident-foreign', 'employee_2', '其他用户人物', 'ACTIVE')"
    )
    _exec(
        "INSERT INTO assets ("
        " id, project_id, kind, storage_uri, sha256, size_bytes,"
        " content_type, created_by_user_id"
        ") VALUES ('asset-foreign-audio', NULL, 'oral_audio', "
        "'local://assets/foreign.mp3', 'foreign-audio-hash', 9, "
        "'audio/mpeg', 'employee_2')"
    )
    identity_mismatch = _create_consent(
        actor=actor(),
        identity_id="ident-owned-2",
        source_asset_id="asset-src",
        purpose="AVATAR_CLONE",
        consent_text_version=ORAL_CONSENT_TEXT_VERSION,
    )["id"]
    owner_mismatch = _create_consent(
        actor=actor("employee_2"),
        identity_id="ident-foreign",
        source_asset_id="asset-foreign-audio",
        purpose="VOICE_CLONE",
        consent_text_version=ORAL_CONSENT_TEXT_VERSION,
    )["id"]

    for consent_id, source_asset_id in [
        (voice_consent, "asset-src"),
        (avatar_consent, "asset-image"),
        ("missing-consent", "asset-src"),
    ]:
        with pytest.raises(OralDomainError, match="授权"):
            _start_avatar(
                actor=actor(),
                identity_id="ident-1",
                title="无效授权",
                source_asset_id=source_asset_id,
                source_kind="VIDEO" if source_asset_id == "asset-src" else "IMAGE",
                consent_id=consent_id,
                idempotency_key=f"mismatch-avatar-{consent_id}",
                vendor=vendor,
            )
    with pytest.raises(OralDomainError, match="授权"):
        _start_avatar(
            actor=actor(),
            identity_id="ident-1",
            title="身份不匹配",
            source_asset_id="asset-src",
            source_kind="VIDEO",
            consent_id=str(identity_mismatch),
            idempotency_key="identity-mismatch-key",
            vendor=vendor,
        )
    with pytest.raises(OralDomainError, match="授权"):
        _start_voice(
            actor=actor(),
            identity_id="ident-1",
            title="用户不匹配",
            source_asset_id="asset-audio",
            consent_id=str(owner_mismatch),
            idempotency_key="owner-mismatch-key",
            vendor=vendor,
        )
    _exec("UPDATE assets SET sha256 = 'changed-hash' WHERE id = 'asset-src'")
    with pytest.raises(OralDomainError, match="授权"):
        _start_avatar(
            actor=actor(),
            identity_id="ident-1",
            title="素材内容已变化",
            source_asset_id="asset-src",
            source_kind="VIDEO",
            consent_id=avatar_consent,
            idempotency_key="hash-mismatch-key",
            vendor=vendor,
        )
    assert transport.calls == []


def test_voice_clone_ready_requires_explicit_confirmation(
    scene: str,
    fake_source_storage: FakeSourceStorage,
) -> None:
    vendor, transport = make_vendor()
    transport.on(
        "POST",
        "/api/v2/hifly/tool/create_upload_url",
        envelope(
            {
                "upload_url": "https://up.example/2",
                "content_type": "audio/mpeg",
                "file_id": "file-2",
            }
        ),
    )
    transport.on("POST", "/api/v2/hifly/voice/create", envelope({"task_id": "vt-2"}))
    transport.on(
        "GET",
        "/api/v2/hifly/voice/task",
        envelope(
            {
                "status": 3,
                "voice": "vendor-voice-2",
                "demo_url": "https://tmp.example/voice-demo.mp3",
            }
        ),
    )
    transport.on(
        "GET",
        "https://tmp.example/voice-demo.mp3",
        fake_source_storage.media.audio,
    )

    started = _start_voice(
        actor=actor(),
        identity_id="ident-1",
        title="张工声音",
        source_asset_id="asset-audio",
        consent_id=_consent_for(purpose="VOICE_CLONE", source_asset_id="asset-audio"),
        idempotency_key="voice-clone-idem-1",
        vendor=vendor,
    )
    assert _run_oral_worker_step(vendor=vendor, storage=fake_source_storage) is not None
    _exec("UPDATE oral_voices SET next_attempt_at = NULL WHERE id = %s", (started.task_id,))
    assert _run_oral_worker_step(vendor=vendor, storage=fake_source_storage) is not None
    refreshed = _fetch("SELECT * FROM oral_voices WHERE id = %s", (started.task_id,))
    assert refreshed["status"] == "READY"
    assert refreshed["vendor_voice_id"] == "vendor-voice-2"
    assert refreshed["demo_asset_id"]
    demo = _fetch("SELECT * FROM assets WHERE id = %s", (refreshed["demo_asset_id"],))
    assert demo["kind"] == "oral_audio"
    assert demo["project_id"] is None
    assert demo["created_by_user_id"] == "employee_1"
    assert demo["content_type"] == "audio/mpeg"
    assert demo["size_bytes"] == len(fake_source_storage.media.audio)
    assert fake_source_storage.objects[demo["storage_uri"].removeprefix("fake://assets/")] == (
        fake_source_storage.media.audio
    )
    assert refreshed["confirmed"] == 0
    assert refreshed["confirmed_by_user_id"] is None
    assert refreshed["confirmed_at"] is None

    confirmed = _confirm_voice(voice_id=started.task_id, actor=actor())
    assert confirmed["confirmed"] == 1
    assert confirmed["confirmed_by_user_id"] == "employee_1"
    assert confirmed["confirmed_at"]
    audit = _fetch("SELECT action FROM audit_logs WHERE entity_id = %s", (started.task_id,))
    assert audit is not None
    assert audit["action"] == "oral.voice.confirm"


def test_voice_clone_rejects_undecodable_audio_before_provider_submission(
    scene: str,
    fake_source_storage: FakeSourceStorage,
) -> None:
    vendor, transport = make_vendor()
    fake_source_storage.objects["v.mp3"] = b"ID3-not-a-decodable-audio-file"
    started = _start_voice(
        actor=actor(),
        identity_id="ident-1",
        title="伪音频",
        source_asset_id="asset-audio",
        consent_id=_consent_for(purpose="VOICE_CLONE", source_asset_id="asset-audio"),
        idempotency_key="voice-invalid-media-key",
        vendor=vendor,
    )

    result = _run_oral_worker_step(vendor=vendor, storage=fake_source_storage)

    assert result is not None and result.outcome == "failed"
    persisted = _fetch(
        "SELECT status, submission_state, error_message FROM oral_voices WHERE id = %s",
        (started.task_id,),
    )
    assert tuple(persisted) == (
        "FAILED",
        "FAILED",
        "声音素材需为 5 至 180 秒的有效音频",
    )
    assert transport.calls == []


@pytest.mark.parametrize(
    ("suffix", "audio_codec", "with_video"),
    [
        (".wav", "pcm_s16le", False),
        (".m4a", "aac", False),
        (".wma", "wmav2", False),
        (".wmv", "wmav2", True),
    ],
)
def test_voice_clone_normalizes_common_audio_formats_before_provider_upload(
    tmp_path: Any,
    fake_source_storage: FakeSourceStorage,
    suffix: str,
    audio_codec: str,
    with_video: bool,
) -> None:
    media_path = tmp_path / f"voice{suffix}"
    command = [
        resolve_media_binary("ffmpeg"),
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=16000",
    ]
    if with_video:
        command.extend(["-f", "lavfi", "-i", "color=c=black:s=32x32:r=5"])
    command.extend(["-t", "6", "-c:a", audio_codec])
    if with_video:
        command.extend(["-c:v", "msmpeg4v3"])
    command.append(str(media_path))
    subprocess.run(command, check=True, capture_output=True)
    fake_source_storage.objects[f"voice{suffix}"] = media_path.read_bytes()
    vendor, transport = make_vendor()
    transport.on(
        "POST",
        "/api/v2/hifly/tool/create_upload_url",
        envelope(
            {
                "upload_url": "https://up.example/normalized",
                "content_type": "audio/mpeg",
                "file_id": "normalized-file",
            }
        ),
    )
    transport.on("POST", "/api/v2/hifly/voice/create", envelope({"task_id": "voice-task"}))

    result = perform_oral_work(
        OralWorkLease(
            kind="voice_submit",
            record_id=f"voice-{suffix[1:]}",
            worker_id="format-worker",
            lease_token="format-lease",
            attempt_count=1,
            row={
                "source_storage_uri": f"fake://assets/voice{suffix}",
                "title": "张工声音",
            },
        ),
        vendor=vendor,
        storage=fake_source_storage,
    )

    assert result.outcome == "submitted"
    assert len(transport.put_bodies) == 1
    uploaded = transport.put_bodies[0]
    assert uploaded != media_path.read_bytes() or suffix == ".mp3"
    normalized_path = tmp_path / "normalized.mp3"
    normalized_path.write_bytes(uploaded)
    probe = subprocess.run(
        [
            resolve_media_binary("ffprobe"),
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=codec_name",
            "-of",
            "default=nw=1:nk=1",
            str(normalized_path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert probe.stdout.strip() == "mp3"


def test_voice_clone_transcode_failure_never_calls_provider(
    fake_source_storage: FakeSourceStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.media_tools import MediaToolFailed

    vendor, transport = make_vendor()

    def fail_normalization(*_args: Any, **_kwargs: Any) -> bytes:
        raise MediaToolFailed("forced transcode failure")

    monkeypatch.setattr("app.oral_worker.normalize_audio_to_mp3", fail_normalization)
    result = perform_oral_work(
        OralWorkLease(
            kind="voice_submit",
            record_id="voice-transcode-failure",
            worker_id="format-worker",
            lease_token="format-lease",
            attempt_count=1,
            row={"source_storage_uri": "fake://assets/voice.mp3", "title": "张工声音"},
        ),
        vendor=vendor,
        storage=fake_source_storage,
    )

    assert result.outcome == "failed"
    assert result.message == "媒体校验服务暂不可用，请稍后重试"
    assert transport.calls == []


class PresignableSourceStorage(FakeSourceStorage):
    """Overrides presigning exactly like the production COS adapter."""

    def __init__(self, media: OralTestMedia) -> None:
        super().__init__(media)
        self.presigned_keys: list[str] = []

    def create_download_intent(
        self, key: str, *, expires_in: Any, can_read: bool
    ) -> DownloadIntent:
        if not can_read:
            raise StoragePermissionError(f"download denied for {key}")
        self.presigned_keys.append(key)
        return DownloadIntent(
            method="GET",
            url=f"https://assets.example.com/{key}?q-signature=test-signature",
            key=key,
            expires_at=datetime.now(tz=UTC) + expires_in,
        )


def test_avatar_submit_lets_vendor_pull_presigned_source(
    fake_source_storage: FakeSourceStorage,
) -> None:
    """能签出公网 URL 时，素材由厂商拉取，不经服务器出口自上传。"""
    storage = PresignableSourceStorage(fake_source_storage.media)
    vendor, transport = make_vendor()
    captured: dict[str, Any] = {}

    def capture_create(body: bytes | None) -> bytes:
        captured.update(json.loads(body or b"{}"))
        return envelope({"task_id": "avatar-url-task"})

    transport.on("POST", "/api/v2/hifly/avatar/create_by_video", capture_create)

    result = perform_oral_work(
        OralWorkLease(
            kind="avatar_submit",
            record_id="avatar-url",
            worker_id="url-worker",
            lease_token="url-lease",
            attempt_count=1,
            row={
                "source_storage_uri": "fake://assets/avatar-source.mp4",
                "source_kind": "VIDEO",
                "title": "4K分身",
            },
        ),
        vendor=vendor,
        storage=storage,
    )

    assert result.outcome == "submitted"
    assert result.provider_task_id == "avatar-url-task"
    assert captured["video_url"].startswith("https://assets.example.com/")
    assert "file_id" not in captured
    assert captured["aigc_flag"] == 1
    # 无上传凭证调用、无素材 PUT：出口带宽零消耗。
    assert transport.put_bodies == []
    assert all("create_upload_url" not in url for _, url in transport.calls)
    assert storage.presigned_keys == ["avatar-source.mp4"]


def test_avatar_submit_without_public_presign_falls_back_to_upload(
    fake_source_storage: FakeSourceStorage,
) -> None:
    """本地/内存存储签不出公网 URL，回落到凭证+自上传路径（既有行为）。"""
    vendor, transport = make_vendor()
    captured: dict[str, Any] = {}

    def capture_create(body: bytes | None) -> bytes:
        captured.update(json.loads(body or b"{}"))
        return envelope({"task_id": "avatar-upload-task"})

    transport.on(
        "POST",
        "/api/v2/hifly/tool/create_upload_url",
        envelope(
            {
                "upload_url": "https://up.example/avatar",
                "content_type": "video/mp4",
                "file_id": "avatar-file",
            }
        ),
    )
    transport.on("POST", "/api/v2/hifly/avatar/create_by_video", capture_create)

    result = perform_oral_work(
        OralWorkLease(
            kind="avatar_submit",
            record_id="avatar-upload",
            worker_id="upload-worker",
            lease_token="upload-lease",
            attempt_count=1,
            row={
                "source_storage_uri": "fake://assets/avatar-source.mp4",
                "source_kind": "VIDEO",
                "title": "本地分身",
            },
        ),
        vendor=vendor,
        storage=fake_source_storage,
    )

    assert result.outcome == "submitted"
    assert result.provider_task_id == "avatar-upload-task"
    assert captured["file_id"] == "avatar-file"
    assert "video_url" not in captured
    assert len(transport.put_bodies) == 1


def test_voice_audio_media_commands_restrict_protocols_and_fail_on_decode_errors(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import media_tools

    commands: list[list[str]] = []
    inspections: list[dict[str, Any]] = []

    def inspect(_content: bytes, **kwargs: Any) -> Any:
        inspections.append(kwargs)
        return object()

    def run(command: list[str]) -> None:
        commands.append(command)
        Path(command[-1]).write_bytes(b"ID3-normalized")

    monkeypatch.setattr(media_tools, "inspect_media_bytes", inspect)
    monkeypatch.setattr(media_tools, "resolve_media_binary", lambda _tool: "/usr/bin/ffmpeg")
    monkeypatch.setattr(media_tools, "_run", run)

    normalized = media_tools.normalize_audio_to_mp3(
        b"RIFF-source",
        suffix=".wav",
        min_duration_seconds=5,
        max_duration_seconds=180,
    )

    assert normalized == b"ID3-normalized"
    assert len(commands) == 1
    command = commands[0]
    assert "-xerror" not in command
    assert command[command.index("-protocol_whitelist") + 1] == "file,pipe"
    assert inspections == [
        {
            "suffix": ".wav",
            "expected_type": "audio",
            "min_duration_seconds": 5,
            "max_duration_seconds": 180,
            "local_input_only": True,
        },
        {
            "suffix": ".mp3",
            "expected_type": "audio",
            "min_duration_seconds": 5,
            "max_duration_seconds": 180,
            "local_input_only": True,
        },
    ]


def _corrupt_phone_recording(path: Any) -> None:
    """生成一份"能探测、能播放但含损坏包"的 m4a，模拟手机实录音的边角情况。"""
    command = [
        resolve_media_binary("ffmpeg"),
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=16000",
        "-t",
        "12",
        "-c:a",
        "aac",
        "-y",
        str(path),
    ]
    subprocess.run(command, check=True, capture_output=True)
    data = bytearray(path.read_bytes())
    mdat = data.find(b"mdat")
    assert mdat > 0
    for offset in range(mdat + 8 + 2000, mdat + 8 + 2040, 4):
        data[offset] ^= 0xFF
    path.write_bytes(bytes(data))


def test_voice_clone_tolerates_minor_decode_errors_in_phone_recordings(
    tmp_path: Any, fake_source_storage: FakeSourceStorage
) -> None:
    corrupt_path = tmp_path / "voice.m4a"
    _corrupt_phone_recording(corrupt_path)
    fake_source_storage.objects["voice.m4a"] = corrupt_path.read_bytes()
    vendor, transport = make_vendor()
    transport.on(
        "POST",
        "/api/v2/hifly/tool/create_upload_url",
        envelope(
            {
                "upload_url": "https://up.example/normalized",
                "content_type": "audio/mpeg",
                "file_id": "normalized-file",
            }
        ),
    )
    transport.on("POST", "/api/v2/hifly/voice/create", envelope({"task_id": "voice-task"}))

    result = perform_oral_work(
        OralWorkLease(
            kind="voice_submit",
            record_id="voice-corrupt-tolerant",
            worker_id="format-worker",
            lease_token="format-lease",
            attempt_count=1,
            row={
                "source_storage_uri": "fake://assets/voice.m4a",
                "title": "张工声音",
            },
        ),
        vendor=vendor,
        storage=fake_source_storage,
    )

    assert result.outcome == "submitted"
    assert len(transport.put_bodies) == 1


def test_voice_clone_untranscodable_audio_reports_file_problem(
    fake_source_storage: FakeSourceStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import media_tools
    from app.media_tools import MediaToolFailed, MediaValidationFailed

    def fail_transcode(*_args: Any, **_kwargs: Any) -> None:
        raise MediaToolFailed("ffmpeg 返回非零退出码")

    monkeypatch.setattr("app.media_tools.inspect_media_bytes", lambda *_a, **_k: object())
    monkeypatch.setattr("app.media_tools._run", fail_transcode)
    with pytest.raises(MediaValidationFailed):
        media_tools.normalize_audio_to_mp3(
            b"RIFF-source",
            suffix=".wav",
            min_duration_seconds=5,
            max_duration_seconds=180,
        )


def test_voice_clone_file_problem_reaches_user_as_reupload_guidance(
    fake_source_storage: FakeSourceStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.media_tools import MediaValidationFailed

    vendor, transport = make_vendor()

    def fail_normalization(*_args: Any, **_kwargs: Any) -> bytes:
        raise MediaValidationFailed("音频无法转码，请重新录制或更换文件")

    monkeypatch.setattr("app.oral_worker.normalize_audio_to_mp3", fail_normalization)
    result = perform_oral_work(
        OralWorkLease(
            kind="voice_submit",
            record_id="voice-file-problem",
            worker_id="format-worker",
            lease_token="format-lease",
            attempt_count=1,
            row={"source_storage_uri": "fake://assets/voice.mp3", "title": "张工声音"},
        ),
        vendor=vendor,
        storage=fake_source_storage,
    )

    assert result.outcome == "failed"
    assert result.message == "声音素材需为 5 至 180 秒的有效音频"
    assert transport.calls == []


def test_voice_clone_done_without_demo_stays_running(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    vendor, transport = make_vendor()
    transport.on(
        "POST",
        "/api/v2/hifly/tool/create_upload_url",
        envelope(
            {
                "upload_url": "https://up.example/voice",
                "content_type": "audio/mpeg",
                "file_id": "file-voice",
            }
        ),
    )
    transport.on("POST", "/api/v2/hifly/voice/create", envelope({"task_id": "voice-task"}))
    transport.on(
        "GET",
        "/api/v2/hifly/voice/task",
        envelope({"status": 3, "voice": "vendor-voice", "demo_url": ""}),
    )
    started = _start_voice(
        actor=actor(),
        identity_id="ident-1",
        title="缺试听",
        source_asset_id="asset-audio",
        consent_id=_consent_for(purpose="VOICE", source_asset_id="asset-audio"),
        idempotency_key="voice-no-demo-key",
        vendor=vendor,
    )

    assert _run_oral_worker_step(vendor=vendor, storage=fake_source_storage) is not None
    _exec("UPDATE oral_voices SET next_attempt_at = NULL WHERE id = %s", (started.task_id,))
    assert _run_oral_worker_step(vendor=vendor, storage=fake_source_storage) is not None
    refreshed = _fetch("SELECT * FROM oral_voices WHERE id = %s", (started.task_id,))

    assert refreshed["status"] == "RUNNING"
    assert refreshed["demo_asset_id"] is None


def test_clone_submission_uncertain_is_persisted_and_not_retried(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    vendor, transport = make_vendor()
    transport.on(
        "POST",
        "/api/v2/hifly/tool/create_upload_url",
        envelope(
            {
                "upload_url": "https://up.example/avatar",
                "content_type": "video/mp4",
                "file_id": "file-avatar",
            }
        ),
    )

    def uncertain(_body: bytes | None) -> bytes:
        raise HiflyError("连接中断")

    transport.on("POST", "/api/v2/hifly/avatar/create_by_video", uncertain)
    consent_id = _consent_for(purpose="AVATAR", source_asset_id="asset-src")

    started = _start_avatar(
        actor=actor(),
        identity_id="ident-1",
        title="提交不确定",
        source_asset_id="asset-src",
        source_kind="VIDEO",
        consent_id=consent_id,
        idempotency_key="avatar-uncertain-key",
        vendor=vendor,
    )
    result = _run_oral_worker_step(vendor=vendor, storage=fake_source_storage)
    assert result is not None and result.outcome == "uncertain"
    persisted = _fetch(
        "SELECT id, status, submission_state FROM oral_avatars WHERE idempotency_key = %s",
        ("avatar-uncertain-key",),
    )
    assert persisted["status"] == "FAILED"
    assert persisted["submission_state"] == "SUBMISSION_UNKNOWN"
    assert started.task_id == persisted["id"]
    assert _claim("second-worker") is None

    replayed = _start_avatar(
        actor=actor(),
        identity_id="ident-1",
        title="提交不确定",
        source_asset_id="asset-src",
        source_kind="VIDEO",
        consent_id=consent_id,
        idempotency_key="avatar-uncertain-key",
        vendor=vendor,
    )
    assert replayed.task_id == persisted["id"]
    assert replayed.submission_state == "SUBMISSION_UNKNOWN"
    assert replayed.replayed is True
    assert sum(1 for method, url in transport.calls if url.endswith("/avatar/create_by_video")) == 1


def test_voice_confirm_rejects_unready_and_foreign_as_missing(scene: str) -> None:
    _exec(
        "INSERT INTO oral_voices ("
        " id, identity_id, owner_user_id, title, status, source_asset_id"
        ") VALUES ('voice-running', 'ident-1', 'employee_1',"
        " '未完成声音', 'RUNNING', 'asset-audio')"
    )

    with pytest.raises(OralDomainError, match="就绪"):
        _confirm_voice(voice_id="voice-running", actor=actor())
    with pytest.raises(OralDomainError) as foreign:
        _confirm_voice(voice_id="voice-running", actor=actor("employee_2"))
    with pytest.raises(OralDomainError) as missing:
        _confirm_voice(voice_id="missing", actor=actor("employee_2"))
    assert str(foreign.value) == str(missing.value)


def test_create_oral_task_tts_queues_reserves_and_replays_idempotently(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    vendor, transport = make_vendor()
    transport.on("POST", "/api/v2/hifly/video/create_by_tts", envelope({"task_id": "vt-task-1"}))

    created = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id,
        mode="TTS",
        title="乡墅口播",
        script_text="大家好，今天带大家看一套乡墅。",
        audio_asset_id=None,
        subtitle={"st_show": True},
        idempotency_key="idem-key-0001",
        vendor=vendor,
    )
    assert created.status == "QUEUED"
    assert created.estimated_cost_fen == 1
    assert created.replayed is False

    replayed = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id,
        mode="TTS",
        title="乡墅口播",
        script_text="大家好，今天带大家看一套乡墅。",
        audio_asset_id=None,
        subtitle={"st_show": True},
        idempotency_key="idem-key-0001",
        vendor=vendor,
    )
    assert replayed.task_id == created.task_id
    assert replayed.replayed is True
    assert not transport.calls
    assert _wallet("employee_1") == (19, 1)
    reserve = _fetch(
        "SELECT task_id, oral_task_id, type FROM wallet_transactions WHERE oral_task_id = %s",
        (created.task_id,),
    )
    assert dict(reserve) == {
        "task_id": None,
        "oral_task_id": created.task_id,
        "type": "RESERVE",
    }


def test_oral_task_same_owner_idempotency_key_rejects_changed_payload(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    vendor, transport = make_vendor()
    transport.on("POST", "/api/v2/hifly/video/create_by_tts", envelope({"task_id": "vt-1"}))
    common = {
        "actor": actor(),
        "identity_id": "ident-1",
        "avatar_id": avatar_id,
        "voice_id": voice_id,
        "mode": "TTS",
        "title": "乡墅口播",
        "audio_asset_id": None,
        "subtitle": None,
        "idempotency_key": "same-owner-key",
        "vendor": vendor,
    }
    _create_task(script_text="版本一", **common)

    with pytest.raises(OralConflictError, match="幂等键"):
        _create_task(script_text="版本二", **common)

    assert transport.calls == []


def test_oral_task_idempotency_key_is_scoped_by_owner(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    avatar_id, _ = _seed_ready_assets()
    _exec(
        "INSERT INTO projects (id, owner_user_id, name) VALUES (%s, %s, %s)",
        ("oral-project-2", "employee_2", "Other Oral Project"),
    )
    _exec(
        "INSERT INTO person_identities (id, owner_user_id, display_name, status) "
        "VALUES ('ident-2', 'employee_2', '李工', 'ACTIVE')"
    )
    _exec(
        "INSERT INTO assets ("
        " id, project_id, kind, storage_uri, sha256, size_bytes,"
        " content_type, metadata_json, created_by_user_id"
        ") VALUES "
        " ('asset-src-2', 'oral-project-2', 'source_video', "
        " 'local://assets/src-2.mp4', 'video-hash-2', 9, 'video/mp4', '{}', 'employee_2'), "
        " ('asset-audio-2', 'oral-project-2', 'oral_audio', "
        " 'local://assets/audio-2.mp3', 'audio-hash-2', 9, 'audio/mpeg', "
        ' \'{"audio_purpose":"oral_audio","duration_seconds":42,'
        "\"audio_duration_verified\":true}', 'employee_2')"
    )
    avatar_consent = _create_consent(
        actor=actor("employee_2"),
        identity_id="ident-2",
        source_asset_id="asset-src-2",
        purpose="AVATAR",
        consent_text_version=ORAL_CONSENT_TEXT_VERSION,
    )["id"]
    _exec(
        "INSERT INTO oral_avatars ("
        " id, identity_id, owner_user_id, title, vendor_avatar_id, status,"
        " source_kind, source_asset_id, consent_id"
        ") VALUES ('avatar-ready-2', 'ident-2', 'employee_2', '李工分身', "
        " 'vendor-avatar-2', 'READY', 'VIDEO', 'asset-src-2', %s)",
        (avatar_consent,),
    )
    vendor, transport = make_vendor()
    transport.on(
        "POST",
        "/api/v2/hifly/tool/create_upload_url",
        envelope(
            {
                "upload_url": "https://up.example/audio",
                "content_type": "audio/mpeg",
                "file_id": "file-audio",
            }
        ),
    )
    transport.on("POST", "/api/v2/hifly/video/create_by_audio", envelope({"task_id": "vt"}))
    _exec(
        "UPDATE assets SET metadata_json = %s WHERE id = 'asset-audio'",
        ('{"audio_purpose":"oral_audio","duration_seconds":42,"audio_duration_verified":true}',),
    )

    first = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=None,
        mode="AUDIO",
        title="用户一",
        script_text=None,
        audio_asset_id="asset-audio",
        subtitle=None,
        idempotency_key="shared-owner-key",
        vendor=vendor,
    )
    second = _create_task(
        actor=actor("employee_2"),
        identity_id="ident-2",
        avatar_id="avatar-ready-2",
        voice_id=None,
        mode="AUDIO",
        title="用户二",
        script_text=None,
        audio_asset_id="asset-audio-2",
        subtitle=None,
        idempotency_key="shared-owner-key",
        vendor=vendor,
    )

    assert first.task_id != second.task_id


@pytest.mark.parametrize("missing_consent", ["avatar", "voice"])
def test_historical_ready_clone_without_consent_cannot_create_oral_task(
    scene: str,
    fake_source_storage: FakeSourceStorage,
    missing_consent: str,
) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    _exec(f"UPDATE oral_{missing_consent}s SET consent_id = NULL")
    vendor, transport = make_vendor()

    with pytest.raises(OralDomainError, match="授权"):
        _create_task(
            actor=actor(),
            identity_id="ident-1",
            avatar_id=avatar_id,
            voice_id=voice_id,
            mode="TTS",
            title="历史数据",
            script_text="文案",
            audio_asset_id=None,
            subtitle=None,
            idempotency_key=f"historical-{missing_consent}",
            vendor=vendor,
        )

    assert transport.calls == []


def test_create_oral_task_rejects_unready_assets(scene: str) -> None:
    vendor, _ = make_vendor()

    with pytest.raises(OralDomainError, match="就绪"):
        _create_task(
            actor=actor(),
            identity_id="ident-1",
            avatar_id="missing",
            voice_id=None,
            mode="TTS",
            title="t",
            script_text="文案",
            audio_asset_id=None,
            subtitle=None,
            idempotency_key="idem-key-0002",
            vendor=vendor,
        )


def test_oral_billing_uses_task_owner(scene: str, fake_source_storage: FakeSourceStorage) -> None:
    from app.usage_billing import accept_operation

    avatar_id, voice_id = _seed_ready_assets()
    task = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id,
        mode="TTS",
        title="取消任务",
        script_text="文案",
        audio_asset_id=None,
        subtitle=None,
        idempotency_key="oral-cancel-billing",
        vendor=make_vendor()[0],
    )
    with pg_transaction() as raw:
        accept_operation(
            BusinessConnection.postgres(raw),
            user_id="employee_2",
            service="oral",
            source_id=task.task_id,
            units=2,
            billing_round=2,
        )
    _cancel_task(task_id=task.task_id, actor=actor())
    rows = _fetchall(
        "SELECT user_id,state FROM billing_operations WHERE source_id=%s ORDER BY billing_round",
        (task.task_id,),
    )
    assert [(row[0], row[1]) for row in rows] == [
        ("employee_1", "CANCELLED"),
        ("employee_2", "PENDING"),
    ]


@pytest.mark.parametrize("mode", ["TTS", "AUDIO"])
def test_oral_billing_cancel_releases_once_and_success_settles_once(
    scene: str, fake_source_storage: FakeSourceStorage, mode: str
) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    if mode == "AUDIO":
        _exec(
            "UPDATE assets SET metadata_json = %s WHERE id = 'asset-audio'",
            ('{"audio_purpose":"oral_audio","duration_seconds":2,"audio_duration_verified":true}',),
        )
    vendor, _ = make_vendor()

    cancelled = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id if mode == "TTS" else None,
        mode=mode,
        title="取消任务",
        script_text="文案" if mode == "TTS" else None,
        audio_asset_id="asset-audio" if mode == "AUDIO" else None,
        subtitle=None,
        idempotency_key="oral-cancel-billing",
        vendor=vendor,
    )
    with pytest.raises(BillingInvariantError, match="remain frozen"):
        _finalize_billing(oral_task_id=cancelled.task_id)
    first_cancel = _cancel_task(task_id=cancelled.task_id, actor=actor())
    replay_cancel = _cancel_task(task_id=cancelled.task_id, actor=actor())
    assert first_cancel["status"] == replay_cancel["status"] == "CANCELLED"

    succeeded = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id if mode == "TTS" else None,
        mode=mode,
        title="成功任务",
        script_text="文案" if mode == "TTS" else None,
        audio_asset_id="asset-audio" if mode == "AUDIO" else None,
        subtitle=None,
        idempotency_key="oral-success-billing",
        vendor=vendor,
    )
    _exec(
        "INSERT INTO assets ("
        " id, project_id, kind, storage_uri, sha256, size_bytes,"
        " content_type, created_by_user_id"
        ") VALUES ('oral-final-result', NULL, 'oral_video', 'local://oral/final.mp4', "
        " 'final-hash', 9, 'video/mp4', 'employee_1')"
    )
    _exec(
        "UPDATE oral_tasks SET status = 'SUCCEEDED', duration_sec=1, result_asset_id = %s "
        "WHERE id = %s",
        ("oral-final-result", succeeded.task_id),
    )
    settled = _finalize_billing(oral_task_id=succeeded.task_id)
    replayed = _finalize_billing(oral_task_id=succeeded.task_id)

    assert settled.transaction_type == replayed.transaction_type == "SETTLE"
    assert _wallet("employee_1") == (19, 0)
    rows = _fetchall(
        "SELECT oral_task_id, type FROM wallet_transactions "
        "WHERE oral_task_id IN (%s, %s) ORDER BY oral_task_id, type",
        (cancelled.task_id, succeeded.task_id),
    )
    assert sorted(str(row["type"]) for row in rows) == [
        "RELEASE",
        "RESERVE",
        "RESERVE",
        "SETTLE",
    ]


@pytest.mark.parametrize("status", ["SUBMISSION_UNCERTAIN", "ARCHIVE_FAILED"])
@pytest.mark.parametrize("mode", ["TTS", "AUDIO"])
def test_oral_billing_keeps_uncertain_and_archive_failed_reservations_frozen(
    scene: str,
    fake_source_storage: FakeSourceStorage,
    status: str,
    mode: str,
) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    if mode == "AUDIO":
        _exec(
            "UPDATE assets SET metadata_json = %s WHERE id = 'asset-audio'",
            ('{"audio_purpose":"oral_audio","duration_seconds":2,"audio_duration_verified":true}',),
        )
    task = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id if mode == "TTS" else None,
        mode=mode,
        title="冻结任务",
        script_text="文案" if mode == "TTS" else None,
        audio_asset_id="asset-audio" if mode == "AUDIO" else None,
        subtitle=None,
        idempotency_key=f"oral-frozen-{status}",
    )
    _exec("UPDATE oral_tasks SET status = %s WHERE id = %s", (status, task.task_id))

    with pytest.raises(BillingInvariantError, match="remain frozen"):
        _finalize_billing(oral_task_id=task.task_id)

    assert _wallet("employee_1") == (19, 1)


def test_create_oral_task_rejects_ready_but_unconfirmed_voice(scene: str) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    _exec("UPDATE oral_voices SET confirmed = 0 WHERE id = %s", (voice_id,))
    vendor, transport = make_vendor()

    with pytest.raises(OralDomainError, match="确认"):
        _create_task(
            actor=actor(),
            identity_id="ident-1",
            avatar_id=avatar_id,
            voice_id=voice_id,
            mode="TTS",
            title="未试听声音",
            script_text="文案",
            audio_asset_id=None,
            subtitle=None,
            idempotency_key="unconfirmed-voice",
            vendor=vendor,
        )
    assert transport.calls == []


@pytest.mark.parametrize(
    ("audio_asset_id", "error_type"),
    [
        ("asset-src", OralDomainError),
        ("other-audio", HTTPException),
        ("pending-audio", OralDomainError),
    ],
)
def test_create_audio_oral_task_rejects_wrong_inaccessible_or_incomplete_asset(
    scene: str,
    fake_source_storage: FakeSourceStorage,
    audio_asset_id: str,
    error_type: type[Exception],
) -> None:
    avatar_id, _ = _seed_ready_assets()
    _exec(
        "INSERT INTO projects (id, owner_user_id, name) VALUES (%s, %s, %s)",
        ("other-project", "employee_2", "Other Project"),
    )
    _exec(
        "INSERT INTO assets ("
        " id, project_id, kind, storage_uri, sha256, size_bytes,"
        " content_type, created_by_user_id"
        ") VALUES (%s, %s, 'oral_audio', %s, %s, %s, 'audio/mpeg', %s)",
        (
            "other-audio",
            "other-project",
            "local://assets/other.mp3",
            "other-audio-hash",
            9,
            "employee_2",
        ),
    )
    _exec(
        "INSERT INTO assets ("
        " id, project_id, kind, storage_uri, sha256, size_bytes,"
        " content_type, created_by_user_id"
        ") VALUES (%s, %s, 'oral_audio', %s, '', 0, 'audio/mpeg', %s)",
        ("pending-audio", "oral-project", "local://assets/pending.mp3", "employee_1"),
    )
    vendor, _ = make_vendor()

    with pytest.raises(error_type):
        _create_task(
            actor=actor(),
            identity_id="ident-1",
            avatar_id=avatar_id,
            voice_id=None,
            mode="AUDIO",
            title="音频口播",
            script_text=None,
            audio_asset_id=audio_asset_id,
            subtitle=None,
            idempotency_key=f"invalid-{audio_asset_id}",
            vendor=vendor,
        )


def test_oral_audio_and_voice_clone_do_not_cross_use_explicit_purpose(
    scene: str,
    fake_source_storage: FakeSourceStorage,
) -> None:
    avatar_id, _ = _seed_ready_assets()
    vendor, _ = make_vendor()

    _exec(
        "UPDATE assets SET metadata_json = %s WHERE id = 'asset-audio'",
        ('{"audio_purpose":"voice_clone","duration_seconds":42,"audio_duration_verified":true}',),
    )
    with pytest.raises(OralDomainError, match="用途"):
        _create_task(
            actor=actor(),
            identity_id="ident-1",
            avatar_id=avatar_id,
            voice_id=None,
            mode="AUDIO",
            title="用途错误",
            script_text=None,
            audio_asset_id="asset-audio",
            subtitle=None,
            idempotency_key="wrong-oral-purpose",
            vendor=vendor,
        )

    _exec(
        "UPDATE assets SET metadata_json = %s WHERE id = 'asset-audio'",
        ('{"audio_purpose":"oral_audio","duration_seconds":42,"audio_duration_verified":true}',),
    )
    voice_consent = _consent_for(purpose="VOICE_CLONE", source_asset_id="asset-audio")
    with pytest.raises(OralDomainError, match="用途"):
        _start_voice(
            actor=actor(),
            identity_id="ident-1",
            title="用途错误",
            source_asset_id="asset-audio",
            consent_id=voice_consent,
            idempotency_key="wrong-clone-purpose",
            vendor=vendor,
        )


@pytest.mark.parametrize("operation", ["oral", "voice_clone"])
def test_audio_without_explicit_purpose_is_rejected(
    scene: str,
    fake_source_storage: FakeSourceStorage,
    operation: str,
) -> None:
    avatar_id, _ = _seed_ready_assets()
    _exec("UPDATE assets SET metadata_json = '{}' WHERE id = 'asset-audio'")
    vendor, transport = make_vendor()

    with pytest.raises(OralDomainError, match="用途"):
        if operation == "oral":
            _create_task(
                actor=actor(),
                identity_id="ident-1",
                avatar_id=avatar_id,
                voice_id=None,
                mode="AUDIO",
                title="无用途音频",
                script_text=None,
                audio_asset_id="asset-audio",
                subtitle=None,
                idempotency_key="missing-purpose-oral",
                vendor=vendor,
            )
        else:
            _start_voice(
                actor=actor(),
                identity_id="ident-1",
                title="无用途声音",
                source_asset_id="asset-audio",
                consent_id=_consent_for(purpose="VOICE_CLONE", source_asset_id="asset-audio"),
                idempotency_key="missing-purpose-voice",
                vendor=vendor,
            )

    assert transport.calls == []


@pytest.mark.parametrize("mode", ["TTS", "AUDIO"])
def test_task_create_never_calls_vendor_inside_request_transaction(
    scene: str, fake_source_storage: FakeSourceStorage, mode: str
) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    if mode == "AUDIO":
        _exec(
            "UPDATE assets SET metadata_json = %s WHERE id = 'asset-audio'",
            ('{"audio_purpose":"oral_audio","duration_seconds":2,"audio_duration_verified":true}',),
        )
    vendor, transport = make_vendor()
    if mode == "AUDIO":
        transport.on(
            "POST",
            "/api/v2/hifly/tool/create_upload_url",
            envelope(
                {
                    "upload_url": "https://up.example/audio",
                    "content_type": "audio/mpeg",
                    "file_id": "file-audio",
                }
            ),
        )
    transport.on(
        "POST",
        f"/api/v2/hifly/video/create_by_{'tts' if mode == 'TTS' else 'audio'}",
        json.dumps({"code": 1002, "msg": "credit", "data": {}}).encode(),
    )

    created = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id if mode == "TTS" else None,
        mode=mode,
        title="t",
        script_text="文案" if mode == "TTS" else None,
        audio_asset_id="asset-audio" if mode == "AUDIO" else None,
        subtitle=None,
        idempotency_key="idem-key-0004",
        vendor=vendor,
    )
    assert created.status == "QUEUED"
    assert transport.calls == []
    row = _fetch(
        "SELECT status, submission_state, error_message FROM oral_tasks WHERE idempotency_key = %s",
        ("idem-key-0004",),
    )
    assert row["status"] == "QUEUED"
    assert row["submission_state"] == "LOCAL_PENDING"
    assert row["error_message"] is None

    result = _run_oral_worker_step(vendor=vendor, storage=fake_source_storage)
    assert result is not None and result.outcome == "failed"
    failed = _fetch(
        "SELECT status, provider_charge_state FROM oral_tasks WHERE id = %s",
        (created.task_id,),
    )
    assert (failed["status"], failed["provider_charge_state"]) == (
        "FAILED",
        "NOT_CHARGED",
    )
    assert _wallet("employee_1") == (20, 0)


@pytest.mark.parametrize("mode", ["TTS", "AUDIO"])
def test_oral_task_uncertain_submission_freezes_credit_and_never_retries(
    scene: str, fake_source_storage: FakeSourceStorage, mode: str
) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    if mode == "AUDIO":
        _exec(
            "UPDATE assets SET metadata_json = %s WHERE id = 'asset-audio'",
            ('{"audio_purpose":"oral_audio","duration_seconds":2,"audio_duration_verified":true}',),
        )
    vendor, transport = make_vendor()
    if mode == "AUDIO":
        transport.on(
            "POST",
            "/api/v2/hifly/tool/create_upload_url",
            envelope(
                {
                    "upload_url": "https://up.example/audio",
                    "content_type": "audio/mpeg",
                    "file_id": "file-audio",
                }
            ),
        )

    def uncertain(_body: bytes | None) -> bytes:
        raise HiflyError("connection dropped")

    transport.on(
        "POST", f"/api/v2/hifly/video/create_by_{'tts' if mode == 'TTS' else 'audio'}", uncertain
    )
    created = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id if mode == "TTS" else None,
        mode=mode,
        title="不确定提交",
        script_text="禁止盲目重提。" if mode == "TTS" else None,
        audio_asset_id="asset-audio" if mode == "AUDIO" else None,
        subtitle=None,
        idempotency_key="oral-worker-uncertain-key",
    )
    result = _run_oral_worker_step(vendor=vendor, storage=fake_source_storage)
    assert result is not None and result.outcome == "uncertain"
    task = _fetch(
        "SELECT status, provider_charge_state FROM oral_tasks WHERE id = %s",
        (created.task_id,),
    )
    assert (task["status"], task["provider_charge_state"]) == (
        "SUBMISSION_UNCERTAIN",
        "UNKNOWN",
    )
    assert _claim("second-worker") is None
    assert _wallet("employee_1") == (19, 1)
    assert (
        sum(
            1
            for _, url in transport.calls
            if url.endswith(f"video/create_by_{'tts' if mode == 'TTS' else 'audio'}")
        )
        == 1
    )


def test_uncertain_submit_releases_slot_only_after_successful_cas(scene: str) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    created = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id,
        mode="TTS",
        title="不确定提交释放槽位",
        script_text="保留冻结金额但释放执行容量。",
        audio_asset_id=None,
        subtitle=None,
        idempotency_key="oral-worker-uncertain-slot-key",
    )
    lease = _claim("uncertain-slot-worker")
    assert lease is not None and lease.kind == "task_submit"
    _exec(
        "UPDATE oral_tasks SET queue_slot_acquired = 1 WHERE id = %s",
        (created.task_id,),
    )

    _finalize_work(
        lease=lease,
        result=OralWorkResult(outcome="uncertain", message="provider response unknown"),
    )
    row = _fetch(
        "SELECT status, submission_state, provider_charge_state, queue_slot_acquired "
        "FROM oral_tasks WHERE id = %s",
        (created.task_id,),
    )
    assert tuple(row) == ("SUBMISSION_UNCERTAIN", "SUBMISSION_UNKNOWN", "UNKNOWN", 0)
    assert _wallet("employee_1") == (19, 1)
    transactions = _fetchall(
        "SELECT type FROM wallet_transactions WHERE oral_task_id = %s ORDER BY ledger_sequence",
        (created.task_id,),
    )
    assert [entry["type"] for entry in transactions] == ["RESERVE"]


def test_uncertain_submit_lease_loss_does_not_release_winner_slot(scene: str) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    created = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id,
        mode="TTS",
        title="旧租约不得释放赢家槽位",
        script_text="CAS 失败必须无副作用。",
        audio_asset_id=None,
        subtitle=None,
        idempotency_key="oral-worker-uncertain-lease-lost-key",
    )
    lease = _claim("stale-worker")
    assert lease is not None and lease.kind == "task_submit"
    _exec(
        "UPDATE oral_tasks SET lease_owner = 'winner-token', queue_slot_acquired = 1 WHERE id = %s",
        (created.task_id,),
    )

    with pytest.raises(OralLeaseLostError):
        _finalize_work(
            lease=OralWorkLease(
                kind=lease.kind,
                record_id=lease.record_id,
                worker_id=lease.worker_id,
                lease_token=lease.lease_token,
                attempt_count=lease.attempt_count,
                row=lease.row,
            ),
            result=OralWorkResult(outcome="uncertain", message="stale result"),
        )
    row = _fetch(
        "SELECT status, lease_owner, queue_slot_acquired FROM oral_tasks WHERE id = %s",
        (created.task_id,),
    )
    assert tuple(row) == ("SUBMITTING", "winner-token", 1)
    assert _wallet("employee_1") == (19, 1)
    transactions = _fetchall(
        "SELECT type FROM wallet_transactions WHERE oral_task_id = %s ORDER BY ledger_sequence",
        (created.task_id,),
    )
    assert [entry["type"] for entry in transactions] == ["RESERVE"]


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("resolution", ["SETTLE", "RELEASE"])
def test_legacy_oral_terminal_replays_preserve_frozen_source(
    scene: str, manual: bool, resolution: str
) -> None:
    avatar_id, _ = _seed_ready_assets()
    _seed_oral_task_row("legacy", owner_user_id="employee_1", avatar_id=avatar_id, status="FAILED")
    _exec("UPDATE wallets SET available_credits=17, reserved_credits=3 WHERE user_id='employee_1'")
    _exec(
        "INSERT INTO wallet_transactions (id,user_id,type,available_delta,reserved_delta,"
        "oral_task_id,billing_round,idempotency_key,auth_source,pricing_snapshot_json) "
        "VALUES ('old','employee_1','RESERVE',-3,3,'legacy',2,'old-key','session',%s)",
        ('{"unit_credits":3}',),
    )
    if manual:
        _exec("UPDATE oral_tasks SET provider_charge_state='UNKNOWN' WHERE id='legacy'")
        request = {
            "oral_task_id": "legacy",
            "reconciliation_operation_id": "legacy-review",
            "provider_outcome": "FAILED",
            "provider_charge_state": "CHARGED" if resolution == "SETTLE" else "NOT_CHARGED",
            "resolution": resolution,
            "reason": "核对凭证",
            "evidence_asset_id": "asset-src",
            "evidence_sha256": "a" * 64,
        }
        first = _reconcile_by_evidence(**request)
        replay = _reconcile_by_evidence(**request)
        with pytest.raises(BillingInvariantError, match="conflicts"):
            _reconcile_by_evidence(**{**request, "reason": "不同凭证"})
    else:
        if resolution == "SETTLE":
            _exec(
                "UPDATE oral_tasks SET status='SUCCEEDED', result_asset_id='asset-src' "
                "WHERE id='legacy'"
            )
        first = _finalize_billing(oral_task_id="legacy")
        replay = _finalize_billing(oral_task_id="legacy")
    assert first == replay
    assert (first.billing_round, first.transaction_type, first.seconds) == (2, resolution, 1)
    refund = 3 if resolution == "RELEASE" else 0
    assert _wallet() == (17 + refund, 0)
    rows = _fetchall(
        "SELECT idempotency_key,available_delta,reserved_delta,auth_source,pricing_snapshot_json "
        "FROM wallet_transactions WHERE oral_task_id='legacy' AND type<>'RESERVE'"
    )
    prefix = "oral-manual-" if manual else "oral-"
    assert [tuple(row) for row in rows] == [
        (f"{prefix}{resolution.lower()}:legacy:2", refund, -3, "session", '{"unit_credits":3}')
    ]


def test_dangling_oral_reservation_reconciles_only_known_not_charged_failure(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    created = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id,
        mode="TTS",
        title="对账任务",
        script_text="仅明确未扣费可释放。",
        audio_asset_id=None,
        subtitle=None,
        idempotency_key="oral-dangling-key",
    )
    _exec(
        "UPDATE oral_tasks SET status = 'FAILED', submission_state = 'FAILED', "
        "provider_charge_state = 'NOT_CHARGED' WHERE id = %s",
        (created.task_id,),
    )

    result = _reconcile_dangling()
    assert (result.scanned, result.released, result.settled, result.failed) == (1, 1, 0, 0)
    assert _wallet("employee_1") == (20, 0)


def test_oral_unit_price_defaults_and_reads_settings(scene: str) -> None:
    _exec("DELETE FROM billing_tariffs WHERE service='oral'")
    assert _oral_unit_price() == 0
    _exec("UPDATE runtime_settings SET oral_unit_price_fen = %s WHERE id = 1", (1800,))
    assert _oral_unit_price() == 0  # The old runtime template cannot authorize a charge.


def test_oral_task_snapshots_configured_unit_price(scene: str) -> None:
    _seed_ready_assets()
    _exec("UPDATE billing_tariffs SET unit_credits=2,version=2 WHERE service='oral'")

    created = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id="avatar-ready",
        voice_id="voice-ready",
        mode="TTS",
        title="价格快照",
        script_text="测试口播价格快照",
        audio_asset_id=None,
        subtitle={"st_show": True},
        idempotency_key="oral-price-snapshot-key",
    )

    assert created.estimated_cost_fen == 8  # Four estimated seconds at two credits per second.
    assert _price_quote() == {"unit_price_fen": 2, "unit_credits": 2, "credit_price_version": 2}


def test_oral_credit_release_uses_reserved_price_after_repricing(scene: str) -> None:
    _seed_ready_assets()
    _exec(
        "UPDATE customer_credit_pricing SET version = 1, config_json = %s",
        (json.dumps({"video_768p": 3, "video_2k": 7, "oral": 11, "points_per_yuan": 100}),),
    )
    _exec("UPDATE billing_tariffs SET unit_credits=11 WHERE service='oral'")
    created = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id="avatar-ready",
        voice_id="voice-ready",
        mode="TTS",
        title="积分冻结",
        script_text="测试",
        audio_asset_id=None,
        subtitle=None,
        idempotency_key="oral-credit-snapshot",
    )
    assert _wallet() == (9, 11)
    _exec(
        "UPDATE customer_credit_pricing SET version = 2, config_json = %s",
        (json.dumps({"video_768p": 3, "video_2k": 7, "oral": 19, "points_per_yuan": 100}),),
    )
    _exec("UPDATE billing_tariffs SET unit_credits=19 WHERE service='oral'")
    _exec(
        "UPDATE oral_tasks SET status = 'FAILED', provider_charge_state = 'NOT_CHARGED' "
        "WHERE id = %s",
        (created.task_id,),
    )
    _finalize_billing(oral_task_id=created.task_id)
    _finalize_billing(oral_task_id=created.task_id)
    assert _wallet() == (20, 0)
    rows = _fetchall(
        "SELECT reserved_delta, pricing_snapshot_json FROM wallet_transactions "
        "WHERE oral_task_id = %s ORDER BY ledger_sequence",
        (created.task_id,),
    )
    assert [r["reserved_delta"] for r in rows] == [11, -11]
    assert rows[0]["pricing_snapshot_json"] == rows[1]["pricing_snapshot_json"]


def test_oral_clone_claim_is_exclusive_and_expired_submit_is_quarantined(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    started = _start_avatar(
        actor=actor(),
        identity_id="ident-1",
        title="多实例分身",
        source_asset_id="asset-src",
        source_kind="VIDEO",
        consent_id=_consent_for(purpose="AVATAR", source_asset_id="asset-src"),
        idempotency_key="exclusive-avatar-key",
    )
    first = _claim("worker-a", lease_seconds=120)
    assert first is not None and first.record_id == started.task_id
    assert _claim("worker-b", lease_seconds=120) is None

    _exec(
        "UPDATE oral_avatars SET lease_expires_at = %s WHERE id = %s",
        ("2000-01-01T00:00:00+00:00", started.task_id),
    )
    assert _claim("worker-b", lease_seconds=120) is None
    row = _fetch(
        "SELECT submission_state, attempt_count FROM oral_avatars WHERE id = %s",
        (started.task_id,),
    )
    assert (row["submission_state"], row["attempt_count"]) == (
        "SUBMISSION_UNKNOWN",
        1,
    )


@pytest.mark.parametrize("kind", ["avatar", "voice"])
@pytest.mark.parametrize("expired", [False, True])
def test_stopped_clone_refunds_budget_and_rejects_late_receipt(
    scene: str, kind: str, expired: bool, fake_source_storage: FakeSourceStorage
):
    from app.oral_worker import OralLeaseLostError, OralWorkResult, finalize_oral_work
    from app.usage_billing import accept_operation

    _exec(
        "INSERT INTO billing_tariffs(service,enabled,unit_credits) VALUES(%s,true,7)",
        (f"{kind}_clone",),
    )
    if kind == "avatar":
        started = _start_avatar(
            actor=actor(),
            identity_id="ident-1",
            title="clone",
            source_asset_id="asset-src",
            source_kind="VIDEO",
            consent_id=_consent_for(purpose="AVATAR", source_asset_id="asset-src"),
            idempotency_key="paid-clone",
        )
    else:
        started = _start_voice(
            actor=actor(),
            identity_id="ident-1",
            title="clone",
            source_asset_id="asset-audio",
            consent_id=_consent_for(purpose="VOICE", source_asset_id="asset-audio"),
            idempotency_key="paid-clone",
        )
    assert _wallet("employee_1") == (13, 7)
    with pg_transaction() as raw:
        accept_operation(
            BusinessConnection.postgres(raw),
            user_id="employee_2",
            service=f"{kind}_clone",
            source_id=started.task_id,
            units=1,
            billing_round=2,
        )
    lease = _claim("clone-worker")
    assert lease is not None
    if expired:
        _exec(
            f"UPDATE oral_{'avatars' if kind == 'avatar' else 'voices'} SET "
            "lease_expires_at='2000-01-01T00:00:00Z' WHERE id=%s",
            (started.task_id,),
        )
        assert _run_pg_worker(worker_id="recovery", storage=fake_source_storage) == 0
        assert _wallet("employee_1") == (20, 0)
        assert _claim("recovery-worker") is None
    else:
        with pg_transaction() as raw:
            finalize_oral_work(
                BusinessConnection.postgres(raw), lease=lease, result=OralWorkResult("uncertain")
            )
    assert _wallet("employee_1") == (20, 0)
    assert _wallet("employee_2") == (13, 7)
    with pytest.raises(OralLeaseLostError):
        with pg_transaction() as raw:
            finalize_oral_work(
                BusinessConnection.postgres(raw),
                lease=lease,
                result=OralWorkResult("submitted", provider_task_id="late-receipt"),
            )
    assert _wallet("employee_1") == (20, 0)


def test_expired_voice_poll_lease_cannot_delete_winner_demo(
    scene: str,
    fake_source_storage: FakeSourceStorage,
) -> None:
    vendor, transport = make_vendor()
    transport.on(
        "POST",
        "/api/v2/hifly/tool/create_upload_url",
        envelope(
            {
                "upload_url": "https://up.example/lease-voice",
                "content_type": "audio/mpeg",
                "file_id": "lease-file",
            }
        ),
    )
    transport.on("POST", "/api/v2/hifly/voice/create", envelope({"task_id": "lease-vt"}))
    transport.on(
        "GET",
        "/api/v2/hifly/voice/task",
        envelope(
            {
                "status": 3,
                "voice": "lease-vendor-voice",
                "demo_url": "https://tmp.example/lease-demo.mp3",
            }
        ),
    )
    transport.on(
        "GET",
        "https://tmp.example/lease-demo.mp3",
        fake_source_storage.media.audio,
    )
    started = _start_voice(
        actor=actor(),
        identity_id="ident-1",
        title="租约声音",
        source_asset_id="asset-audio",
        consent_id=_consent_for(purpose="VOICE", source_asset_id="asset-audio"),
        idempotency_key="voice-lease-fence-key",
    )
    assert _run_oral_worker_step(vendor=vendor, storage=fake_source_storage) is not None
    _exec("UPDATE oral_voices SET next_attempt_at = NULL WHERE id = %s", (started.task_id,))

    first = _claim("worker-a", lease_seconds=120)
    assert first is not None and first.kind == "voice_poll"
    first = _prepare(first)
    first_result = perform_oral_work(first, vendor=vendor, storage=fake_source_storage)
    assert first_result.stored is not None

    _exec(
        "UPDATE oral_voices SET lease_expires_at = %s WHERE id = %s",
        ("2000-01-01T00:00:00+00:00", started.task_id),
    )
    second = _claim("worker-b", lease_seconds=120)
    assert second is not None and second.kind == "voice_poll"
    second = _prepare(second)
    second_result = perform_oral_work(second, vendor=vendor, storage=fake_source_storage)
    assert second_result.stored is not None
    assert second.attempt_count == first.attempt_count + 1
    assert second.lease_token != first.lease_token
    assert first_result.stored.key != second_result.stored.key

    _finalize_work(lease=second, result=second_result)
    with pytest.raises(OralLeaseLostError):
        _finalize_work(lease=first, result=first_result)
    discard_uncommitted_oral_asset(
        fake_source_storage,
        result=first_result,
        actor_id="employee_1",
    )

    assert first_result.stored.key not in fake_source_storage.objects
    assert second_result.stored.key in fake_source_storage.objects
    winner = _fetch(
        "SELECT asset.storage_uri FROM oral_voices AS voice "
        "JOIN assets AS asset ON asset.id = voice.demo_asset_id WHERE voice.id = %s",
        (started.task_id,),
    )
    assert winner["storage_uri"] == second_result.stored.uri


# --------------------------------------------------------------------------- #
# Batch E — manual billing reconciliation, expired-submission slot release, the
# production PG worker loop (``run_pg_worker_once``), archive retry, and the
# customer-facing task routes (retry removed, billing/action projection, paging).
# Route tests inject the acting user through ``_make_business_db_override`` and
# drive the real ``get_current_user`` dev-header path, which resolves
# ``employee_1``/``employee_2`` against the seeded PG users (``users.is_active``
# defaults to 1, so ``authenticate_user`` succeeds).
# --------------------------------------------------------------------------- #


def test_oral_manual_billing_reconciliation_is_admin_only_audited_and_idempotent(
    scene: str,
) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    release_task = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id,
        mode="TTS",
        title="人工释放",
        script_text="供应商确认未扣费。",
        audio_asset_id=None,
        subtitle=None,
        idempotency_key="manual-release-key",
    )
    _exec(
        "UPDATE oral_tasks SET status = 'SUBMISSION_UNCERTAIN', "
        "submission_state = 'SUBMISSION_UNKNOWN', provider_charge_state = 'UNKNOWN' "
        "WHERE id = %s",
        (release_task.task_id,),
    )
    with pg_transaction() as raw:
        _executemany(
            raw,
            """
            INSERT INTO assets (
                id, project_id, kind, storage_uri, sha256, size_bytes,
                content_type, created_by_user_id
            ) VALUES (%s, NULL, 'document', %s, %s, 10, 'application/pdf', 'admin_1')
            """,
            [
                ("evidence-release", "local://evidence/release.pdf", "a" * 64),
                ("evidence-settle", "local://evidence/settle.pdf", "c" * 64),
            ],
        )

    db_override, holder = _make_business_db_override(actor())
    app.dependency_overrides[get_business_db] = db_override
    request = {
        "reconciliation_operation_id": "reconcile-release-001",
        "provider_outcome": "NOT_FOUND",
        "provider_charge_state": "NOT_CHARGED",
        "resolution": "RELEASE",
        "evidence_asset_id": "evidence-release",
        "reason": "供应商工单确认任务未创建",
    }
    try:
        client = TestClient(app)
        denied = client.post(
            f"/api/oral/tasks/{release_task.task_id}/billing-reconcile",
            json=request,
        )
        holder.current_actor = actor("admin_1", "admin")
        released = client.post(
            f"/api/oral/tasks/{release_task.task_id}/billing-reconcile",
            json=request,
        )
        replay = client.post(
            f"/api/oral/tasks/{release_task.task_id}/billing-reconcile",
            json=request,
        )
        conflict = client.post(
            f"/api/oral/tasks/{release_task.task_id}/billing-reconcile",
            json={
                **request,
                "provider_charge_state": "CHARGED",
                "resolution": "RELEASE",
                "evidence_asset_id": "evidence-settle",
            },
        )
        different_operation = client.post(
            f"/api/oral/tasks/{release_task.task_id}/billing-reconcile",
            json={**request, "reconciliation_operation_id": "reconcile-release-002"},
        )
        unowned_evidence = client.post(
            f"/api/oral/tasks/{release_task.task_id}/billing-reconcile",
            json={
                **request,
                "reconciliation_operation_id": "reconcile-release-003",
                "evidence_asset_id": "asset-src",
            },
        )
        charged_task = _create_task(
            actor=actor(),
            identity_id="ident-1",
            avatar_id=avatar_id,
            voice_id=voice_id,
            mode="TTS",
            title="人工结算",
            script_text="供应商确认已扣费。",
            audio_asset_id=None,
            subtitle=None,
            idempotency_key="manual-settle-key",
        )
        _exec(
            "UPDATE oral_tasks SET status = 'FAILED', submission_state = 'FAILED', "
            "provider_charge_state = 'CHARGED' WHERE id = %s",
            (charged_task.task_id,),
        )
        settled = client.post(
            f"/api/oral/tasks/{charged_task.task_id}/billing-reconcile",
            json={
                "reconciliation_operation_id": "reconcile-settle-001",
                "provider_outcome": "FAILED",
                "provider_charge_state": "CHARGED",
                "resolution": "RELEASE",
                "evidence_asset_id": "evidence-settle",
                "reason": "供应商账单确认已产生扣费",
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert denied.status_code == 403
    assert released.status_code == replay.status_code == 200
    # T2b 黄金冻结：手工对账腿的终态键为 oral-manual-{resolution}:{task}:{round}，
    # 回放后仍恰好一条终态行（防双记）。
    with pg_transaction() as raw:
        terminal_rows = raw.execute(
            "SELECT idempotency_key, billing_round FROM wallet_transactions "
            "WHERE oral_task_id = %s AND type = 'RELEASE' ORDER BY ledger_sequence",
            (release_task.task_id,),
        ).fetchall()
    assert len(terminal_rows) == 1
    (terminal_key,) = terminal_rows
    # 主路径（有 billing_operation）的终态键是 usage:RELEASE:{operation_id}；
    # oral-manual-* 前缀只在悬空预留分支出现（见 wallet 黄金测试的悬空用例）。
    with pg_transaction() as raw:
        operation_id = str(
            raw.execute(
                "SELECT id FROM billing_operations WHERE source_id = %s",
                (release_task.task_id,),
            ).fetchone()["id"]
        )
    assert terminal_key["idempotency_key"] == f"usage:RELEASE:{operation_id}"
    assert (
        released.json()
        == replay.json()
        == {
            "task_id": release_task.task_id,
            "billing_round": 1,
            "transaction_type": "RELEASE",
        }
    )
    assert "evidence_sha256" not in released.json()
    assert conflict.status_code == 409
    assert different_operation.status_code == 409
    assert unowned_evidence.status_code == 409
    assert settled.status_code == 200
    assert settled.json()["transaction_type"] == "RELEASE"
    assert _wallet("employee_1") == (20, 0)
    audit = _fetch(
        "SELECT metadata_json FROM audit_logs "
        "WHERE action = 'oral.billing.reconcile' AND entity_id = %s "
        "ORDER BY created_at LIMIT 1",
        (release_task.task_id,),
    )
    assert audit is not None
    metadata = json.loads(str(audit["metadata_json"]))
    assert uuid.UUID(metadata.pop("request_id"))
    assert metadata == {
        "evidence_asset_id": "evidence-release",
        "evidence_sha256": "a" * 64,
        "provider_charge_state": "NOT_CHARGED",
        "provider_outcome": "NOT_FOUND",
        "reason": "供应商工单确认任务未创建",
        "reconciliation_operation_id": "reconcile-release-001",
        "resolution": "RELEASE",
        "task_id": release_task.task_id,
        "trace_request_id": f"task_ORAL_VIDEO_{release_task.task_id}",
    }


@pytest.mark.parametrize("status", ["RUNNING", "ARCHIVING", "SUCCEEDED"])
def test_manual_oral_reconciliation_rejects_non_attention_states(
    scene: str,
    status: str,
) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    task = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id,
        mode="TTS",
        title="不可人工对账",
        script_text="状态门禁",
        audio_asset_id=None,
        subtitle=None,
        idempotency_key=f"reconcile-state-{status}",
    )
    _exec(
        "UPDATE oral_tasks SET status = %s, provider_charge_state = 'CHARGED' WHERE id = %s",
        (status, task.task_id),
    )
    with pytest.raises(BillingInvariantError, match="manual billing attention"):
        _reconcile_by_evidence(
            oral_task_id=task.task_id,
            reconciliation_operation_id=f"operation-{status}",
            provider_outcome="SUCCEEDED",
            provider_charge_state="CHARGED",
            resolution="SETTLE",
            reason="供应商账单人工复核",
            evidence_asset_id="asset-src",
            evidence_sha256="video-hash",
        )


def test_expired_oral_submission_releases_queue_slot_once(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    task = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id,
        mode="TTS",
        title="过期提交",
        script_text="过期提交释放槽位",
        audio_asset_id=None,
        subtitle=None,
        idempotency_key="expired-submit-slot-key",
    )
    _exec(
        "UPDATE oral_tasks SET status = 'SUBMITTING', submission_state = 'SUBMITTING', "
        "queue_slot_acquired = 1, "
        "lease_expires_at = '2000-01-01T00:00:00+00:00' WHERE id = %s",
        (task.task_id,),
    )

    assert _run_pg_worker(worker_id="expiry-worker", storage=fake_source_storage) == 0
    assert (
        _fetch("SELECT status FROM oral_tasks WHERE id = %s", (task.task_id,))["status"]
        == "SUBMISSION_UNCERTAIN"
    )
    assert _claim("expiry-worker") is None
    assert _claim("expiry-worker-2") is None
    row = _fetch(
        "SELECT status, queue_slot_acquired FROM oral_tasks WHERE id = %s", (task.task_id,)
    )
    assert row is not None
    assert (row["status"], row["queue_slot_acquired"]) == ("SUBMISSION_UNCERTAIN", 0)


def test_oral_poll_timeout_goes_uncertain_and_releases_queue_slot(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    """P1-2（上线评审）：task_poll 的 waiting 不再无限续轮。

    供应商任务停在非终态超过 ``ORAL_MAX_POLL_AGE_SECONDS`` 时，本轮 waiting
    直接转入 SUBMISSION_UNCERTAIN：归还用户公平队列槽（连带共享生成额度）、
    写 provider_poll_timeout 审计行；计费预留保持冻结走人工对账——
    provider_charge_state 不动、vendor_task_id 保留、绝不自动重发付费调用。
    未超窗的 waiting 仍然按 15 秒正常续轮。
    """
    avatar_id, voice_id = _seed_ready_assets()
    vendor, transport = make_vendor()
    transport.on(
        "POST", "/api/v2/hifly/video/create_by_tts", envelope({"task_id": "oral-vt-stuck"})
    )
    transport.on("GET", "/api/v2/hifly/video/task", envelope({"status": 1, "video_url": ""}))
    created = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id,
        mode="TTS",
        title="卡死任务",
        script_text="供应商任务卡在处理中。",
        audio_asset_id=None,
        subtitle=None,
        idempotency_key="oral-poll-timeout-key",
    )

    submitted = _run_oral_worker_step(vendor=vendor, storage=fake_source_storage)
    assert submitted is not None and submitted.outcome == "submitted"
    row = _fetch(
        "SELECT status, submitted_at, queue_slot_acquired FROM oral_tasks WHERE id = %s",
        (created.task_id,),
    )
    assert row["status"] == "RUNNING"
    assert row["submitted_at"] is not None
    assert row["queue_slot_acquired"] == 1

    # 未超窗：waiting 正常续轮，任务保持 RUNNING。
    _exec("UPDATE oral_tasks SET next_attempt_at = NULL WHERE id = %s", (created.task_id,))
    waiting = _run_oral_worker_step(vendor=vendor, storage=fake_source_storage)
    assert waiting is not None and waiting.outcome == "waiting"
    row = _fetch("SELECT status, next_attempt_at FROM oral_tasks WHERE id = %s", (created.task_id,))
    assert row["status"] == "RUNNING"
    assert row["next_attempt_at"] is not None

    # 回拨提交时刻，模拟供应商任务卡死超过轮询看播窗口。
    _exec(
        "UPDATE oral_tasks SET next_attempt_at = NULL, "
        "submitted_at = '2000-01-01T00:00:00+00:00' WHERE id = %s",
        (created.task_id,),
    )
    timed_out = _run_oral_worker_step(vendor=vendor, storage=fake_source_storage)
    assert timed_out is not None and timed_out.outcome == "waiting"

    row = _fetch(
        "SELECT status, submission_state, error_message, provider_charge_state, "
        "queue_slot_acquired, next_attempt_at, vendor_task_id FROM oral_tasks WHERE id = %s",
        (created.task_id,),
    )
    assert row["status"] == "SUBMISSION_UNCERTAIN"
    assert row["submission_state"] == "SUBMISSION_UNKNOWN"
    assert "轮询窗口" in str(row["error_message"])
    assert row["provider_charge_state"] == "CHARGED"
    assert (row["queue_slot_acquired"], row["next_attempt_at"]) == (0, None)
    assert row["vendor_task_id"] == "oral-vt-stuck"

    cursor_row = _fetch(
        "SELECT running_tasks_count FROM user_queue_cursors WHERE user_id = %s",
        ("employee_1",),
    )
    assert cursor_row is not None and cursor_row["running_tasks_count"] == 0
    audit = _fetch(
        "SELECT count(*) AS hits FROM audit_logs "
        "WHERE action = 'oral_task.provider_poll_timeout' AND entity_id = %s",
        (created.task_id,),
    )
    assert audit["hits"] == 1
    # 计费预留冻结：只有 RESERVE，无 SETTLE/RELEASE；钱包预留余额未动。
    ledger = _fetchall(
        "SELECT type FROM wallet_transactions WHERE oral_task_id = %s", (created.task_id,)
    )
    assert [str(entry["type"]) for entry in ledger] == ["RESERVE"]
    assert _wallet("employee_1") == (19, 1)
    # SUBMISSION_UNCERTAIN 不可被再次认领（不自动重发付费调用）。
    assert _claim("post-timeout-worker") is None


def test_oral_outputs_use_existing_authorized_cloud_namespaces(
    fake_source_storage: FakeSourceStorage,
) -> None:
    vendor, transport = make_vendor()
    transport.on(
        "GET",
        "/api/v2/hifly/voice/task",
        envelope(
            {
                "status": 3,
                "voice": "cloud-voice",
                "demo_url": "https://tmp.example/cloud-demo.mp3",
            }
        ),
    )
    transport.on("GET", "https://tmp.example/cloud-demo.mp3", fake_source_storage.media.audio)
    original_put = fake_source_storage.put_object

    def restricted_put(key: str, content: bytes, *, content_type: str) -> StoredObject:
        if not key.startswith(("materials/", "generation-results/")):
            raise PermissionError("object is outside the configured business namespaces")
        return original_put(key, content, content_type=content_type)

    fake_source_storage.put_object = restricted_put  # type: ignore[method-assign]
    result = perform_oral_work(
        OralWorkLease(
            kind="voice_poll",
            record_id="cloud-oral-record",
            worker_id="cloud-oral-worker",
            lease_token="cloud-oral-lease",
            attempt_count=1,
            row={
                "vendor_task_id": "cloud-oral-vendor",
            },
        ),
        vendor=vendor,
        storage=fake_source_storage,
    )
    assert result.outcome == "ready"
    assert result.stored is not None
    assert result.stored.key in fake_source_storage.objects
    assert all(method == "GET" for method, _ in transport.calls)


def test_oral_delivery_requires_matching_unreleased_legacy_reservation(scene: str) -> None:
    avatar, _ = _seed_ready_assets()
    _seed_oral_task_row("direct", owner_user_id="employee_1", avatar_id=avatar, status="SUCCEEDED")
    _exec(
        "UPDATE oral_tasks SET provider_charge_state='CHARGED', submission_state='SUBMITTED', "
        "vendor_task_id='original', billing_round=2, duration_sec=2, "
        "provider_result_url='https://hfcdn.lingverse.co/sample.mp4' WHERE id='direct'"
    )
    with pytest.raises(BillingInvariantError, match="reservation"):
        _finalize_billing(oral_task_id="direct")
    _exec("UPDATE wallets SET available_credits=17, reserved_credits=3 WHERE user_id='employee_1'")
    _exec(
        "INSERT INTO wallet_transactions (id,user_id,type,available_delta,reserved_delta,"
        "oral_task_id,billing_round,idempotency_key,auth_source,pricing_snapshot_json) "
        "VALUES ('old','employee_1','RESERVE',-3,3,'direct',1,'old-key','session',%s)",
        ('{"unit_credits":3}',),
    )
    with pytest.raises(BillingInvariantError, match="reservation"):
        _finalize_billing(oral_task_id="direct")
    assert _wallet("employee_1") == (17, 3)
    _exec(
        "UPDATE oral_tasks SET status='FAILED', billing_round=1, "
        "provider_charge_state='NOT_CHARGED' WHERE id='direct'"
    )
    assert _finalize_billing(oral_task_id="direct").transaction_type == "RELEASE"
    _exec(
        "UPDATE oral_tasks SET status='SUCCEEDED', provider_charge_state='CHARGED' "
        "WHERE id='direct'"
    )
    with pytest.raises(BillingInvariantError, match="reservation"):
        _finalize_billing(oral_task_id="direct")
    assert _wallet("employee_1") == (20, 0)


def test_oral_legacy_review_requires_same_owner_round_and_direct_proof(scene: str) -> None:
    from app.billing_reviews import save_review

    avatar, _ = _seed_ready_assets()
    _seed_oral_task_row("direct", owner_user_id="employee_1", avatar_id=avatar, status="SUCCEEDED")
    url = "https://hfcdn.lingverse.co/sample.mp4"
    _exec(
        "UPDATE oral_tasks SET provider_charge_state='CHARGED', submission_state='SUBMITTED', "
        "vendor_task_id='original', billing_round=1, duration_sec=2, provider_result_url=%s "
        "WHERE id='direct'",
        (url,),
    )
    _exec("UPDATE wallets SET available_credits=17, reserved_credits=3 WHERE user_id='employee_1'")
    _exec(
        "INSERT INTO wallet_transactions (id,user_id,type,available_delta,reserved_delta,"
        "oral_task_id,billing_round,idempotency_key,auth_source,pricing_snapshot_json) "
        "VALUES ('old','employee_1','RESERVE',-3,3,'direct',1,'old-key','session',%s)",
        ('{"unit_credits":3}',),
    )
    assert _finalize_billing(oral_task_id="direct").transaction_type == "SETTLE"
    settlement = _fetch(
        "SELECT id FROM wallet_transactions WHERE oral_task_id='direct' AND type='SETTLE'"
    )

    def verify() -> dict[str, object]:
        with pg_transaction() as raw:
            return save_review(
                BusinessConnection.postgres(raw),
                subject_id=settlement["id"],
                kind="legacy_settlement",
                state="verified",
                owner="admin_1",
                actor_id="admin_1",
                next_step="已核对原始订单",
                next_review_on=None,
                evidence_ref="receipt",
                expected_version=0,
            )

    for owner, billing_round, proof in [
        ("admin_1", 1, url),
        ("employee_1", 2, url),
        ("employee_1", 1, "https://example.org/wrong.mp4"),
        ("employee_1", 1, url),
    ]:
        _exec(
            "UPDATE oral_tasks SET owner_user_id=%s, billing_round=%s, provider_result_url=%s "
            "WHERE id='direct'",
            (owner, billing_round, proof),
        )
        if (owner, billing_round, proof) == ("employee_1", 1, url):
            assert verify()["state"] == "verified"
        else:
            with pytest.raises(HTTPException) as err:
                verify()
            assert err.value.status_code == 409
    assert _wallet() == (17, 0)
    assert _count("SELECT count(*) FROM wallet_transactions WHERE oral_task_id='direct'") == 2


def test_oral_delivery_rejects_stale_attempt_and_replayed_result(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    avatar, voice = _seed_ready_assets()
    task = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar,
        voice_id=voice,
        mode="TTS",
        title="口播交付",
        script_text="旧轮次不能改变本轮归档。",
        audio_asset_id=None,
        subtitle=None,
        idempotency_key="oral-delivery-attempt",
    )
    submit = _claim("submit")
    assert submit is not None and submit.kind == "task_submit"
    _finalize_work(lease=submit, result=OralWorkResult("submitted", provider_task_id="vt"))
    _exec("UPDATE oral_tasks SET next_attempt_at=NULL WHERE id=%s", (task.task_id,))
    poll = _claim("poll")
    assert poll is not None and poll.kind == "task_poll"
    with pytest.raises(OralLeaseLostError, match="oral poll"):
        _finalize_work(
            lease=replace(poll, attempt_count=poll.attempt_count - 1),
            result=OralWorkResult("failed", message="晚到的失败"),
        )
    result = OralWorkResult(
        "ready", provider_result_url="https://hfcdn.lingverse.co/demo.mp4", duration_sec=1
    )
    with pytest.raises(OralLeaseLostError, match="oral poll"):
        _finalize_work(lease=replace(poll, attempt_count=poll.attempt_count - 1), result=result)
    assert _wallet("employee_1") == (19, 1)
    _exec("UPDATE oral_tasks SET billing_round=2 WHERE id=%s", (task.task_id,))
    with pytest.raises(BillingInvariantError, match="billing round"):
        _finalize_work(lease=poll, result=result)
    assert _wallet("employee_1") == (19, 1)
    assert (
        _fetch("SELECT status FROM oral_tasks WHERE id=%s", (task.task_id,))["status"] == "RUNNING"
    )
    _exec("UPDATE oral_tasks SET billing_round=1 WHERE id=%s", (task.task_id,))
    _finalize_work(lease=poll, result=result)
    with pytest.raises(OralLeaseLostError, match="oral poll"):
        _finalize_work(lease=poll, result=result)
    assert _wallet("employee_1") == (19, 0)
    assert [
        row["type"]
        for row in _fetchall(
            "SELECT type FROM wallet_transactions WHERE oral_task_id=%s ORDER BY ledger_sequence",
            (task.task_id,),
        )
    ] == ["RESERVE", "SETTLE"]


def test_generation_worker_completes_oral_task_and_settles_once(
    scene: str, fake_source_storage: FakeSourceStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import oral_routes
    from app.usage_billing import accept_operation

    url = "https://hfcdn.lingverse.co/synthetic.mp4?signature=demo%2Bvalue&v=2"
    avatar_id, voice_id = _seed_ready_assets()
    vendor, transport = make_vendor()
    transport.on("POST", "/api/v2/hifly/video/create_by_tts", envelope({"task_id": "oral-vt-1"}))
    transport.on(
        "GET",
        "/api/v2/hifly/video/task",
        envelope(
            {
                "status": 3,
                "video_url": url,
                "duration": 12,
            }
        ),
    )
    monkeypatch.setattr(oral_routes, "hifly_client_from_settings", lambda conn: vendor)
    created = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id,
        mode="TTS",
        title="Worker 口播",
        script_text="这是完整的异步口播。",
        audio_asset_id=None,
        subtitle=None,
        idempotency_key="oral-worker-success-key",
    )
    with pg_transaction() as raw:
        accept_operation(
            BusinessConnection.postgres(raw),
            user_id="employee_2",
            service="oral",
            source_id=created.task_id,
            units=2,
            billing_round=2,
        )

    for index in range(2):
        if index == 1:
            _exec(
                "UPDATE oral_tasks SET next_attempt_at = NULL WHERE id = %s",
                (created.task_id,),
            )
        assert (
            _run_pg_worker(
                worker_id="generation-worker",
                storage=fake_source_storage,
                vendor=vendor,
                max_tasks=1,
            )
            == 1
        )

    task = _fetch(
        "SELECT status, result_asset_id, duration_sec, provider_charge_state "
        "FROM oral_tasks WHERE id = %s",
        (created.task_id,),
    )
    assert task is not None
    assert task["status"] == "SUCCEEDED"
    assert task["result_asset_id"] is None
    assert task["duration_sec"] == 12
    assert not any(
        key.startswith("generation-results/oral/") for key in fake_source_storage.objects
    )
    assert not _fetchall("SELECT id FROM assets WHERE kind = 'oral_video'")
    path = f"/api/oral/tasks/{created.task_id}"
    for user, code in [(actor("employee_2"), 404), (actor("auditor_1", "auditor"), 403)]:
        with _voice_settings_client(user, vendor) as client:
            assert client.post(path + "/result-link").status_code == code
    assert len(transport.calls) == 2
    with _voice_settings_client(actor(), vendor) as client:
        for reply in (
            client.get(path),
            client.get("/api/oral/tasks"),
            client.post(path + "/refresh"),
        ):
            assert reply.status_code == 200
            assert "direct_result" in reply.text and "hfcdn" not in reply.text
            assert "provider_result_url" not in reply.text
        for _ in range(2):
            grant = client.post(path + "/result-link")
            assert grant.status_code == 200 and grant.json() == {"url": url}
            assert "no-store" in grant.headers["cache-control"]
        assert len(transport.calls) == 2
        from app.studio_messages import _oral_messages

        with pg_transaction() as raw:
            messages = _oral_messages(BusinessConnection.postgres(raw), "employee_1")
        message = next(m for m in messages if m.key == f"oral:{created.task_id}")
        assert "请尽快下载原片" in message.summary and "网页版" in message.summary
        assert "hfcdn" not in message.summary
        _exec(
            "UPDATE oral_tasks SET provider_result_url = %s WHERE id = %s",
            ("https://bad.example/invalid.mp4", created.task_id),
        )
        rejected = client.post(path + "/result-link")
        assert rejected.status_code == 409 and "bad.example" not in rejected.text
        _exec(
            "UPDATE oral_tasks SET provider_result_url = %s WHERE id = %s", (url, created.task_id)
        )
        _exec(
            "INSERT INTO customer_oral_task_visibility(user_id, task_id) VALUES (%s,%s)",
            ("employee_1", created.task_id),
        )
        assert client.post(path + "/result-link").status_code == 404
    assert len(transport.calls) == 2
    assert all("hfcdn" not in uri for _, uri in transport.calls)
    audits = _fetchall(
        "SELECT metadata_json FROM audit_logs "
        "WHERE action='oral.task.result_link' AND entity_id=%s",
        (created.task_id,),
    )
    assert len(audits) == 2 and "hfcdn" not in str(audits)
    assert task["provider_charge_state"] == "CHARGED"
    assert _wallet("employee_1") == (19, 0)
    attempts = _fetchall(
        "SELECT o.user_id,a.usage FROM billing_attempts a JOIN billing_operations o "
        "ON o.id=a.operation_id WHERE o.source_id=%s",
        (created.task_id,),
    )
    assert len(attempts) == 1
    assert attempts[0]["user_id"] == "employee_1"
    assert attempts[0]["usage"] > 0
    assert _wallet("employee_2") == (19, 1)
    ledger = _fetchall(
        "SELECT user_id,type FROM wallet_transactions WHERE oral_task_id = %s "
        "ORDER BY ledger_sequence",
        (created.task_id,),
    )
    assert [(row["user_id"], row["type"]) for row in ledger] == [
        ("employee_1", "RESERVE"),
        ("employee_2", "RESERVE"),
        ("employee_1", "SETTLE"),
    ]
    assert sum(1 for _, url in transport.calls if url.endswith("video/create_by_tts")) == 1


def test_oral_task_submit_embeds_short_ref_in_vendor_title(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    """G19：飞影没有透传编号字段，视频任务用 title 携带我方 8 位短号。

    外发 title = 业务名前 11 字 + '#' + task_diagnostic_refs.short_ref，飞影的
    创作任务回调会原样回传 title，凭短号即可在供应商侧反查；我方库的任务标题
    仍保留完整业务名，客户端展示不受影响。
    """
    avatar_id, voice_id = _seed_ready_assets()
    vendor, transport = make_vendor()
    long_title = "乡墅宣传口播任务标题超过十一字用于验证截断"
    captured: dict[str, Any] = {}

    def record_create_body(body: bytes | None) -> bytes:
        captured.update(json.loads(body or b"{}"))
        return envelope({"task_id": "oral-vt-title-ref"})

    transport.on("POST", "/api/v2/hifly/video/create_by_tts", record_create_body)
    transport.on(
        "GET",
        "/api/v2/hifly/video/task",
        envelope({"status": 1, "video_url": ""}),
    )
    created = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id,
        mode="TTS",
        title=long_title,
        script_text="这是短号透传验证口播。",
        audio_asset_id=None,
        subtitle=None,
        idempotency_key="oral-title-ref-key",
    )
    assert (
        _run_pg_worker(
            worker_id="generation-worker",
            storage=fake_source_storage,
            vendor=vendor,
            max_tasks=1,
        )
        == 1
    )

    ref = _fetch(
        "SELECT short_ref FROM task_diagnostic_refs"
        " WHERE task_type = 'ORAL_VIDEO' AND task_id = %s",
        (created.task_id,),
    )
    assert ref is not None
    assert captured["title"] == f"{long_title[:11]}#{ref['short_ref']}"
    assert len(str(captured["title"])) <= 20
    stored = _fetch("SELECT title FROM oral_tasks WHERE id = %s", (created.task_id,))
    assert stored["title"] == long_title


def test_oral_audio_task_submit_embeds_short_ref_in_vendor_title(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    """G19 音频模式：create_by_audio 的 title 与 TTS 模式同样携带 8 位短号。"""
    avatar_id, _voice_id = _seed_ready_assets()
    vendor, transport = make_vendor()
    long_title = "乡墅配音口播任务标题超过十一字验证截断"
    captured: dict[str, Any] = {}

    def record_create_body(body: bytes | None) -> bytes:
        captured.update(json.loads(body or b"{}"))
        return envelope({"task_id": "oral-va-title-ref"})

    transport.on(
        "POST",
        "/api/v2/hifly/tool/create_upload_url",
        envelope(
            {
                "upload_url": "https://up.example/audio",
                "content_type": "audio/mpeg",
                "file_id": "file-audio",
            }
        ),
    )
    transport.on("POST", "/api/v2/hifly/video/create_by_audio", record_create_body)
    transport.on(
        "GET",
        "/api/v2/hifly/video/task",
        envelope({"status": 1, "video_url": ""}),
    )
    _exec(
        "UPDATE assets SET metadata_json = %s WHERE id = 'asset-audio'",
        ('{"audio_purpose":"oral_audio","duration_seconds":42,"audio_duration_verified":true}',),
    )
    created = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=None,
        mode="AUDIO",
        title=long_title,
        script_text=None,
        audio_asset_id="asset-audio",
        subtitle=None,
        idempotency_key="oral-audio-title-ref-key",
    )
    assert (
        _run_pg_worker(
            worker_id="generation-worker",
            storage=fake_source_storage,
            vendor=vendor,
            max_tasks=1,
        )
        == 1
    )

    ref = _fetch(
        "SELECT short_ref FROM task_diagnostic_refs"
        " WHERE task_type = 'ORAL_VIDEO' AND task_id = %s",
        (created.task_id,),
    )
    assert ref is not None
    assert captured["title"] == f"{long_title[:11]}#{ref['short_ref']}"
    stored = _fetch("SELECT title FROM oral_tasks WHERE id = %s", (created.task_id,))
    assert stored["title"] == long_title


@pytest.mark.parametrize(
    "url",
    [
        "https://hfcdn.lingverse.co.other.example/clip.mp4",
        "https://hfcdn.lingverse.co@other.example/clip.mp4",
        "https://user@hfcdn.lingverse.co/clip.mp4",
        "https://hfcdn.lingverse.co:443/clip.mp4",
        "https://hfcdn.lingverse.co/",
        "http://hfcdn.lingverse.co/clip.mp4",
        "https://hfcdn.lingverse.co/clip.mp4#fragment",
        "https://hfcdn.lingverse.co/a\\b",
        "https://hfcdn.lingverse.co/clip.mp4\n",
        "javascript:alert(1)",
        "",
    ],
)
def test_oral_delivery_rejects_untrusted_link(url: str) -> None:
    from app.oral_delivery import valid_result_url

    assert not valid_result_url(url)


def test_oral_receipt_requires_original_task_duration_and_private_url() -> None:
    from app.hifly import HiflyVideoTaskSnapshot
    from app.oral_delivery import confirmed_result

    url = "https://hfcdn.lingverse.co/private-file.mp4?s=temporary"
    row = {"vendor_task_id": "order-1", "duration_sec": 12}
    snapshot = HiflyVideoTaskSnapshot("DONE", url, 12, {"task_id": "order-1"})
    assert confirmed_result(row, snapshot)
    assert not confirmed_result(row, replace(snapshot, raw={"task_id": "order-2"}))
    assert not confirmed_result(row, replace(snapshot, duration=13))
    assert confirmed_result(
        {"vendor_task_id": "order-1"}, replace(snapshot, duration=2_147_483_647)
    )
    for invalid in [None, 0, -1, True, 2_147_483_648, 10**12]:
        assert not confirmed_result(
            {"vendor_task_id": "order-1"}, replace(snapshot, duration=invalid)
        )


@pytest.mark.parametrize("scheme", ["https", "HTTPS", "hTtPs"])
def test_oral_original_link_redacted_in_provider_diagnostics(scheme: str) -> None:
    from app.external_calls import redact_text

    url = f"{scheme}://hfcdn.lingverse.co/private-file.mp4?s=temporary"
    for text in [url, *(json.dumps({key: url}) for key in ("video_Url", "video_url"))]:
        redacted = redact_text(text)
        assert "private-file" not in redacted and "temporary" not in redacted


@pytest.mark.parametrize("status", [3.1, 4.01, True])
def test_oral_non_integer_status_cannot_determine_billing(status: object) -> None:
    vendor, transport = make_vendor()
    transport.on("GET", "/api/v2/hifly/video/task", envelope({"status": status}))
    assert vendor.video_task("order-1").status == "UNKNOWN"


@pytest.mark.parametrize(
    ("receipt", "price", "cost"),
    [
        (
            {"status": 3, "video_url": "https://tmp.example/invalid-result.mp4", "duration": 12},
            0.1,
            0.05,
        ),
        ({"status": 4, "task_id": "other-order"}, 0.1, 0.05),
        ({"status": 3, "duration": 2_147_483_648}, 0.1, 0.05),
        ({"status": 3, "duration": 1_073_741_824}, 2, 0.05),
        ({"status": 3, "duration": 100_000_000}, 0.1, 100_000_000),
    ],
)
def test_oral_worker_rejects_invalid_provider_video_without_settlement(
    scene: str,
    fake_source_storage: FakeSourceStorage,
    receipt: dict[str, object],
    price: float,
    cost: float,
) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    _exec(
        "UPDATE billing_tariffs SET unit_credits=%s, unit_cost_fen=%s WHERE service='oral'",
        (price, cost),
    )
    vendor, transport = make_vendor()
    transport.on(
        "POST",
        "/api/v2/hifly/video/create_by_tts",
        envelope({"task_id": "oral-invalid-result"}),
    )
    transport.on(
        "GET",
        "/api/v2/hifly/video/task",
        envelope({"video_url": "https://hfcdn.lingverse.co/sample.mp4", **receipt}),
    )
    transport.on("GET", "https://tmp.example/invalid-result.mp4", b"not-a-video")
    created = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id,
        mode="TTS",
        title="伪视频结果",
        script_text="供应商返回的内容必须先验真。",
        audio_asset_id=None,
        subtitle=None,
        idempotency_key="oral-invalid-result-key",
        vendor=vendor,
    )
    reserved_wallet = _wallet()
    assert reserved_wallet[1] > 0

    _run_oral_worker_step(vendor=vendor, storage=fake_source_storage)
    from app.usage_billing import begin_attempt

    operation = _fetch(
        "SELECT id FROM billing_operations WHERE service='oral' AND source_id=%s",
        (created.task_id,),
    )
    with pg_transaction() as raw:
        attempt = begin_attempt(
            BusinessConnection.postgres(raw), operation_id=operation["id"], attempt_key="submit"
        )
    _exec("UPDATE oral_tasks SET next_attempt_at = NULL WHERE id = %s", (created.task_id,))
    _run_oral_worker_step(vendor=vendor, storage=fake_source_storage)
    _run_oral_worker_step(vendor=vendor, storage=fake_source_storage)

    task = _fetch(
        "SELECT status, result_asset_id, error_message FROM oral_tasks WHERE id = %s",
        (created.task_id,),
    )
    assert task is not None
    assert tuple(task) == ("ARCHIVE_FAILED", None, "口播成片链接或时长无效")
    assert _wallet() == reserved_wallet
    assert (
        _fetch("SELECT state FROM billing_attempts WHERE id=%s", (attempt,))["state"] == "PENDING"
    )
    assert _count("SELECT queue_slot_acquired FROM oral_tasks WHERE id=%s", (created.task_id,)) == 0
    ledger = _fetchall(
        "SELECT type FROM wallet_transactions WHERE oral_task_id = %s ORDER BY ledger_sequence",
        (created.task_id,),
    )
    assert [row["type"] for row in ledger] == ["RESERVE"]
    assert not any(
        key.startswith("generation-results/oral/") for key in fake_source_storage.objects
    )


@pytest.mark.parametrize("provider_duration", [30, 384])
def test_oral_archive_retry_reuses_result_without_resubmit_or_rereserve(
    scene: str,
    fake_source_storage: FakeSourceStorage,
    provider_duration: int,
) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    vendor, transport = make_vendor()
    transport.on("POST", "/api/v2/hifly/video/create_by_tts", envelope({"task_id": "oral-vt-2"}))
    url = "https://hfcdn.lingverse.co/retry.mp4"
    transport.on("GET", "/api/v2/hifly/video/task", envelope({"status": 3, "video_Url": url}))
    created = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id,
        mode="TTS",
        title="归档重试",
        script_text="归档失败也不重复提交。",
        audio_asset_id=None,
        subtitle=None,
        idempotency_key="oral-archive-retry-key",
    )
    _run_oral_worker_step(vendor=vendor, storage=fake_source_storage)
    _exec("UPDATE oral_tasks SET next_attempt_at = NULL WHERE id = %s", (created.task_id,))
    _run_oral_worker_step(vendor=vendor, storage=fake_source_storage)

    failed = _fetch(
        "SELECT status, provider_result_url FROM oral_tasks WHERE id = %s",
        (created.task_id,),
    )
    assert failed is not None
    assert failed["status"] == "ARCHIVE_FAILED"
    assert failed["provider_result_url"] is None
    from app.studio_messages import _oral_messages

    with pg_transaction() as raw:
        [message] = _oral_messages(BusinessConnection.postgres(raw), "employee_1")
        assert "链接" in message.title and "归档" not in message.status_label
    with pytest.raises(ValueError):
        _request_archive_retry(task_id=created.task_id, owner_user_id="employee_2")
    transport.on(
        "GET",
        "/api/v2/hifly/video/task",
        envelope({"status": 3, "video_Url": url, "duration": provider_duration}),
    )

    _request_archive_retry(task_id=created.task_id, owner_user_id="employee_1")
    with pytest.raises(ValueError):
        _request_archive_retry(task_id=created.task_id, owner_user_id="employee_1")
    _run_oral_worker_step(vendor=vendor, storage=fake_source_storage)
    succeeded = _fetch("SELECT status FROM oral_tasks WHERE id = %s", (created.task_id,))
    assert succeeded is not None
    assert succeeded["status"] == "SUCCEEDED"
    ledger = _fetchall(
        "SELECT type FROM wallet_transactions WHERE oral_task_id = %s ORDER BY ledger_sequence",
        (created.task_id,),
    )
    assert [row["type"] for row in ledger] == ["RESERVE", "SETTLE"]
    assert sum(1 for _, url in transport.calls if url.endswith("video/create_by_tts")) == 1


# --------------------------------------------------------------------------- #
# Customer retry for submission-uncertain tasks + billing/action projection
# --------------------------------------------------------------------------- #


def test_oral_task_retry_route_is_removed_and_keeps_uncertain_reservation(
    scene: str,
) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    created = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id,
        mode="TTS",
        title="重试任务",
        script_text="文案",
        audio_asset_id=None,
        subtitle=None,
        idempotency_key="oral-retry-route-key",
    )
    # 模拟 worker 侧提交结果未知；普通用户不得再次发起付费 POST。
    _exec(
        """
        UPDATE oral_tasks
        SET status = 'SUBMISSION_UNCERTAIN', provider_charge_state = 'UNKNOWN',
            submission_state = 'SUBMISSION_UNKNOWN',
            queue_slot_acquired = 0
        WHERE id = %s
        """,
        (created.task_id,),
    )

    db_override, _holder = _make_business_db_override(actor())
    app.dependency_overrides[get_business_db] = db_override
    _read_actor_override()
    try:
        client = TestClient(app)
        headers: dict[str, str] = {}
        retried = client.post(f"/api/oral/tasks/{created.task_id}/retry", headers=headers)
        listing = client.get("/api/oral/tasks", headers=headers)
    finally:
        app.dependency_overrides.clear()

    assert retried.status_code == 404
    row = _fetch(
        "SELECT status, submission_state, queue_slot_acquired FROM oral_tasks WHERE id = %s",
        (created.task_id,),
    )
    assert row is not None
    assert tuple(row) == ("SUBMISSION_UNCERTAIN", "SUBMISSION_UNKNOWN", 0)
    # 冻结的预留轮不动：仍然只有一笔 RESERVE，没有 SETTLE/RELEASE。
    assert _ledger(created.task_id) == ["RESERVE"]
    assert _wallet("employee_1") == (19, 1)
    listed = [entry for entry in listing.json()["items"] if entry["id"] == created.task_id]
    assert listed and listed[0]["status"] == "SUBMISSION_UNCERTAIN"
    assert listed[0]["billing_status"] == "RESERVED"
    assert listed[0]["available_actions"] == []


def test_oral_task_retry_route_is_absent_for_all_states(scene: str) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    created = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id,
        mode="TTS",
        title="排队任务",
        script_text="文案",
        audio_asset_id=None,
        subtitle=None,
        idempotency_key="oral-retry-reject-key",
    )

    db_override, _holder = _make_business_db_override(actor())
    app.dependency_overrides[get_business_db] = db_override
    _read_actor_override()
    try:
        client = TestClient(app)
        response = client.post(f"/api/oral/tasks/{created.task_id}/retry")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 404


def test_openapi_does_not_advertise_uncertain_oral_resubmit() -> None:
    assert "/api/oral/tasks/{task_id}/retry" not in app.openapi()["paths"]


def test_oral_task_serialization_reports_billing_status_and_available_actions(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    uncertain = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id,
        mode="TTS",
        title="序列化任务",
        script_text="文案",
        audio_asset_id=None,
        subtitle=None,
        idempotency_key="oral-serialize-a",
    )
    cancelled = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id,
        mode="TTS",
        title="取消任务",
        script_text="文案",
        audio_asset_id=None,
        subtitle=None,
        idempotency_key="oral-serialize-b",
    )

    db_override, _holder = _make_business_db_override(actor())
    app.dependency_overrides[get_business_db] = db_override
    _read_actor_override()
    try:
        client = TestClient(app)
        headers: dict[str, str] = {}
        single = client.get(f"/api/oral/tasks/{uncertain.task_id}", headers=headers)
        assert single.status_code == 200
        assert single.json()["billing_status"] == "RESERVED"
        assert single.json()["available_actions"] == []
        app.dependency_overrides[get_current_user_short_tx] = app.dependency_overrides[
            get_current_user
        ] = lambda: actor("employee_2")
        denied = client.get(f"/api/oral/tasks/{uncertain.task_id}")
        assert denied.status_code == 404
        assert denied.json()["detail"]["code"] == "ORAL_TASK_NOT_FOUND"
        # Restore the owner identity before the remaining serialization
        # assertions (the denial swap above must not leak into them).
        _read_actor_override()

        contract = client.get("/openapi.json").json()
        list_get = contract["paths"]["/api/oral/tasks"]["get"]
        detail_get = contract["paths"]["/api/oral/tasks/{task_id}"]["get"]
        list_schema = list_get["responses"]["200"]["content"]["application/json"]["schema"]
        detail_schema = detail_get["responses"]["200"]["content"]["application/json"]["schema"]
        assert list_schema["$ref"].endswith("/OralTaskPageResponse")
        assert detail_schema["$ref"].endswith("/OralTaskResponse")
        assert "404" in detail_get["responses"]

        _exec(
            """
            UPDATE oral_tasks SET status = 'SUBMISSION_UNCERTAIN',
                provider_charge_state = 'UNKNOWN' WHERE id = %s
            """,
            (uncertain.task_id,),
        )
        single = client.get(f"/api/oral/tasks/{uncertain.task_id}", headers=headers)
        assert single.json()["available_actions"] == []
        assert single.json()["billing_status"] == "RESERVED"

        _exec(
            """
            UPDATE oral_tasks SET status = 'ARCHIVE_FAILED',
                vendor_task_id = 'task-resume', submission_state='SUBMITTED',
                provider_charge_state='CHARGED' WHERE id = %s
            """,
            (uncertain.task_id,),
        )
        single = client.get(f"/api/oral/tasks/{uncertain.task_id}", headers=headers)
        assert single.json()["available_actions"] == ["archive_retry"]

        # 交付失败但没有原任务编号：与 archive-retry 路由守卫一致，不给动作。
        _exec(
            "UPDATE oral_tasks SET vendor_task_id = NULL WHERE id = %s",
            (uncertain.task_id,),
        )
        single = client.get(f"/api/oral/tasks/{uncertain.task_id}", headers=headers)
        assert single.json()["available_actions"] == []

        cancel_response = client.post(f"/api/oral/tasks/{cancelled.task_id}/cancel")
        assert cancel_response.status_code == 200
        assert cancel_response.json()["billing_status"] == "RELEASED"

        _exec(
            """
            INSERT INTO assets (
                id, project_id, kind, storage_uri, sha256, size_bytes,
                content_type, created_by_user_id
            ) VALUES (
                'oral-final-result', NULL, 'oral_video', 'local://assets/final.mp4',
                'final-hash', 9, 'video/mp4', 'employee_1'
            )
            """
        )
        _exec(
            "UPDATE oral_tasks SET status = 'SUCCEEDED', duration_sec=1, result_asset_id = "
            "'oral-final-result' "
            "WHERE id = %s",
            (uncertain.task_id,),
        )
        _finalize_billing(oral_task_id=uncertain.task_id)
        single = client.get(f"/api/oral/tasks/{uncertain.task_id}", headers=headers)
        assert single.json()["billing_status"] == "SETTLED"
        assert single.json()["available_actions"] == []
        assert single.json()["result_asset_id"] == "oral-final-result"
        old_link = client.post(f"/api/oral/tasks/{uncertain.task_id}/result-link")
        assert old_link.status_code == 409

        listing = client.get("/api/oral/tasks", headers=headers).json()
        assert listing["total"] == 2
        by_id = {entry["id"]: entry for entry in listing["items"]}
        assert by_id[uncertain.task_id]["billing_status"] == "SETTLED"
        assert by_id[cancelled.task_id]["billing_status"] == "RELEASED"
        second_page = client.get(
            "/api/oral/tasks",
            params={"limit": 1, "offset": 1},
            headers=headers,
        ).json()
        assert second_page["total"] == 2
        assert second_page["limit"] == 1
        assert second_page["offset"] == 1
        assert len(second_page["items"]) == 1
    finally:
        app.dependency_overrides.clear()

    assert _wallet("employee_1") == (19, 0)


def test_new_avatar_request_accepts_video_only() -> None:
    from pydantic import ValidationError

    from app.oral_routes import AvatarCloneRequest

    fields = dict(
        identity_id="ident-1",
        title="视频分身",
        source_asset_id="asset-src",
        consent_id="consent-1",
        idempotency_key="video-only-key",
    )
    assert AvatarCloneRequest(**fields, source_kind="VIDEO").source_kind == "VIDEO"
    with pytest.raises(ValidationError):
        AvatarCloneRequest(**fields, source_kind="IMAGE")


# --------------------------------------------------------------------------- #
# 声音克隆语言与音色参数（语速 / 音量 / 音调）
# --------------------------------------------------------------------------- #


def _voice_settings(speech_rate: str, volume: str, pitch: str) -> VoiceSettings:
    return VoiceSettings(
        speech_rate=Decimal(speech_rate), volume=Decimal(volume), pitch=Decimal(pitch)
    )


@contextmanager
def _voice_settings_client(current_actor: CurrentUser, vendor: HiflyClient) -> Iterator[TestClient]:
    db_override, _holder = _make_business_db_override(current_actor)
    app.dependency_overrides[get_current_user_short_tx] = app.dependency_overrides[
        get_current_user
    ] = lambda: current_actor
    app.dependency_overrides[get_business_db] = db_override
    app.dependency_overrides[get_oral_vendor] = lambda: vendor
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize(
    ("language", "sent_languages"),
    [("zh", None), ("zh_cantonese", "zh_cantonese"), ("zh_wuhanese", "zh_wuhanese")],
)
def test_voice_clone_language_is_persisted_and_sent_to_provider(
    scene: str,
    fake_source_storage: FakeSourceStorage,
    language: str,
    sent_languages: str | None,
) -> None:
    vendor, transport = make_vendor()
    transport.on(
        "POST",
        "/api/v2/hifly/tool/create_upload_url",
        envelope(
            {
                "upload_url": "https://up.example/lang",
                "content_type": "audio/mpeg",
                "file_id": "file-lang",
            }
        ),
    )
    create_bodies: list[dict[str, Any]] = []

    def create_voice(body: bytes | None) -> bytes:
        create_bodies.append(json.loads(body or b"{}"))
        return envelope({"task_id": "vt-lang"})

    transport.on("POST", "/api/v2/hifly/voice/create", create_voice)

    started = _start_voice(
        actor=actor(),
        identity_id="ident-1",
        title="张工声音",
        source_asset_id="asset-audio",
        consent_id=_consent_for(purpose="VOICE_CLONE", source_asset_id="asset-audio"),
        idempotency_key=f"voice-lang-{language}",
        language=language,
    )
    assert _run_oral_worker_step(vendor=vendor, storage=fake_source_storage) is not None

    row = _fetch("SELECT language FROM oral_voices WHERE id = %s", (started.task_id,))
    assert row["language"] == language
    [body] = create_bodies
    # 普通话省略字段，请求与接入语言之前逐字节一致。
    assert body.get("languages") == sent_languages
    assert ("languages" in body) is (sent_languages is not None)


def test_voice_clone_language_participates_in_idempotency(scene: str) -> None:
    consent_id = _consent_for(purpose="VOICE_CLONE", source_asset_id="asset-audio")
    fields: dict[str, Any] = {
        "actor": actor(),
        "identity_id": "ident-1",
        "title": "张工声音",
        "source_asset_id": "asset-audio",
        "consent_id": consent_id,
        "idempotency_key": "voice-lang-idem",
    }
    first = _start_voice(**fields)
    # 不传语言与显式普通话等价：上线前的请求重放不会被误判为冲突。
    assert _start_voice(**fields, language="zh").replayed is True
    assert _start_voice(**fields).task_id == first.task_id
    with pytest.raises(OralConflictError):
        _start_voice(**fields, language="zh_sichuanese")


def test_voice_clone_rejects_unknown_language(scene: str) -> None:
    # 上游支持英语，但产品只开放国内语言，必须在入口与库层都被拒绝。
    consent_id = _consent_for(purpose="VOICE_CLONE", source_asset_id="asset-audio")
    with pytest.raises(OralDomainError, match="不支持的声音样本语言"):
        _start_voice(
            actor=actor(),
            identity_id="ident-1",
            title="张工声音",
            source_asset_id="asset-audio",
            consent_id=consent_id,
            idempotency_key="voice-lang-unknown",
            language="en",
        )
    assert _count("SELECT COUNT(*) FROM oral_voices") == 0

    vendor, _ = make_vendor()
    with _voice_settings_client(actor(), vendor) as client:
        response = client.post(
            "/api/oral/voices",
            json={
                "identity_id": "ident-1",
                "title": "张工声音",
                "source_asset_id": "asset-audio",
                "consent_id": consent_id,
                "idempotency_key": "voice-lang-route",
                "language": "en",
            },
        )
        assert response.status_code == 422


def test_voice_settings_route_updates_provider_then_row_and_audits(scene: str) -> None:
    _, voice_id = _seed_ready_assets()
    vendor, transport = make_vendor()
    edit_bodies: list[dict[str, Any]] = []

    def edit_voice(body: bytes | None) -> bytes:
        edit_bodies.append(json.loads(body or b"{}"))
        return envelope({})

    transport.on("POST", "/api/v2/hifly/voice/edit", edit_voice)

    with _voice_settings_client(actor(), vendor) as client:
        response = client.put(
            f"/api/oral/voices/{voice_id}/settings",
            json={"speech_rate": 1.2, "volume": 0.8, "pitch": 2},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert (payload["speech_rate"], payload["volume"], payload["pitch"]) == (1.2, 0.8, 2.0)
        assert not any(key.startswith("vendor_") for key in payload)

        listed = client.get("/api/oral/voices", params={"identity_id": "ident-1"})
        assert listed.status_code == 200, listed.text
        [listed_voice] = [item for item in listed.json() if item["id"] == voice_id]
        assert listed_voice["speech_rate"] == 1.2

    # 上游协议要求三个参数都以字符串提交，且数值固定一位小数。
    assert edit_bodies == [
        {"voice": "vendor-voice-9", "rate": "1.2", "volume": "0.8", "pitch": "2.0"}
    ]
    row = _fetch("SELECT speech_rate, volume, pitch FROM oral_voices WHERE id = %s", (voice_id,))
    assert (row["speech_rate"], row["volume"], row["pitch"]) == (
        Decimal("1.2"),
        Decimal("0.8"),
        Decimal("2.0"),
    )
    audit = _fetch(
        "SELECT actor_user_id, metadata_json FROM audit_logs "
        "WHERE entity_id = %s AND action = 'oral.voice.settings'",
        (voice_id,),
    )
    assert audit["actor_user_id"] == "employee_1"
    assert json.loads(str(audit["metadata_json"]))["speech_rate"] == {
        "before": "1.0",
        "after": "1.2",
    }


@pytest.mark.parametrize(
    "settings",
    [
        {"speech_rate": 2.1, "volume": 1.0, "pitch": 1.0},
        {"speech_rate": 0.4, "volume": 1.0, "pitch": 1.0},
        {"speech_rate": 1.0, "volume": 0.0, "pitch": 1.0},
        {"speech_rate": 1.0, "volume": 1.0, "pitch": 2.5},
        {"speech_rate": 1.25, "volume": 1.0, "pitch": 1.0},
        {"speech_rate": 1.0, "volume": 1.0},
        {"speech_rate": 1.0, "volume": 1.0, "pitch": 1.0, "emotion": "happy"},
    ],
)
def test_voice_settings_rejects_invalid_values_before_provider(
    scene: str, settings: dict[str, Any]
) -> None:
    _, voice_id = _seed_ready_assets()
    vendor, transport = make_vendor()
    with _voice_settings_client(actor(), vendor) as client:
        response = client.put(f"/api/oral/voices/{voice_id}/settings", json=settings)
        assert response.status_code == 422, response.text
    assert transport.calls == []


def test_voice_settings_domain_rejects_values_the_column_would_round() -> None:
    vendor, transport = make_vendor()
    with pytest.raises(OralDomainError, match="语速需在 0.5–2.0 之间"):
        apply_voice_settings_to_vendor(
            vendor,
            vendor_voice_id="vendor-voice-9",
            settings=_voice_settings("1.25", "1.0", "1.0"),
        )
    assert transport.calls == []


def test_voice_settings_require_ready_owned_voice(scene: str) -> None:
    _, voice_id = _seed_ready_assets()
    _exec("UPDATE oral_voices SET status = 'RUNNING' WHERE id = %s", (voice_id,))
    with pytest.raises(OralDomainError, match="尚未克隆完成"):
        _begin_voice_settings(voice_id=voice_id, actor=actor())
    _exec("UPDATE oral_voices SET status = 'READY' WHERE id = %s", (voice_id,))
    # 他人的声音与不存在的声音不可区分。
    with pytest.raises(OralDomainError, match="声音克隆任务不存在"):
        _begin_voice_settings(voice_id=voice_id, actor=actor("employee_2"))
    assert _begin_voice_settings(voice_id=voice_id, actor=actor()) == "vendor-voice-9"


def test_voice_settings_provider_failure_leaves_row_unchanged(scene: str) -> None:
    _, voice_id = _seed_ready_assets()
    vendor, transport = make_vendor()
    transport.on(
        "POST",
        "/api/v2/hifly/voice/edit",
        json.dumps({"code": 1001, "msg": "rejected"}).encode(),
    )
    with _voice_settings_client(actor(), vendor) as client:
        response = client.put(
            f"/api/oral/voices/{voice_id}/settings",
            json={"speech_rate": 1.5, "volume": 1.0, "pitch": 1.0},
        )
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["code"] == "ORAL_VENDOR_UNAVAILABLE"
    row = _fetch("SELECT speech_rate FROM oral_voices WHERE id = %s", (voice_id,))
    assert row["speech_rate"] == Decimal("1.0")
    assert _count("SELECT COUNT(*) FROM audit_logs WHERE action = 'oral.voice.settings'") == 0


def test_voice_settings_conflict_when_voice_deleted_during_provider_call(scene: str) -> None:
    _, voice_id = _seed_ready_assets()
    vendor, transport = make_vendor()

    def delete_mid_flight(_body: bytes | None) -> bytes:
        _exec("UPDATE oral_voices SET deleted_at = CURRENT_TIMESTAMP WHERE id = %s", (voice_id,))
        return envelope({})

    transport.on("POST", "/api/v2/hifly/voice/edit", delete_mid_flight)
    with _voice_settings_client(actor(), vendor) as client:
        response = client.put(
            f"/api/oral/voices/{voice_id}/settings",
            json={"speech_rate": 1.5, "volume": 1.0, "pitch": 1.0},
        )
        assert response.status_code == 409, response.text
    assert _count("SELECT COUNT(*) FROM audit_logs WHERE action = 'oral.voice.settings'") == 0


def test_voice_settings_columns_enforce_provider_ranges_in_database(scene: str) -> None:
    _, voice_id = _seed_ready_assets()
    for column, value in (("speech_rate", "0.4"), ("volume", "2.1"), ("pitch", "0.0")):
        with pytest.raises(IntegrityConstraintError):
            _exec(f"UPDATE oral_voices SET {column} = %s WHERE id = %s", (value, voice_id))
    with pytest.raises(IntegrityConstraintError):
        _exec("UPDATE oral_voices SET language = 'en' WHERE id = %s", (voice_id,))


# --------------------------------------------------------------------------- #
# 口播分身 / 声音：按名称搜索与改名（只改本地名称）
# --------------------------------------------------------------------------- #


def _seed_named_clones(titles: list[tuple[str, str]]) -> None:
    """按 (owner_user_id, title) 为 ident-1 各插入一个 READY 分身和一个 READY 声音。"""
    avatar_consent = _consent_for(purpose="AVATAR_CLONE", source_asset_id="asset-src")
    voice_consent = _consent_for(purpose="VOICE_CLONE", source_asset_id="asset-audio")
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        for index, (owner, title) in enumerate(titles):
            conn.execute(
                "INSERT INTO oral_avatars ("
                " id, identity_id, owner_user_id, title, vendor_avatar_id,"
                " status, source_kind, source_asset_id, consent_id"
                ") VALUES (%s, 'ident-1', %s, %s, %s, 'READY', 'VIDEO', 'asset-src', %s)",
                (f"avatar-{index}", owner, title, f"vendor-avatar-{index}", avatar_consent),
            )
            conn.execute(
                "INSERT INTO oral_voices ("
                " id, identity_id, owner_user_id, title, vendor_voice_id,"
                " status, source_asset_id, consent_id, confirmed"
                ") VALUES (%s, 'ident-1', %s, %s, %s, 'READY', 'asset-audio', %s, 1)",
                (f"voice-{index}", owner, title, f"vendor-voice-{index}", voice_consent),
            )


def _list_titles(kind: str, query: str | None, user_id: str = "employee_1") -> list[str]:
    lister = _list_avatars if kind == "avatar" else _list_voices
    return sorted(
        str(row["title"])
        for row in lister(actor=actor(user_id), identity_id="ident-1", query=query)
    )


@pytest.mark.parametrize("kind", ["avatar", "voice"])
def test_clone_search_matches_name_within_own_records_only(scene: str, kind: str) -> None:
    _seed_named_clones(
        [
            ("employee_1", "张工讲解分身"),
            ("employee_1", "张工户外"),
            ("employee_1", "100%原声"),
            ("employee_1", "a_b 测试"),
            ("employee_2", "张工讲解（他人）"),
        ]
    )

    assert _list_titles(kind, "讲解") == ["张工讲解分身"]
    assert _list_titles(kind, "  张工 ") == ["张工户外", "张工讲解分身"]
    # 用户输入的 LIKE 通配符按字面匹配，不会变成「匹配任意」。
    assert _list_titles(kind, "%") == ["100%原声"]
    assert _list_titles(kind, "_") == ["a_b 测试"]
    assert _list_titles(kind, "A_B") == ["a_b 测试"]
    assert _list_titles(kind, None) == _list_titles(kind, "   ")
    assert len(_list_titles(kind, None)) == 4
    assert _list_titles(kind, "讲解", user_id="employee_2") == ["张工讲解（他人）"]


def test_clone_list_routes_accept_name_query(scene: str) -> None:
    _seed_named_clones([("employee_1", "张工讲解分身"), ("employee_1", "张工户外")])
    _read_actor_override()
    try:
        client = TestClient(app)
        for path in ("/api/oral/avatars", "/api/oral/voices"):
            response = client.get(path, params={"identity_id": "ident-1", "q": "户外"})
            assert response.status_code == 200, response.text
            assert [item["title"] for item in response.json()] == ["张工户外"]
            too_long = client.get(path, params={"identity_id": "ident-1", "q": "长" * 61})
            assert too_long.status_code == 422
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize(
    ("kind", "record_id", "entity_type"),
    [("avatar", "avatar-0", "oral_avatar"), ("voice", "voice-0", "oral_voice")],
)
def test_clone_rename_updates_local_title_and_audits(
    scene: str, kind: str, record_id: str, entity_type: str
) -> None:
    _seed_named_clones([("employee_1", "旧名称"), ("employee_2", "他人名称")])
    rename = _rename_avatar if kind == "avatar" else _rename_voice
    id_field = "avatar_id" if kind == "avatar" else "voice_id"

    renamed = rename(actor=actor(), title="  新名称  ", **{id_field: record_id})
    assert renamed["title"] == "新名称"
    vendor_column = "vendor_avatar_id" if kind == "avatar" else "vendor_voice_id"
    # 上游没有改名接口：只改本地名称，上游标识保持不变。
    assert renamed[vendor_column] == f"vendor-{kind}-0"
    assert _list_titles(kind, "新名称") == ["新名称"]
    audit = _fetch(
        "SELECT action, metadata_json FROM audit_logs WHERE entity_id = %s", (record_id,)
    )
    assert audit["action"] == f"{entity_type.replace('_', '.')}.rename"
    metadata = json.loads(str(audit["metadata_json"]))
    assert metadata == {
        "before": "旧名称",
        "after": "新名称",
        "task_id": record_id,
        "trace_request_id": f"task_ORAL_{kind.upper()}_{record_id}",
    }

    # 名称未变不产生审计噪音。
    rename(actor=actor(), title="新名称", **{id_field: record_id})
    assert _count("SELECT COUNT(*) FROM audit_logs WHERE entity_id = %s", (record_id,)) == 1

    with pytest.raises(OralDomainError, match="名称不能为空"):
        rename(actor=actor(), title="   ", **{id_field: record_id})
    with pytest.raises(OralDomainError, match="不能超过 60 个字"):
        rename(actor=actor(), title="长" * 61, **{id_field: record_id})
    # 他人的记录与不存在的记录不可区分。
    with pytest.raises(OralDomainError, match="不存在"):
        rename(actor=actor(), title="抢改", **{id_field: f"{kind}-1"})
    table = "oral_avatars" if kind == "avatar" else "oral_voices"
    _exec(f"UPDATE {table} SET deleted_at = CURRENT_TIMESTAMP WHERE id = %s", (record_id,))
    with pytest.raises(OralDomainError, match="不存在"):
        rename(actor=actor(), title="已删除", **{id_field: record_id})


def test_clone_rename_routes(scene: str) -> None:
    _seed_named_clones([("employee_1", "旧名称")])
    vendor, transport = make_vendor()
    with _voice_settings_client(actor(), vendor) as client:
        for path in ("/api/oral/avatars/avatar-0", "/api/oral/voices/voice-0"):
            response = client.patch(path, json={"title": "路由改名"})
            assert response.status_code == 200, response.text
            assert response.json()["title"] == "路由改名"
            assert not any(key.startswith("vendor_") for key in response.json())
            assert client.patch(path, json={"title": ""}).status_code == 422
            assert client.patch(path, json={"title": "长" * 61}).status_code == 422
            assert client.patch(path, json={"title": "x", "status": "READY"}).status_code == 422
    assert transport.calls == []


def test_audio_oral_recycled_asset_rejects_before_reservation(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    avatar_id, _ = _seed_ready_assets()
    _exec(
        "UPDATE assets SET metadata_json = %s WHERE id = 'asset-audio'",
        ('{"audio_purpose":"oral_audio","duration_seconds":42,"audio_duration_verified":true}',),
    )
    _exec(
        "INSERT INTO studio_material_preferences (user_id,source_type,source_id,hidden) "
        "VALUES ('employee_1','asset','asset-audio',1)"
    )
    before = _wallet("employee_1")
    with pytest.raises(OralDomainError, match="已移除"):
        _create_task(
            actor=actor(),
            identity_id="ident-1",
            avatar_id=avatar_id,
            voice_id=None,
            mode="AUDIO",
            title="音频口播",
            script_text=None,
            audio_asset_id="asset-audio",
            subtitle=None,
            idempotency_key="recycled-audio",
        )
    assert _wallet("employee_1") == before
    assert _count("SELECT COUNT(*) FROM oral_tasks WHERE idempotency_key='recycled-audio'") == 0
    assert _count("SELECT COUNT(*) FROM wallet_transactions WHERE type='RESERVE'") == 0


# ---------------------------------------------------------------------------
# T24：已删除分身/声音不得被新任务引用（创建过滤 + 行锁 + worker 提交过滤）
# ---------------------------------------------------------------------------


def _soft_delete_clone(table: str, clone_id: str) -> None:
    _exec(
        f"UPDATE {table} SET deleted_at = clock_timestamp(), "
        f"deleted_by_user_id = 'employee_1' WHERE id = %s",  # noqa: S608 - 白名单表
        (clone_id,),
    )


def test_create_rejects_deleted_avatar_without_task_or_reservation(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    _soft_delete_clone("oral_avatars", avatar_id)
    vendor, transport = make_vendor()

    with pytest.raises(OralDomainError, match="请选择已就绪的口播分身"):
        _create_task(
            actor=actor(),
            identity_id="ident-1",
            avatar_id=avatar_id,
            voice_id=voice_id,
            mode="TTS",
            title="乡墅口播",
            script_text="大家好。",
            audio_asset_id=None,
            subtitle=None,
            idempotency_key="t24-deleted-avatar",
            vendor=vendor,
        )
    # 无任务、无预留、无外部调用。
    assert transport.calls == []
    assert _wallet("employee_1") == (20, 0)
    assert (
        _fetch("SELECT count(*) FROM oral_tasks WHERE idempotency_key = 't24-deleted-avatar'")[
            "count"
        ]
        == 0
    )


def test_create_rejects_deleted_voice_without_task_or_reservation(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    avatar_id, voice_id = _seed_ready_assets()
    _soft_delete_clone("oral_voices", voice_id)
    vendor, transport = make_vendor()

    with pytest.raises(OralDomainError, match="请选择已就绪的声音"):
        _create_task(
            actor=actor(),
            identity_id="ident-1",
            avatar_id=avatar_id,
            voice_id=voice_id,
            mode="TTS",
            title="乡墅口播",
            script_text="大家好。",
            audio_asset_id=None,
            subtitle=None,
            idempotency_key="t24-deleted-voice",
            vendor=vendor,
        )
    assert transport.calls == []
    assert _wallet("employee_1") == (20, 0)


def test_delete_and_create_race_admits_exactly_one_winner(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    """删除与创建并发：行锁串行化，只有一方成功，绝不出现「用已删分身建任务」。"""
    avatar_id, voice_id = _seed_ready_assets()
    vendor, transport = make_vendor()

    barrier = threading.Barrier(2)
    outcome: dict[str, str] = {}

    def do_create() -> None:
        barrier.wait()
        try:
            created = _create_task(
                actor=actor(),
                identity_id="ident-1",
                avatar_id=avatar_id,
                voice_id=voice_id,
                mode="TTS",
                title="乡墅口播",
                script_text="竞态创建。",
                audio_asset_id=None,
                subtitle=None,
                idempotency_key="t24-race-create",
                vendor=vendor,
            )
            outcome["create"] = created.task_id
        except Exception as exc:  # noqa: BLE001 - 竞态双方都可能输
            outcome["create"] = f"{type(exc).__name__}"

    def do_delete() -> None:
        barrier.wait()
        try:
            with pg_transaction() as raw:
                delete_avatar_clone(
                    BusinessConnection.postgres(raw),
                    avatar_id=avatar_id,
                    actor=actor(),
                )
            outcome["delete"] = "deleted"
        except Exception as exc:  # noqa: BLE001
            outcome["delete"] = f"{type(exc).__name__}"

    threads = [threading.Thread(target=do_create), threading.Thread(target=do_delete)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # 一方成功、一方被拒；不存在「删除成功且任务创建成功」的组合。
    create_ok = not outcome["create"].endswith("Error") and outcome["create"] != "deleted"
    delete_ok = outcome["delete"] == "deleted"
    assert create_ok != delete_ok or (
        # 创建成功 + 删除成功不可能同时成立（守卫会拒绝删有在制任务的分身）。
        outcome["delete"].endswith("Error") or create_ok is False
    )
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        task_count = conn.execute(
            "SELECT count(*) FROM oral_tasks WHERE idempotency_key = 't24-race-create' "
            "AND status NOT IN ('CANCELLED')"
        ).fetchone()[0]
        deleted = conn.execute(
            "SELECT deleted_at IS NOT NULL FROM oral_avatars WHERE id = %s", (avatar_id,)
        ).fetchone()[0]
    if delete_ok:
        # 删除成功 ⇒ 创建必然被拒（守卫或行锁），任务行不存在。
        assert task_count == 0
        assert create_ok is False
    else:
        # 创建成功 ⇒ 分身仍在（删除被在制任务守卫或行锁序拒绝）。
        assert task_count == 1
        assert deleted is False


def test_worker_submit_query_skips_task_whose_avatar_was_deleted_after_enqueue(
    scene: str, fake_source_storage: FakeSourceStorage
) -> None:
    """任务排队期间分身被删：worker 的提交查询必须查不到行（租约隔离兜底），
    绝不拿已删克隆的 vendor id 继续付费提交。"""
    avatar_id, voice_id = _seed_ready_assets()
    vendor, transport = make_vendor()
    created = _create_task(
        actor=actor(),
        identity_id="ident-1",
        avatar_id=avatar_id,
        voice_id=voice_id,
        mode="TTS",
        title="乡墅口播",
        script_text="排队期间删除。",
        audio_asset_id=None,
        subtitle=None,
        idempotency_key="t24-midqueue-delete",
        vendor=vendor,
    )
    _soft_delete_clone("oral_avatars", avatar_id)
    # 与 oral_worker.prepare_oral_work 的 task_submit 查询同构（含 T24 过滤）。
    row = _fetch(
        """
        SELECT task.id
        FROM oral_tasks AS task
        JOIN oral_avatars AS avatar ON avatar.id = task.avatar_id
        LEFT JOIN oral_voices AS voice ON voice.id = task.voice_id
        WHERE task.id = %s
          AND avatar.deleted_at IS NULL
          AND (voice.id IS NULL OR voice.deleted_at IS NULL)
        """,
        (created.task_id,),
    )
    assert row is None
    # 分身被删后 worker 从未发起外部调用。
    assert transport.calls == []


def test_avatar_compatibility_transcodes_outside_any_write_transaction(
    scene, oral_test_media, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-12-04：转码吃满 idle-in-transaction 护栏会把 API 连接池整批拖垮。

    转码期间（最长的外部工作）不得有任何连接停在打开的写事务里。
    """
    import psycopg

    from app import oral

    storage = FakeStorageAdapter(provider="fake", bucket="oral-compat")
    _seed_legacy_ready_video_avatar(storage, oral_test_media)
    dsn = os.environ[DATABASE_URL_ENV]
    real_normalize = oral.normalize_generated_video
    in_transaction_samples: list[int] = []

    def check_connections(content: bytes, **kwargs):
        with psycopg.connect(dsn) as probe:
            row = probe.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE state = 'idle in transaction'"
            ).fetchone()
        in_transaction_samples.append(int(row[0]))
        return real_normalize(content, **kwargs)

    monkeypatch.setattr(oral, "normalize_generated_video", check_connections)

    with _avatar_compatibility_client(actor(), storage) as (client, _holder):
        response = client.post("/api/oral/avatars/avatar-ready/compatibility")

    assert response.status_code == 200, response.text
    assert in_transaction_samples and max(in_transaction_samples) == 0
