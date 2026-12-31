"""CW-030 — per-worker-class PG claim / lease / recovery matrix.

Every formally supported task class is verified on the real PostgreSQL lane
through the exact claim/complete/fail functions the production PG worker loop
(``run_pg_worker_once``) uses, in fenced ``pg_transaction`` blocks:

- 独立任务 (independent ``generation_batches`` riding the shared generation
  machinery): 2-worker double claim, expired lease → SUBMISSION_UNCERTAIN +
  slot release, late duplicate uncertainty cannot disturb a replacement task,
  worker settle with exactly-once billing, crash after claim leaves a durable
  RUNNING that never blind-resubmits;
- 首帧/联系表 (the shared ``image_tasks`` state machine): double claim,
  expired lease quarantined to ``IMAGE_TASK_LEASE_EXPIRED`` or resumed from a
  recoverable checkpoint, stale-lease failure is a no-op, and the
  submission fence splits SUBMISSION_UNCERTAIN from retryable FAILED;
- 人物图 (``character_generation_tasks``): SKIP LOCKED double-claim guard,
  expired lease with attempts left is recoverable, exhausted attempts fail
  closed (this class has no SUBMISSION_UNCERTAIN semantics — registered as
  the CW-002 known limitation);
- 源帧 (``source_frame_tasks``): double claim is exclusive, an expired task
  fails closed to manual recovery (never auto-retried), and the degraded
  worker round processes source frames locally when quality settings are
  missing;
- 文案改写 (``script_rewrite_tasks``): exclusivity, expired submission
  quarantined without recalling the provider, a 504 after submission lands in
  SUBMISSION_UNCERTAIN, a stale-lease completion cannot overwrite recovered
  state, and the worker settles on PG;
- ASR (``script_from_audio_tasks``): exclusivity, expired pre-submission
  leases reset to PENDING while expired in-flight submissions quarantine,
  provider failure is terminal without blind resubmit, and the durable audio
  receipt survives a retry;
- 混合队列/两设备: mixed H3 + independent rounds rotate within the frozen
  per-user ``running<=1`` slot and the ``_FAIR_QUEUE_MAX_ROUNDS`` bound, and a
  second device cannot grow the same user's running slot from 1 to 2.

Per CW-002's signed scope the fair queue covers H3/独立/口播; 图片/文案/ASR
have no fairness rotation and this suite registers (not fakes) that limit.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from typing import Any, cast

# Set HMAC key before importing app modules (audit writers require it).
os.environ.setdefault(
    "VIDEO_REPLICA_ADMIN_SESSION_HMAC_KEY",
    "test-key-for-cw030-worker-matrix-tests-minimum-48-bytes-long-1",
)

import psycopg
import pytest
from fastapi import HTTPException
from pg_test_kit import (
    create_test_database,
    drop_test_database,
    require_pg_or_explicit_skip,
    upgrade_test_database_to_head,
)
from psycopg.rows import dict_row

from app.character_identity import character_error
from app.character_image_generation import acquire_character_generation_task
from app.db_pg import DATABASE_URL_ENV, close_pg_pool, pg_transaction
from app.db_portable import BusinessConnection
from app.first_frames import (
    ImageProviderFailed,
    ImageProviderResultUnusable,
    RetryableImageProviderFailed,
    first_frame_error,
)
from app.generation import (
    acquire_generation_task_lease,
    mark_expired_active_leases_needing_attention,
    mark_task_submission_uncertain,
)
from app.generation_worker import (
    _cleanup_audio_objects,
    _worker_transaction,
    run_pg_worker_once,
    run_pg_worker_round,
)
from app.image_tasks import (
    acquire_character_sheet_task,
    acquire_first_frame_task,
    fail_image_task,
    rate_limit_backoff_seconds,
    record_image_task_provider,
    save_first_frame_provider_submission,
)
from app.script_from_audio import (
    acquire_script_from_audio_task,
    fail_script_from_audio_task,
    prepare_script_from_audio_task,
)
from app.script_rewrite import (
    _script_rewrite_request_hash,
    acquire_script_rewrite_task,
    complete_script_rewrite_task,
    fail_script_rewrite_task,
    mark_script_rewrite_submission_started,
    prepare_script_rewrite_task,
)
from app.source_frames import ExtractedSourceFrame, acquire_source_frame_task
from app.storage import FakeStorageAdapter

CW030_DB_NAME = "cw030_worker_matrix_test"

DEFAULT_DSN = "postgresql://testuser:testpass@localhost:5433/customer_v3_test"

_MATRIX_CLEANUP_ORDER = (
    "replica_pipeline_submit_intents",
    "replica_pipeline_tasks",
    "viral_copy_upload_receipts",
    "viral_keyword_runs",
    "viral_content_usage_events",
    "viral_content_sources",
    "viral_script_cache",
    # Reset only this isolated fixture, including new immutable billing descendants.
    "wallet_transactions",
    "generation_task_operations",
    "external_call_logs",
    "operation_cost_records",
    "generation_tasks",
    "generation_batches",
    "script_rewrite_tasks",
    "script_from_audio_tasks",
    "source_frame_tasks",
    "first_frame_tasks",
    "character_sheet_tasks",
    "character_generation_tasks",
    "character_assets",
    "character_versions",
    "character_personas",
    "person_identities",
    "user_queue_cursors",
    "audit_logs",
    "assets",
    "versions",
    "projects",
    "internal_access_tokens",
    "recharge_orders",
    "wallets",
    "users",
    "runtime_settings",
    "billing_tariffs",
)

_REQUEST_SNAPSHOT = '{"output_duration_seconds": 10, "resolution": "768P"}'
_PROMPT_SNAPSHOT = '{"prompt_text": "a cat", "first_frame_uri": "cos://bucket/ff.jpg"}'

_SHA_A = "a" * 64
_FIRST_FRAME_CHECKPOINT_JSON = (
    '{"execution": {"provider": "fake-image", "model": "fake-image-model"},'
    ' "checkpoint": {"schema_version": 1, "candidates": ['
    '{"index": 0, "storage_uri": "fake://generation-results/candidate-0.png",'
    ' "sha256": "' + _SHA_A + '", "size_bytes": 9, "content_type": "image/png",'
    ' "quality": {"passed": true}}]}}'
)


def _pg_dsn() -> str:
    return os.environ.get("TEST_POSTGRESQL_URL", DEFAULT_DSN)


@pytest.fixture(scope="module")
def matrix_dsn() -> Iterator[str]:
    require_pg_or_explicit_skip(_pg_dsn())
    dsn = create_test_database(CW030_DB_NAME)
    upgrade_test_database_to_head(dsn)
    try:
        yield dsn
    finally:
        drop_test_database(CW030_DB_NAME)


@pytest.fixture()
def pg_state(matrix_dsn: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    close_pg_pool()
    monkeypatch.setenv(DATABASE_URL_ENV, matrix_dsn)
    monkeypatch.delenv("VIDEO_REPLICA_CUSTOMER_PRODUCTION", raising=False)
    monkeypatch.delenv("VIDEO_REPLICA_FAKE_H3_OUTCOME", raising=False)
    yield matrix_dsn
    close_pg_pool()


# ---------------------------------------------------------------------------
# Raw-seed helpers (worker-identical rows, no route machinery)
# ---------------------------------------------------------------------------


def _exec(dsn: str, sql: str, params: tuple[Any, ...] = ()) -> None:
    with psycopg.connect(dsn, autocommit=True) as pg:
        pg.execute(sql, params)


def _rows(dsn: str, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as pg:
        found = pg.execute(sql, params).fetchall()
        return [dict(row) for row in found]


def _one(dsn: str, sql: str, params: tuple[Any, ...] = ()) -> Any:
    with psycopg.connect(dsn, autocommit=True) as pg:
        row = pg.execute(sql, params).fetchone()
        return None if row is None else row[0]


def _truncate(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as pg:
        pg.execute("SET session_replication_role = replica")
        pg.execute("TRUNCATE " + ",".join(_MATRIX_CLEANUP_ORDER) + " CASCADE")
        pg.execute("SET session_replication_role = DEFAULT")


def _seed_base(dsn: str, *, fair_queue: bool = True) -> None:
    _truncate(dsn)
    _exec(
        dsn,
        "INSERT INTO runtime_settings ("
        " id, max_generation_count_per_batch, max_concurrent_h3_tasks,"
        " internal_base_unit_price_fen, min_recharge_fen, recharge_step_fen,"
        " fair_queue_enabled"
        ") VALUES (1, 4, 100, 1000, 10000, 1000, %s)",
        (fair_queue,),
    )
    _exec(
        dsn,
        "INSERT INTO users (id, username, display_name, role) VALUES"
        " ('u1', 'u1', 'User One', 'employee'),"
        " ('u2', 'u2', 'User Two', 'user'),"
        " ('u3', 'u3', 'User Three', 'user')",
    )
    _exec(
        dsn,
        "INSERT INTO wallets (user_id, available_credits, reserved_credits) VALUES"
        " ('u1', 1000, 0), ('u2', 1000, 0), ('u3', 1000, 0)",
    )
    _exec(
        dsn,
        "INSERT INTO projects (id, name, owner_user_id) VALUES ('proj-1', 'CW030 Matrix', 'u1')",
    )
    _exec(
        dsn,
        "INSERT INTO versions (id, project_id, kind, version_number, payload_json) VALUES"
        " ('pv-1', 'proj-1', 'video', 1, '{}')",
    )
    _exec(
        dsn,
        "INSERT INTO person_identities (id, owner_user_id, display_name,"
        " authorization_status) VALUES ('identity-owned', 'u1', '张工', 'AUTHORIZED')",
    )


def _seed_generation_task(
    dsn: str,
    *,
    task_id: str,
    user_id: str,
    batch_id: str | None = None,
    creation_kind: str = "replica",
    project_id: str | None = "proj-1",
    provider: str = "fake_h3",
    status: str = "PENDING",
) -> str:
    batch = batch_id or f"batch-{task_id}"
    _exec(
        dsn,
        "INSERT INTO generation_batches ("
        " id, project_id, created_by_user_id, idempotency_key,"
        " request_hash, request_snapshot_json, status, creation_kind"
        ") VALUES (%s, %s, %s, %s, %s, %s, 'QUEUED', %s)",
        (
            batch,
            project_id,
            user_id,
            f"ik-{batch}",
            f"rh-{batch}",
            _REQUEST_SNAPSHOT,
            creation_kind,
        ),
    )
    _exec(
        dsn,
        "INSERT INTO generation_tasks ("
        " id, batch_id, generation_mode, provider, model,"
        " status, archive_status, quality_status,"
        " prompt_version_id, prompt_snapshot_json, next_poll_at"
        ") VALUES (%s, %s, 'I2V', %s, 'h3', %s, 'PENDING', 'PENDING', 'pv-1', %s, NULL)",
        (task_id, batch, provider, status, _PROMPT_SNAPSHOT),
    )
    _exec(
        dsn,
        "INSERT INTO user_queue_cursors (user_id, last_dispatched_at, running_tasks_count)"
        " VALUES (%s, now(), 0) ON CONFLICT (user_id) DO NOTHING",
        (user_id,),
    )
    return task_id


def _acquire(dsn: str, worker_id: str) -> Any:
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        return acquire_generation_task_lease(conn, worker_id=worker_id)


def _cursor_count(dsn: str, user_id: str) -> int:
    value = _one(
        dsn,
        "SELECT running_tasks_count FROM user_queue_cursors WHERE user_id = %s",
        (user_id,),
    )
    return -1 if value is None else int(value)


def _task_status(dsn: str, table: str, task_id: str) -> str | None:
    return cast(str | None, _one(dsn, f"SELECT status FROM {table} WHERE id = %s", (task_id,)))


def _run_worker(worker_id: str, *, max_tasks: int | None = 1) -> int:
    storage = FakeStorageAdapter(provider="cos", bucket="bucket")
    return run_pg_worker_once(worker_id=worker_id, storage=storage, max_tasks=max_tasks)


# ---------------------------------------------------------------------------
# A. 独立任务 — shared generation machinery, independent-kind seeds
# ---------------------------------------------------------------------------


def test_independent_double_claim_is_exclusive(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_generation_task(
        pg_state, task_id="ind-1", user_id="u1", creation_kind="independent", project_id=None
    )
    first = _acquire(pg_state, "worker-a")
    assert first is not None
    assert str(first["id"]) == "ind-1"
    second = _acquire(pg_state, "worker-b")
    assert second is None, "the same independent task must never be claimed twice"
    assert _cursor_count(pg_state, "u1") == 1


def test_independent_expired_lease_marks_uncertain_and_releases_slot(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_generation_task(
        pg_state, task_id="ind-1", user_id="u1", creation_kind="independent", project_id=None
    )
    lease = _acquire(pg_state, "worker-a")
    assert lease is not None
    _exec(
        pg_state,
        "UPDATE generation_tasks SET locked_until = now() - interval '5 minutes' WHERE id = %s",
        ("ind-1",),
    )
    with pg_transaction() as raw:
        mark_expired_active_leases_needing_attention(BusinessConnection.postgres(raw))
    assert _cursor_count(pg_state, "u1") == 0
    assert _task_status(pg_state, "generation_tasks", "ind-1") == "SUBMISSION_UNCERTAIN"
    replacement = _acquire(pg_state, "worker-b")
    assert replacement is None, "an uncertain task must not be silently resubmitted"


def test_independent_late_uncertainty_cannot_disturb_replacement(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_generation_task(
        pg_state, task_id="ind-1", user_id="u1", creation_kind="independent", project_id=None
    )
    lease = _acquire(pg_state, "worker-a")
    assert lease is not None
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        mark_task_submission_uncertain(
            conn,
            lease=lease,
            message="POST timed out",
            provider_task_id="prov-ind-1",
        )
    assert _cursor_count(pg_state, "u1") == 0
    # A replacement task takes the freed slot; a late duplicate uncertainty
    # signal for the old task must not touch the replacement's slot.
    _seed_generation_task(
        pg_state, task_id="ind-2", user_id="u1", creation_kind="independent", project_id=None
    )
    replacement = _acquire(pg_state, "worker-b")
    assert replacement is not None
    assert _cursor_count(pg_state, "u1") == 1
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        mark_task_submission_uncertain(
            conn,
            lease=lease,
            message="duplicate late signal",
            provider_task_id="prov-ind-1",
        )
    assert _cursor_count(pg_state, "u1") == 1, "late duplicate uncertainty must not double-count"
    assert _task_status(pg_state, "generation_tasks", "ind-2") == "SUBMITTING"


def test_independent_worker_settles_exactly_once_on_pg(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_generation_task(
        pg_state, task_id="ind-1", user_id="u1", creation_kind="independent", project_id=None
    )
    # The creation route commits the RESERVE (billing_round 1) before the
    # task is claimable; the worker owns the SETTLE side of the round.
    _exec(
        pg_state,
        "UPDATE wallets SET available_credits = 999, reserved_credits = 1 WHERE user_id = 'u1'",
    )
    _exec(
        pg_state,
        "INSERT INTO wallet_transactions ("
        " id, user_id, type, available_delta, reserved_delta, task_id,"
        " billing_round, idempotency_key"
        ") VALUES ('wt-ind-1-r1', 'u1', 'RESERVE', -1, 1, 'ind-1', 1, 'reserve:ind-1:1')",
    )
    processed = _run_worker("cw030-independent-worker")
    final = _rows(
        pg_state,
        "SELECT status, error_code, error_message_redacted FROM generation_tasks"
        " WHERE id = 'ind-1'",
    )[0]
    assert processed == 1, final
    assert final["status"] == "SUCCEEDED", final
    ledger = _rows(
        pg_state,
        "SELECT type, billing_round FROM wallet_transactions WHERE task_id = 'ind-1'"
        " ORDER BY billing_round, type",
    )
    assert [(str(r["type"]), int(r["billing_round"])) for r in ledger] == [
        ("RESERVE", 1),
        ("SETTLE", 1),
    ], ledger
    assert _one(pg_state, "SELECT reserved_credits FROM wallets WHERE user_id = 'u1'") == 0


def test_independent_crash_after_claim_never_blind_resubmits(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_generation_task(
        pg_state, task_id="ind-1", user_id="u1", creation_kind="independent", project_id=None
    )
    lease = _acquire(pg_state, "worker-a")
    assert lease is not None
    # The claim transaction committed the durable SUBMITTING lease; a crash
    # here must never silently re-fire the paid provider from a fresh worker.
    assert _task_status(pg_state, "generation_tasks", "ind-1") == "SUBMITTING"
    _exec(
        pg_state,
        "UPDATE generation_tasks SET locked_until = now() - interval '5 minutes' WHERE id = %s",
        ("ind-1",),
    )
    processed = _run_worker("restart-worker")
    assert processed == 0, "the restart must not blind-resubmit the uncertain task"
    assert _task_status(pg_state, "generation_tasks", "ind-1") == "SUBMISSION_UNCERTAIN"


# ---------------------------------------------------------------------------
# B/C. 首帧 + 联系表 — the shared image_tasks state machine
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "shot",
    [
        {"subject": "主讲人", "person_count": 3},
        {"subject": "主讲人"},
    ],
)
def test_first_frame_generation_gate_accepts_multi_person_and_legacy_analysis(
    pg_state: str, shot: dict[str, Any]
) -> None:
    from app.first_frames import require_readable_video_analysis

    _seed_base(pg_state)
    _exec(
        pg_state,
        "INSERT INTO versions (id,project_id,kind,version_number,payload_json) "
        "VALUES ('analysis-1','proj-1','analysis',1,%s)",
        (json.dumps({"analysis": {"shots": [shot]}}),),
    )

    with pg_transaction() as raw:
        require_readable_video_analysis(
            BusinessConnection.postgres(raw),
            project_id="proj-1",
        )


def _seed_image_task(
    dsn: str,
    *,
    table: str,
    task_id: str,
    user_id: str = "u1",
    status: str = "PENDING",
    result_json: str | None = None,
    attempt: int = 0,
) -> None:
    locked_by = user_id if status == "RUNNING" else None
    if table == "first_frame_tasks":
        _exec(
            dsn,
            "INSERT INTO first_frame_tasks ("
            " id, created_by_user_id, project_id, idempotency_key, request_hash,"
            " request_json, result_json, status, attempt, locked_by"
            ") VALUES (%s, %s, 'proj-1', %s, %s, '{}', %s, %s, %s, %s)",
            (
                task_id,
                user_id,
                f"ik-{task_id}",
                f"rh-{task_id}",
                result_json,
                status,
                attempt,
                locked_by,
            ),
        )
    else:
        _exec(
            dsn,
            "INSERT INTO character_sheet_tasks ("
            " id, created_by_user_id, identity_id, idempotency_key, request_hash,"
            " request_json, result_json, status, attempt, locked_by, operation,"
            " source_storage_uri, source_content_type, source_sha256, source_size_bytes"
            ") VALUES (%s, %s, 'identity-owned', %s, %s, '{}', %s, %s, %s, %s, 'CREATE',"
            " 'fake://sf-uploads/identity-owned.png', 'image/png', '" + "f" * 64 + "', 9)",
            (
                task_id,
                user_id,
                f"ik-{task_id}",
                f"rh-{task_id}",
                result_json,
                status,
                attempt,
                locked_by,
            ),
        )


def _expire_running_lease(dsn: str, table: str, task_id: str) -> None:
    _exec(
        dsn,
        f"UPDATE {table} SET locked_until = now() - interval '5 minutes' WHERE id = %s",
        (task_id,),
    )


def test_first_frame_double_claim_is_exclusive(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="ff-1")
    with pg_transaction() as raw:
        first = acquire_first_frame_task(BusinessConnection.postgres(raw), worker_id="worker-a")
    assert first is not None
    assert first.id == "ff-1"
    with pg_transaction() as raw:
        second = acquire_first_frame_task(BusinessConnection.postgres(raw), worker_id="worker-b")
    assert second is None
    assert _task_status(pg_state, "first_frame_tasks", "ff-1") == "RUNNING"


def test_first_frame_expired_without_checkpoint_is_quarantined(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_image_task(
        pg_state,
        table="first_frame_tasks",
        task_id="ff-1",
        status="RUNNING",
        attempt=3,
    )
    _expire_running_lease(pg_state, "first_frame_tasks", "ff-1")
    # attempt>=3: no checkpoint resume, no retry — quarantine to UNCERTAIN.
    with pg_transaction() as raw:
        lease = acquire_first_frame_task(BusinessConnection.postgres(raw), worker_id="worker-a")
    assert lease is None
    row = _rows(
        pg_state,
        "SELECT status, error_code FROM first_frame_tasks WHERE id = 'ff-1'",
    )[0]
    assert row["status"] == "SUBMISSION_UNCERTAIN"
    assert row["error_code"] == "IMAGE_TASK_LEASE_EXPIRED"


def test_first_frame_expired_with_checkpoint_resumes(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_image_task(
        pg_state,
        table="first_frame_tasks",
        task_id="ff-1",
        status="RUNNING",
        attempt=1,
        result_json=_FIRST_FRAME_CHECKPOINT_JSON,
    )
    _expire_running_lease(pg_state, "first_frame_tasks", "ff-1")
    with pg_transaction() as raw:
        lease = acquire_first_frame_task(BusinessConnection.postgres(raw), worker_id="worker-a")
    # The resume marker is transient (the claim clears error_code); the
    # resume is proven by attempt 1->2 under the new owner — a
    # non-recoverable task would have been quarantined at attempt 1.
    row = _rows(
        pg_state,
        "SELECT status, attempt, locked_by FROM first_frame_tasks WHERE id = 'ff-1'",
    )[0]
    assert row["status"] == "RUNNING"
    assert row["locked_by"] == "worker-a"
    assert int(row["attempt"]) == 2
    assert lease is not None and lease.id == "ff-1"


def test_first_frame_expiry_scan_does_not_steal_a_new_lease(
    pg_state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """两条真实连接在读取过期检查点与回收之间交错，原任务只能被恢复一次。"""
    from app import image_tasks

    _seed_base(pg_state)
    _seed_image_task(
        pg_state,
        table="first_frame_tasks",
        task_id="ff-race",
        status="RUNNING",
        attempt=1,
        result_json=_FIRST_FRAME_CHECKPOINT_JSON,
    )
    _expire_running_lease(pg_state, "first_frame_tasks", "ff-race")
    check = image_tasks._read_first_frame_result
    claims = []

    def concurrent_claim(payload: object) -> image_tasks._FirstFrameResult:
        monkeypatch.setattr(image_tasks, "_read_first_frame_result", check)
        with psycopg.connect(pg_state) as other:
            other.execute("SET LOCAL lock_timeout = '1s'")
            claims.append(
                acquire_first_frame_task(BusinessConnection.postgres(other), worker_id="b")
            )
        return check(payload)

    monkeypatch.setattr(image_tasks, "_read_first_frame_result", concurrent_claim)
    with pg_transaction() as raw:
        claims.append(acquire_first_frame_task(BusinessConnection.postgres(raw), worker_id="a"))
    assert len(claims) == 2
    assert [claim.attempt for claim in claims if claim is not None] == [2]


def test_first_frame_stale_lease_failure_is_a_noop(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="ff-1")
    with pg_transaction() as raw:
        lease = acquire_first_frame_task(BusinessConnection.postgres(raw), worker_id="worker-a")
    assert lease is not None
    # The lease is lost (quarantined underneath the stale worker).
    _exec(
        pg_state,
        "UPDATE first_frame_tasks SET status = 'SUBMISSION_UNCERTAIN',"
        " error_code = 'IMAGE_TASK_LEASE_EXPIRED', locked_by = NULL,"
        " locked_until = NULL WHERE id = 'ff-1'",
    )
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        fail_image_task(
            conn,
            table="first_frame_tasks",
            lease=lease,
            cause=RuntimeError("late provider failure from the stale worker"),
            submission_started=True,
        )
    row = _rows(pg_state, "SELECT status, error_code FROM first_frame_tasks WHERE id = 'ff-1'")[0]
    assert row["status"] == "SUBMISSION_UNCERTAIN", (
        "the stale worker's late failure must not overwrite the recovered state"
    )
    assert row["error_code"] == "IMAGE_TASK_LEASE_EXPIRED"


@pytest.mark.parametrize("action", ["renew", "provider", "checkpoint", "prepare"])
def test_first_frame_stale_attempt_cannot_change_checkpoint_or_lease(pg_state: str, action: str):
    from app.image_tasks import (
        _require_owned_task,
        record_image_task_provider,
        renew_image_task_lease,
        save_first_frame_task_checkpoint,
    )

    _seed_base(pg_state)
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="late-image")
    with pg_transaction() as raw:
        lease = acquire_first_frame_task(BusinessConnection.postgres(raw), worker_id="reused-id")
    assert lease is not None
    _exec(pg_state, "UPDATE first_frame_tasks SET attempt=attempt+1 WHERE id='late-image'")
    with pytest.raises(RuntimeError, match="lease was lost"):
        with pg_transaction() as raw:
            conn = BusinessConnection.postgres(raw)
            if action == "renew":
                renew_image_task_lease(conn, table="first_frame_tasks", lease=lease)
            elif action == "provider":
                record_image_task_provider(
                    conn, table="first_frame_tasks", lease=lease, provider="old", model="old"
                )
            elif action == "checkpoint":
                save_first_frame_task_checkpoint(conn, lease=lease, candidates=[])
            else:
                _require_owned_task(conn, "first_frame_tasks", lease)


def test_first_frame_submission_fence_splits_uncertain_and_retryable(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="ff-1")
    with pg_transaction() as raw:
        lease = acquire_first_frame_task(BusinessConnection.postgres(raw), worker_id="worker-a")
    assert lease is not None
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        fail_image_task(
            conn,
            table="first_frame_tasks",
            lease=lease,
            cause=RuntimeError("provider transport dropped after submission"),
            submission_started=True,
        )
    row = _rows(pg_state, "SELECT status, retryable FROM first_frame_tasks WHERE id = 'ff-1'")[0]
    assert row["status"] == "SUBMISSION_UNCERTAIN"
    assert int(row["retryable"]) == 0

    _seed_image_task(pg_state, table="first_frame_tasks", task_id="ff-2")
    with pg_transaction() as raw:
        lease2 = acquire_first_frame_task(BusinessConnection.postgres(raw), worker_id="worker-a")
    assert lease2 is not None
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        fail_image_task(
            conn,
            table="first_frame_tasks",
            lease=lease2,
            cause=RuntimeError("storage unavailable before any provider call"),
            submission_started=False,
        )
    row2 = _rows(pg_state, "SELECT status, retryable FROM first_frame_tasks WHERE id = 'ff-2'")[0]
    assert row2["status"] == "FAILED"
    assert int(row2["retryable"]) == 1


def test_character_sheet_double_claim_and_expiry(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_image_task(pg_state, table="character_sheet_tasks", task_id="cs-1")
    with pg_transaction() as raw:
        first = acquire_character_sheet_task(BusinessConnection.postgres(raw), worker_id="worker-a")
    assert first is not None
    with pg_transaction() as raw:
        second = acquire_character_sheet_task(
            BusinessConnection.postgres(raw), worker_id="worker-b"
        )
    assert second is None
    # Expire the RUNNING lease; the next acquire quarantines it (no checkpoint
    # resume exists for contact sheets).
    _expire_running_lease(pg_state, "character_sheet_tasks", "cs-1")
    with pg_transaction() as raw:
        third = acquire_character_sheet_task(BusinessConnection.postgres(raw), worker_id="worker-b")
    assert third is None
    row = _rows(
        pg_state,
        "SELECT status, error_code FROM character_sheet_tasks WHERE id = 'cs-1'",
    )[0]
    assert row["status"] == "SUBMISSION_UNCERTAIN"
    assert row["error_code"] == "IMAGE_TASK_LEASE_EXPIRED"


def test_character_sheet_uncertain_expires_to_failed_after_window(pg_state: str) -> None:
    """人物五视图上游是同步接口、无任务号可回查：UNCERTAIN 不可能自愈。

    超过窗口后自动落 FAILED（额度在落 UNCERTAIN 时已解冻，这里不再动钱），
    客户端走现成的「失败可重新生成」路径解锁创建入口；未到窗口的保持
    UNCERTAIN，不被误杀。
    """
    _seed_base(pg_state)
    _seed_image_task(
        pg_state, table="character_sheet_tasks", task_id="cs-exp", status="SUBMISSION_UNCERTAIN"
    )
    _exec(
        pg_state,
        "UPDATE character_sheet_tasks"
        " SET completed_at = now() - interval '6 minutes' WHERE id = 'cs-exp'",
    )
    _seed_image_task(
        pg_state, table="character_sheet_tasks", task_id="cs-fresh", status="SUBMISSION_UNCERTAIN"
    )
    _exec(
        pg_state,
        "UPDATE character_sheet_tasks"
        " SET completed_at = now() - interval '2 minutes' WHERE id = 'cs-fresh'",
    )
    with pg_transaction() as raw:
        lease = acquire_character_sheet_task(BusinessConnection.postgres(raw), worker_id="worker-a")
    assert lease is None
    expired = _rows(
        pg_state,
        "SELECT status, error_code, error_message_redacted, retryable"
        " FROM character_sheet_tasks WHERE id = 'cs-exp'",
    )[0]
    assert expired["status"] == "FAILED"
    assert expired["error_code"] == "IMAGE_TASK_SUBMISSION_EXPIRED"
    assert "额度已释放" in str(expired["error_message_redacted"])
    assert int(expired["retryable"]) == 1
    fresh = _rows(pg_state, "SELECT status FROM character_sheet_tasks WHERE id = 'cs-fresh'")[0]
    assert fresh["status"] == "SUBMISSION_UNCERTAIN"


def test_first_frame_uncertain_is_not_auto_expired(pg_state: str) -> None:
    """首帧上游有任务号与回执续查通道：UNCERTAIN 保持人工核对，不自动转失败。"""
    _seed_base(pg_state)
    _seed_image_task(
        pg_state, table="first_frame_tasks", task_id="ff-exp", status="SUBMISSION_UNCERTAIN"
    )
    _exec(
        pg_state,
        "UPDATE first_frame_tasks"
        " SET completed_at = now() - interval '30 minutes' WHERE id = 'ff-exp'",
    )
    with pg_transaction() as raw:
        lease = acquire_first_frame_task(BusinessConnection.postgres(raw), worker_id="worker-a")
    assert lease is None
    row = _rows(pg_state, "SELECT status FROM first_frame_tasks WHERE id = 'ff-exp'")[0]
    assert row["status"] == "SUBMISSION_UNCERTAIN"


# ---------------------------------------------------------------------------
# D. 人物图 — character_generation_tasks (no SUBMISSION_UNCERTAIN semantics:
# registered CW-002 limitation; failure closes through attempt exhaustion)
# ---------------------------------------------------------------------------


def _seed_character_domain(dsn: str) -> None:
    _exec(
        dsn,
        "INSERT INTO person_identities (id, owner_user_id, display_name,"
        " authorization_status) VALUES ('pi-1', 'u1', '张工', 'AUTHORIZED')",
    )
    _exec(
        dsn,
        "INSERT INTO character_personas (id, identity_id, name) VALUES ('cp-1', 'pi-1', '张工')",
    )
    _exec(
        dsn,
        "INSERT INTO assets ("
        " id, project_id, kind, storage_uri, sha256, size_bytes, content_type,"
        " created_by_user_id"
        ") VALUES ('char-src', NULL, 'material_image',"
        " 'fake://generation-results/char-src.png', '" + "c" * 64 + "', 9, 'image/png', 'u1')"
        " ON CONFLICT (id) DO NOTHING",
    )
    _exec(
        dsn,
        "INSERT INTO character_versions ("
        " id, persona_id, version_number, status, source_asset_id, source_sha256,"
        " persona_snapshot_json, provider, model, generation_params_json,"
        " template_version, template_hash, required_view_types_json, created_by"
        ") VALUES ('cv-1', 'cp-1', 1, 'PUBLISHED', 'char-src', '"
        + "d" * 64
        + "', '{}', 'fake-image', 'fake-image-model', '{}', 'v1', '"
        + "e" * 64
        + "', '[]', 'u1')",
    )


def _seed_character_task(
    dsn: str,
    *,
    task_id: str,
    status: str = "PENDING",
    attempt: int = 0,
    max_attempts: int = 3,
) -> None:
    _exec(
        dsn,
        "INSERT INTO character_generation_tasks ("
        " id, character_version_id, view_type, provider, model, idempotency_key,"
        " request_hash, candidate_number, status, attempt, max_attempts, locked_by,"
        " created_by"
        ") VALUES (%s, 'cv-1', 'FRONT_FACE', 'fake-image', 'fake-image-model', %s, %s, 1,"
        " %s, %s, %s, %s, 'u1')",
        (
            task_id,
            f"ik-{task_id}",
            f"rh-{task_id}",
            status,
            attempt,
            max_attempts,
            "worker-a" if status == "RUNNING" else None,
        ),
    )


def test_character_generation_skip_locked_double_claim(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_character_domain(pg_state)
    _seed_character_task(pg_state, task_id="cg-1")
    with pg_transaction() as raw:
        first = acquire_character_generation_task(
            BusinessConnection.postgres(raw), worker_id="worker-a"
        )
    assert first is not None
    assert str(first["id"]) == "cg-1"
    with pg_transaction() as raw:
        second = acquire_character_generation_task(
            BusinessConnection.postgres(raw), worker_id="worker-b"
        )
    assert second is None


def test_character_generation_expired_lease_with_attempts_left_recovers(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_character_domain(pg_state)
    _seed_character_task(pg_state, task_id="cg-1", status="RUNNING", attempt=1)
    _expire_running_lease(pg_state, "character_generation_tasks", "cg-1")
    with pg_transaction() as raw:
        reacquired = acquire_character_generation_task(
            BusinessConnection.postgres(raw), worker_id="worker-b"
        )
    assert reacquired is not None
    row = _rows(
        pg_state,
        "SELECT status, attempt, locked_by FROM character_generation_tasks WHERE id = 'cg-1'",
    )[0]
    assert row["status"] == "RUNNING"
    assert row["locked_by"] == "worker-b"
    assert int(row["attempt"]) == 2


def test_character_generation_exhausted_attempts_fail_closed(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_character_domain(pg_state)
    _seed_character_task(pg_state, task_id="cg-1", status="RUNNING", attempt=3, max_attempts=3)
    _expire_running_lease(pg_state, "character_generation_tasks", "cg-1")
    with pg_transaction() as raw:
        lease = acquire_character_generation_task(
            BusinessConnection.postgres(raw), worker_id="worker-b"
        )
    assert lease is None
    row = _rows(
        pg_state,
        "SELECT status, error_code FROM character_generation_tasks WHERE id = 'cg-1'",
    )[0]
    assert row["status"] == "FAILED"
    assert row["error_code"] == "CHARACTER_LEASE_EXPIRED"


# ---------------------------------------------------------------------------
# E. 源帧 — exclusivity + manual recovery + degraded worker round
# ---------------------------------------------------------------------------


def _seed_source_frame_task(
    dsn: str,
    *,
    task_id: str,
    status: str = "PENDING",
    timestamps: str = "[1.0]",
) -> None:
    _exec(
        dsn,
        "INSERT INTO assets ("
        " id, project_id, kind, storage_uri, sha256, size_bytes, content_type,"
        " created_by_user_id"
        ") VALUES ('asset-ref', 'proj-1', 'reference_video',"
        " 'fake://sf-uploads/reference.mp4', '" + "b" * 64 + "', 16, 'video/mp4', 'u1')"
        " ON CONFLICT (id) DO NOTHING",
    )
    _exec(
        dsn,
        "INSERT INTO source_frame_tasks ("
        " id, project_id, asset_id, created_by_user_id, idempotency_key,"
        " request_hash, request_json, status"
        ") VALUES (%s, 'proj-1', 'asset-ref', 'u1', %s, %s, %s, %s)",
        (
            task_id,
            f"ik-{task_id}",
            f"rh-{task_id}",
            '{"timestamps_seconds": ' + timestamps + "}",
            status,
        ),
    )


class _FakeSourceFrameExtractor:
    def extract(
        self,
        content: bytes,
        *,
        filename: str,
        timestamps_seconds: tuple[float, ...],
    ) -> list[ExtractedSourceFrame]:
        assert content == b"reference-video"
        return [
            ExtractedSourceFrame(
                timestamp_seconds=timestamp,
                image=f"frame-{timestamp}".encode(),
                technical_score=round(timestamp / 12, 3),
            )
            for timestamp in timestamps_seconds
        ]


def test_source_frame_double_claim_is_exclusive(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_source_frame_task(pg_state, task_id="sf-1")
    with pg_transaction() as raw:
        first = acquire_source_frame_task(BusinessConnection.postgres(raw), worker_id="worker-a")
    assert first is not None
    with pg_transaction() as raw:
        second = acquire_source_frame_task(BusinessConnection.postgres(raw), worker_id="worker-b")
    assert second is None


def test_source_frame_expired_fails_closed_to_manual_recovery(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_source_frame_task(pg_state, task_id="sf-1", status="RUNNING")
    # 抽帧、改写、音频的租约是 UTC 文本，不能让数据库按本地时区隐式转成字符串。
    _exec(
        pg_state,
        "UPDATE source_frame_tasks SET locked_by = 'worker-a',"
        " locked_until = (now() AT TIME ZONE 'UTC') - interval '5 minutes' WHERE id = 'sf-1'",
    )
    with pg_transaction() as raw:
        reacquired = acquire_source_frame_task(
            BusinessConnection.postgres(raw), worker_id="worker-b"
        )
    assert reacquired is None
    row = _rows(
        pg_state, "SELECT status, error_code, retryable FROM source_frame_tasks WHERE id = 'sf-1'"
    )[0]
    assert row["status"] == "FAILED"
    assert row["error_code"] == "SOURCE_FRAME_TASK_RECOVERY_REQUIRED"
    assert int(row["retryable"]) == 1, "manual restart stays possible; auto-retry stays off"


def test_pg_worker_round_processes_source_frames_with_missing_quality_settings(
    pg_state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_base(pg_state)
    _seed_source_frame_task(pg_state, task_id="sf-1")
    storage = FakeStorageAdapter(provider="fake", bucket="sf-uploads")
    storage.put_object("reference.mp4", b"reference-video", content_type="video/mp4")
    monkeypatch.setattr(
        "app.generation_worker.get_first_frame_quality_inspector",
        lambda _conn: (_ for _ in ()).throw(
            HTTPException(
                status_code=503,
                detail={"code": "FIRST_FRAME_QUALITY_SETTINGS_UNAVAILABLE"},
            )
        ),
    )
    monkeypatch.setattr(
        "app.generation_worker.get_media_storage",
        lambda _conn: storage,
    )
    monkeypatch.setattr(
        "app.generation_worker.FFmpegSourceFrameExtractor",
        lambda: _FakeSourceFrameExtractor(),
    )
    processed = run_pg_worker_round(worker_id="sf-fallback-worker", max_tasks=1)
    final = _rows(
        pg_state,
        "SELECT status, error_code, error_message_redacted FROM source_frame_tasks"
        " WHERE id = 'sf-1'",
    )[0]
    assert processed == 1, final
    assert final["status"] == "SUCCEEDED", final


# ---------------------------------------------------------------------------
# F. 文案改写 — script_rewrite_tasks on the PG lane
# ---------------------------------------------------------------------------


_REWRITE_TEXT = "原始口播稿。"
_REWRITE_HASH = _script_rewrite_request_hash({"text": _REWRITE_TEXT})


def _seed_script_rewrite_task(
    dsn: str, *, task_id: str, user_id: str = "u1", status: str = "PENDING"
) -> None:
    _exec(
        dsn,
        "INSERT INTO script_rewrite_tasks ("
        " id, project_id, created_by_user_id, idempotency_key, request_hash,"
        " request_json, status"
        ") VALUES (%s, 'proj-1', %s, %s, %s, %s, %s)",
        (
            task_id,
            user_id,
            f"ik-{task_id}",
            _REWRITE_HASH,
            json.dumps({"text": _REWRITE_TEXT}, ensure_ascii=False, separators=(",", ":")),
            status,
        ),
    )


def _rewrite_lease(dsn: str, worker_id: str) -> Any:
    with pg_transaction() as raw:
        return acquire_script_rewrite_task(BusinessConnection.postgres(raw), worker_id=worker_id)


def _configure_deepseek(monkeypatch: pytest.MonkeyPatch) -> None:
    """prepare resolves DeepSeek settings through SettingsRepository; the
    matrix stubs that seam so the paid HTTP boundary (_request_deepseek)
    stays the only faked layer."""

    class _StubSettingsRepository:
        def __init__(self, conn: object) -> None:
            self._conn = conn

        def load_provider_config(self, provider: str) -> dict[str, str]:
            assert provider == "deepseek"
            return {"api_key": "test-key", "model": "deepseek-chat"}

    import app.script_rewrite as script_rewrite

    monkeypatch.setattr(script_rewrite, "SettingsRepository", _StubSettingsRepository)


@pytest.mark.parametrize("service", ["first_frame", "rewrite"])
def test_stale_failure_cannot_release_current_attempt_budget(pg_state: str, service: str) -> None:
    from app.usage_billing import accept_operation

    _seed_base(pg_state)
    _exec(
        pg_state,
        "INSERT INTO billing_tariffs(service,enabled,unit_credits) VALUES(%s,true,7)",
        (service,),
    )
    if service == "first_frame":
        _seed_image_task(pg_state, table="first_frame_tasks", task_id="late")
        table = "first_frame_tasks"
        with pg_transaction() as raw:
            lease = acquire_first_frame_task(
                BusinessConnection.postgres(raw), worker_id="same-worker"
            )
    else:
        _seed_script_rewrite_task(pg_state, task_id="late")
        table = "script_rewrite_tasks"
        lease = _rewrite_lease(pg_state, "same-worker")
    assert lease is not None
    with pg_transaction() as raw:
        accept_operation(
            BusinessConnection.postgres(raw),
            user_id="u1",
            service=service,
            source_id="late",
            units=1,
        )
    # A restarted worker may reuse its name: attempt is the fencing token.
    _exec(pg_state, f"UPDATE {table} SET attempt=attempt+1 WHERE id='late'")
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        if service == "first_frame":
            fail_image_task(
                conn,
                table="first_frame_tasks",
                lease=lease,
                cause=ValueError("late"),
                submission_started=False,
            )
        else:
            fail_script_rewrite_task(
                conn, lease=lease, cause=ValueError("late"), submission_started=False
            )
    assert _one(pg_state, "SELECT reserved_credits FROM wallets WHERE user_id='u1'") == 7
    assert _task_status(pg_state, table, "late") == "RUNNING"


def test_uncertain_checkpoint_recovery_releases_old_budget(pg_state: str) -> None:
    from app.usage_billing import accept_operation, finish_source, reconcile_operations

    _seed_base(pg_state)
    _exec(
        pg_state,
        "INSERT INTO billing_tariffs(service,enabled,unit_credits) VALUES('first_frame',true,7)",
    )
    _seed_image_task(
        pg_state,
        table="first_frame_tasks",
        task_id="old",
        status="SUBMISSION_UNCERTAIN",
        result_json=_FIRST_FRAME_CHECKPOINT_JSON,
    )
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        accept_operation(conn, user_id="u1", service="first_frame", source_id="old", units=1)
        assert reconcile_operations(conn) == 1
        accept_operation(conn, user_id="u1", service="first_frame", source_id="new", units=1)
        finish_source(conn, "new", units=1, succeeded=True)
    assert _one(pg_state, "SELECT reserved_credits FROM wallets WHERE user_id='u1'") == 0
    assert _one(pg_state, "SELECT sum(charged_credits) FROM billing_operations") == 7


def test_pg_first_frame_quality_transport_records_parent_cost(pg_state: str, monkeypatch) -> None:
    from types import SimpleNamespace

    from app.first_frames import ApilioFirstFrameQualityInspector
    from app.usage_billing import accept_operation

    _seed_base(pg_state)
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="quality-cost")
    _exec(
        pg_state,
        "INSERT INTO billing_tariffs(service,unit_cost_fen) VALUES('quality_inspection',0.125)",
    )
    with pg_transaction() as raw:
        accept_operation(
            BusinessConnection.postgres(raw),
            user_id="u1",
            service="first_frame",
            source_id="quality-cost",
            units=1,
        )

        accept_operation(
            BusinessConnection.postgres(raw),
            user_id="u1",
            service="rewrite",
            source_id="quality-cost",
            units=1,
            billing_round=2,
        )

    class Transport:
        def post(self, *args, **kwargs):
            return b'{"choices":[{"message":{"content":"{}"}}]}', {}

    inspector = ApilioFirstFrameQualityInspector(api_key="test-key", transport=Transport())
    monkeypatch.setattr(
        "app.generation_worker.prepare_first_frame_task",
        lambda *args, **kwargs: SimpleNamespace(
            provider=SimpleNamespace(provider_name="fake"),
            plan=SimpleNamespace(model="fake"),
            provider_submission=None,
        ),
    )
    monkeypatch.setattr(
        "app.generation_worker.record_image_task_provider", lambda *args, **kwargs: None
    )

    def execute(*args, **kwargs):
        inspector._chat_json([])
        raise ValueError("publication unavailable")

    monkeypatch.setattr("app.generation_worker.run_first_frame_task_outside_transaction", execute)
    assert _run_worker("quality-worker") == 1
    assert (
        _one(pg_state, "SELECT cost_fen FROM billing_attempts WHERE service='quality_inspection'")
        == 0.125
    )
    assert (
        _one(
            pg_state,
            "SELECT service FROM billing_operations WHERE source_id='quality-cost' "
            "AND id=(SELECT operation_id "
            "FROM billing_attempts WHERE service='quality_inspection')",
        )
        == "first_frame"
    )


def test_analysis_publication_is_atomic_and_repeat_completion_is_noop(pg_state, monkeypatch):
    from app import analysis_routes
    from app.analysis import FakeGemini, analyze_video

    _seed_base(pg_state)
    _seed_source_frame_task(pg_state, task_id="atomic-source")
    _exec(
        pg_state,
        "INSERT INTO analysis_tasks(id,project_id,asset_id,created_by_user_id,duration_seconds,"
        "status,locked_by,attempt) VALUES('atomic-analysis','proj-1','asset-ref','u1',4,"
        "'RUNNING','atomic-worker',1)",
    )
    work = analysis_routes.AnalysisTaskWork(
        lease=analysis_routes.AnalysisTaskLease(
            id="atomic-analysis",
            project_id="proj-1",
            asset_id="asset-ref",
            created_by_user_id="u1",
            duration_seconds=4,
            worker_id="atomic-worker",
        ),
        provider=FakeGemini(),
        video_uri="fake",
        asset_uri="fake://sf-uploads/reference.mp4",
    )
    result = analyze_video(video_uri="fake", video_duration_seconds=4, provider=FakeGemini())
    original_audit = analysis_routes.write_audit

    def unavailable_audit(*args, **kwargs):
        raise RuntimeError("publication interrupted")

    monkeypatch.setattr(analysis_routes, "write_audit", unavailable_audit)
    with pytest.raises(RuntimeError, match="publication interrupted"):
        with pg_transaction() as raw:
            analysis_routes.complete_analysis_task(
                BusinessConnection.postgres(raw),
                work=work,
                result=result,
            )
    assert (
        _one(pg_state, "SELECT COUNT(*) FROM versions WHERE kind IN ('analysis', 'shot_card')") == 0
    )
    assert _one(pg_state, "SELECT status FROM analysis_tasks") == "RUNNING"
    monkeypatch.setattr(analysis_routes, "write_audit", original_audit)
    for _ in range(2):
        with pg_transaction() as raw:
            analysis_routes.complete_analysis_task(
                BusinessConnection.postgres(raw),
                work=work,
                result=result,
            )
    assert _one(pg_state, "SELECT status FROM analysis_tasks") == "SUCCEEDED"
    assert _one(pg_state, "SELECT COUNT(*) FROM versions WHERE kind='analysis'") == 1
    assert _one(pg_state, "SELECT COUNT(*) FROM versions WHERE kind='shot_card'") == 1


def test_pg_analysis_keeps_known_call_cost_when_repair_fails(pg_state: str) -> None:
    from app.analysis import ProviderResponse
    from app.usage_billing import accept_operation

    _seed_base(pg_state)
    _exec(
        pg_state,
        "INSERT INTO "
        "assets(id,project_id,kind,storage_uri,sha256,size_bytes,content_type,created_by_user_id) VALUES('analysis-input','proj-1','reference_video','fake://bucket/ref.mp4',%s,8,'video/mp4','u1')",
        ("a" * 64,),
    )
    _exec(
        pg_state,
        "INSERT INTO "
        "analysis_tasks(id,project_id,asset_id,created_by_user_id,duration_seconds) "
        "VALUES('analysis-failed','proj-1','analysis-input','u1',5)",
    )
    _exec(
        pg_state,
        "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
        "VALUES('analysis',true,7,2.5)",
    )
    with pg_transaction() as raw:
        accept_operation(
            BusinessConnection.postgres(raw),
            user_id="u1",
            service="analysis",
            source_id="analysis-failed",
            units=1,
        )

    class Provider:
        requires_https_video_url = False

        def analyze(self, **kwargs):
            return ProviderResponse(text="invalid", raw={})

        def repair_json(self, **kwargs):
            raise ValueError("repair failed")

    assert (
        run_pg_worker_once(
            worker_id="analysis-worker",
            storage=FakeStorageAdapter(provider="fake", bucket="bucket"),
            analysis_provider=Provider(),
            max_tasks=1,
        )
        == 1
    )
    assert _one(pg_state, "SELECT cost_fen FROM billing_attempts WHERE service='analysis'") == 2.5
    assert _one(pg_state, "SELECT charged_credits FROM billing_operations") == 0
    assert _one(pg_state, "SELECT reserved_credits FROM wallets WHERE user_id='u1'") == 0


def test_script_rewrite_claim_is_exclusive(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_script_rewrite_task(pg_state, task_id="sr-1")
    first = _rewrite_lease(pg_state, "worker-a")
    assert first is not None
    assert _rewrite_lease(pg_state, "worker-b") is None


def test_script_rewrite_expired_submission_quarantines_without_recall(
    pg_state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_base(pg_state)
    _configure_deepseek(monkeypatch)
    _seed_script_rewrite_task(pg_state, task_id="sr-1")
    lease = _rewrite_lease(pg_state, "crashed-worker")
    assert lease is not None
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        prepare_script_rewrite_task(conn, lease=lease)
        mark_script_rewrite_submission_started(conn, lease=lease)
    # Expire the lease from outside the fenced transaction (an in-block
    # UPDATE would self-deadlock on the row the transaction just marked).
    _exec(
        pg_state,
        "UPDATE script_rewrite_tasks SET locked_until = (now() AT TIME ZONE 'UTC') "
        "- interval '5 minutes' WHERE id = 'sr-1'",
    )
    # The replacement worker must NOT pick the uncertain task back up (the
    # provider call already left; a resubmit would double-charge DeepSeek).
    assert _rewrite_lease(pg_state, "replacement-worker") is None
    assert _task_status(pg_state, "script_rewrite_tasks", "sr-1") == "SUBMISSION_UNCERTAIN"


def test_script_rewrite_network_timeout_lands_uncertain_not_retried(
    pg_state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_base(pg_state)
    _configure_deepseek(monkeypatch)
    _seed_script_rewrite_task(pg_state, task_id="sr-1")
    lease = _rewrite_lease(pg_state, "timeout-worker")
    assert lease is not None
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        prepare_script_rewrite_task(conn, lease=lease)
        mark_script_rewrite_submission_started(conn, lease=lease)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        fail_script_rewrite_task(
            conn,
            lease=lease,
            cause=HTTPException(
                504,
                detail={
                    "code": "DEEPSEEK_NETWORK_FAILED",
                    "message": "连接 AI 改写服务失败，请检查网络后重试。",
                },
            ),
            submission_started=True,
        )
    assert _task_status(pg_state, "script_rewrite_tasks", "sr-1") == "SUBMISSION_UNCERTAIN"
    assert _rewrite_lease(pg_state, "second-worker") is None


def test_script_rewrite_stale_completion_cannot_overwrite_recovered_state(
    pg_state: str,
) -> None:
    from app.script_rewrite import ScriptRewriteResult

    _seed_base(pg_state)
    _seed_script_rewrite_task(pg_state, task_id="sr-1")
    stale_lease = _rewrite_lease(pg_state, "worker-a")
    assert stale_lease is not None
    # The lease is lost underneath the stale worker (quarantined).
    _exec(
        pg_state,
        "UPDATE script_rewrite_tasks SET status = 'SUBMISSION_UNCERTAIN', locked_by = NULL,"
        " locked_until = NULL WHERE id = 'sr-1'",
    )
    with pytest.raises(RuntimeError, match="lease was lost"):
        with pg_transaction() as raw:
            conn = BusinessConnection.postgres(raw)
            complete_script_rewrite_task(
                conn,
                lease=stale_lease,
                result=ScriptRewriteResult(
                    rewritten_text="迟到结果",
                    provider="deepseek",
                    model="deepseek-chat",
                ),
            )
    row = _rows(
        pg_state,
        "SELECT status, result_json FROM script_rewrite_tasks WHERE id = 'sr-1'",
    )[0]
    assert row["status"] == "SUBMISSION_UNCERTAIN"
    assert row["result_json"] is None, "the late result must not overwrite recovered state"


@pytest.mark.parametrize("submitted", [False, True])
def test_rewrite_worker_timeout_follows_submission_boundary(pg_state, monkeypatch, submitted):
    from app import generation_worker, script_rewrite

    _seed_base(pg_state)
    _configure_deepseek(monkeypatch)
    _seed_script_rewrite_task(pg_state, task_id="sr-timeout")

    def timeout(*args, **kwargs):
        raise HTTPException(504, detail={"code": "DEEPSEEK_NETWORK_FAILED"})

    if submitted:
        monkeypatch.setattr(script_rewrite, "_request_deepseek", timeout)
    else:
        monkeypatch.setattr(generation_worker, "prepare_script_rewrite_task", timeout)
    assert _run_worker("rewrite-timeout") == 1
    row = _rows(
        pg_state,
        "SELECT status,retryable,provider_started_at FROM script_rewrite_tasks "
        "WHERE id='sr-timeout'",
    )[0]
    assert (row["provider_started_at"] is not None) == submitted
    expected = ("SUBMISSION_UNCERTAIN", 0) if submitted else ("FAILED", 1)
    assert (row["status"], row["retryable"]) == expected


def test_script_rewrite_worker_settles_on_pg(
    pg_state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.script_rewrite as script_rewrite

    _seed_base(pg_state)
    _configure_deepseek(monkeypatch)
    _seed_script_rewrite_task(pg_state, task_id="sr-1")
    monkeypatch.setattr(
        script_rewrite,
        "_request_deepseek",
        lambda **_kwargs: "这是改写后的口播稿。",
    )
    processed = _run_worker("cw030-rewrite-worker")
    assert processed == 1
    row = _rows(
        pg_state,
        "SELECT status, result_json FROM script_rewrite_tasks WHERE id = 'sr-1'",
    )[0]
    assert row["status"] == "SUCCEEDED"
    assert "这是改写后的口播稿。" in str(row["result_json"])


@pytest.mark.parametrize("primary_outcome", ["success", "rate_limit", "timeout", "gateway_timeout"])
def test_rewrite_gemini_and_deepseek_track_only_one_customer_charge(
    pg_state, monkeypatch, primary_outcome
):
    from unittest.mock import Mock

    from app import script_rewrite
    from app.analysis import HTTP_FAILURE_PHASE, NETWORK_FAILURE_PHASE, AnalysisProviderFailed
    from app.usage_billing import accept_operation

    _seed_base(pg_state)
    _configure_deepseek(monkeypatch)
    _seed_script_rewrite_task(pg_state, task_id="sr-gemini")
    _exec(
        pg_state,
        "INSERT INTO wallets(user_id,available_credits) VALUES('u1',100) "
        "ON CONFLICT(user_id) DO UPDATE SET available_credits=100",
    )
    _exec(
        pg_state,
        "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
        "VALUES('rewrite',true,5,2),('rewrite_gemini',false,NULL,3)",
    )
    with pg_transaction() as raw:
        accept_operation(
            BusinessConnection.postgres(raw),
            user_id="u1",
            service="rewrite",
            source_id="sr-gemini",
            units=1,
        )

    primary = Mock(model="gemini-4-carbon")
    if primary_outcome == "rate_limit":
        primary._complete.side_effect = AnalysisProviderFailed(
            "limited", http_status=429, failure_phase=HTTP_FAILURE_PHASE
        )
    elif primary_outcome == "timeout":
        primary._complete.side_effect = AnalysisProviderFailed(
            "timeout", failure_phase=NETWORK_FAILURE_PHASE
        )
    elif primary_outcome == "gateway_timeout":
        primary._complete.side_effect = AnalysisProviderFailed(
            "gateway timeout", http_status=504, failure_phase=HTTP_FAILURE_PHASE
        )
    else:
        primary._complete.return_value = ("改写好的文案。", {})
    fallback = Mock(return_value="备选模型改写的文案。")
    monkeypatch.setattr(script_rewrite, "load_gemini_text_provider", lambda _conn, **_kw: primary)
    monkeypatch.setattr(script_rewrite, "_request_deepseek", fallback)

    assert _run_worker("rewrite-primary-and-fallback") == 1

    status = _task_status(pg_state, "script_rewrite_tasks", "sr-gemini")
    usage = {
        row["service"]: (row["provider"], row["usage"])
        for row in _rows(pg_state, "SELECT service, provider, usage FROM billing_attempts")
    }
    charged = _one(pg_state, "SELECT charged_credits FROM billing_operations")
    if primary_outcome in {"timeout", "gateway_timeout"}:
        assert status == "SUBMISSION_UNCERTAIN"
        assert usage == {"rewrite_gemini": ("apilio", None)}
        assert charged == 0
        fallback.assert_not_called()
    else:
        expected = {"rewrite_gemini": ("apilio", 1)}
        if primary_outcome == "rate_limit":
            expected = {"rewrite_gemini": ("apilio", 0), "rewrite": ("deepseek", 1)}
            fallback.assert_called_once()
            assert fallback.call_args.kwargs["model"] == "deepseek-flash"
        else:
            fallback.assert_not_called()
        assert status == "SUCCEEDED"
        assert usage == expected
        assert charged == 5


def test_truncated_rewrite_refunds_customer_but_preserves_confirmed_cost(pg_state, monkeypatch):
    from types import SimpleNamespace

    from app.usage_billing import accept_operation

    _seed_base(pg_state)
    _configure_deepseek(monkeypatch)
    _seed_script_rewrite_task(pg_state, task_id="sr-truncated")
    _exec(
        pg_state,
        "INSERT INTO wallets(user_id,available_credits) VALUES('u1',100) ON CONFLICT(user_id) "
        "DO UPDATE SET available_credits=100",
    )
    _exec(
        pg_state,
        "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
        "VALUES('rewrite',true,5,2)",
    )
    with pg_transaction() as raw:
        accept_operation(
            BusinessConnection.postgres(raw),
            user_id="u1",
            service="rewrite",
            source_id="sr-truncated",
            units=1,
        )
    monkeypatch.setattr(
        "curl_cffi.requests.post",
        lambda *args, **kwargs: SimpleNamespace(
            status_code=200,
            content=b'{"choices":[{"message":{"content":"partial"},"finish_reason":"length"}]}',
        ),
    )
    assert _run_worker("truncated-cost") == 1
    assert _task_status(pg_state, "script_rewrite_tasks", "sr-truncated") == "FAILED"
    assert _one(pg_state, "SELECT available_credits FROM wallets WHERE user_id='u1'") == 100
    assert _one(pg_state, "SELECT cost_fen FROM billing_attempts WHERE service='rewrite'") == 2


def test_empty_asr_text_refunds_customer_and_preserves_actual_duration_cost(pg_state):
    from test_asr_provider import StubTransport, make_config

    from app.asr import AsrProviderError, DashScopeFunAsr
    from app.usage_billing import accept_operation, begin_source_attempt

    _seed_base(pg_state)
    _seed_source_frame_task(pg_state, task_id="asr-cost-asset")
    _seed_audio_task(pg_state, task_id="asr-cost")
    lease = _audio_lease(pg_state, "asr-cost-worker")
    _exec(
        pg_state,
        "INSERT INTO wallets(user_id,available_credits) VALUES('u1',100) ON CONFLICT(user_id) "
        "DO UPDATE SET available_credits=100",
    )
    _exec(
        pg_state,
        "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
        "VALUES('asr',true,2,0.25)",
    )
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        accept_operation(conn, user_id="u1", service="asr", source_id="asr-cost", units=20)
        begin_source_attempt(conn, "asr-cost")
    provider = DashScopeFunAsr(
        make_config(),
        transport=StubTransport([(200, b'{"output":{"text":""},"usage":{"duration":12.5}}')]),
    )
    with pytest.raises(AsrProviderError) as failure:
        provider.transcribe("https://media.example/asr", duration_sec=20)
    with pg_transaction() as raw:
        fail_script_from_audio_task(
            BusinessConnection.postgres(raw),
            lease=lease,
            cause=failure.value,
            submission_started=True,
        )
    assert _one(pg_state, "SELECT available_credits FROM wallets WHERE user_id='u1'") == 100
    assert _one(pg_state, "SELECT cost_fen FROM billing_attempts WHERE service='asr'") == 3.125
    assert _task_status(pg_state, "script_from_audio_tasks", "asr-cost") == "FAILED"


def test_asr_success_without_duration_settles_at_reserved_budget(pg_state):
    """成功结果缺时长时按预留预算结算：文案已交付，不允许「交付未扣费」.

    供应商没回 duration 的转写仍然成功交付了文案；旧行为直接跳过结算，
    计费单永远 PENDING（对账器按「SUCCEEDED 且有时长」过滤，兜不到），
    用户白拿文案。
    """
    from app.asr import TranscriptResult
    from app.db_pg import pg_transaction
    from app.db_portable import BusinessConnection
    from app.script_from_audio import complete_script_from_audio_task
    from app.usage_billing import accept_operation, begin_source_attempt

    _seed_base(pg_state)
    _seed_source_frame_task(pg_state, task_id="asr-nodur-asset")
    _seed_audio_task(pg_state, task_id="asr-nodur")
    lease = _audio_lease(pg_state, "asr-nodur-worker")
    _exec(
        pg_state,
        "INSERT INTO wallets(user_id,available_credits) VALUES('u1',100) ON CONFLICT(user_id) "
        "DO UPDATE SET available_credits=100",
    )
    _exec(
        pg_state,
        "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
        "VALUES('asr',true,2,0.25)",
    )
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        accept_operation(conn, user_id="u1", service="asr", source_id="asr-nodur", units=20)
        begin_source_attempt(conn, "asr-nodur")
    with pg_transaction() as raw:
        complete_script_from_audio_task(
            BusinessConnection.postgres(raw),
            lease=lease,
            result=TranscriptResult(text="完整文案", duration_sec=None, language="zh"),
        )
    assert _task_status(pg_state, "script_from_audio_tasks", "asr-nodur") == "SUCCEEDED"
    assert (
        _one(
            pg_state,
            "SELECT state FROM billing_operations WHERE source_id='asr-nodur' AND service='asr'",
        )
        == "SUCCEEDED"
    )
    assert (
        _one(
            pg_state,
            "SELECT charged_credits FROM billing_operations "
            "WHERE source_id='asr-nodur' AND service='asr'",
        )
        == 40
    )
    assert _one(pg_state, "SELECT available_credits FROM wallets WHERE user_id='u1'") == 60
    assert _one(pg_state, "SELECT reserved_credits FROM wallets WHERE user_id='u1'") == 0


# ---------------------------------------------------------------------------
# G. ASR — script_from_audio_tasks on the PG lane
# ---------------------------------------------------------------------------


def _seed_audio_task(
    dsn: str,
    *,
    task_id: str,
    status: str = "PENDING",
    audio_object_key: str | None = None,
) -> None:
    _exec(
        dsn,
        "INSERT INTO script_from_audio_tasks ("
        " id, project_id, source_asset_id, created_by_user_id, idempotency_key,"
        " request_hash, request_json, audio_object_key, status"
        ") VALUES (%s, 'proj-1', 'asset-ref', 'u1', %s, %s, '{}', %s, %s)"
        " ON CONFLICT (id) DO NOTHING",
        (task_id, f"ik-{task_id}", f"rh-{task_id}", audio_object_key, status),
    )


def _audio_lease(dsn: str, worker_id: str) -> Any:
    with pg_transaction() as raw:
        return acquire_script_from_audio_task(BusinessConnection.postgres(raw), worker_id=worker_id)


def _seed_viral_copy(
    dsn: str, user: str, *, platform: str = "douyin", imported: bool = True
) -> None:
    _exec(
        dsn,
        "INSERT INTO projects(id,name,owner_user_id) VALUES (%s,'copy',%s)",
        (f"copy-{user}", user),
    )
    _exec(
        dsn,
        "INSERT INTO assets(id,project_id,kind,storage_uri,sha256,size_bytes,"
        "content_type,created_by_user_id,metadata_json) VALUES (%s,%s,'reference_video',"
        "'fake://copies/source.mp4',%s,5,'video/mp4',%s,%s)",
        (
            f"copy-asset-{user}",
            f"copy-{user}",
            hashlib.sha256(b"video").hexdigest(),
            user,
            json.dumps({"duration_seconds": 12, "platform": platform, "video_id": "123"}),
        ),
    )
    if imported:
        _exec(
            dsn,
            "INSERT INTO viral_import_tasks(id,owner_user_id,project_id,source_asset_id,"
            "platform,video_id,purpose,idempotency_key,request_hash,request_json,status) "
            "VALUES (%s,%s,%s,%s,%s,'123','copy',%s,'hash','{}','SUCCEEDED')",
            (f"import-{user}", user, f"copy-{user}", f"copy-asset-{user}", platform, user),
        )

    if imported:
        from app.content_store import retain_content_object

        with psycopg.connect(dsn) as raw:
            conn = BusinessConnection.postgres(raw)
            obj, _ = retain_content_object(
                conn,
                sha256=hashlib.sha256(b"video").hexdigest(),
                size_bytes=5,
                content_type="video/mp4",
                provider="fake",
                bucket="copies",
                object_key="source.mp4",
                scope="global",
                pinned=True,
            )
            conn.execute(
                "UPDATE assets SET content_object_id=%s WHERE id=%s", (obj.id, f"copy-asset-{user}")
            )


def _enqueue_copy(dsn: str, user: str, key: str) -> Any:
    from app.auth import CurrentUser
    from app.script_from_audio import enqueue_script_from_audio_task

    with psycopg.connect(dsn) as raw:
        return enqueue_script_from_audio_task(
            BusinessConnection.postgres(raw),
            actor=CurrentUser(user, user, user, "employee"),
            project_id=f"copy-{user}",
            source_asset_id=f"copy-asset-{user}",
            idempotency_key=key,
        )


def _copy_fixture(dsn: str, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, list[str]]:
    from app import script_from_audio as pipeline
    from app.asr import TranscriptResult

    _seed_base(dsn)
    _exec(dsn, "DELETE FROM billing_tariffs WHERE service='asr'")
    _exec(
        dsn,
        "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
        "VALUES ('asr',true,2,1)",
    )
    calls: list[str] = []

    class Provider:
        name = "fake-copy-asr"

        def transcribe(self, url: str, *, duration_sec: float | None = None) -> TranscriptResult:
            calls.append(url)
            return TranscriptResult("服务器共享的原视频文案", 12, "zh")

    monkeypatch.setattr(pipeline, "_configured_asr", lambda conn: Provider())
    monkeypatch.setattr(pipeline, "resolve_media_binary", lambda name: name)
    monkeypatch.setattr(
        pipeline, "extract_audio", lambda binary, source, dest: dest.write_bytes(b"audio")
    )
    monkeypatch.setattr(pipeline, "probe_duration_seconds", lambda binary, path: 12)
    storage = FakeStorageAdapter(provider="fake", bucket="copies")
    storage.put_object("source.mp4", b"video", content_type="video/mp4")
    return storage, calls


def _run_copy(dsn: str, storage: Any, worker: str = "copy-worker") -> Any:
    from app.generation_worker import _run_audio_lease

    lease = _audio_lease(dsn, worker)
    assert lease is not None
    _run_audio_lease(lease, storage=storage)
    return lease


def test_asr_worker_resumes_recorded_receipt_without_second_submission(pg_state, monkeypatch):
    from test_asr_provider import StubTransport, make_config

    from app.asr import DashScopeFunAsr

    storage, _ = _copy_fixture(pg_state, monkeypatch)
    _seed_viral_copy(pg_state, "u1")
    task = _enqueue_copy(pg_state, "u1", "resume")
    monkeypatch.setattr(storage, "_signed_url", lambda *args: "https://media.example/audio.m4a")
    transport = StubTransport(
        [
            (200, b'{"output":{"task_id":"durable-task"}}'),
            (200, b'{"output":{"task_status":"RUNNING"}}'),
            (
                200,
                json.dumps(
                    {
                        "output": {
                            "task_status": "SUCCEEDED",
                            "results": [
                                {
                                    "subtask_status": "SUCCEEDED",
                                    "transcription_url": "https://result.example/text",
                                }
                            ],
                        }
                    }
                ).encode(),
            ),
            (200, json.dumps({"transcripts": [{"text": "恢复查询后交付"}]}).encode()),
        ]
    )
    provider = DashScopeFunAsr(
        make_config(flash_threshold_sec=1, poll_max_attempts=1), transport=transport
    )
    monkeypatch.setattr("app.script_from_audio._configured_asr", lambda conn: provider)
    _run_copy(pg_state, storage)
    row = _rows(
        pg_state,
        "SELECT status,provider_task_id,audio_object_key FROM script_from_audio_tasks WHERE id=%s",
        (task["id"],),
    )[0]
    assert row["status"] == "PENDING" and row["provider_task_id"] == "durable-task"
    assert storage.head_object(row["audio_object_key"]) is not None
    _exec(
        pg_state,
        "UPDATE script_from_audio_tasks SET next_attempt_at=NULL WHERE id=%s",
        (task["id"],),
    )
    _run_copy(pg_state, storage, worker="replacement")
    assert [method for method, _ in transport.calls] == ["POST", "GET", "GET", "GET"]
    assert _task_status(pg_state, "script_from_audio_tasks", task["id"]) == "SUCCEEDED"
    assert storage.head_object(row["audio_object_key"]) is None
    assert _one(pg_state, "SELECT count(*) FROM billing_attempts WHERE service='asr'") == 1
    assert (
        _one(pg_state, "SELECT charged_credits FROM billing_operations WHERE service='asr'") == 24
    )


def test_script_from_audio_claim_is_exclusive(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_source_frame_task(pg_state, task_id="sf-asset")  # ensures asset-ref exists
    _seed_audio_task(pg_state, task_id="sfa-1")
    first = _audio_lease(pg_state, "worker-a")
    assert first is not None
    assert _audio_lease(pg_state, "worker-b") is None


@pytest.mark.parametrize("existing_key", [None, "legacy/input.m4a"])
def test_asr_audio_uses_project_storage_and_preserves_existing_receipt(
    pg_state: str, monkeypatch: pytest.MonkeyPatch, existing_key: str | None
) -> None:
    _seed_base(pg_state)
    _seed_source_frame_task(pg_state, task_id="sf-asset")
    _seed_audio_task(pg_state, task_id="sfa-storage", audio_object_key=existing_key)
    _exec(
        pg_state,
        "UPDATE script_from_audio_tasks SET request_json=%s WHERE id='sfa-storage'",
        (json.dumps({"source_asset_id": "asset-ref"}),),
    )
    monkeypatch.setattr("app.script_from_audio.resolve_media_binary", lambda name: name)
    monkeypatch.setattr("app.script_from_audio._configured_asr", lambda conn: object())
    lease = _audio_lease(pg_state, "worker-a")
    assert lease is not None
    with pg_transaction() as raw:
        work = prepare_script_from_audio_task(
            BusinessConnection.postgres(raw),
            lease=lease,
            storage=FakeStorageAdapter(provider="cos", bucket="bucket"),
        )
    assert work.audio_object_key == (existing_key or "projects/proj-1/asr/sfa-storage.m4a")


def test_asr_cleanup_failure_backs_off_and_keeps_the_object_receipt(
    pg_state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_base(pg_state)
    _seed_source_frame_task(pg_state, task_id="sf-asset")
    _seed_audio_task(
        pg_state,
        task_id="sfa-cleanup",
        status="FAILED",
        audio_object_key="projects/proj-1/asr/cleanup.m4a",
    )
    storage = FakeStorageAdapter(provider="cos", bucket="bucket")
    calls: list[str] = []

    def failed_delete(key: str, *, actor_id: str | None = None) -> None:
        calls.append(key)
        raise RuntimeError("object store unavailable")

    monkeypatch.setattr(storage, "delete_object", failed_delete)
    _cleanup_audio_objects(_worker_transaction, storage)
    _cleanup_audio_objects(_worker_transaction, storage)
    assert calls == ["projects/proj-1/asr/cleanup.m4a"]
    row = _rows(
        pg_state,
        "SELECT audio_object_key,next_attempt_at FROM script_from_audio_tasks "
        "WHERE id='sfa-cleanup'",
    )[0]
    assert row["audio_object_key"] == calls[0]
    assert row["next_attempt_at"] is not None
    _exec(
        pg_state, "UPDATE script_from_audio_tasks SET next_attempt_at=NULL WHERE id='sfa-cleanup'"
    )
    monkeypatch.setattr(storage, "delete_object", lambda key, **kwargs: calls.append(key))
    _cleanup_audio_objects(_worker_transaction, storage)
    assert len(calls) == 2
    assert (
        _rows(
            pg_state, "SELECT audio_object_key FROM script_from_audio_tasks WHERE id='sfa-cleanup'"
        )[0]["audio_object_key"]
        is None
    )


def test_script_from_audio_expired_presubmission_lease_resets_to_pending(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_source_frame_task(pg_state, task_id="sf-asset")
    _seed_audio_task(pg_state, task_id="sfa-1", status="RUNNING")
    _exec(
        pg_state,
        "UPDATE script_from_audio_tasks SET locked_by = 'worker-a',"
        " locked_until = (now() AT TIME ZONE 'UTC') - interval '5 minutes' WHERE id = 'sfa-1'",
    )
    # No provider submission happened: the lease resets to PENDING and the
    # task is safely re-claimable (the audio receipt stays durable).
    reacquired = _audio_lease(pg_state, "worker-b")
    assert reacquired is not None
    row = _rows(
        pg_state,
        "SELECT status, locked_by, attempt FROM script_from_audio_tasks WHERE id = 'sfa-1'",
    )[0]
    assert row["status"] == "RUNNING"
    assert row["locked_by"] == "worker-b"
    assert int(row["attempt"]) == 1


def test_script_from_audio_receipt_waits_then_reclaims_atomically(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_source_frame_task(pg_state, task_id="sf-asset")
    _seed_audio_task(pg_state, task_id="sfa-1", status="RUNNING")
    _exec(
        pg_state,
        """UPDATE script_from_audio_tasks
           SET locked_by = 'old', locked_until = (now() AT TIME ZONE 'UTC') - interval '1 hour',
               provider_started_at = (now() AT TIME ZONE 'UTC')::text,
               provider_task_id = 'receipt',
               next_attempt_at = (now() AT TIME ZONE 'UTC') + interval '1 hour',
               attempt = 2
           WHERE id = 'sfa-1'""",
    )
    assert _audio_lease(pg_state, "too-soon") is None
    query = "SELECT * FROM script_from_audio_tasks WHERE id = 'sfa-1'"
    waiting = _rows(pg_state, query)[0]
    assert waiting["status"] == "PENDING" and waiting["locked_by"] is None
    assert waiting["attempt"] == 2 and waiting["provider_task_id"] == "receipt"
    _exec(
        pg_state,
        """UPDATE script_from_audio_tasks
           SET next_attempt_at = (now() AT TIME ZONE 'UTC') - interval '1 hour'
           WHERE id = 'sfa-1'""",
    )
    with pytest.raises(RuntimeError, match="abort claim"):
        with pg_transaction() as raw:
            lease = acquire_script_from_audio_task(
                BusinessConnection.postgres(raw), worker_id="lost"
            )
            assert lease is not None and lease.attempt == 3
            raise RuntimeError("abort claim")
    retry = _audio_lease(pg_state, "winner")
    assert retry is not None and retry.attempt == 3
    assert _rows(pg_state, query)[0]["provider_task_id"] == "receipt"


def test_script_from_audio_expired_inflight_submission_quarantines(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_source_frame_task(pg_state, task_id="sf-asset")
    _seed_audio_task(pg_state, task_id="sfa-1", status="RUNNING")
    _exec(
        pg_state,
        "UPDATE script_from_audio_tasks SET locked_by = 'worker-a',"
        " provider_started_at = now()::text, provider_task_id = NULL,"
        " locked_until = (now() AT TIME ZONE 'UTC') - interval '5 minutes' WHERE id = 'sfa-1'",
    )
    assert _audio_lease(pg_state, "worker-b") is None
    row = _rows(
        pg_state,
        "SELECT status, error_code, retryable FROM script_from_audio_tasks WHERE id = 'sfa-1'",
    )[0]
    assert row["status"] == "SUBMISSION_UNCERTAIN"
    assert row["error_code"] == "SCRIPT_FROM_AUDIO_SUBMISSION_UNCERTAIN"
    assert int(row["retryable"]) == 0


def test_script_from_audio_provider_failure_is_terminal_without_resubmit(
    pg_state: str,
) -> None:
    _seed_base(pg_state)
    _seed_source_frame_task(pg_state, task_id="sf-asset")
    _seed_audio_task(pg_state, task_id="sfa-1")
    lease = _audio_lease(pg_state, "worker-a")
    assert lease is not None
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        fail_script_from_audio_task(
            conn,
            lease=lease,
            cause=RuntimeError("ASR provider timeout after 30s"),
            submission_started=True,
        )
    row = _rows(
        pg_state,
        "SELECT status, retryable FROM script_from_audio_tasks WHERE id = 'sfa-1'",
    )[0]
    assert row["status"] == "SUBMISSION_UNCERTAIN"
    assert int(row["retryable"]) == 0
    assert _audio_lease(pg_state, "worker-b") is None, "never blind-resubmit a paid ASR call"


def test_script_from_audio_receipt_survives_retry(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_source_frame_task(pg_state, task_id="sf-asset")
    _seed_audio_task(pg_state, task_id="sfa-1", audio_object_key="audio/sfa-1.opus")
    lease = _audio_lease(pg_state, "worker-a")
    assert lease is not None
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        fail_script_from_audio_task(
            conn,
            lease=lease,
            cause=RuntimeError("transcription worker crashed after upload"),
            submission_started=False,
        )
    row = _rows(
        pg_state,
        "SELECT audio_object_key FROM script_from_audio_tasks WHERE id = 'sfa-1'",
    )[0]
    assert row["audio_object_key"] == "audio/sfa-1.opus", (
        "the durable audio receipt must survive a worker retry"
    )


# ---------------------------------------------------------------------------
# H. 混合队列与两设备
# ---------------------------------------------------------------------------


def test_mixed_h3_and_independent_rotation_within_frozen_bounds(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_generation_task(pg_state, task_id="h3-u1", user_id="u1")
    _seed_generation_task(
        pg_state, task_id="ind-u2", user_id="u2", creation_kind="independent", project_id=None
    )
    _seed_generation_task(pg_state, task_id="h3-u3", user_id="u3")
    served: set[str] = set()
    rounds = 0
    while rounds < 8 and len(served) < 3:
        rounds += 1
        _run_worker(f"mixed-worker-{rounds}", max_tasks=3)
        served = {
            str(row["id"])
            for row in _rows(pg_state, "SELECT id FROM generation_tasks WHERE status = 'SUCCEEDED'")
        }
    assert len(served) == 3, f"every user must be served within the 8-round bound: {served}"
    assert rounds <= 8
    for user in ("u1", "u2", "u3"):
        assert _cursor_count(pg_state, user) == 0


def test_second_device_cannot_grow_same_user_running_slot(pg_state: str) -> None:
    _seed_base(pg_state)
    # Device A submits one task; a worker claims it (running slot = 1).
    _seed_generation_task(pg_state, task_id="dev-a-task", user_id="u1")
    first = _acquire(pg_state, "worker-device-a")
    assert first is not None
    assert _cursor_count(pg_state, "u1") == 1
    # Device B (same user, second device/session) submits another task.
    _seed_generation_task(pg_state, task_id="dev-b-task", user_id="u1")
    blocked = _acquire(pg_state, "worker-device-b")
    assert blocked is None, "the second device must not grow running_tasks_count past 1"
    assert (
        _one(pg_state, "SELECT running_tasks_count FROM user_queue_cursors WHERE user_id = 'u1'")
        == 1
    )


def test_first_frame_quality_lease_is_short_and_generation_can_extend_it(pg_state):
    from app.image_tasks import renew_image_task_lease

    _seed_base(pg_state)
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="quality-lease")
    with pg_transaction() as raw:
        lease = acquire_first_frame_task(BusinessConnection.postgres(raw), worker_id="worker-a")
    with pg_transaction() as raw:
        renew_image_task_lease(
            BusinessConnection.postgres(raw),
            table="first_frame_tasks",
            lease=lease,
            lease_minutes=3,
        )
    seconds = float(
        _one(
            pg_state,
            "SELECT extract(epoch FROM locked_until::timestamptz-now()) "
            "FROM first_frame_tasks WHERE id='quality-lease'",
        )
    )
    assert 0 < seconds <= 180
    with pg_transaction() as raw:
        renew_image_task_lease(
            BusinessConnection.postgres(raw), table="first_frame_tasks", lease=lease
        )
    seconds = float(
        _one(
            pg_state,
            "SELECT extract(epoch FROM locked_until::timestamptz-now()) "
            "FROM first_frame_tasks WHERE id='quality-lease'",
        )
    )
    assert seconds > 1700


def test_compiled_video_prompt_uses_confirmed_image_instead_of_source_appearance():
    from app.generation import compile_prompt_text

    prompt = compile_prompt_text(
        script_payload={"full_text": "先把建房预算规划好。"},
        shot_payload={
            "shots": [
                {
                    "shot_id": "shot-1",
                    "start_time": 0,
                    "end_time": 4,
                    "shot_type": "中景",
                    "composition": "人物居中",
                    "camera_motion": "缓慢拉远",
                    "subject": "穿浅色条纹衬衫的男子",
                    "action": "右手抬起做手势，左手拿图纸",
                    "scene": "建筑工地，背景有农田和房屋",
                    "transition": "无",
                }
            ],
        },
        source_duration_seconds=4,
        duration_seconds=4,
        resolution="768P",
    )
    assert "穿浅色条纹衬衫" not in prompt
    assert "主体：已确认首帧中的人物" in prompt
    for preserved in [
        "人物居中",
        "缓慢拉远",
        "右手抬起做手势，左手拿图纸",
        "建筑工地，背景有农田和房屋",
        "先把建房预算规划好。",
    ]:
        assert preserved in prompt


@pytest.mark.parametrize("manual_review", [False, True])
def test_first_frame_human_review_records_user_without_fake_qc_pass(
    pg_state, monkeypatch, manual_review
):
    from app import first_frames
    from app.auth import CurrentUser

    _seed_base(pg_state)
    _exec(
        pg_state,
        "INSERT INTO assets (id,project_id,kind,storage_uri,sha256,size_bytes,"
        "content_type,created_by_user_id) VALUES ('manual-frame','proj-1','first_frame',"
        "'cos://qa/manual.png','hash',20,'image/png','u1')",
    )
    payload = {"candidates": [{"asset_id": "manual-frame", "quality": None}]}
    if manual_review:
        payload["review_mode"] = "HUMAN_CONFIRMATION"
    from app.analysis import insert_version

    with pg_transaction() as raw:
        candidate = insert_version(
            BusinessConnection.postgres(raw),
            project_id="proj-1",
            asset_id="manual-frame",
            kind="first_frame_candidates",
            created_by_user_id="u1",
            payload=payload,
        )
    monkeypatch.setattr(
        first_frames,
        "current_first_frame_candidates",
        lambda *args, **kwargs: candidate,
    )
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        actor = CurrentUser(id="u1", username="u1", display_name="User One", role="employee")
        row = first_frames.confirm_first_frame(
            conn, project_id="proj-1", first_frame_asset_id="manual-frame", actor=actor
        )
        stored = json.loads(row["payload_json"])
        assert stored["review_mode"] == "HUMAN_CONFIRMATION"
        assert stored["reviewed_by_user_id"] == "u1"
        assert "quality_override" not in stored
        from app.generation import confirmed_first_frame_sources

        sources = confirmed_first_frame_sources(
            conn, project_id="proj-1", first_frame_asset_id="manual-frame"
        )
        assert sources["first_frame_selection_version_id"] == str(row["id"])
        for unverified_reviewer in (None, "u2"):
            insert_version(
                conn,
                project_id="proj-1",
                asset_id="manual-frame",
                kind="first_frame_selection",
                created_by_user_id="u1",
                payload={**stored, "reviewed_by_user_id": unverified_reviewer},
            )
            with pytest.raises(HTTPException) as exc:
                confirmed_first_frame_sources(
                    conn, project_id="proj-1", first_frame_asset_id="manual-frame"
                )
            assert exc.value.detail["code"] == "FIRST_FRAME_QUALITY_NOT_VERIFIED"
    assert _rows(
        pg_state, "SELECT available_credits,reserved_credits FROM wallets WHERE user_id='u1'"
    )[0] == {"available_credits": 1000, "reserved_credits": 0}


def _seed_first_frame_asset(dsn: str, asset_id: str) -> None:
    _exec(
        dsn,
        "INSERT INTO assets (id, project_id, kind, storage_uri, sha256, size_bytes,"
        " content_type, created_by_user_id)"
        " VALUES (%s, 'proj-1', 'first_frame', %s, %s, 20, 'image/png', 'u1')",
        (asset_id, f"cos://qa/{asset_id}.png", asset_id + "f" * 60),
    )


def test_first_frame_confirm_accepts_explicit_history_candidates_version(
    pg_state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """置换首帧历史版本放开：显式带上候选版本 id 时，确认不再要求
    “必须是最新候选集”；selection 记录该历史版本，生成侧（来源绑定与 H3
    门禁）跟随 selection 指向的版本读取，且历史确认跳过 b5 输入新鲜度检查
    （基于旧输入的警示由前端承担）。"""
    from app import first_frames
    from app.analysis import insert_version
    from app.auth import CurrentUser
    from app.generation import confirmed_first_frame_sources, require_confirmed_first_frame

    _seed_base(pg_state)
    _seed_first_frame_asset(pg_state, "ff-hist")
    _seed_first_frame_asset(pg_state, "ff-new")
    actor = CurrentUser(id="u1", username="u1", display_name="User One", role="employee")
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        history = insert_version(
            conn,
            project_id="proj-1",
            asset_id="ff-hist",
            kind="first_frame_candidates",
            created_by_user_id="u1",
            payload={
                "schema_version": "b5.first-frame.v1",
                "candidates": [{"asset_id": "ff-hist", "quality": None}],
            },
        )
        insert_version(
            conn,
            project_id="proj-1",
            asset_id="ff-new",
            kind="first_frame_candidates",
            created_by_user_id="u1",
            payload={
                "schema_version": "b5.first-frame.v1",
                "candidates": [{"asset_id": "ff-new", "quality": None}],
            },
        )
        row = first_frames.confirm_first_frame(
            conn,
            project_id="proj-1",
            first_frame_asset_id="ff-hist",
            actor=actor,
            first_frame_candidates_version_id=str(history["id"]),
        )
        stored = json.loads(str(row["payload_json"]))
        assert stored["first_frame_candidates_version_id"] == str(history["id"])
        assert stored["first_frame_asset_id"] == "ff-hist"

        sources = confirmed_first_frame_sources(
            conn, project_id="proj-1", first_frame_asset_id="ff-hist"
        )
        assert sources["first_frame_candidates_version_id"] == str(history["id"])
        assert sources["first_frame_selection_version_id"] == str(row["id"])

        def _stale(*args: Any, **kwargs: Any) -> None:
            raise first_frames.stale_first_frame_inputs()

        monkeypatch.setattr(first_frames, "current_first_frame_candidates", _stale)
        # 历史确认不因“当前候选集已过期”被拦：b5 新鲜度检查只作用于指向
        # 最新候选版本的确认。
        require_confirmed_first_frame(conn, project_id="proj-1", first_frame_asset_id="ff-hist")


def test_first_frame_generation_gate_keeps_b5_freshness_for_latest_selection(
    pg_state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """selection 指向最新候选版本时，b5 输入新鲜度检查保持原判：源画面或
    人物已变化（最新候选集过期）→ H3 门禁必须 409，不能沉默放行。"""
    from app import first_frames
    from app.analysis import insert_version

    _seed_base(pg_state)
    _seed_first_frame_asset(pg_state, "ff-now")
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        candidates = insert_version(
            conn,
            project_id="proj-1",
            asset_id="ff-now",
            kind="first_frame_candidates",
            created_by_user_id="u1",
            payload={
                "schema_version": "b5.first-frame.v1",
                "candidates": [{"asset_id": "ff-now", "quality": None}],
            },
        )

        def select_frame():
            return insert_version(
                conn,
                project_id="proj-1",
                asset_id="ff-now",
                kind="first_frame_selection",
                created_by_user_id="u1",
                payload={
                    "first_frame_candidates_version_id": str(candidates["id"]),
                    "first_frame_asset_id": "ff-now",
                    "review_mode": "HUMAN_CONFIRMATION",
                    "reviewed_by_user_id": "u1",
                },
            )

        selection = select_frame()

        def _stale(*args: Any, **kwargs: Any) -> None:
            raise first_frames.stale_first_frame_inputs()

        monkeypatch.setattr(first_frames, "current_first_frame_candidates", _stale)
        from app.generation import confirmed_first_frame_sources, require_confirmed_first_frame

        with pytest.raises(HTTPException) as exc:
            require_confirmed_first_frame(conn, project_id="proj-1", first_frame_asset_id="ff-now")
        assert exc.value.detail["code"] == "FIRST_FRAME_CONFIRMATION_REQUIRED"

        # 校验完成后出现新确认，不能把没校验过的版本当作本次来源。
        monkeypatch.setattr(
            first_frames, "current_first_frame_candidates", lambda *a, **kw: select_frame()
        )
        sources = confirmed_first_frame_sources(
            conn, project_id="proj-1", first_frame_asset_id="ff-now"
        )
        assert sources["first_frame_selection_version_id"] == str(selection["id"])


def test_first_frame_confirm_default_path_still_accepts_latest_set_only(
    pg_state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不带版本的确认保持原契约：只在最新候选集里找 asset，历史图仍报
    422（客户端必须显式带上目标版本 id 才能确认历史图）。"""
    from app import first_frames
    from app.analysis import insert_version
    from app.auth import CurrentUser

    _seed_base(pg_state)
    _seed_first_frame_asset(pg_state, "ff-hist")
    _seed_first_frame_asset(pg_state, "ff-new")
    actor = CurrentUser(id="u1", username="u1", display_name="User One", role="employee")
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        insert_version(
            conn,
            project_id="proj-1",
            asset_id="ff-hist",
            kind="first_frame_candidates",
            created_by_user_id="u1",
            payload={"candidates": [{"asset_id": "ff-hist", "quality": None}]},
        )
        latest = insert_version(
            conn,
            project_id="proj-1",
            asset_id="ff-new",
            kind="first_frame_candidates",
            created_by_user_id="u1",
            payload={"candidates": [{"asset_id": "ff-new", "quality": None}]},
        )
        monkeypatch.setattr(
            first_frames, "current_first_frame_candidates", lambda *args, **kwargs: latest
        )
        with pytest.raises(HTTPException) as exc:
            first_frames.confirm_first_frame(
                conn, project_id="proj-1", first_frame_asset_id="ff-hist", actor=actor
            )
        assert exc.value.detail["code"] == "FIRST_FRAME_CANDIDATE_NOT_FOUND"


def test_first_frame_selection_latest_returns_history_confirmation(pg_state: str) -> None:
    """selection/latest 不再对“指向历史候选版本”的已确认首帧整体 409：
    读取端直接返回记录本身（过期与否交给生成门禁与前端警示）。"""
    from app.analysis import insert_version
    from app.auth import CurrentUser
    from app.first_frame_routes import read_latest_first_frame_selection

    _seed_base(pg_state)
    _seed_first_frame_asset(pg_state, "ff-hist")
    _seed_first_frame_asset(pg_state, "ff-new")
    actor = CurrentUser(id="u1", username="u1", display_name="User One", role="employee")
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        history = insert_version(
            conn,
            project_id="proj-1",
            asset_id="ff-hist",
            kind="first_frame_candidates",
            created_by_user_id="u1",
            payload={"candidates": [{"asset_id": "ff-hist", "quality": None}]},
        )
        insert_version(
            conn,
            project_id="proj-1",
            asset_id="ff-new",
            kind="first_frame_candidates",
            created_by_user_id="u1",
            payload={"candidates": [{"asset_id": "ff-new", "quality": None}]},
        )
        selection = insert_version(
            conn,
            project_id="proj-1",
            asset_id="ff-hist",
            kind="first_frame_selection",
            created_by_user_id="u1",
            payload={
                "first_frame_candidates_version_id": str(history["id"]),
                "first_frame_asset_id": "ff-hist",
                "review_mode": "HUMAN_CONFIRMATION",
                "reviewed_by_user_id": "u1",
            },
        )
        response = read_latest_first_frame_selection("proj-1", conn=conn, actor=actor)
    assert response is not None
    assert response.id == str(selection["id"])
    assert response.payload["first_frame_candidates_version_id"] == str(history["id"])


def test_first_frame_async_receipt_is_fenced_and_resumes_original_task(pg_state):
    import json

    from app.image_tasks import (
        _read_first_frame_result,
        record_image_task_provider,
        save_first_frame_provider_submission,
    )

    _seed_base(pg_state)
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="ff-1")
    # Production requests are SHA256-bound; the raw fixture uses a placeholder.
    _exec(pg_state, "UPDATE first_frame_tasks SET request_hash=%s WHERE id='ff-1'", (_SHA_A,))
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        lease = acquire_first_frame_task(conn, worker_id="worker-a")
        record_image_task_provider(
            conn, table="first_frame_tasks", lease=lease, provider="apilio", model="gpt-image-2"
        )
        receipt = {
            "schema_version": 1,
            "task_id": "vendor-1",
            "account_fingerprint": _SHA_A,
            "model": "gpt-image-2",
            "output_count": 1,
        }
        save_first_frame_provider_submission(
            conn, lease=lease, submission=receipt, cost_record_id="cost-original"
        )
    row = _rows(pg_state, "SELECT result_json FROM first_frame_tasks WHERE id='ff-1'")[0]
    result = _read_first_frame_result(row["result_json"])
    assert result.ready_candidates() == []
    assert result.submission is not None and result.submission["cost_record_id"] == "cost-original"
    _expire_running_lease(pg_state, "first_frame_tasks", "ff-1")
    with pg_transaction() as raw:
        resumed = acquire_first_frame_task(BusinessConnection.postgres(raw), worker_id="worker-b")
    assert resumed.attempt == 2
    with pg_transaction() as raw:
        with pytest.raises((RuntimeError, HTTPException)):
            save_first_frame_provider_submission(
                BusinessConnection.postgres(raw),
                lease=lease,
                submission={**receipt, "task_id": "must-not-overwrite"},
            )
    row = _rows(pg_state, "SELECT result_json FROM first_frame_tasks WHERE id='ff-1'")[0]
    assert json.loads(row["result_json"])["provider_submission"]["task_id"] == "vendor-1"


def test_first_frame_reclaim_keeps_both_receipt_and_archived_candidate(pg_state: str) -> None:
    from app.first_frames import GeneratedImage
    from app.image_tasks import (
        _read_first_frame_result,
        save_first_frame_task_checkpoint,
    )

    _seed_base(pg_state)
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="ff-1")
    lease = _claim_first_frame_with_receipt(pg_state, "ff-1")
    candidate = _candidate("saved")
    with pg_transaction() as raw:
        save_first_frame_task_checkpoint(
            BusinessConnection.postgres(raw),
            lease=lease,
            candidates=[
                GeneratedImage(
                    content=b"candidate",
                    content_type="image/png",
                    stored_candidate=candidate,
                    quality_attempt=1,
                )
            ],
        )
    _expire_running_lease(pg_state, "first_frame_tasks", "ff-1")
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        resumed = acquire_first_frame_task(conn, worker_id="worker-b")
        assert resumed is not None and resumed.attempt == 2 and not resumed.fresh_submission
        with pytest.raises(RuntimeError, match="lease was lost"):
            save_first_frame_task_checkpoint(conn, lease=lease, candidates=[])
        row = conn.execute("SELECT result_json FROM first_frame_tasks WHERE id='ff-1'").fetchone()
        result = _read_first_frame_result(row["result_json"])
        assert result.ready_candidates() == [{**candidate, "quality_attempt": 1}]
        receipt = result.submission
        assert receipt is not None and receipt["task_id"] == "vendor-unusable-1"
        assert receipt["cost_record_id"] == "cost-rec-unusable"


def _seed_source_frame_asset(dsn: str, asset_id: str = "source-asset") -> None:
    _exec(
        dsn,
        "INSERT INTO assets (id, project_id, kind, storage_uri, sha256, size_bytes,"
        " content_type, created_by_user_id)"
        " VALUES (%s, 'proj-1', 'source_frame', 'fake://cos/source.png', %s, 9,"
        " 'image/png', 'u1')",
        (asset_id, _SHA_A),
    )


def _single_shot_work(fingerprint: str, *, main_character_version_id: str = "char-v1"):
    from types import SimpleNamespace

    character_inputs = SimpleNamespace(
        main_character_version_id=main_character_version_id,
        character_reference_selection_id=None,
        character_version_id=main_character_version_id,
        reference_asset_ids=["scene"],
        reference_asset_roles=["scene_image"],
        character_snapshot={},
        character_name="张工",
    )
    appearance = SimpleNamespace(
        fingerprint=fingerprint,
        source_timestamp_seconds=0,
        shot_card_version_id=None,
        appearance_source="SCENE_LOOK",
        as_payload=lambda: {"fingerprint": fingerprint},
    )
    return SimpleNamespace(
        project_id="proj-1",
        actor=SimpleNamespace(id="u1"),
        model="gpt-image-2",
        effective_prompt="template",
        source_frame_selection_version_id="sel-1",
        source_frame_asset_id="source-asset",
        character_inputs=character_inputs,
        project_appearance=appearance,
        aspect_ratio="9:16",
        replace_scene=False,
        quantity=1,
        retry_guidance=None,
    )


def _candidate(asset_id: str) -> dict[str, object]:
    return {
        "asset_id": asset_id,
        "storage_key": f"projects/proj-1/first-frames/{asset_id}.png",
        "storage_uri": f"fake://cos/projects/proj-1/first-frames/{asset_id}.png",
        "sha256": _SHA_A,
        "size_bytes": 9,
        "content_type": "image/png",
        "quality": None,
    }


def _latest_first_frame_payload(dsn: str) -> dict[str, Any]:
    row = _rows(
        dsn,
        "SELECT payload_json FROM versions WHERE project_id='proj-1'"
        " AND kind='first_frame_candidates' ORDER BY version_number DESC LIMIT 1",
    )[0]
    return cast(dict[str, Any], json.loads(str(row["payload_json"])))


def test_first_frame_single_shot_regen_accumulates_into_latest_candidates(pg_state, monkeypatch):
    """单张产品流：每次付费任务交付 1 张；同输入绑定的再次生成把新候选
    追加进最新候选版本（确认与 H3 围栏只看最新版本，历史图必须仍可选）。"""
    from types import SimpleNamespace

    from app import first_frames as ff
    from app.first_frames import (
        StoredFirstFrameCandidates,
        complete_first_frame_generation,
    )

    _seed_base(pg_state)
    _seed_source_frame_asset(pg_state)
    work = _single_shot_work(_SHA_A)
    provider = SimpleNamespace(provider_name="apilio")
    monkeypatch.setattr(ff, "require_current_first_frame_inputs", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        ff, "resolve_project_appearance_spec", lambda *args, **kwargs: work.project_appearance
    )
    monkeypatch.setattr(
        ff, "apply_selected_scene_look", lambda *args, **kwargs: work.project_appearance
    )

    def complete(asset_id: str, *, override_work=None):
        with pg_transaction() as raw:
            return complete_first_frame_generation(
                BusinessConnection.postgres(raw),
                work=override_work or work,
                provider=provider,
                stored=StoredFirstFrameCandidates(
                    candidates=[_candidate(asset_id)], created_assets=[]
                ),
            )

    complete("ff-a1")
    payload = _latest_first_frame_payload(pg_state)
    assert [c["asset_id"] for c in payload["candidates"]] == ["ff-a1"]

    complete("ff-a2")
    payload = _latest_first_frame_payload(pg_state)
    assert [c["asset_id"] for c in payload["candidates"]] == ["ff-a1", "ff-a2"]

    # 输入绑定变化（换人物版本）→ 另起新池，不混入旧输入的候选。
    stale_binding_work = _single_shot_work(_SHA_A, main_character_version_id="char-v2")
    complete("ff-b1", override_work=stale_binding_work)
    payload = _latest_first_frame_payload(pg_state)
    assert [c["asset_id"] for c in payload["candidates"]] == ["ff-b1"]


def test_first_frame_correction_keeps_earlier_candidates_selectable(pg_state, monkeypatch):
    """带质检修正要求的重生成仍属于同一组输入：不带要求的上一张必须随新版本结转，
    否则确认与 H3 围栏只认最新候选版本，先付费的那张在转人工选图时反而选不到
    （2026-12-30 评审 F03）。"""
    from types import SimpleNamespace

    from app import first_frames as ff
    from app.first_frames import StoredFirstFrameCandidates, complete_first_frame_generation

    _seed_base(pg_state)
    _seed_source_frame_asset(pg_state)
    work = _single_shot_work(_SHA_A)
    corrected = SimpleNamespace(
        **{**vars(work), "retry_guidance": "自动质检未通过，第 2 次生成必须修正"}
    )
    provider = SimpleNamespace(provider_name="apilio")
    monkeypatch.setattr(ff, "require_current_first_frame_inputs", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        ff, "resolve_project_appearance_spec", lambda *args, **kwargs: work.project_appearance
    )
    monkeypatch.setattr(
        ff, "apply_selected_scene_look", lambda *args, **kwargs: work.project_appearance
    )

    for current, asset_id in ((work, "ff-a1"), (corrected, "ff-a2")):
        with pg_transaction() as raw:
            complete_first_frame_generation(
                BusinessConnection.postgres(raw),
                work=current,
                provider=provider,
                stored=StoredFirstFrameCandidates(
                    candidates=[_candidate(asset_id)], created_assets=[]
                ),
            )
    payload = _latest_first_frame_payload(pg_state)
    assert [c["asset_id"] for c in payload["candidates"]] == ["ff-a1", "ff-a2"]
    # 修正要求只留档；并进 prompt 会让它参与候选池绑定。
    assert payload["prompt"] == "template"
    assert payload["retry_guidance"] == "自动质检未通过，第 2 次生成必须修正"


def test_first_frame_candidate_pool_is_capped_to_newest_six(pg_state, monkeypatch):
    from types import SimpleNamespace

    from app import first_frames as ff
    from app.first_frames import (
        MAX_FIRST_FRAME_CANDIDATE_POOL,
        StoredFirstFrameCandidates,
        complete_first_frame_generation,
    )

    _seed_base(pg_state)
    _seed_source_frame_asset(pg_state)
    work = _single_shot_work(_SHA_A)
    provider = SimpleNamespace(provider_name="apilio")
    monkeypatch.setattr(ff, "require_current_first_frame_inputs", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        ff, "resolve_project_appearance_spec", lambda *args, **kwargs: work.project_appearance
    )
    monkeypatch.setattr(
        ff, "apply_selected_scene_look", lambda *args, **kwargs: work.project_appearance
    )

    for index in range(1, MAX_FIRST_FRAME_CANDIDATE_POOL + 3):
        with pg_transaction() as raw:
            complete_first_frame_generation(
                BusinessConnection.postgres(raw),
                work=work,
                provider=provider,
                stored=StoredFirstFrameCandidates(
                    candidates=[_candidate(f"ff-c{index}")], created_assets=[]
                ),
            )
    payload = _latest_first_frame_payload(pg_state)
    candidates = [c["asset_id"] for c in payload["candidates"]]
    assert len(candidates) == MAX_FIRST_FRAME_CANDIDATE_POOL
    assert candidates == [f"ff-c{index}" for index in range(3, MAX_FIRST_FRAME_CANDIDATE_POOL + 3)]


@pytest.mark.parametrize("upstream", ["analysis", "source"])
def test_first_frame_waits_for_active_inputs_before_reserving_or_submitting(
    pg_state, monkeypatch, upstream
):
    from app.first_frames import FakeImageProvider, FirstFrameCharacterInputs
    from app.image_tasks import (
        enqueue_first_frame_task,
        load_image_task_actor,
        prepare_first_frame_task,
    )

    _seed_base(pg_state)
    _seed_source_frame_asset(pg_state)
    _seed_source_frame_task(pg_state, task_id="source", status="SUCCEEDED")
    _exec(
        pg_state,
        "INSERT INTO billing_tariffs(service,enabled,unit_credits) VALUES('first_frame',true,8)",
    )
    for kind, version_id, payload in (
        (
            "analysis",
            "analysis-1",
            {
                "analysis": {
                    "shots": [
                        {"start_time": 0, "end_time": 3, "subject": "讲解者", "person_count": 1}
                    ]
                }
            },
        ),
        ("source_frame_candidates", "frames", {}),
        (
            "source_frame_selection",
            "selected",
            {
                "source_frame_candidates_version_id": "frames",
                "source_frame_asset_id": "source-asset",
                "timestamp_seconds": 0.5,
            },
        ),
    ):
        _exec(
            pg_state,
            "INSERT INTO versions (id, project_id, kind, version_number, payload_json) "
            "VALUES (%s, 'proj-1', %s, 1, %s)",
            (version_id, kind, json.dumps(payload)),
        )
    monkeypatch.setattr(
        "app.first_frames.resolve_first_frame_character_inputs",
        lambda *a, **kw: FirstFrameCharacterInputs("char-v1", {}, [], "张工", ["proj-1"]),
    )
    if upstream == "analysis":
        _exec(
            pg_state,
            "INSERT INTO analysis_tasks(id,project_id,asset_id,created_by_user_id,"
            "duration_seconds,status) VALUES('refresh','proj-1','asset-ref','u1',4,'RUNNING')",
        )
        table = "analysis_tasks"
    else:
        _exec(pg_state, "UPDATE source_frame_tasks SET status='PENDING'")
        table = "source_frame_tasks"

    def enqueue(conn):
        return enqueue_first_frame_task(
            conn,
            actor=load_image_task_actor(conn, "u1"),
            project_id="proj-1",
            model="gpt-image-2",
            prompt=None,
            quantity=1,
            character_version_id=None,
            character_reference_selection_id=None,
            idempotency_key="first-frame-key",
        )

    with pg_transaction() as raw, pytest.raises(HTTPException) as blocked:
        enqueue(BusinessConnection.postgres(raw))
    assert blocked.value.status_code == 409
    assert blocked.value.detail["code"] == "FIRST_FRAME_INPUTS_UPDATING"
    assert _one(pg_state, "SELECT count(*) FROM first_frame_tasks") == 0
    assert (
        _one(pg_state, "SELECT count(*) FROM billing_operations WHERE service='first_frame'") == 0
    )

    _exec(pg_state, f"UPDATE {table} SET status='SUCCEEDED'")
    with pg_transaction() as raw:
        accepted = enqueue(BusinessConnection.postgres(raw))
    assert _one(pg_state, "SELECT reserved_credits FROM wallets WHERE user_id='u1'") == 8
    # 模拟升级前已交叉入队的任务，原键重放仍能取回任务，Worker 不应发起付费调用。
    _exec(pg_state, f"UPDATE {table} SET status='RUNNING'")
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        assert enqueue(conn)["id"] == accepted["id"]
        lease = acquire_first_frame_task(conn, worker_id="frame-worker")
        with pytest.raises(HTTPException) as changed:
            prepare_first_frame_task(conn, lease=lease, provider=FakeImageProvider())
        assert changed.value.detail["code"] == "FIRST_FRAME_INPUTS_UPDATING"
        fail_image_task(
            conn,
            table="first_frame_tasks",
            lease=lease,
            cause=changed.value,
            submission_started=False,
        )
    assert _one(pg_state, "SELECT reserved_credits FROM wallets WHERE user_id='u1'") == 0
    assert _one(pg_state, "SELECT available_credits FROM wallets WHERE user_id='u1'") == 1000
    assert (
        _one(pg_state, "SELECT state FROM billing_operations WHERE service='first_frame'")
        == "FAILED"
    )


@pytest.mark.parametrize("operation", ["extract", "select", "analyze"])
@pytest.mark.parametrize("status", ["RUNNING", "SUBMISSION_UNCERTAIN"])
def test_active_first_frame_protects_its_inputs(pg_state, operation, status):
    from app.analysis import enqueue_analysis_task
    from app.image_tasks import load_image_task_actor
    from app.source_frames import confirm_source_frame, enqueue_source_frame_task

    _seed_base(pg_state)
    _seed_source_frame_asset(pg_state)
    _seed_source_frame_task(pg_state, task_id="old", status="SUCCEEDED")
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="paid", status=status)
    _exec(
        pg_state,
        "INSERT INTO versions (id,project_id,kind,version_number,payload_json) "
        "VALUES ('frames','proj-1','source_frame_candidates',1,%s)",
        (json.dumps({"candidates": [{"asset_id": "source-asset", "timestamp_seconds": 0.5}]}),),
    )
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        actor = load_image_task_actor(conn, "u1")
        with pytest.raises(HTTPException) as blocked:
            if operation == "extract":
                enqueue_source_frame_task(
                    conn,
                    actor=actor,
                    project_id="proj-1",
                    asset_id="asset-ref",
                    timestamps_seconds=(1.0,),
                    idempotency_key="new-frames",
                )
            elif operation == "select":
                confirm_source_frame(
                    conn, actor=actor, project_id="proj-1", source_frame_asset_id="source-asset"
                )
            else:
                enqueue_analysis_task(
                    conn,
                    project_id="proj-1",
                    asset_id="asset-ref",
                    created_by_user_id="u1",
                    duration_seconds=4,
                    generation_context={},
                )
        assert blocked.value.status_code == 409
        assert blocked.value.detail["code"] == "FIRST_FRAME_IN_PROGRESS"
    assert _one(pg_state, "SELECT count(*) FROM analysis_tasks") == 0
    assert _one(pg_state, "SELECT count(*) FROM source_frame_tasks") == 1
    assert _one(pg_state, "SELECT count(*) FROM versions WHERE kind='source_frame_selection'") == 0


def test_source_refresh_serializes_first_frame_checks_only_for_the_same_project(pg_state):
    from app.first_frame_guards import require_stable_first_frame_inputs
    from app.image_tasks import load_image_task_actor
    from app.source_frames import enqueue_source_frame_task

    _seed_base(pg_state)
    _seed_source_frame_task(pg_state, task_id="old", status="SUCCEEDED")
    _exec(
        pg_state, "INSERT INTO projects (id, name, owner_user_id) VALUES ('other', 'other', 'u1')"
    )
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        enqueue_source_frame_task(
            conn,
            actor=load_image_task_actor(conn, "u1"),
            project_id="proj-1",
            asset_id="asset-ref",
            timestamps_seconds=(1.0,),
            idempotency_key="new-frames",
        )
        # 第一笔尚未提交，另一连接看不到新任务。互斥必须覆盖这段窗口，不能只查任务表。
        with psycopg.connect(pg_state) as other:
            other.execute("SET LOCAL lock_timeout = '250ms'")
            second = BusinessConnection.postgres(other)
            require_stable_first_frame_inputs(second, "other")
            with pytest.raises(psycopg.errors.LockNotAvailable), other.transaction():
                require_stable_first_frame_inputs(second, "proj-1")

    with pg_transaction() as raw, pytest.raises(HTTPException) as blocked:
        require_stable_first_frame_inputs(BusinessConnection.postgres(raw), "proj-1")
    assert blocked.value.detail["code"] == "FIRST_FRAME_INPUTS_UPDATING"


def test_manual_first_frame_queue_binds_saved_shot_card_and_rechecks_it(pg_state, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from pydantic import ValidationError

    from app import first_frame_routes as routes
    from app.customer_fence import get_business_db
    from app.first_frames import FakeImageProvider, FirstFrameCharacterInputs
    from app.image_tasks import load_image_task_actor, prepare_first_frame_task

    _seed_base(pg_state)
    _seed_source_frame_asset(pg_state)
    original = {"start_time": 0, "end_time": 3, "subject": "讲解者", "person_count": 2}
    saved = {**original, "subject": "最右侧穿蓝衣的讲解者"}
    # 开场容差 1 秒：0.5 秒的源画面可以直接用，1.5 秒的仍要对齐。
    selection = {
        "source_frame_candidates_version_id": "frames",
        "source_frame_asset_id": "source-asset",
        "timestamp_seconds": 0.5,
    }

    def version(kind, version_id, payload, number=1):
        _exec(
            pg_state,
            "INSERT INTO versions (id, project_id, kind, version_number, payload_json) "
            "VALUES (%s, 'proj-1', %s, %s, %s)",
            (version_id, kind, number, json.dumps(payload)),
        )

    analysis = {"analysis": {"shots": [original]}}
    version("analysis", "analysis-1", analysis)
    version("shot_card", "card-1", {"source_analysis_version_id": "analysis-1", "shots": [saved]})
    version("source_frame_candidates", "frames", {})
    version("source_frame_selection", "late", {**selection, "timestamp_seconds": 1.5})
    monkeypatch.setattr(
        "app.first_frames.resolve_first_frame_character_inputs",
        lambda *a, **kw: FirstFrameCharacterInputs("char-v1", {}, [], "张工", ["proj-1"]),
    )

    @contextmanager
    def write():
        with pg_transaction() as raw:
            conn = BusinessConnection.postgres(raw)
            yield conn, load_image_task_actor(conn, "u1")

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_business_db] = lambda: SimpleNamespace(write=write)
    url = "/api/projects/proj-1/first-frame-tasks"
    base = {"idempotency_key": "manual-card-key", "quantity": 1}
    request = {**base, "shot_card_version_id": "card-1"}
    with pytest.raises(ValidationError):
        routes.GenerateFirstFramesRequest(shot_card_version_id="card-1")
    with TestClient(app) as client:
        late = client.post(url, json=request)
        assert late.status_code == 409
        assert late.json()["detail"]["code"] == "FIRST_FRAME_ALIGNMENT_REQUIRED"
        version("source_frame_selection", "opening", selection, 2)
        stale = client.post(url, json={**base, "shot_card_version_id": "another-card"})
        assert stale.status_code == 409
        assert stale.json()["detail"]["code"] == "FIRST_FRAME_CANDIDATES_STALE"
        accepted = client.post(url, json=request)
        assert accepted.status_code == 202
        assert client.post(url, json=request).json()["id"] == accepted.json()["id"]
        for changed in (base, {**base, "shot_card_version_id": "another-card"}):
            conflict = client.post(url, json=changed)
            assert conflict.status_code == 409
            assert conflict.json()["detail"]["code"] == "FIRST_FRAME_TASK_IDEMPOTENCY_CONFLICT"
        assert _one(pg_state, "SELECT count(*) FROM first_frame_tasks") == 1

    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        lease = acquire_first_frame_task(conn, worker_id="manual-card-worker")
        prepared = prepare_first_frame_task(conn, lease=lease, provider=FakeImageProvider())
        assert prepared.plan.project_appearance.shot_card_version_id == "card-1"
        assert saved["subject"] in prepared.plan.effective_prompt

    # 排队后若重新拆解，即使分镜编号没变，也不能套用旧版画面。
    version("analysis", "analysis-2", analysis, 2)
    with pg_transaction() as raw, pytest.raises(HTTPException) as changed_input:
        prepare_first_frame_task(
            BusinessConnection.postgres(raw), lease=lease, provider=FakeImageProvider()
        )
    assert changed_input.value.detail["code"] == "FIRST_FRAME_TASK_INPUTS_CHANGED"


@pytest.mark.parametrize(
    ("storyboard", "measured", "expected"),
    [(4, 1, 1), (4, 2, 2), (4, 0, 0), (4, None, 4), (1, 3, 3)],
)
def test_first_frame_plan_counts_people_in_the_selected_frame(
    pg_state, monkeypatch, storyboard, measured, expected
):
    """首帧人数以选定源画面的实测人数为准：分镜统计整段镜头，有人稍后才入镜。"""
    from app.first_frames import FakeImageProvider, FirstFrameCharacterInputs
    from app.image_tasks import (
        enqueue_first_frame_task,
        load_image_task_actor,
        prepare_first_frame_task,
    )

    _seed_base(pg_state)
    _seed_source_frame_asset(pg_state)
    _exec(
        pg_state,
        "INSERT INTO billing_tariffs(service,enabled,unit_credits) VALUES('first_frame',true,8)",
    )
    shot = {
        "start_time": 0,
        "end_time": 3,
        "subject": "最右侧穿蓝衣的讲解者",
        "person_count": storyboard,
    }
    candidate = {"asset_id": "source-asset", "timestamp_seconds": 0.1}
    if measured is not None:
        candidate["semantic_assessment"] = {"person_count": measured, "motion_blur_detected": False}
    versions = (
        ("analysis", "analysis-1", {"analysis": {"shots": [shot]}}),
        ("shot_card", "card-1", {"source_analysis_version_id": "analysis-1", "shots": [shot]}),
        ("source_frame_candidates", "frames", {"candidates": [candidate]}),
        (
            "source_frame_selection",
            "selected",
            {
                "source_frame_candidates_version_id": "frames",
                "source_frame_asset_id": "source-asset",
                "timestamp_seconds": 0.1,
            },
        ),
    )
    for kind, version_id, payload in versions:
        _exec(
            pg_state,
            "INSERT INTO versions (id, project_id, kind, version_number, payload_json) "
            "VALUES (%s, 'proj-1', %s, 1, %s)",
            (version_id, kind, json.dumps(payload)),
        )
    monkeypatch.setattr(
        "app.first_frames.resolve_first_frame_character_inputs",
        lambda *a, **kw: FirstFrameCharacterInputs("char-v1", {}, [], "张工", ["proj-1"]),
    )

    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        enqueue_first_frame_task(
            conn,
            actor=load_image_task_actor(conn, "u1"),
            project_id="proj-1",
            model="gpt-image-2",
            prompt=None,
            quantity=1,
            character_version_id=None,
            character_reference_selection_id=None,
            shot_card_version_id="card-1",
            idempotency_key="frame-count-key",
        )
        lease = acquire_first_frame_task(conn, worker_id="frame-count-worker")
        prepared = prepare_first_frame_task(conn, lease=lease, provider=FakeImageProvider())

    # 逐帧人数缺失（抽帧时没有逐帧评估）才回落到分镜人数。分镜写 1 人、画面实测
    # 3 人时按 3 人走多人保护——这一项靠的就是这里的覆盖值大于 1。
    assert prepared.plan.project_appearance.expected_person_count == expected


@pytest.mark.parametrize("replace_scene", [False, True])
def test_first_frame_ratio_is_frozen_in_request_and_idempotency(
    pg_state, monkeypatch, replace_scene
):
    import json
    from types import SimpleNamespace

    from app.first_frames import ApilioImageProvider
    from app.image_tasks import (
        enqueue_first_frame_task,
        load_image_task_actor,
        prepare_first_frame_task,
    )

    _seed_base(pg_state)
    observed = []

    def plan(*args, **kwargs):
        observed.append((kwargs.get("aspect_ratio"), kwargs.get("replace_scene")))
        return SimpleNamespace(
            model="gpt-image-2",
            quantity=1,
            source_frame_selection_version_id="source-selection",
            source_frame_asset_id="source-asset",
            character_inputs=SimpleNamespace(reference_asset_ids=["scene"]),
            project_appearance=SimpleNamespace(
                fingerprint=_SHA_A,
                source_analysis_version_id="analysis",
                appearance_source="SCENE_LOOK",
            ),
        )

    monkeypatch.setattr("app.image_tasks.prepare_first_frame_generation", plan)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        actor = load_image_task_actor(conn, "u1")
        kwargs = dict(
            actor=actor,
            project_id="proj-1",
            model="gpt-image-2",
            prompt=None,
            quantity=1,
            character_version_id=None,
            character_reference_selection_id=None,
            idempotency_key="ratio-key-1",
            replace_scene=replace_scene,
        )
        first = enqueue_first_frame_task(conn, **kwargs, aspect_ratio="9:16")
        assert json.loads(first["request_json"])["aspect_ratio"] == "9:16"
        assert enqueue_first_frame_task(conn, **kwargs, aspect_ratio="9:16")["id"] == first["id"]
    with pg_transaction() as raw:
        with pytest.raises(HTTPException) as conflict:
            enqueue_first_frame_task(
                BusinessConnection.postgres(raw), **kwargs, aspect_ratio="16:9"
            )
        assert conflict.value.status_code == 409
    with pg_transaction() as raw:
        with pytest.raises(HTTPException) as conflict:
            enqueue_first_frame_task(
                BusinessConnection.postgres(raw),
                **{**kwargs, "replace_scene": not replace_scene},
                aspect_ratio="9:16",
            )
        assert conflict.value.status_code == 409
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        lease = acquire_first_frame_task(conn, worker_id="ratio-worker")
        prepared = prepare_first_frame_task(
            conn,
            lease=lease,
            provider=ApilioImageProvider(api_key="test-key"),
            quality_inspector_factory=lambda: pytest.fail("手工任务不应创建质检器"),
        )
        assert prepared.auto_inspect is False
    assert observed[-1] == ("9:16", replace_scene)


def test_authorized_pipeline_first_frame_worker_enables_verified_auto_inspection(
    pg_state, monkeypatch
):
    from types import SimpleNamespace

    from app import image_tasks
    from app.image_tasks import (
        acquire_first_frame_task,
        enqueue_first_frame_task,
        load_image_task_actor,
        prepare_first_frame_task,
        run_first_frame_task_outside_transaction,
    )

    _seed_base(pg_state)
    plan = SimpleNamespace(
        model="gpt-image-2",
        quantity=3,
        source_frame_selection_version_id="source-selection",
        source_frame_asset_id="source-asset",
        character_inputs=SimpleNamespace(reference_asset_ids=["scene"]),
        project_appearance=SimpleNamespace(
            fingerprint=_SHA_A,
            source_analysis_version_id="analysis",
            appearance_source="SCENE_LOOK",
        ),
    )
    monkeypatch.setattr(image_tasks, "prepare_first_frame_generation", lambda *a, **k: plan)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        actor = load_image_task_actor(conn, "u1")
        conn.execute(
            "INSERT INTO billing_tariffs(service, enabled, unit_credits, unit_rounding) "
            "VALUES('first_frame', true, 99, 'ceil') ON CONFLICT(service) DO UPDATE "
            "SET enabled=true, unit_credits=99"
        )
        frozen_pricing = {
            "service": "first_frame",
            "version": 1,
            "unit": "image",
            "units": "3",
            "enabled": True,
            "unit_credits": "4",
            "unit_rounding": "ceil",
            "credits": 12,
            "discount_basis_points": 10_000,
            "discount_rate": None,
            "discount_source": None,
            "consumption_rounding": "ceil",
            "points_per_yuan": 100,
            "free_reason": None,
            "quote_wallet_owner_id": "u1",
            "quote_actor_user_id": "u1",
            "quote_max_credits": 12,
            "quote_quantity": 1,
            "quote_expires_at": 1,
        }
        task = enqueue_first_frame_task(
            conn,
            actor=actor,
            project_id="proj-1",
            model="gpt-image-2",
            prompt=None,
            quantity=3,
            character_version_id=None,
            character_reference_selection_id=None,
            idempotency_key="authorized-first-frame",
            pipeline_id="rplc-auto-inspect",
            pricing_snapshot=frozen_pricing,
        )
        conn.execute(
            "INSERT INTO replica_pipeline_tasks ("
            "id, owner_user_id, project_id, platform, video_id, request_hash, status, stage, "
            "idempotency_key, next_poll_at, first_frame_task_id, stage_detail) "
            "VALUES (%s, 'u1', 'proj-1', 'upload', 'video', 'hash', 'FIRST_FRAMING', "
            "'first_frame', 'pipeline-auto-inspect', now(), %s, %s)",
            (
                "rplc-auto-inspect",
                str(task["id"]),
                json.dumps({"totalAuthorization": {"pipelineId": "rplc-auto-inspect"}}),
            ),
        )
        operation = conn.execute(
            "SELECT reserved_credits, pricing_snapshot_json FROM billing_operations "
            "WHERE source_id=%s AND service='first_frame'",
            (str(task["id"]),),
        ).fetchone()
        assert operation is not None and int(operation["reserved_credits"]) == 12
        charged_snapshot = json.loads(str(operation["pricing_snapshot_json"]))
        assert float(charged_snapshot["units"]) == 3
        assert charged_snapshot["quote_quantity"] == 1
    inspector = SimpleNamespace(name="real-inspector")
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        lease = acquire_first_frame_task(conn, worker_id="auto-inspect-worker")
        assert lease is not None
        prepared = prepare_first_frame_task(
            conn,
            lease=lease,
            provider=SimpleNamespace(provider_name="fake-image"),
            quality_inspector_factory=lambda: inspector,
        )
    assert prepared.auto_inspect is True
    assert prepared.quality_inspector is inspector

    observed: dict[str, Any] = {}
    work = SimpleNamespace(actor=SimpleNamespace(id="u1"))
    stored = SimpleNamespace(candidates=[], created_assets=[])
    monkeypatch.setattr(image_tasks, "load_first_frame_generation_work", lambda *a, **k: work)
    monkeypatch.setattr(
        image_tasks,
        "perform_first_frame_generation",
        lambda *a, **kwargs: observed.update(kwargs) or [],
    )
    monkeypatch.setattr(image_tasks, "store_first_frame_generation", lambda *a, **k: stored)
    returned_work, returned_stored = run_first_frame_task_outside_transaction(
        prepared, storage=FakeStorageAdapter(provider="fake", bucket="auto-inspect")
    )
    assert observed["auto_inspect"] is True
    assert observed["quality_inspector"] is inspector
    assert (returned_work, returned_stored) == (work, stored)


def test_first_frame_replacement_contract_change_does_not_reuse_old_checkpoint(
    pg_state, monkeypatch
):
    from types import SimpleNamespace

    from app.image_tasks import enqueue_first_frame_task, load_image_task_actor

    _seed_base(pg_state)
    current_fingerprint = {"value": "old-contract-fingerprint"}

    def plan(*args, **kwargs):
        return SimpleNamespace(
            source_frame_selection_version_id="source-selection",
            source_frame_asset_id="source-asset",
            character_inputs=SimpleNamespace(reference_asset_ids=["scene"]),
            project_appearance=SimpleNamespace(
                fingerprint=current_fingerprint["value"],
                source_analysis_version_id="analysis",
            ),
        )

    monkeypatch.setattr("app.image_tasks.prepare_first_frame_generation", plan)
    common = dict(
        project_id="proj-1",
        model="gpt-image-2",
        prompt=None,
        quantity=3,
        character_version_id=None,
        character_reference_selection_id=None,
    )
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        actor = load_image_task_actor(conn, "u1")
        old_task = enqueue_first_frame_task(
            conn,
            actor=actor,
            idempotency_key="old-contract",
            **common,
        )
    _exec(
        pg_state,
        "UPDATE first_frame_tasks SET status='FAILED',result_json=%s WHERE id=%s",
        (_FIRST_FRAME_CHECKPOINT_JSON, str(old_task["id"])),
    )

    current_fingerprint["value"] = "primary-subject-contract-v3"
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        actor = load_image_task_actor(conn, "u1")
        new_task = enqueue_first_frame_task(
            conn,
            actor=actor,
            idempotency_key="primary-subject-contract-v3",
            **common,
        )

    assert new_task["id"] != old_task["id"]
    assert new_task["request_hash"] != old_task["request_hash"]
    assert new_task["result_json"] is None


def test_first_frame_correction_changes_the_request_hash_only_when_present(pg_state, monkeypatch):
    """质检修正要求进请求哈希：换一条要求就是另一次请求（不会复用别的候选留下的
    检查点），同一条要求的重试哈希不变（能命中失败前驱留下的可恢复检查点）；
    不带要求的请求哈希与升级前完全一致——存量任务的续跑与失败前驱查找都靠它
    （评审 F04）。"""
    from types import SimpleNamespace

    from app.image_tasks import enqueue_first_frame_task, load_image_task_actor

    _seed_base(pg_state)
    prepared: list[str | None] = []

    def plan(*args, **kwargs):
        prepared.append(kwargs.get("retry_guidance"))
        return SimpleNamespace(
            source_frame_selection_version_id="source-selection",
            source_frame_asset_id="source-asset",
            character_inputs=SimpleNamespace(reference_asset_ids=["scene"]),
            project_appearance=SimpleNamespace(
                fingerprint="contract-fingerprint", source_analysis_version_id="analysis"
            ),
        )

    monkeypatch.setattr("app.image_tasks.prepare_first_frame_generation", plan)
    common = dict(
        project_id="proj-1",
        model="gpt-image-2",
        prompt=None,
        quantity=1,
        character_version_id=None,
        character_reference_selection_id=None,
    )
    hashes: dict[str, str] = {}
    for key, guidance in (
        ("plain", None),
        ("plain-again", None),
        # 空白修正要求 = 没有要求：否则同一份提示词会算出另一个请求哈希（评审 R3-05）。
        ("blank", ""),
        ("spaces", "   "),
        ("fix", "修正要求"),
        ("fix-again", "修正要求"),
        ("other-fix", "另一条修正要求"),
    ):
        with pg_transaction() as raw:
            conn = BusinessConnection.postgres(raw)
            actor = load_image_task_actor(conn, "u1")
            task = enqueue_first_frame_task(
                conn, actor=actor, idempotency_key=key, retry_guidance=guidance, **common
            )
        hashes[key] = str(task["request_hash"])
        stored = json.loads(str(task["request_json"]))
        # 不带要求的任务不写这个键：存量任务重放时按键逐个比对。
        assert (
            ("retry_guidance" not in stored)
            if not (guidance or "").strip()
            else stored["retry_guidance"] == guidance
        )

    assert prepared == [
        None,
        None,
        None,
        None,
        "修正要求",
        "修正要求",
        "另一条修正要求",
    ]
    assert hashes["plain"] == hashes["plain-again"]
    assert hashes["blank"] == hashes["plain"]
    assert hashes["spaces"] == hashes["plain"]
    assert hashes["fix"] == hashes["fix-again"]
    assert len({hashes["plain"], hashes["fix"], hashes["other-fix"]}) == 3
    # 升级前的请求结构（没有 retry_guidance 这个键）算出来的哈希就是现在不带要求
    # 的哈希：存量任务续跑、失败前驱查找都靠这一点（评审 R2-08）。
    from app.image_tasks import canonical_request_hash

    pre_upgrade_request = {
        "model": "gpt-image-2",
        "prompt": None,
        "quantity": 1,
        "character_version_id": None,
        "character_reference_selection_id": None,
        "source_frame_selection_version_id": "source-selection",
        "source_frame_asset_id": "source-asset",
        "reference_asset_ids": ["scene"],
        "project_appearance_fingerprint": "contract-fingerprint",
        "source_analysis_version_id": "analysis",
    }
    assert hashes["plain"] == canonical_request_hash(pre_upgrade_request)


def test_first_frame_replay_compares_the_correction_in_both_directions(pg_state, monkeypatch):
    """同一个幂等键重放时，修正要求的有无与内容都算参数变化。「原先没有、这次有」本来
    就查得出；「原先有、这次取消」此前漏掉——没有要求的请求不写这个键，按本次请求的
    键逐个比对时根本没比到它，会把带要求的旧任务当成重放返回（评审 R4-06）。空白与
    没有要求等价。"""
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.image_tasks import enqueue_first_frame_task, load_image_task_actor

    _seed_base(pg_state)

    def plan(*args, **kwargs):
        return SimpleNamespace(
            source_frame_selection_version_id="source-selection",
            source_frame_asset_id="source-asset",
            character_inputs=SimpleNamespace(reference_asset_ids=["scene"]),
            project_appearance=SimpleNamespace(
                fingerprint="contract-fingerprint", source_analysis_version_id="analysis"
            ),
        )

    monkeypatch.setattr("app.image_tasks.prepare_first_frame_generation", plan)
    common = dict(
        project_id="proj-1",
        model="gpt-image-2",
        prompt=None,
        quantity=1,
        character_version_id=None,
        character_reference_selection_id=None,
    )

    def submit(key: str, guidance: str | None):
        with pg_transaction() as raw:
            conn = BusinessConnection.postgres(raw)
            actor = load_image_task_actor(conn, "u1")
            return enqueue_first_frame_task(
                conn, actor=actor, idempotency_key=key, retry_guidance=guidance, **common
            )

    def assert_conflict(key: str, guidance: str | None) -> None:
        with pytest.raises(HTTPException) as conflict:
            submit(key, guidance)
        assert conflict.value.status_code == 409
        assert conflict.value.detail["code"] == "FIRST_FRAME_TASK_IDEMPOTENCY_CONFLICT"

    with_guidance = submit("replay-with-guidance", "修正要求")
    # 同一条要求（首尾空白不算差别）：幂等重放，返回原任务。
    assert submit("replay-with-guidance", " 修正要求 ")["id"] == with_guidance["id"]
    # 取消要求：参数变了，不能当成重放。
    for guidance in (None, "", "   "):
        assert_conflict("replay-with-guidance", guidance)
    # 换一条要求：同样拦下。
    assert_conflict("replay-with-guidance", "另一条修正要求")

    # 反方向：原先没有要求，这次加上。
    plain = submit("replay-plain", None)
    assert_conflict("replay-plain", "修正要求")
    # 升级前落库的空串（当时没有归一）：重放时视同没有要求。
    with pg_transaction() as raw:
        raw.execute(
            "UPDATE first_frame_tasks SET request_json = "
            '(request_json::jsonb || \'{"retry_guidance": ""}\'::jsonb)::text WHERE id = %s',
            (plain["id"],),
        )
    assert submit("replay-plain", None)["id"] == plain["id"]
    assert submit("replay-plain", "   ")["id"] == plain["id"]


def test_first_frame_retry_without_correction_reuses_failed_predecessor_checkpoint(
    pg_state, monkeypatch
):
    """升级前入队、不带修正要求的首帧任务失败后留下可恢复的候选检查点：按同样参数
    再入队（仍然不带要求）要命中这条失败前驱、把检查点带过来，而不是从头再付一次
    费（评审 R2-08：请求哈希不变的实际意义）。"""
    from types import SimpleNamespace

    from app.image_tasks import enqueue_first_frame_task, load_image_task_actor

    _seed_base(pg_state)

    def plan(*args, **kwargs):
        return SimpleNamespace(
            source_frame_selection_version_id="source-selection",
            source_frame_asset_id="source-asset",
            character_inputs=SimpleNamespace(reference_asset_ids=["scene"]),
            project_appearance=SimpleNamespace(
                fingerprint="contract-fingerprint", source_analysis_version_id="analysis"
            ),
        )

    monkeypatch.setattr("app.image_tasks.prepare_first_frame_generation", plan)
    common = dict(
        project_id="proj-1",
        model="gpt-image-2",
        prompt=None,
        quantity=1,
        character_version_id=None,
        character_reference_selection_id=None,
    )
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        actor = load_image_task_actor(conn, "u1")
        old_task = enqueue_first_frame_task(
            conn, actor=actor, idempotency_key="legacy-plain", **common
        )
    _exec(
        pg_state,
        "UPDATE first_frame_tasks SET status='FAILED',result_json=%s WHERE id=%s",
        (_FIRST_FRAME_CHECKPOINT_JSON, str(old_task["id"])),
    )
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        actor = load_image_task_actor(conn, "u1")
        retry = enqueue_first_frame_task(
            conn, actor=actor, idempotency_key="legacy-plain-retry", **common
        )

    assert retry["id"] != old_task["id"]
    assert retry["request_hash"] == old_task["request_hash"]
    assert retry["result_json"] is not None
    assert retry["status"] == "PENDING"


def test_rewrite_instructions_and_extended_profile_contract():
    from app.script_rewrite import ScriptRewriteRequest, _validated_ip_profile_snapshot
    from app.simple_character_routes import SimpleCharacterProfileRequest

    request = ScriptRewriteRequest(text="来源原文", instructions="精简至 200 字")
    assert request.instructions == "精简至 200 字"
    profile = SimpleCharacterProfileRequest(
        display_name="张工",
        role="乡墅设计师",
        service_scope="乡墅设计",
        target_audience="回乡建房家庭",
        expression_style="朴实",
        audience_needs="预算与布局",
        factual_background="已确认的项目资料",
        sample_script="先规划预算。\n再考虑空间。",
        forbidden_claims="不承诺最低价",
    )
    snapshot = _validated_ip_profile_snapshot(
        {
            "identity_id": "person-1",
            "profile_version": 1,
            **profile.model_dump(),
        }
    )
    assert snapshot["sample_script"] == "先规划预算。\n再考虑空间。"


@pytest.mark.parametrize("purpose", ["rewrite", "analysis", "title", "prompt"])
def test_text_ai_purposes_use_same_deepseek_transport(monkeypatch, purpose):
    from types import SimpleNamespace

    import app.script_rewrite as rewrite

    requests = []

    def respond(url, **_kwargs):
        assert _kwargs["timeout"] == 240
        assert _kwargs["stream"] is False
        assert _kwargs["allow_redirects"] is False
        requests.append((url, _kwargs["data"]))
        return SimpleNamespace(
            status_code=200,
            content=json.dumps(
                {"choices": [{"finish_reason": "stop", "message": {"content": "测试输出"}}]}
            ).encode(),
        )

    monkeypatch.setattr("curl_cffi.requests.post", respond)
    result = rewrite.request_deepseek_text(
        base_url="https://api.deepseek.com",
        api_key="test-key",
        model="deepseek-flash",
        source_text="来源文本",
        instructions="简洁表达",
        purpose=purpose,
    )
    assert result == "测试输出"
    assert requests[0][0] == "https://api.deepseek.com/chat/completions"
    body = json.loads(requests[0][1])
    assert body["model"] == "deepseek-flash"
    assert body["thinking"] == {"type": "disabled"}
    assert body["max_tokens"] == 8192
    assert "简洁表达" in body["messages"][-2]["content"]
    assert "来源文本" in body["messages"][-1]["content"]


def test_deepseek_total_deadline_stops_continuous_keep_alive(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Event, Thread
    from time import monotonic

    import app.script_rewrite as rewrite

    stop = Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()
            try:
                while not stop.wait(0.02):
                    self.wfile.write(b"\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    monkeypatch.setattr(rewrite, "DEEPSEEK_TIMEOUT_SECONDS", 0.2)
    started = monotonic()
    try:
        with pytest.raises(HTTPException) as failure:
            rewrite.request_deepseek_text(
                base_url=f"http://127.0.0.1:{server.server_port}",
                api_key="test-key",
                model="test-model",
                source_text="原文",
            )
        assert failure.value.status_code == 504
        assert monotonic() - started < 2
    finally:
        stop.set()
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def test_rewrite_submission_refreshes_valid_lease_and_rejects_expired(pg_state):
    _seed_base(pg_state)
    _seed_script_rewrite_task(pg_state, task_id="sr-deadline")
    lease = _rewrite_lease(pg_state, "deadline-worker")
    assert lease is not None
    _exec(
        pg_state,
        "UPDATE script_rewrite_tasks SET locked_until=(now() AT TIME ZONE 'UTC')"
        "+interval '5 seconds' WHERE id='sr-deadline'",
    )
    with pg_transaction() as raw:
        mark_script_rewrite_submission_started(BusinessConnection.postgres(raw), lease=lease)
    assert _one(
        pg_state,
        "SELECT locked_until::timestamp > (now() AT TIME ZONE 'UTC')+interval '250 seconds' "
        "FROM script_rewrite_tasks WHERE id='sr-deadline'",
    )
    with pytest.raises(RuntimeError, match="lease was lost"):
        with pg_transaction() as raw:
            mark_script_rewrite_submission_started(BusinessConnection.postgres(raw), lease=lease)
    _exec(
        pg_state,
        "UPDATE script_rewrite_tasks SET locked_until=(now() AT TIME ZONE 'UTC')"
        "-interval '1 second', provider_started_at=NULL WHERE id='sr-deadline'",
    )
    with pytest.raises(RuntimeError, match="lease was lost"):
        with pg_transaction() as raw:
            mark_script_rewrite_submission_started(BusinessConnection.postgres(raw), lease=lease)


def _analysis_with_deepseek(monkeypatch):
    from unittest.mock import Mock

    from app import analysis_routes

    configs = {
        "apilio": {"api_key": "vision-test-key"},
        "deepseek": {"api_key": "text-test-key", "model": "deepseek-chat"},
    }
    repository = Mock()
    repository.load_provider_config.side_effect = lambda provider: configs[provider]
    monkeypatch.setattr(analysis_routes, "SettingsRepository", lambda conn: repository)
    monkeypatch.setattr("app.script_rewrite.SettingsRepository", lambda conn: repository)
    provider = analysis_routes.get_video_analysis_provider(Mock())
    return provider, configs


def test_analysis_factory_does_not_repair_invalid_json_or_switch_visual_provider(monkeypatch):
    from unittest.mock import Mock

    from app.analysis import AnalysisProviderFailed, analyze_video

    provider, _ = _analysis_with_deepseek(monkeypatch)
    provider.transport = Mock()
    provider.transport.post.return_value = (
        b'{"choices":[{"message":{"content":"broken JSON"}}]}',
        {},
    )
    text_request = Mock(side_effect=AssertionError("Unexpected paid JSON repair"))
    monkeypatch.setattr("curl_cffi.requests.post", text_request)
    with pytest.raises(AnalysisProviderFailed, match="自动修复未成功"):
        analyze_video(
            video_uri="https://example.com/source.mp4", video_duration_seconds=10, provider=provider
        )
    # 付费修复通道（deepseek curl_cffi）不触碰：格式修复走同模型文本重问。
    text_request.assert_not_called()
    assert provider.transport.post.call_count == 2
    second_body = json.loads(provider.transport.post.call_args_list[1].kwargs["body"])
    assert "修复" in second_body["messages"][0]["content"]
    assert (
        provider.transport.post.call_args.kwargs["headers"]["Authorization"]
        == "Bearer vision-test-key"
    )
    assert "gemini" in json.loads(provider.transport.post.call_args.kwargs["body"])["model"]


def test_analysis_factory_does_not_require_unused_text_ai_configuration(monkeypatch):
    from unittest.mock import Mock

    from app import analysis_routes
    from app.analysis import ApilioGemini

    _, configs = _analysis_with_deepseek(monkeypatch)
    configs["deepseek"] = {}
    provider = analysis_routes.get_video_analysis_provider(Mock())
    assert isinstance(provider, ApilioGemini)
    assert provider.api_key == "vision-test-key"
    # P2 格式自愈内建于 ApilioGemini（同模型文本重问）；deepseek 付费修复
    # 通道是另一个 provider（curl_cffi），与本工厂无关。
    assert hasattr(provider, "repair_json")


def test_rewrite_instructions_persist_and_conflicting_retry_is_rejected(pg_state, monkeypatch):
    import app.script_rewrite as rewrite
    from app.auth import CurrentUser

    _seed_base(pg_state)
    _configure_deepseek(monkeypatch)
    actor = CurrentUser(id="u1", username="u1", display_name="User One", role="employee")
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        row = rewrite.enqueue_script_rewrite_task(
            conn,
            actor=actor,
            project_id="proj-1",
            source_text="原文内容",
            instructions="  约200字，不添加报价  ",
            idempotency_key="custom-rewrite-test",
        )
        request = rewrite.validated_script_rewrite_request(row)
        assert request.source_text == "原文内容"
        assert request.instructions == "约200字，不添加报价"
        assert request.ip_profile_snapshot is None
    with pytest.raises(HTTPException) as conflict:
        with pg_transaction() as raw:
            rewrite.enqueue_script_rewrite_task(
                BusinessConnection.postgres(raw),
                actor=actor,
                project_id="proj-1",
                source_text="原文内容",
                instructions="另一种要求",
                idempotency_key="custom-rewrite-test",
            )
    assert conflict.value.status_code == 409
    observed = []

    def generate(**kwargs):
        observed.append(kwargs)
        return "完成的二创正文"

    monkeypatch.setattr(rewrite, "_request_deepseek", generate)
    assert _run_worker("ip-custom-worker") == 1
    assert observed[0]["instructions"] == "约200字，不添加报价"
    assert observed[0]["source_text"] == "原文内容"


def test_ip_extended_profile_roundtrip_and_legacy_update_preserves_fields(pg_state):
    from app.auth import CurrentUser
    from app.script_rewrite import _load_owned_ip_profile_snapshot
    from app.simple_character import update_simple_character_profile

    _seed_base(pg_state)
    _exec(
        pg_state,
        "INSERT INTO character_personas (id, identity_id, name) "
        "VALUES ('cp-owned', 'identity-owned', '张工')",
    )
    actor = CurrentUser(id="u1", username="u1", display_name="User One", role="employee")
    kwargs = dict(
        actor=actor,
        identity_id="identity-owned",
        display_name="张工",
        role="设计师",
        service_scope="乡墅",
        target_audience="建房家庭",
        expression_style="朴实",
    )
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        entry = update_simple_character_profile(
            conn,
            **kwargs,
            audience_needs="预算规划",
            factual_background="经确认的项目资料",
            sample_script="先规划。\n再动工。",
            forbidden_claims="不保证最低价",
        )
        assert entry.sample_script == "先规划。\n再动工。"
        entry = update_simple_character_profile(conn, **kwargs)
        assert entry.forbidden_claims == "不保证最低价"
        snapshot = _load_owned_ip_profile_snapshot(conn, actor=actor, identity_id="identity-owned")
        assert snapshot["audience_needs"] == "预算规划"
        assert snapshot["sample_script"] == "先规划。\n再动工。"
    with pytest.raises(HTTPException) as denied:
        with pg_transaction() as raw:
            update_simple_character_profile(
                BusinessConnection.postgres(raw),
                **{
                    **kwargs,
                    "actor": CurrentUser(
                        id="u2", username="u2", display_name="Other", role="employee"
                    ),
                },
                factual_background="不能修改",
            )
    assert denied.value.status_code == 404


# ---------------------------------------------------------------------------
# G. FIRSTFRAME-RECONCILE — 确定性失败归类 / 任务级日志 / 管理端核对
# ---------------------------------------------------------------------------


def _claim_first_frame_with_receipt(dsn: str, task_id: str, cost_id: str = "cost-rec-unusable"):
    """领取手动首帧任务并写入上游回执：出图「结果不可用」时任务的真实形态。"""
    _exec(dsn, "UPDATE first_frame_tasks SET request_hash=%s WHERE id=%s", (_SHA_A, task_id))
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        lease = acquire_first_frame_task(conn, worker_id="worker-a")
        record_image_task_provider(
            conn, table="first_frame_tasks", lease=lease, provider="apilio", model="gpt-image-2"
        )
        save_first_frame_provider_submission(
            conn,
            lease=lease,
            submission={
                "schema_version": 1,
                "task_id": "vendor-unusable-1",
                "account_fingerprint": _SHA_A,
                "model": "gpt-image-2",
                "output_count": 1,
            },
            cost_record_id=cost_id,
        )
    assert lease is not None
    return lease


def _reserve_first_frame_credits(dsn: str, task_id: str) -> int:
    from app.usage_billing import accept_operation

    _exec(
        dsn,
        "INSERT INTO billing_tariffs(service,enabled,unit_credits)"
        " VALUES('first_frame',true,7) ON CONFLICT DO NOTHING",
    )
    with pg_transaction() as raw:
        accept_operation(
            BusinessConnection.postgres(raw),
            user_id="u1",
            service="first_frame",
            source_id=task_id,
            units=1,
        )
    return int(_one(dsn, "SELECT reserved_credits FROM wallets WHERE user_id='u1'"))


def test_unusable_first_frame_result_requeues_a_manual_task_once(pg_state: str) -> None:
    """出图「结果不可用」时，手动首帧任务自动重新提交一次（2026-12-19 用户拍板）。

    上游已报成功但结果没法用（缺图、空图、张数不符）。旧回执对应的任务已经
    结束，续查只会拿到同一份结果，所以重排队时清掉回执、只留来源绑定。预占
    留到重试出结果再结算，客户不会被重复扣费。生产上手动任务遇到这类失败后，
    客户重新发起的两次两次都成，所以值得自动试一次。
    """
    from app.image_tasks import _read_first_frame_result

    _seed_base(pg_state)
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="ff-unusable-a")
    lease = _claim_first_frame_with_receipt(pg_state, "ff-unusable-a")
    reserved = _reserve_first_frame_credits(pg_state, "ff-unusable-a")
    with pg_transaction() as raw:
        fail_image_task(
            BusinessConnection.postgres(raw),
            table="first_frame_tasks",
            lease=lease,
            cause=ImageProviderResultUnusable(
                "Apilio returned an unexpected number of image outputs"
            ),
            submission_started=True,
        )
    row = _rows(
        pg_state,
        "SELECT status, error_code, retryable, locked_by, completed_at, result_json"
        " FROM first_frame_tasks WHERE id = 'ff-unusable-a'",
    )[0]
    assert row["status"] == "PENDING"
    assert row["error_code"] == "IMAGE_TASK_RESULT_UNUSABLE"
    assert int(row["retryable"]) == 1
    assert row["locked_by"] is None
    assert row["completed_at"] is None
    assert json.loads(row["result_json"]) == {
        "execution": {"provider": "apilio", "model": "gpt-image-2"}
    }
    # 预占原样保留：没有释放或结算流水。
    assert (
        int(_one(pg_state, "SELECT reserved_credits FROM wallets WHERE user_id='u1'")) == reserved
    )
    assert (
        _one(
            pg_state, "SELECT COUNT(*) FROM wallet_transactions WHERE type IN ('RELEASE','SETTLE')"
        )
        == 0
    )

    # 重新领取：这是第二次尝试，按「重新提交」处理；只留来源绑定的记录不能被判成
    # 损坏的检查点（否则重试在出图前就被 409 拦下）。
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        retry = acquire_first_frame_task(conn, worker_id="worker-a")
        assert retry is not None and retry.id == "ff-unusable-a"
        assert retry.attempt == 2
        assert retry.fresh_submission is True
        saved = conn.execute(
            "SELECT result_json FROM first_frame_tasks WHERE id = %s", (retry.id,)
        ).fetchone()
        assert (
            _read_first_frame_result(saved["result_json"]).ready_candidates(fresh_submission=True)
            == []
        )


@pytest.mark.parametrize(
    ("seeded_attempt", "submission_started"),
    [(1, True), (0, False)],
    ids=["retry-exhausted", "nothing-submitted"],
)
def test_unusable_first_frame_result_fails_without_further_retries(
    pg_state: str, seeded_attempt: int, submission_started: bool
) -> None:
    """自动重试那一次仍不可用，或根本没发起付费调用：落可重试的失败并释放预占，
    不进「待核对」（2026-09-17 事故类别的兜底归类）。"""
    _seed_base(pg_state)
    _seed_image_task(
        pg_state, table="first_frame_tasks", task_id="ff-unusable-b", attempt=seeded_attempt
    )
    lease = _claim_first_frame_with_receipt(pg_state, "ff-unusable-b")
    reserved = _reserve_first_frame_credits(pg_state, "ff-unusable-b")
    with pg_transaction() as raw:
        fail_image_task(
            BusinessConnection.postgres(raw),
            table="first_frame_tasks",
            lease=lease,
            cause=ImageProviderResultUnusable(
                "Apilio returned an unexpected number of image outputs"
            ),
            submission_started=submission_started,
        )
    row = _rows(
        pg_state,
        "SELECT status, error_code, retryable FROM first_frame_tasks WHERE id = 'ff-unusable-b'",
    )[0]
    assert row["status"] == "FAILED"
    assert row["error_code"] == "IMAGE_TASK_PROVIDER_FAILED"
    assert int(row["retryable"]) == 1
    assert int(_one(pg_state, "SELECT reserved_credits FROM wallets WHERE user_id='u1'")) == (
        reserved - 7
    )


def test_unusable_first_frame_result_inside_replica_pipeline_is_left_to_the_pipeline(
    pg_state: str,
) -> None:
    """一键复刻的单张首帧任务不在这里重试：管线会在付费预算内换下一张（逐张
    生成），两边都重试会让最坏情况下的上游调用翻倍。"""
    _seed_base(pg_state)
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="ff-1")
    _seed_pipeline_for_first_frame(pg_state)
    lease = _claim_first_frame_with_receipt(pg_state, "ff-1")
    with pg_transaction() as raw:
        fail_image_task(
            BusinessConnection.postgres(raw),
            table="first_frame_tasks",
            lease=lease,
            cause=ImageProviderResultUnusable(
                "Apilio returned an unexpected number of image outputs"
            ),
            submission_started=True,
        )
    row = _rows(
        pg_state,
        "SELECT status, error_code, retryable FROM first_frame_tasks WHERE id = 'ff-1'",
    )[0]
    assert row["status"] == "FAILED"
    assert row["error_code"] == "IMAGE_TASK_PROVIDER_FAILED"
    assert int(row["retryable"]) == 1


def test_unreadable_provider_status_keeps_the_receipt_and_is_not_retried(
    pg_state: str,
) -> None:
    """轮询时状态读不出：上游结果未知，回执照旧保留（留档）。

    这类失败不是「结果不可用」——不重排队、不清回执，照旧落已知失败；清掉回执
    重发只是让平台多付一次，还丢了这张回执的记录。
    """
    _seed_base(pg_state)
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="ff-unreadable")
    lease = _claim_first_frame_with_receipt(pg_state, "ff-unreadable")
    _reserve_first_frame_credits(pg_state, "ff-unreadable")
    with pg_transaction() as raw:
        fail_image_task(
            BusinessConnection.postgres(raw),
            table="first_frame_tasks",
            lease=lease,
            cause=ImageProviderFailed("Apilio returned an unknown task status"),
            submission_started=True,
        )
    row = _rows(
        pg_state,
        "SELECT status, error_code, attempt, result_json FROM first_frame_tasks"
        " WHERE id = 'ff-unreadable'",
    )[0]
    assert row["status"] == "FAILED"
    assert row["error_code"] == "IMAGE_TASK_PROVIDER_FAILED"
    assert int(row["attempt"]) == 1
    assert "provider_submission" in json.loads(row["result_json"])


def test_response_invalid_http_failure_lands_failed_not_uncertain(pg_state: str) -> None:
    _seed_base(pg_state)
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="ff-inv")
    with pg_transaction() as raw:
        lease = acquire_first_frame_task(BusinessConnection.postgres(raw), worker_id="worker-a")
    assert lease is not None
    with pg_transaction() as raw:
        fail_image_task(
            BusinessConnection.postgres(raw),
            table="first_frame_tasks",
            lease=lease,
            cause=first_frame_error(
                502,
                "FIRST_FRAME_PROVIDER_RESPONSE_INVALID",
                "The image provider did not return the requested candidates.",
            ),
            submission_started=True,
        )
    row = _rows(
        pg_state,
        "SELECT status, error_code, retryable FROM first_frame_tasks WHERE id = 'ff-inv'",
    )[0]
    assert row["status"] == "FAILED"
    assert row["error_code"] == "FIRST_FRAME_PROVIDER_RESPONSE_INVALID"
    assert int(row["retryable"]) == 1


def test_retryable_transport_failure_stays_uncertain(pg_state: str) -> None:
    """传输层超时/429/5xx 仍是"结果未知"：回执可续轮询，不能盲目判死。"""
    _seed_base(pg_state)
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="ff-trx")
    with pg_transaction() as raw:
        lease = acquire_first_frame_task(BusinessConnection.postgres(raw), worker_id="worker-a")
    assert lease is not None
    with pg_transaction() as raw:
        fail_image_task(
            BusinessConnection.postgres(raw),
            table="first_frame_tasks",
            lease=lease,
            cause=RetryableImageProviderFailed("Apilio image request failed"),
            submission_started=True,
        )
    row = _rows(
        pg_state,
        "SELECT status, error_code FROM first_frame_tasks WHERE id = 'ff-trx'",
    )[0]
    assert row["status"] == "SUBMISSION_UNCERTAIN"
    assert row["error_code"] == "IMAGE_TASK_SUBMISSION_UNCERTAIN"


def test_character_sheet_definitive_provider_failure_lands_failed(pg_state: str) -> None:
    """复现 2026-09-27 批量事故：人物五视图包装层把确定性供应商失败包成
    502 后，任务不得落入 SUBMISSION_UNCERTAIN——上游已明确回答，没有
    "结果未知"可言，应当置为可重试的 FAILED 让用户自助重新生成。"""
    _seed_base(pg_state)
    _seed_image_task(pg_state, table="character_sheet_tasks", task_id="cs-det")
    with pg_transaction() as raw:
        lease = acquire_character_sheet_task(BusinessConnection.postgres(raw), worker_id="worker-a")
    assert lease is not None
    with pg_transaction() as raw:
        fail_image_task(
            BusinessConnection.postgres(raw),
            table="character_sheet_tasks",
            lease=lease,
            cause=character_error(
                502,
                "CONTACT_SHEET_PROVIDER_FAILED",
                "生成服务返回了无效结果，本次未扣除积分，请重新生成。",
                failure_kind="definitive",
            ),
            submission_started=True,
        )
    row = _rows(
        pg_state,
        "SELECT status, error_code, retryable FROM character_sheet_tasks WHERE id = 'cs-det'",
    )[0]
    assert row["status"] == "FAILED"
    assert row["error_code"] == "CONTACT_SHEET_PROVIDER_FAILED"
    assert int(row["retryable"]) == 1


def test_character_sheet_rate_limit_requeues_until_attempts_exhausted(pg_state: str) -> None:
    """429 是上游明确拒绝（未受理、未计费）：尝试未用尽时放回 PENDING
    队列由 worker 错峰重取，而不是进 SUBMISSION_UNCERTAIN；attempt 耗尽
    后落为可重试的 FAILED（忙碌），不再消耗自动重试。"""
    _seed_base(pg_state)
    _seed_image_task(pg_state, table="character_sheet_tasks", task_id="cs-429a", attempt=1)
    with pg_transaction() as raw:
        lease = acquire_character_sheet_task(BusinessConnection.postgres(raw), worker_id="worker-a")
    assert lease is not None and lease.attempt == 2
    busy_error = character_error(
        429,
        "CONTACT_SHEET_PROVIDER_BUSY",
        "生成服务繁忙，本次未扣除积分，请稍后重新生成。",
        failure_kind="rate_limited",
    )
    with pg_transaction() as raw:
        fail_image_task(
            BusinessConnection.postgres(raw),
            table="character_sheet_tasks",
            lease=lease,
            cause=busy_error,
            submission_started=True,
        )
    row = _rows(
        pg_state,
        "SELECT status, error_code, retryable, locked_by, completed_at"
        " FROM character_sheet_tasks WHERE id = 'cs-429a'",
    )[0]
    assert row["status"] == "PENDING"
    assert row["error_code"] == "IMAGE_TASK_PROVIDER_BUSY"
    assert int(row["retryable"]) == 1
    assert row["locked_by"] is None
    assert row["completed_at"] is None

    # attempt 已达上限：终态为忙碌失败，用户可自助重新生成。
    # 领取按 created_at 先进先出，先清掉第一阶段重排队的任务，保证领到 cs-429b。
    _exec(pg_state, "DELETE FROM character_sheet_tasks WHERE id = 'cs-429a'")
    _seed_image_task(pg_state, table="character_sheet_tasks", task_id="cs-429b", attempt=2)
    with pg_transaction() as raw:
        last_lease = acquire_character_sheet_task(
            BusinessConnection.postgres(raw), worker_id="worker-a"
        )
    assert last_lease is not None and last_lease.attempt == 3
    with pg_transaction() as raw:
        fail_image_task(
            BusinessConnection.postgres(raw),
            table="character_sheet_tasks",
            lease=last_lease,
            cause=busy_error,
            submission_started=True,
        )
    final = _rows(
        pg_state,
        "SELECT status, error_code, retryable FROM character_sheet_tasks WHERE id = 'cs-429b'",
    )[0]
    assert final["status"] == "FAILED"
    assert final["error_code"] == "IMAGE_TASK_PROVIDER_BUSY"
    assert int(final["retryable"]) == 1


def test_first_frame_rate_limit_cannot_discard_an_unknown_or_invalid_receipt() -> None:
    from app.image_tasks import _read_first_frame_result

    binding = {"execution": {"provider": "apilio", "model": "gpt-image-2"}}
    for rate_limited, payload in (
        (False, binding),
        (True, {**binding, "provider_submission": {"task_id": "unverified"}}),
        (True, {**binding, "checkpoint": {}}),
    ):
        with pytest.raises(HTTPException) as error:
            _read_first_frame_result(json.dumps(payload)).ready_candidates(
                fresh_submission=rate_limited
            )
        assert error.value.detail["code"] == "FIRST_FRAME_CHECKPOINT_INVALID"


def test_first_frame_rate_limit_transport_requeues_then_fails_busy(pg_state: str) -> None:
    """首帧 submit 阶段 429（无回执）以原始传输异常形态到达：尝试未用尽时
    同样重排队错峰重试；耗尽后落忙碌失败，不再涌入 SUBMISSION_UNCERTAIN
    （对无回执任务对账只能 fail-closed，等于把用户推给管理员）。"""
    _seed_base(pg_state)
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="ff-429a", attempt=1)
    with pg_transaction() as raw:
        lease = acquire_first_frame_task(BusinessConnection.postgres(raw), worker_id="worker-a")
    assert lease is not None and lease.attempt == 2
    with pg_transaction() as raw:
        fail_image_task(
            BusinessConnection.postgres(raw),
            table="first_frame_tasks",
            lease=lease,
            cause=RetryableImageProviderFailed("Apilio returned HTTP 429", rate_limited=True),
            submission_started=True,
        )
    row = _rows(
        pg_state,
        "SELECT status, error_code, retryable FROM first_frame_tasks WHERE id = 'ff-429a'",
    )[0]
    assert row["status"] == "PENDING"
    assert row["error_code"] == "IMAGE_TASK_PROVIDER_BUSY"
    assert int(row["retryable"]) == 1

    _exec(pg_state, "DELETE FROM first_frame_tasks WHERE id = 'ff-429a'")
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="ff-429b", attempt=2)
    with pg_transaction() as raw:
        last_lease = acquire_first_frame_task(
            BusinessConnection.postgres(raw), worker_id="worker-a"
        )
    assert last_lease is not None and last_lease.attempt == 3
    with pg_transaction() as raw:
        fail_image_task(
            BusinessConnection.postgres(raw),
            table="first_frame_tasks",
            lease=last_lease,
            cause=RetryableImageProviderFailed("Apilio returned HTTP 429", rate_limited=True),
            submission_started=True,
        )
    final = _rows(
        pg_state,
        "SELECT status, error_code, retryable FROM first_frame_tasks WHERE id = 'ff-429b'",
    )[0]
    assert final["status"] == "FAILED"
    assert final["error_code"] == "IMAGE_TASK_PROVIDER_BUSY"
    assert int(final["retryable"]) == 1


def test_character_sheet_transport_outage_stays_uncertain(pg_state: str) -> None:
    """传输层中断（超时/连接断）结果真未知：人物五视图与首帧同样保守，
    仍归档 SUBMISSION_UNCERTAIN 交管理员核对，绝不盲目重试。"""
    _seed_base(pg_state)
    _seed_image_task(pg_state, table="character_sheet_tasks", task_id="cs-trx")
    with pg_transaction() as raw:
        lease = acquire_character_sheet_task(BusinessConnection.postgres(raw), worker_id="worker-a")
    assert lease is not None
    with pg_transaction() as raw:
        fail_image_task(
            BusinessConnection.postgres(raw),
            table="character_sheet_tasks",
            lease=lease,
            cause=character_error(
                502,
                "CONTACT_SHEET_PROVIDER_FAILED",
                "人物五视图生成服务暂不可用，请稍后重试。",
                failure_kind="transport_uncertain",
            ),
            submission_started=True,
        )
    row = _rows(
        pg_state,
        "SELECT status, error_code FROM character_sheet_tasks WHERE id = 'cs-trx'",
    )[0]
    assert row["status"] == "SUBMISSION_UNCERTAIN"
    assert row["error_code"] == "IMAGE_TASK_SUBMISSION_UNCERTAIN"


def test_character_sheet_create_lost_lease_rolls_back_version_and_preserves_upload(
    pg_state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import image_tasks
    from app.auth import CurrentUser
    from app.character_image_generation import deterministic_png
    from app.first_frames import FakeFirstFrameQualityInspector, FakeImageProvider

    _seed_base(pg_state)
    _seed_image_task(pg_state, table="character_sheet_tasks", task_id="cs-1")
    source = deterministic_png(b"portrait")
    storage = FakeStorageAdapter(provider="fake", bucket="sf-uploads")
    storage.put_object("identity-owned.png", source, content_type="image/png")
    with pg_transaction() as raw:
        lease = acquire_character_sheet_task(BusinessConnection.postgres(raw), worker_id="worker-a")
    assert lease is not None
    prepared = image_tasks.CharacterSheetTaskPrepared(
        lease=lease,
        actor=CurrentUser(id="u1", username="u1", display_name="User One", role="employee"),
        operation="CREATE",
        project_id=None,
        identity_id=None,
        display_name="张工",
        persona_name="张工",
        scene_description=None,
        costume_description=None,
        source_content=source,
        source_content_type="image/png",
        source_storage_key="identity-owned.png",
        provider=FakeImageProvider(),
        quality_inspector=FakeFirstFrameQualityInspector(),
    )
    generation = image_tasks.perform_character_sheet_task(prepared)
    publish = image_tasks._publish_image_result

    def lose_lease(conn: BusinessConnection, *args: Any, **kwargs: Any) -> None:
        conn.execute("UPDATE character_sheet_tasks SET attempt=attempt+1 WHERE id='cs-1'")
        publish(conn, *args, **kwargs)

    monkeypatch.setattr(image_tasks, "_publish_image_result", lose_lease)
    with pytest.raises((HTTPException, RuntimeError)) as error, pg_transaction() as raw:
        image_tasks.complete_character_sheet_task(
            BusinessConnection.postgres(raw),
            prepared=prepared,
            generation=generation,
            storage=storage,
        )
    assert "lease was lost" in str(error.value.__cause__ or error.value)
    assert _one(pg_state, "SELECT count(*) FROM character_versions") == 0
    assert _one(pg_state, "SELECT count(*) FROM assets") == 0
    assert _one(pg_state, "SELECT status FROM character_sheet_tasks") == "RUNNING"
    assert set(storage._objects) == {"identity-owned.png"}
    assert storage.get_object("identity-owned.png") == source


@pytest.mark.parametrize(
    ("change", "error_code"),
    [
        (
            "UPDATE person_identities SET authorization_expires_at = '2000-01-01T00:00:00+00:00' "
            "WHERE id = 'pi-1'",
            "CHARACTER_SHEET_IDENTITY_NOT_ACTIVE",
        ),
        (
            "DELETE FROM character_versions; DELETE FROM character_personas",
            "SIMPLE_CHARACTER_VERSION_MISSING",
        ),
        ("DELETE FROM character_versions", "SIMPLE_CHARACTER_VERSION_MISSING"),
        (
            "UPDATE character_personas "
            """SET appearance_constraints_json='{"appearance_type":"scene"}'""",
            "SIMPLE_CHARACTER_VERSION_MISSING",
        ),
        ("", None),
    ],
    ids=["expired", "no-persona", "no-version", "scene-only", "valid"],
)
def test_character_sheet_regeneration_checks_before_paid_call(
    pg_state: str,
    change: str,
    error_code: str | None,
) -> None:
    """排队后失去授权或基础版本时，付费前停止并释放预留。"""
    from app.character_image_generation import deterministic_png
    from app.first_frames import FakeFirstFrameQualityInspector, GeneratedImage
    from app.image_tasks import enqueue_character_sheet_task
    from app.simple_character import contact_sheet_placeholder_png

    _seed_base(pg_state)
    _seed_character_domain(pg_state)
    _exec(
        pg_state,
        "UPDATE person_identities SET source_quality_status = 'PASSED', status = 'ACTIVE' "
        "WHERE id = 'pi-1'",
    )
    _exec(
        pg_state,
        "INSERT INTO billing_tariffs(service,enabled,unit_credits) VALUES "
        "('character',true,1) ON CONFLICT(service) DO UPDATE SET enabled=true,unit_credits=1",
    )
    source_bytes = deterministic_png(b"portrait")
    source_sha = hashlib.sha256(source_bytes).hexdigest()
    _exec(
        pg_state,
        "INSERT INTO assets (id, project_id, kind, storage_uri, sha256, size_bytes, "
        "content_type, created_by_user_id) VALUES "
        "('auth-src', NULL, 'character_source_image', 'fake://bucket/source.png', %s, %s, "
        "'image/png', 'u1')",
        (source_sha, len(source_bytes)),
    )
    _exec(pg_state, "UPDATE person_identities SET source_asset_id = 'auth-src' WHERE id = 'pi-1'")
    from app.auth import CurrentUser

    def submit() -> str:
        with pg_transaction() as raw:
            task = enqueue_character_sheet_task(
                BusinessConnection.postgres(raw),
                actor=CurrentUser(id="u1", username="u1", display_name="User One", role="employee"),
                operation="REGENERATE",
                project_id=None,
                identity_id="pi-1",
                display_name="张工",
                persona_name="张工",
                source_storage_uri="fake://bucket/source.png",
                source_content_type="image/png",
                source_sha256=source_sha,
                source_size_bytes=len(source_bytes),
                idempotency_key="regeneration-1",
                source_asset_id="auth-src",
            )
        return str(task["id"])

    task_id = submit()
    assert _one(pg_state, "SELECT reserved_credits FROM wallets WHERE user_id='u1'") == 1
    if change:
        _exec(pg_state, change)

    class _CountingProvider:
        # 避免 fake 分支直接生成占位图，必须实际进入 edit 才能计数。
        provider_name = "test-image"

        def __init__(self) -> None:
            self.calls = 0

        def edit(self, **kwargs: object) -> list[GeneratedImage]:
            self.calls += 1
            return [
                GeneratedImage(
                    content=contact_sheet_placeholder_png(b"sheet"), content_type="image/png"
                )
            ]

    provider = _CountingProvider()
    storage = FakeStorageAdapter(provider="fake", bucket="bucket")
    storage.put_object("source.png", source_bytes, content_type="image/png")
    run_pg_worker_once(
        worker_id="worker-auth",
        storage=storage,
        image_provider=provider,
        first_frame_quality_inspector=FakeFirstFrameQualityInspector(),
        max_tasks=1,
    )

    assert submit() == task_id
    assert provider.calls == int(error_code is None)
    row = _rows(
        pg_state,
        "SELECT status, error_code, retryable, result_version_id FROM character_sheet_tasks",
    )[0]
    assert row["status"] == ("FAILED" if error_code else "SUCCEEDED")
    assert row["error_code"] == error_code
    assert int(row["retryable"]) == 0
    assert (row["result_version_id"] is None) == bool(error_code)
    assert _one(pg_state, "SELECT count(*) FROM operation_cost_records") == provider.calls
    assert _one(pg_state, "SELECT reserved_credits FROM wallets WHERE user_id='u1'") == 0
    assert (
        _one(pg_state, "SELECT available_credits FROM wallets WHERE user_id='u1'")
        == 1000 - provider.calls
    )
    assert _rows(
        pg_state, "SELECT state, charged_credits FROM billing_operations WHERE service='character'"
    ) == [{"state": row["status"], "charged_credits": provider.calls}]


def test_rate_limit_backoff_seconds_jitter_bounds() -> None:
    """退避秒数只对限流失败生效：full jitter 指数退避并封顶，非限流为 0。"""
    busy = character_error(
        429, "CONTACT_SHEET_PROVIDER_BUSY", "生成服务繁忙", failure_kind="rate_limited"
    )
    plain_502 = character_error(502, "CONTACT_SHEET_PROVIDER_FAILED", "服务暂不可用")
    transport = RetryableImageProviderFailed("Apilio image request failed")
    rate_limited_transport = RetryableImageProviderFailed(
        "Apilio returned HTTP 429", rate_limited=True
    )
    for cause in (plain_502, transport):
        assert rate_limit_backoff_seconds(cause, attempt=1) == 0.0
    for attempt, cap in ((1, 5.0), (2, 10.0), (3, 20.0), (9, 45.0)):
        backoff = rate_limit_backoff_seconds(busy, attempt=attempt)
        assert 0.0 <= backoff <= cap
        assert 0.0 < rate_limit_backoff_seconds(rate_limited_transport, attempt=attempt) <= cap


def test_worker_round_logs_task_scoped_failure(
    pg_state: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """worker 任务级失败必须留下带任务标识的错误日志（2026-09-17 事故归因
    当时全靠裸读代码）。"""
    import logging as _logging

    from cryptography.fernet import Fernet

    _seed_base(pg_state)
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="ff-log")
    monkeypatch.setenv("VIDEO_REPLICA_SETTINGS_KEY", Fernet.generate_key().decode("ascii"))
    storage = FakeStorageAdapter(provider="fake", bucket="sf-uploads")
    monkeypatch.setattr(
        "app.generation_worker.get_media_storage",
        lambda _conn: storage,
    )
    with caplog.at_level(_logging.ERROR, logger="app.image_tasks"):
        processed = run_pg_worker_round(worker_id="log-worker", max_tasks=1)
    row = _rows(pg_state, "SELECT status FROM first_frame_tasks WHERE id = 'ff-log'")[0]
    assert processed == 1
    assert row["status"] == "FAILED"
    assert any(
        "ff-log" in record.getMessage() and "first_frame_tasks" in record.getMessage()
        for record in caplog.records
    )


def _seed_uncertain_task_with_receipt(dsn: str, task_id: str = "ff-rec") -> None:
    _seed_base(dsn)
    _seed_image_task(dsn, table="first_frame_tasks", task_id=task_id)
    # Production receipts are SHA256-bound; align request_hash with the
    # receipt fingerprint check (the _seed_image_task placeholder is not hex).
    _exec(
        dsn,
        "UPDATE first_frame_tasks SET request_hash=%s WHERE id=%s",
        (_SHA_A, task_id),
    )
    receipt = {
        "schema_version": 1,
        "task_id": "vendor-rec-1",
        "account_fingerprint": _SHA_A,
        "model": "gpt-image-2",
        "output_count": 1,
    }
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        lease = acquire_first_frame_task(conn, worker_id="worker-a")
        record_image_task_provider(
            conn, table="first_frame_tasks", lease=lease, provider="apilio", model="gpt-image-2"
        )
        save_first_frame_provider_submission(
            conn, lease=lease, submission=receipt, cost_record_id="cost-rec-1"
        )
    _exec(
        dsn,
        "UPDATE first_frame_tasks SET status='SUBMISSION_UNCERTAIN', locked_by=NULL,"
        " locked_until=NULL WHERE id=%s",
        (task_id,),
    )


class _StubReconcileProvider:
    provider_name = "apilio"
    account_fingerprint = _SHA_A

    def __init__(self, outcome: str) -> None:
        self.outcome = outcome
        self.calls: list[tuple[str, int]] = []

    def poll_edit(self, task_id: str, *, output_count: int) -> list[object] | None:
        self.calls.append((task_id, output_count))
        if self.outcome == "success":
            return [object() for _ in range(output_count)]
        if self.outcome == "running":
            return None
        if self.outcome == "failure":
            raise first_frame_error(
                422, "FIRST_FRAME_PROVIDER_REJECTED", "图像服务生成失败，请调整素材后重试。"
            )
        if self.outcome == "unreadable":
            raise ImageProviderFailed("Apilio returned an unknown task status")
        raise RetryableImageProviderFailed("Apilio image request failed")


def test_first_frame_reconcile_resumes_when_provider_task_alive(pg_state: str) -> None:
    from types import SimpleNamespace

    from app.image_tasks import (
        apply_first_frame_reconcile,
        first_frame_reconcile_decision,
        prepare_first_frame_reconcile,
    )

    _seed_uncertain_task_with_receipt(pg_state)
    provider = _StubReconcileProvider("success")
    with pg_transaction() as raw:
        plan = prepare_first_frame_reconcile(BusinessConnection.postgres(raw), task_id="ff-rec")
    decision, detail_code = first_frame_reconcile_decision(plan, provider)
    assert decision == "RESUME"
    assert detail_code is None
    assert provider.calls == [("vendor-rec-1", 1)]
    actor = SimpleNamespace(id="u1", username="u1", display_name="User One", role="employee")
    with pg_transaction() as raw:
        result = apply_first_frame_reconcile(
            BusinessConnection.postgres(raw),
            task_id="ff-rec",
            decision=decision,
            detail_code=detail_code,
            actor=actor,
        )
    assert result == "RESUMED"
    row = _rows(
        pg_state,
        "SELECT status, error_code, retryable, completed_at FROM first_frame_tasks"
        " WHERE id = 'ff-rec'",
    )[0]
    assert row["status"] == "PENDING"
    assert row["error_code"] == "IMAGE_TASK_RECONCILE_RESUMED"
    assert int(row["retryable"]) == 1
    assert row["completed_at"] is None
    audit = _rows(
        pg_state,
        "SELECT action FROM audit_logs WHERE entity_id = 'ff-rec'"
        " AND action = 'first_frame_task.reconcile'",
    )
    assert len(audit) == 1


def test_first_frame_reconcile_fails_when_provider_task_failed(pg_state: str) -> None:
    from types import SimpleNamespace

    from app.first_frame_guards import require_first_frame_idle
    from app.image_tasks import (
        apply_first_frame_reconcile,
        first_frame_reconcile_decision,
        prepare_first_frame_reconcile,
    )

    _seed_uncertain_task_with_receipt(pg_state)
    provider = _StubReconcileProvider("failure")
    with pg_transaction() as raw:
        plan = prepare_first_frame_reconcile(BusinessConnection.postgres(raw), task_id="ff-rec")
    decision, detail_code = first_frame_reconcile_decision(plan, provider)
    assert decision == "FAIL"
    assert detail_code == "FIRST_FRAME_PROVIDER_REJECTED"
    actor = SimpleNamespace(id="u1", username="u1", display_name="User One", role="employee")
    with pg_transaction() as raw:
        result = apply_first_frame_reconcile(
            BusinessConnection.postgres(raw),
            task_id="ff-rec",
            decision=decision,
            detail_code=detail_code,
            actor=actor,
        )
    assert result == "FAILED"
    row = _rows(
        pg_state,
        "SELECT status, error_code, retryable FROM first_frame_tasks WHERE id = 'ff-rec'",
    )[0]
    assert row["status"] == "FAILED"
    assert row["error_code"] == "FIRST_FRAME_PROVIDER_REJECTED"
    with pg_transaction() as raw:
        require_first_frame_idle(BusinessConnection.postgres(raw), "proj-1")


def test_first_frame_reconcile_running_provider_task_resumes(pg_state: str) -> None:
    from app.image_tasks import (
        first_frame_reconcile_decision,
        prepare_first_frame_reconcile,
    )

    _seed_uncertain_task_with_receipt(pg_state)
    provider = _StubReconcileProvider("running")
    with pg_transaction() as raw:
        plan = prepare_first_frame_reconcile(BusinessConnection.postgres(raw), task_id="ff-rec")
    decision, detail_code = first_frame_reconcile_decision(plan, provider)
    assert decision == "RESUME"
    assert detail_code is None


def test_first_frame_reconcile_without_receipt_fails_closed(pg_state: str) -> None:
    from types import SimpleNamespace

    from app.image_tasks import (
        apply_first_frame_reconcile,
        first_frame_reconcile_decision,
        prepare_first_frame_reconcile,
    )

    _seed_base(pg_state)
    _seed_image_task(
        pg_state, table="first_frame_tasks", task_id="ff-norc", status="SUBMISSION_UNCERTAIN"
    )
    provider = _StubReconcileProvider("success")
    with pg_transaction() as raw:
        plan = prepare_first_frame_reconcile(BusinessConnection.postgres(raw), task_id="ff-norc")
    decision, detail_code = first_frame_reconcile_decision(plan, provider)
    assert decision == "FAIL"
    assert detail_code == "IMAGE_TASK_RECONCILE_NO_RECEIPT"
    assert provider.calls == []
    actor = SimpleNamespace(id="u1", username="u1", display_name="User One", role="employee")
    with pg_transaction() as raw:
        result = apply_first_frame_reconcile(
            BusinessConnection.postgres(raw),
            task_id="ff-norc",
            decision=decision,
            detail_code=detail_code,
            actor=actor,
        )
    assert result == "FAILED"
    row = _rows(pg_state, "SELECT status FROM first_frame_tasks WHERE id = 'ff-norc'")[0]
    assert row["status"] == "FAILED"


def test_first_frame_reconcile_unreadable_provider_stays_put(pg_state: str) -> None:
    from app.image_tasks import (
        first_frame_reconcile_decision,
        prepare_first_frame_reconcile,
    )

    _seed_uncertain_task_with_receipt(pg_state)
    provider = _StubReconcileProvider("unreadable")
    with pg_transaction() as raw:
        plan = prepare_first_frame_reconcile(BusinessConnection.postgres(raw), task_id="ff-rec")
    decision, detail_code = first_frame_reconcile_decision(plan, provider)
    assert decision == "RETRY"
    assert detail_code == "IMAGE_TASK_RECONCILE_PROVIDER_INCONCLUSIVE"
    row = _rows(pg_state, "SELECT status FROM first_frame_tasks WHERE id = 'ff-rec'")[0]
    assert row["status"] == "SUBMISSION_UNCERTAIN"


def test_first_frame_reconcile_apply_fences_concurrent_change(pg_state: str) -> None:
    from types import SimpleNamespace

    from app.image_tasks import apply_first_frame_reconcile

    _seed_base(pg_state)
    _seed_image_task(
        pg_state, table="first_frame_tasks", task_id="ff-fence", status="SUBMISSION_UNCERTAIN"
    )
    actor = SimpleNamespace(id="u1", username="u1", display_name="User One", role="employee")
    with pg_transaction() as raw:
        apply_first_frame_reconcile(
            BusinessConnection.postgres(raw),
            task_id="ff-fence",
            decision="FAIL",
            detail_code="IMAGE_TASK_RECONCILE_NO_RECEIPT",
            actor=actor,
        )
    with pg_transaction() as raw:
        with pytest.raises(HTTPException) as conflict:
            apply_first_frame_reconcile(
                BusinessConnection.postgres(raw),
                task_id="ff-fence",
                decision="FAIL",
                detail_code="IMAGE_TASK_RECONCILE_NO_RECEIPT",
                actor=actor,
            )
    assert conflict.value.status_code == 409


def test_first_frame_reconcile_rejects_non_uncertain_task(pg_state: str) -> None:
    from app.image_tasks import prepare_first_frame_reconcile

    _seed_base(pg_state)
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="ff-ok", status="PENDING")
    with pg_transaction() as raw:
        with pytest.raises(HTTPException) as conflict:
            prepare_first_frame_reconcile(BusinessConnection.postgres(raw), task_id="ff-ok")
    assert conflict.value.status_code == 409


# ---------------------------------------------------------------------------
# H. 文案（客户端本地抽音轨上传）— 素材登记
#
# 「客户端本地抽音轨 → 上传 → ASR → 回填」的输入来源：平台不再需要为文案留存
# 原片。登记只是把客户端上传的音轨落成服务端认可身份的素材；2026-11-11 共享
# 文案缓存退役后，登记不再有「共享缓存生产者绑定」语义，本段验证登记本身与
# 登记后与既有项目链路完全同形（任务、计费走既有私有转写路径）。
# ---------------------------------------------------------------------------

_COPY_RESULT_JSON = json.dumps(
    {
        "text": "服务器共享的原视频文案",
        "duration_sec": 12.0,
        "language": "zh",
        "archive": {
            "platform": "douyin",
            "video_id": "123",
            "sha256": "b" * 64,
            "storage_uri": "fake://copies/source.mp4",
        },
    }
)


def _copy_video(
    *, platform: str = "douyin", video_id: str = "123", duration_ms: int = 12000
) -> Any:
    from app.viral_tikhub import ViralVideo

    return ViralVideo(
        platform=platform,
        video_id=video_id,
        category="文案",
        title="爆款视频文案提取",
        author="作者",
        author_avatar=None,
        verified=False,
        cover_url=None,
        duration_ms=duration_ms,
        likes=1,
        comments=None,
        shares=None,
        collects=None,
        published_at=None,
        published_display=None,
        like_display=None,
    )


def _seed_copy_fixture(dsn: str) -> None:
    """基础座子 + 内容池里的一条视频 + asr 资费（按秒预留）."""
    from app.viral_store import upsert_viral_videos

    _seed_base(dsn)
    _exec(dsn, "DELETE FROM viral_videos WHERE platform='douyin' AND video_id='123'")
    with psycopg.connect(dsn) as raw:
        upsert_viral_videos(BusinessConnection.postgres(raw), [_copy_video()])
    _exec(
        dsn,
        "UPDATE viral_videos SET collection_published=1,deleted_at=NULL, "
        "published_at=floor(EXTRACT(EPOCH FROM now()))::bigint,cover_key='viral/covers/copy.jpg' "
        "WHERE platform='douyin' AND video_id='123'",
    )
    _exec(
        dsn,
        "INSERT INTO viral_media_preparations "
        "(id,platform,video_id,media_kind,status,storage_uri) "
        "VALUES('upload-fixture-media','douyin','123','video','SUCCEEDED',"
        "'fake://copies/source.mp4') "
        "ON CONFLICT(platform,video_id,media_kind) DO UPDATE SET status='SUCCEEDED', "
        "storage_uri=excluded.storage_uri",
    )
    _exec(dsn, "DELETE FROM billing_tariffs WHERE service='asr'")
    _exec(
        dsn,
        "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
        "VALUES ('asr',true,2,1)",
    )
    # viral_copy 交付计费已退役（2026-11-11）：座子不再需要「获取文案」资费。
    # 运行开关的种子行由迁移写入，但它带 users 外键而 _truncate 用 CASCADE，
    # 会被基础座子连带清掉；本段依赖它，所以自己重建一行。
    _exec(
        dsn,
        "INSERT INTO viral_runtime_controls (id, collection_enabled, import_enabled) "
        "VALUES (1, 1, 1) ON CONFLICT (id) DO UPDATE SET import_enabled = 1",
    )


def _copy_upload(*, size: int = 4096, sha256: str = "c" * 64) -> Any:
    from datetime import UTC, datetime

    from app.storage import StoredObject
    from app.viral_import import ViralCopyUpload

    return ViralCopyUpload(
        stored=StoredObject(
            provider="fake",
            bucket="copies",
            key="viral/copy/deadbeef.m4a",
            uri="fake://copies/viral/copy/deadbeef.m4a",
            size=size,
            content_type="audio/mp4",
            sha256=sha256,
            updated_at=datetime.now(UTC),
        ),
        duration_seconds=12.0,
    )


def _register_copy(
    dsn: str,
    *,
    key: str,
    user: str = "u1",
    video: Any = None,
    upload: Any = None,
) -> Any:
    from app.auth import CurrentUser
    from app.viral_import import register_viral_copy_source

    with psycopg.connect(dsn) as raw:
        return register_viral_copy_source(
            BusinessConnection.postgres(raw),
            actor=CurrentUser(user, user, user, "employee"),
            video=video or _copy_video(),
            upload=upload or _copy_upload(),
            idempotency_key=key,
        )


def _enqueue_registered_copy(dsn: str, source: Any, *, key: str, user: str = "u1") -> Any:
    from app.auth import CurrentUser
    from app.script_from_audio import enqueue_script_from_audio_task

    with psycopg.connect(dsn) as raw:
        return enqueue_script_from_audio_task(
            BusinessConnection.postgres(raw),
            actor=CurrentUser(user, user, user, "employee"),
            project_id=source.project_id,
            source_asset_id=source.asset_id,
            idempotency_key=key,
        )


def _no_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """共享缓存命中不该触发任何 provider 调用；被调用即失败."""
    from app import script_from_audio as pipeline

    def call(conn: Any) -> Any:
        pytest.fail("共享文案缓存命中时不应解析 ASR provider")

    monkeypatch.setattr(pipeline, "_configured_asr", call)


def test_viral_copy_upload_is_private_and_cannot_bind_shared_cache(
    pg_state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """登记 → 资产元数据可映射 → 私有转写入队 + 按秒预留."""
    from app import script_from_audio as pipeline
    from app.asr import TranscriptResult

    _seed_copy_fixture(pg_state)
    source = _register_copy(pg_state, key="copy-1")
    asset = _rows(
        pg_state,
        "SELECT kind, content_type, metadata_json, storage_uri FROM assets WHERE id=%s",
        (source.asset_id,),
    )[0]
    assert asset["kind"] == "reference_audio"
    assert asset["content_type"] == "audio/mp4"
    assert asset["storage_uri"] == "fake://copies/viral/copy/deadbeef.m4a"
    metadata = json.loads(asset["metadata_json"])
    # 标记由服务端写下：归因报表只认它，不认客户端能自证的任何字段。
    assert metadata["viral_copy_upload"] is True
    assert (metadata["platform"], metadata["video_id"]) == ("douyin", "123")
    assert metadata["duration_seconds"] == 12.0
    import_task = _rows(
        pg_state,
        "SELECT status, purpose, source_asset_id FROM viral_import_tasks WHERE id=%s",
        (source.import_task_id,),
    )[0]
    assert import_task["status"] == "SUCCEEDED"
    assert import_task["purpose"] == "copy"
    assert import_task["source_asset_id"] == source.asset_id

    class Provider:
        name = "fake-copy-asr"

        def transcribe(self, url: str, *, duration_sec: float | None = None) -> TranscriptResult:
            return TranscriptResult("客户端上传的音轨文案", 12, "zh")

    monkeypatch.setattr(pipeline, "_configured_asr", lambda conn: Provider())
    task = _enqueue_registered_copy(pg_state, source, key="copy-1")
    assert task["status"] == "PENDING"
    # 共享缓存已退役：登记后的上传走纯私有转写，不写缓存行；viral_source 保留为
    # 内容经营报表的归因记录（服务端从 SUCCEEDED 导入行写入，不参与资格判定）。
    assert _one(pg_state, "SELECT count(*) FROM viral_script_cache") == 0
    assert json.loads(task["request_json"])["viral_source"] == ["douyin", "123"]
    operations = _rows(pg_state, "SELECT budget_units FROM billing_operations WHERE service='asr'")
    assert [float(item["budget_units"]) for item in operations] == [12.0]


def test_viral_copy_upload_replay_reuses_project_asset_and_task(pg_state: str) -> None:
    """同一把幂等键重放：同一个占位项目、同一份资产、同一条任务，不重复登记."""
    from app.viral_import import ViralImportError

    _seed_copy_fixture(pg_state)
    first = _register_copy(pg_state, key="same-key")
    second = _register_copy(pg_state, key="same-key")
    assert second.project_id == first.project_id
    assert second.asset_id == first.asset_id
    assert second.import_task_id == first.import_task_id
    # proj-1 是座子项目，占位项目只应多出一个。
    assert _one(pg_state, "SELECT count(*) FROM projects") == 2
    assert _one(pg_state, "SELECT count(*) FROM assets") == 1
    assert _one(pg_state, "SELECT count(*) FROM viral_import_tasks") == 1
    with pytest.raises(ViralImportError) as conflict:
        _register_copy(pg_state, key="same-key", upload=_copy_upload(size=999))
    assert conflict.value.status_code == 409


def test_viral_copy_upload_private_task_does_not_use_unrelated_shared_cache(
    pg_state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """共享缓存行存在也不影响登记后的任务：照常 PENDING 等自己的私有转写."""
    _seed_copy_fixture(pg_state)
    _exec(
        pg_state,
        "INSERT INTO viral_script_cache(platform,video_id,result_json) VALUES ('douyin','123',%s)",
        (_COPY_RESULT_JSON,),
    )
    from app import script_from_audio as pipeline

    monkeypatch.setattr(pipeline, "_configured_asr", lambda conn: object())
    source = _register_copy(pg_state, key="cache-hit")
    task = _enqueue_registered_copy(pg_state, source, key="cache-hit")
    assert task["status"] == "PENDING"
    assert task["result_json"] is None
    # 缓存行不被消费；viral_source 只作归因记录照常写入。
    assert json.loads(task["request_json"])["viral_source"] == ["douyin", "123"]


def test_retired_copy_upload_endpoint_returns_410_for_any_request(
    pg_state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """受理端点退役（2026-11 WP2）：任何请求一律 410，不触库、不建任务、不计费.

    旧桌面客户端调用时得到明确引导（VIRAL_COPY_UPLOAD_RETIRED）而不是裸 404；
    文案交付与计费的唯一口径是 POST /videos/copy/claim 与服务端导入转写。
    """
    from app.viral_import_routes import extract_viral_video_copy

    _seed_copy_fixture(pg_state)
    _no_provider(monkeypatch)
    with pytest.raises(HTTPException) as retired:
        extract_viral_video_copy()
    assert retired.value.status_code == 410
    assert retired.value.detail["code"] == "VIRAL_COPY_UPLOAD_RETIRED"
    # 退役壳不触达任何数据：没有任务、凭据或计费单产生。
    assert _one(pg_state, "SELECT count(*) FROM script_from_audio_tasks") == 0
    assert _one(pg_state, "SELECT count(*) FROM viral_copy_upload_receipts") == 0
    assert _one(pg_state, "SELECT count(*) FROM billing_operations") == 0


@pytest.mark.parametrize("label", ["FAILED", "CANCELED"])
def test_confirmed_asr_failure_fences_old_lease_and_allows_new_rounds(pg_state, monkeypatch, label):
    """确定性失败后：旧租约的晚到完成被拒，各账号照常开自己的新一轮转写."""
    from app.asr import AsrConfirmedFailure, TranscriptResult
    from app.script_from_audio import (
        complete_script_from_audio_task,
        mark_script_from_audio_submission_started,
    )

    storage, calls = _copy_fixture(pg_state, monkeypatch)
    _seed_viral_copy(pg_state, "u1")
    _seed_viral_copy(pg_state, "u2")
    first = _enqueue_copy(pg_state, "u1", "failed-first")
    lease = _audio_lease(pg_state, "old-producer")
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        mark_script_from_audio_submission_started(conn, lease=lease)
        fail_script_from_audio_task(
            conn, lease=lease, cause=AsrConfirmedFailure(label), submission_started=True
        )
    second = _enqueue_copy(pg_state, "u2", "new-round")
    follower = _enqueue_copy(pg_state, "u1", "follow-round")
    assert first["id"] != second["id"] != follower["id"]
    with pg_transaction() as raw:
        with pytest.raises(HTTPException):
            complete_script_from_audio_task(
                BusinessConnection.postgres(raw),
                lease=lease,
                result=TranscriptResult("旧结果", 12, "zh"),
            )
    # 共享缓存退役：两个新任务各自真实转写（不再有等待者复用生产者调用的口径）。
    _run_copy(pg_state, storage)
    _run_copy(pg_state, storage)
    assert len(calls) == 2
    for task in (second, follower):
        assert _task_status(pg_state, "script_from_audio_tasks", task["id"]) == "SUCCEEDED"


@pytest.mark.parametrize("replacement", [b"wrong", b"wrong larger bytes"])
def test_asr_worker_checks_digest_and_size_before_any_provider_call(
    pg_state, monkeypatch, replacement
):
    storage, calls = _copy_fixture(pg_state, monkeypatch)
    _seed_viral_copy(pg_state, "u1")
    task = _enqueue_copy(pg_state, "u1", "original")
    storage.put_object("source.mp4", replacement, content_type="video/mp4")
    _run_copy(pg_state, storage)
    assert calls == []
    assert _task_status(pg_state, "script_from_audio_tasks", task["id"]) == "FAILED"
    assert _one(pg_state, "SELECT result_json FROM viral_script_cache") is None


def test_changed_archive_version_starts_private_round_without_cache(pg_state, monkeypatch):
    """同链接换版本重归档：不写缓存行、照常开自己的转写轮，归因记录照常保留."""
    storage, calls = _copy_fixture(pg_state, monkeypatch)
    _seed_viral_copy(pg_state, "u1")
    _seed_viral_copy(pg_state, "u2")
    _enqueue_copy(pg_state, "u1", "original")
    _run_copy(pg_state, storage)
    assert len(calls) == 1
    _exec(pg_state, "UPDATE assets SET sha256=%s WHERE id='copy-asset-u2'", ("a" * 64,))
    task = _enqueue_copy(pg_state, "u2", "changed")
    assert task["status"] == "PENDING"
    assert json.loads(task["request_json"])["viral_source"] == ["douyin", "123"]
    assert _one(pg_state, "SELECT result_json FROM viral_script_cache") is None


def test_followup_private_unknown_source_cannot_reserve_again_with_new_key(pg_state, monkeypatch):
    from app.asr import AsrSubmissionUncertain
    from app.script_from_audio import mark_script_from_audio_submission_started
    from app.viral_import import ViralCopyUpload

    storage, _ = _copy_fixture(pg_state, monkeypatch)
    stored = storage.put_object("private.m4a", b"private source", content_type="audio/mp4")
    source = _register_copy(pg_state, key="original", upload=ViralCopyUpload(stored, 12.0))
    first = _enqueue_registered_copy(pg_state, source, key="original")
    lease = _audio_lease(pg_state, "unknown-worker")
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        mark_script_from_audio_submission_started(conn, lease=lease)
        fail_script_from_audio_task(
            conn, lease=lease, cause=AsrSubmissionUncertain("unknown"), submission_started=True
        )
    with pytest.raises(HTTPException) as blocked:
        _enqueue_registered_copy(pg_state, source, key="changed-key")
    assert blocked.value.status_code == 409
    assert _one(pg_state, "SELECT count(*) FROM script_from_audio_tasks") == 1
    assert _one(pg_state, "SELECT count(*) FROM billing_operations WHERE service='asr'") == 1
    assert _task_status(pg_state, "script_from_audio_tasks", first["id"]) == "SUBMISSION_UNCERTAIN"


def test_followup_cleanup_failure_is_durable_and_retries_late_objects(pg_state, monkeypatch):
    """回收耐久性（服务存量凭据）：CLEANUP 凭据删除失败可重试，迟到 PUT 被墓碑复查回收.

    受理端点退役（WP2 410）后不再产生新凭据；本用例改用 stage_upload 直调构造
    同形状的历史凭据，验证 worker 回收扫掠对存量凭据仍然耐久。
    """
    from app.viral_copy_uploads import reclaim_staged_uploads, stage_upload

    _seed_base(pg_state)
    storage = FakeStorageAdapter(provider="fake", bucket="copies")
    key = "viral/copy/rollback/object.m4a"
    with psycopg.connect(pg_state) as raw:
        receipt_id = stage_upload(
            BusinessConnection.postgres(raw),
            owner="u1",
            key="rollback",
            request_hash="known",
            storage=storage,
            object_key=key,
        )
    storage.put_object(key, b"0000ftypM4A rollback", content_type="audio/mp4")
    # 模拟受理事务失败后的凭据状态：进入 CLEANUP 且首次删除尝试失败。
    _exec(
        pg_state,
        "UPDATE viral_copy_upload_receipts SET state='CLEANUP', cleanup_attempts=1 WHERE id=%s",
        (receipt_id,),
    )

    def failed_delete(*args, **kwargs):
        raise RuntimeError("fixture storage temporarily unavailable")

    delete = storage.delete_object
    monkeypatch.setattr(storage, "delete_object", failed_delete)
    with psycopg.connect(pg_state) as raw:
        assert reclaim_staged_uploads(
            BusinessConnection.postgres(raw), storage, receipt_id=receipt_id
        ) == {"deleted": 0, "failed": 1, "skipped": 0}
    receipt = _rows(pg_state, "SELECT * FROM viral_copy_upload_receipts")[0]
    assert receipt["state"] == "CLEANUP" and int(receipt["cleanup_attempts"]) >= 1
    assert storage.head_object(receipt["object_key"]) is not None
    monkeypatch.setattr(storage, "delete_object", delete)
    _exec(
        pg_state, "UPDATE viral_copy_upload_receipts SET next_cleanup_at=now()-interval '1 second'"
    )
    with psycopg.connect(pg_state) as raw:
        assert (
            reclaim_staged_uploads(
                BusinessConnection.postgres(raw), storage, receipt_id=receipt_id
            )["deleted"]
            == 1
        )
    assert storage.head_object(receipt["object_key"]) is None
    # 崩溃时远端 PUT 的迟到完成不能逃过已清理墓碑的后续复查。
    storage.put_object(receipt["object_key"], b"late completion", content_type="audio/mp4")
    _exec(
        pg_state, "UPDATE viral_copy_upload_receipts SET next_cleanup_at=now()-interval '1 second'"
    )
    with psycopg.connect(pg_state) as raw:
        assert reclaim_staged_uploads(BusinessConnection.postgres(raw), storage)["deleted"] == 1
    assert _one(pg_state, "SELECT state FROM viral_copy_upload_receipts") == "REAPED"


def test_followup_crash_receipt_is_recovered_by_new_transaction_and_protects_references(pg_state):
    from app.viral_copy_uploads import reclaim_staged_uploads, stage_upload

    _seed_base(pg_state)
    storage = FakeStorageAdapter(provider="fake", bucket="copies")
    key = "viral/copy/crash/object.m4a"
    with psycopg.connect(pg_state) as raw:
        receipt_id = stage_upload(
            BusinessConnection.postgres(raw),
            owner="u1",
            key="crashed",
            request_hash="known",
            storage=storage,
            object_key=key,
        )
    storage.put_object(key, b"orphan", content_type="audio/mp4")
    _exec(
        pg_state,
        "UPDATE viral_copy_upload_receipts SET lease_expires_at=now()-interval '1 hour', "
        "next_cleanup_at=now()-interval '1 hour'",
    )
    with psycopg.connect(pg_state) as raw:
        assert (
            reclaim_staged_uploads(
                BusinessConnection.postgres(raw),
                FakeStorageAdapter(provider="fake", bucket="other"),
            )["deleted"]
            == 0
        )
        assert reclaim_staged_uploads(BusinessConnection.postgres(raw), storage)["deleted"] == 1
    stored = storage.put_object(key, b"published", content_type="audio/mp4")
    _exec(
        pg_state,
        "INSERT INTO assets(id,project_id,kind,storage_uri,sha256,size_bytes,"
        "content_type,created_by_user_id) "
        "VALUES('protected','proj-1','reference_audio',%s,%s,%s,'audio/mp4','u1')",
        (stored.uri, stored.sha256, stored.size),
    )
    with psycopg.connect(pg_state) as raw:
        assert (
            reclaim_staged_uploads(
                BusinessConnection.postgres(raw), storage, receipt_id=receipt_id
            )["skipped"]
            == 1
        )
    assert storage.get_object(key) == b"published"


@pytest.mark.parametrize("known", [False, True])
def test_followup_private_fingerprint_across_projects_respects_unknown_and_known_failure(
    pg_state, monkeypatch, known
):
    from app.asr import AsrConfirmedFailure, AsrSubmissionUncertain
    from app.script_from_audio import mark_script_from_audio_submission_started
    from app.viral_import import ViralCopyUpload

    storage, _ = _copy_fixture(pg_state, monkeypatch)
    stored = storage.put_object(
        "private.m4a", b"identical private source", content_type="audio/mp4"
    )
    first_source = _register_copy(pg_state, key="one", upload=ViralCopyUpload(stored, 12.0))
    first = _enqueue_registered_copy(pg_state, first_source, key="one")
    lease = _audio_lease(pg_state, "first")
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        mark_script_from_audio_submission_started(conn, lease=lease)
        fail_script_from_audio_task(
            conn,
            lease=lease,
            cause=AsrConfirmedFailure("FAILED") if known else AsrSubmissionUncertain("unknown"),
            submission_started=True,
        )
    second_source = _register_copy(pg_state, key="two", upload=ViralCopyUpload(stored, 12.0))
    if known:
        second = _enqueue_registered_copy(pg_state, second_source, key="two")
        assert second["id"] != first["id"]
        assert _one(pg_state, "SELECT count(*) FROM billing_operations WHERE service='asr'") == 2
    else:
        with pytest.raises(HTTPException) as blocked:
            _enqueue_registered_copy(pg_state, second_source, key="two")
        assert blocked.value.detail["code"] == "SCRIPT_FROM_AUDIO_SOURCE_UNCERTAIN"
        assert _one(pg_state, "SELECT count(*) FROM billing_operations WHERE service='asr'") == 1


def test_followup_concurrent_private_sources_have_one_reserved_task_and_reuse_receipt(
    pg_state, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from app.viral_import import ViralCopyUpload

    storage, _ = _copy_fixture(pg_state, monkeypatch)
    stored = storage.put_object("private.m4a", b"same content", content_type="audio/mp4")
    sources = [
        _register_copy(pg_state, key=key, upload=ViralCopyUpload(stored, 12.0))
        for key in ("a", "b")
    ]
    barrier = Barrier(2)

    def enqueue(index):
        barrier.wait(timeout=5)
        return _enqueue_registered_copy(pg_state, sources[index], key=str(index))

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(enqueue, i) for i in range(2)]
        tasks = [job.result(timeout=10) for job in jobs]
    assert tasks[0]["id"] == tasks[1]["id"]
    assert _one(pg_state, "SELECT count(*) FROM billing_operations WHERE service='asr'") == 1
    _exec(
        pg_state,
        "UPDATE script_from_audio_tasks SET provider_task_id='known-receipt',"
        "provider_started_at=now()",
    )
    resumed = _enqueue_registered_copy(pg_state, sources[1], key="new-key-with-receipt")
    assert resumed["id"] == tasks[0]["id"] and resumed["provider_task_id"] == "known-receipt"
    assert _one(pg_state, "SELECT count(*) FROM billing_operations WHERE service='asr'") == 1


# ---------------------------------------------------------------------------
# M6b #1：首帧 worker 提交点 fencing（方案 §6「发送意图落库」线性化点）
# ---------------------------------------------------------------------------


def _seed_pipeline_for_first_frame(dsn: str) -> None:
    """在途 pipeline 指向 ff-1；next_poll_at 推远，只验证 worker 侧提交拦截."""
    _exec(
        dsn,
        "INSERT INTO replica_pipeline_tasks ("
        " id, owner_user_id, project_id, platform, video_id, request_hash,"
        " status, stage, idempotency_key, next_poll_at, created_at, updated_at,"
        " first_frame_task_id"
        ") VALUES ("
        " 'pipe-1', 'u1', 'proj-1', 'douyin', 'v1', 'pipeline-hash-1',"
        " 'FIRST_FRAMING', 'first_frame', 'pipeline-idem-1',"
        " now() + interval '1 hour', now(), now(), 'ff-1'"
        ")",
    )


@pytest.mark.parametrize("expired", [False, True])
def test_worker_skips_empty_claims_around_replica_lease(
    pg_state: str, monkeypatch: pytest.MonkeyPatch, expired: bool
) -> None:
    from app import generation_worker as worker
    from app import prompt_optimizer, replica_pipeline

    _seed_base(pg_state, fair_queue=False)
    _seed_pipeline_for_first_frame(pg_state)
    _exec(
        pg_state,
        "UPDATE replica_pipeline_tasks SET next_poll_at = now(), locked_by = 'other',"
        " locked_until = now() + %s::interval, attempt = 1",
        ("-1 hour" if expired else "1 hour",),
    )
    _seed_source_frame_task(pg_state, task_id="sf-1", status="RUNNING")
    _expire_running_lease(pg_state, "source_frame_tasks", "sf-1")
    empty_claims = []
    for module, name in (
        (prompt_optimizer, "run_prompt_task"),
        (worker, "acquire_character_generation_task"),
        (worker, "acquire_analysis_task"),
        (worker, "acquire_replica_prompt_task"),
        (worker, "acquire_script_rewrite_task"),
        (worker, "acquire_script_from_audio_task"),
        (worker, "acquire_generation_reconcile_operation"),
    ):
        monkeypatch.setattr(module, name, lambda *a, claim=name, **kw: empty_claims.append(claim))

    claims = []
    acquire = replica_pipeline.acquire_replica_pipeline

    def claim_pipeline(conn, *, worker_id):
        claims.append(worker_id)
        return acquire(conn, worker_id=worker_id)

    monkeypatch.setattr(replica_pipeline, "acquire_replica_pipeline", claim_pipeline)
    drives = []
    monkeypatch.setattr(worker, "_drive_replica_pipeline", lambda conn, lease: drives.append(lease))
    assert _run_worker("worker", max_tasks=None) == int(expired)
    assert claims == (["worker"] if expired else [])
    assert [lease.attempt for lease in drives] == ([2] if expired else [])
    assert _task_status(pg_state, "source_frame_tasks", "sf-1") == "FAILED"
    assert _one(pg_state, "SELECT count(*) FROM replica_pipeline_submit_intents") == 0
    assert empty_claims == []


def test_first_frame_pipeline_fence_holds_when_switch_off(pg_state: str) -> None:
    """总开关关闭：已入队首帧任务被领取后不得发起供应商调用，退回 PENDING."""
    _seed_base(pg_state)
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="ff-1")
    _seed_pipeline_for_first_frame(pg_state)

    _run_worker("worker-fence-off")

    row = _rows(
        pg_state,
        "SELECT status, error_code, locked_by FROM first_frame_tasks WHERE id = 'ff-1'",
    )[0]
    assert row["status"] == "PENDING"
    assert row["error_code"] == "REPLICA_PIPELINE_SUSPENDED"
    assert row["locked_by"] is None
    assert _one(pg_state, "SELECT COUNT(*) FROM replica_pipeline_submit_intents") == 0


def test_first_frame_pipeline_fence_issues_intent_when_switch_on(pg_state: str) -> None:
    """总开关开启：意图先落库（linearization point），随后才允许准备供应商调用."""
    _seed_base(pg_state)
    _exec(pg_state, "UPDATE runtime_settings SET replica_pipeline_enabled = true")
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="ff-1")
    _seed_pipeline_for_first_frame(pg_state)

    _run_worker("worker-fence-on")

    assert _one(pg_state, "SELECT COUNT(*) FROM replica_pipeline_submit_intents") == 1
    intent = _rows(
        pg_state,
        "SELECT pipeline_id, sub_task_id, domain, attempt FROM replica_pipeline_submit_intents",
    )[0]
    assert intent["pipeline_id"] == "pipe-1"
    assert intent["sub_task_id"] == "ff-1"
    assert intent["domain"] == "first_frame"
    assert int(intent["attempt"]) == 1


def test_generation_pipeline_fence_holds_when_switch_off(pg_state: str) -> None:
    """总开关关闭：已入队生成任务不得发起供应商调用，退回 PENDING 保留预占."""
    _seed_base(pg_state)
    _seed_generation_task(pg_state, task_id="gen-1", user_id="u1")
    _exec(
        pg_state,
        "INSERT INTO replica_pipeline_tasks ("
        " id, owner_user_id, project_id, platform, video_id, request_hash,"
        " status, stage, idempotency_key, next_poll_at, created_at, updated_at, batch_id"
        ") VALUES ("
        " 'pipe-gen-1', 'u1', 'proj-1', 'douyin', 'v1', 'pipeline-hash-1',"
        " 'GENERATING', 'generate', 'pipeline-idem-gen-1',"
        " now() + interval '1 hour', now(), now(), 'batch-gen-1'"
        ")",
    )

    _run_worker("worker-gen-fence-off")

    row = _rows(
        pg_state,
        "SELECT status, error_code FROM generation_tasks WHERE id = 'gen-1'",
    )[0]
    assert row["status"] == "PENDING"
    assert row["error_code"] == "REPLICA_PIPELINE_SUSPENDED"
    assert _one(pg_state, "SELECT COUNT(*) FROM replica_pipeline_submit_intents") == 0


def test_analysis_pipeline_fence_holds_when_switch_off(pg_state: str) -> None:
    """总开关关闭：已入队拆解任务不得发起供应商调用，退回 PENDING."""
    _seed_base(pg_state)
    _exec(
        pg_state,
        "INSERT INTO assets ("
        " id, project_id, kind, storage_uri, sha256, size_bytes, content_type,"
        " created_by_user_id"
        ") VALUES ('asset-ref', 'proj-1', 'reference_video',"
        " 'fake://sf-uploads/reference.mp4', '" + "b" * 64 + "', 9, 'video/mp4', 'u1')",
    )
    _exec(
        pg_state,
        "INSERT INTO analysis_tasks(id,project_id,asset_id,created_by_user_id,"
        "duration_seconds,status) VALUES('an-1','proj-1','asset-ref','u1',4,'PENDING')",
    )
    _exec(
        pg_state,
        "INSERT INTO replica_pipeline_tasks ("
        " id, owner_user_id, project_id, platform, video_id, request_hash,"
        " status, stage, idempotency_key, next_poll_at, created_at, updated_at,"
        " analysis_task_id"
        ") VALUES ("
        " 'pipe-an-1', 'u1', 'proj-1', 'douyin', 'v1', 'pipeline-hash-1',"
        " 'ANALYZING', 'analyze', 'pipeline-idem-an-1',"
        " now() + interval '1 hour', now(), now(), 'an-1'"
        ")",
    )

    _run_worker("worker-an-fence-off")

    row = _rows(
        pg_state,
        "SELECT status, error_code FROM analysis_tasks WHERE id = 'an-1'",
    )[0]
    assert row["status"] == "PENDING"
    assert row["error_code"] == "REPLICA_PIPELINE_SUSPENDED"
    assert _one(pg_state, "SELECT COUNT(*) FROM replica_pipeline_submit_intents") == 0


def test_generation_pipeline_fence_cancels_when_draining(pg_state: str) -> None:
    """DRAINING：无意图的确定未发送任务直接终态 + 预占释放 + 归还槽位（r6#3）.

    Codex r-P1 挂账闭环：生成任务在 DRAINING 里若仍 hold 回 PENDING，批次
    观察会把它当未收口，在途资格与预占永久占用；现在直接终态并走批次取消
    同款结算（finalize_internal_billing outcome=failed）。
    """
    _seed_base(pg_state)
    _seed_generation_task(pg_state, task_id="gen-drain", user_id="u1")
    _exec(
        pg_state,
        "INSERT INTO replica_pipeline_tasks ("
        " id, owner_user_id, project_id, platform, video_id, request_hash,"
        " status, stage, idempotency_key, next_poll_at, created_at, updated_at, batch_id"
        ") VALUES ("
        " 'pipe-drain', 'u1', 'proj-1', 'douyin', 'v1', 'pipeline-hash-1',"
        " 'DRAINING', 'generate', 'pipeline-idem-drain',"
        " now() + interval '1 hour', now(), now(), 'batch-gen-drain'"
        ")",
    )

    _run_worker("worker-gen-drain")

    row = _rows(
        pg_state,
        "SELECT status, error_code FROM generation_tasks WHERE id = 'gen-drain'",
    )[0]
    assert row["status"] == "CANCELLED"
    assert row["error_code"] == "REPLICA_PIPELINE_DRAIN_CANCELLED"
    # 公平队列槽已归还：认领 +1、取消 -1，回到 0。
    assert _cursor_count(pg_state, "u1") == 0
    assert _one(pg_state, "SELECT COUNT(*) FROM replica_pipeline_submit_intents") == 0


def _seed_resume_pipeline(dsn: str, domain: str) -> str:
    table, column, status = {
        "analysis": ("analysis_tasks", "analysis_task_id", "ANALYZING"),
        "first_frame": ("first_frame_tasks", "first_frame_task_id", "FIRST_FRAMING"),
        "generation": ("generation_tasks", "batch_id", "GENERATING"),
    }[domain]
    reference = "resume-child"
    if domain == "analysis":
        _exec(
            dsn,
            "INSERT INTO assets (id, project_id, kind, storage_uri, sha256, size_bytes, "
            "content_type, created_by_user_id) VALUES ('resume-asset', 'proj-1', "
            "'reference_video', 'fake://uploads/ref.mp4', %s, 9, 'video/mp4', 'u1')",
            ("b" * 64,),
        )
        _exec(
            dsn,
            "INSERT INTO analysis_tasks (id, project_id, asset_id, created_by_user_id, "
            "duration_seconds, status) VALUES "
            "('resume-child', 'proj-1', 'resume-asset', 'u1', 4, 'PENDING')",
        )
    elif domain == "first_frame":
        _seed_image_task(dsn, table=table, task_id=reference)
    else:
        _seed_generation_task(dsn, task_id=reference, user_id="u1")
        reference = "batch-resume-child"
    _exec(
        dsn,
        "INSERT INTO replica_pipeline_tasks (id, owner_user_id, project_id, platform, "
        "video_id, request_hash, status, stage, idempotency_key, next_poll_at, "
        f"{column}) VALUES ('pipeline-resume', 'u1', 'proj-1', 'douyin', 'v1', 'hash', "
        "%s, %s, 'resume-key', now() + interval '1 hour', %s)",
        (status, domain, reference),
    )
    return table


def _claim_resume_child(domain: str) -> str | None:
    from app.analysis_routes import acquire_analysis_task

    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        if domain == "generation":
            task = acquire_generation_task_lease(conn, worker_id="resume-claim")
            return str(task["id"]) if task is not None else None
        lease = (
            acquire_analysis_task(conn, worker_id="resume-claim")
            if domain == "analysis"
            else acquire_first_frame_task(conn, worker_id="resume-claim")
        )
        return lease.id if lease is not None else None


def _sweep_resume(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    from app import generation_worker as worker

    monkeypatch.setattr(worker, "_last_replica_pipeline_sweep_at", 0.0)
    return worker.sweep_replica_pipelines(
        storage=FakeStorageAdapter(provider="cos", bucket="bucket")
    )


@pytest.mark.parametrize(
    ("domain", "fair_queue"),
    [("analysis", True), ("first_frame", True), ("generation", True), ("generation", False)],
)
@pytest.mark.parametrize("parent_suspended", [True, False])
def test_worker_switch_resume_releases_held_children(
    pg_state: str,
    monkeypatch: pytest.MonkeyPatch,
    domain: str,
    fair_queue: bool,
    parent_suspended: bool,
) -> None:
    """实际 worker 关开流程须恢复三域领取；父挂起滞后的窗口也不能丢任务。"""
    from app import generation_worker as worker
    from app import replica_pipeline as rp

    _seed_base(pg_state, fair_queue=fair_queue)
    table = _seed_resume_pipeline(pg_state, domain)
    assert _run_worker("resume-switch-off") == 1
    assert _one(pg_state, f"SELECT error_code FROM {table}") == "REPLICA_PIPELINE_SUSPENDED"
    assert _claim_resume_child(domain) is None
    assert _sweep_resume(monkeypatch)["resumed"] == 0
    if parent_suspended:
        _exec(
            pg_state,
            "UPDATE replica_pipeline_tasks SET suspended_at = now() - interval '5 minutes', "
            "suspended_seconds_total = 20 WHERE id = 'pipeline-resume'",
        )
    _exec(pg_state, "UPDATE runtime_settings SET replica_pipeline_enabled = true")
    # 仅隔离后续阶段业务；恢复必须由 worker 入口真正调用的维护扫描完成。
    monkeypatch.setattr(
        worker, "_drive_replica_pipeline", lambda conn, lease: rp.set_next_poll(conn, lease)
    )
    monkeypatch.setattr(worker, "_last_replica_pipeline_sweep_at", 0.0)
    assert _run_worker("resume-switch-on") == 1
    child = _rows(pg_state, f"SELECT status, error_code, attempt FROM {table}")[0]
    assert child == {"status": "PENDING", "error_code": None, "attempt": 1}
    parent = _rows(
        pg_state, "SELECT suspended_at, suspended_seconds_total FROM replica_pipeline_tasks"
    )[0]
    assert parent["suspended_at"] is None
    if parent_suspended:
        assert 320 <= parent["suspended_seconds_total"] < 325
    else:
        assert parent["suspended_seconds_total"] == 0
    assert _sweep_resume(monkeypatch)["resumed"] == 0
    assert (
        _rows(pg_state, "SELECT suspended_at, suspended_seconds_total FROM replica_pipeline_tasks")[
            0
        ]
        == parent
    )
    assert _claim_resume_child(domain) == "resume-child"
    assert _claim_resume_child(domain) is None
    assert _one(pg_state, "SELECT COUNT(*) FROM replica_pipeline_submit_intents") == 0


@pytest.mark.parametrize(
    "status", ["DELIVERED", "DELIVERED_PARTIAL", "FAILED", "CANCELLED", "EXPIRED"]
)
def test_worker_resume_does_not_reopen_terminal_pipeline(
    pg_state: str, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    from app import replica_pipeline as rp

    _seed_base(pg_state)
    _seed_resume_pipeline(pg_state, "generation")
    _exec(pg_state, "UPDATE runtime_settings SET replica_pipeline_enabled = true")
    _exec(
        pg_state,
        "UPDATE generation_tasks SET error_code = 'REPLICA_PIPELINE_SUSPENDED'",
    )
    _exec(
        pg_state,
        "UPDATE replica_pipeline_tasks SET status = %s, suspended_at = now()",
        (status,),
    )
    assert _sweep_resume(monkeypatch)["resumed"] == 0
    with pg_transaction() as raw:
        assert (
            rp.resume_from_suspension(BusinessConnection.postgres(raw), "pipeline-resume") is False
        )
    assert _one(pg_state, "SELECT status FROM replica_pipeline_tasks") == status
    assert _one(pg_state, "SELECT suspended_at FROM replica_pipeline_tasks") is not None
    assert _claim_resume_child("generation") is None


@pytest.mark.parametrize(
    ("domain", "status"),
    [
        ("analysis", "FAILED"),
        ("analysis", "SUCCEEDED"),
        ("first_frame", "FAILED"),
        ("first_frame", "SUCCEEDED"),
        ("first_frame", "SUBMISSION_UNCERTAIN"),
        ("generation", "CANCELLED"),
        ("generation", "SUBMISSION_UNCERTAIN"),
    ],
)
def test_worker_resume_preserves_nonpending_children(
    pg_state: str, monkeypatch: pytest.MonkeyPatch, domain: str, status: str
) -> None:
    _seed_base(pg_state)
    table = _seed_resume_pipeline(pg_state, domain)
    _exec(pg_state, "UPDATE runtime_settings SET replica_pipeline_enabled = true")
    _exec(pg_state, "UPDATE replica_pipeline_tasks SET suspended_at = now()")
    _exec(
        pg_state,
        f"UPDATE {table} SET status = %s, error_code = 'REPLICA_PIPELINE_SUSPENDED'",
        (status,),
    )
    assert _sweep_resume(monkeypatch)["resumed"] == 1
    row = _rows(pg_state, f"SELECT status, error_code, attempt FROM {table}")[0]
    assert row == {"status": status, "error_code": "REPLICA_PIPELINE_SUSPENDED", "attempt": 0}
    assert _claim_resume_child(domain) is None


@pytest.mark.parametrize("parent_flag", [True, False])
def test_worker_resume_observes_uncertainty_before_releasing_pending_siblings(
    pg_state: str, monkeypatch: pytest.MonkeyPatch, parent_flag: bool
) -> None:
    from app import replica_pipeline as rp
    from app.replica_pipeline_stages import drive_pipeline_once

    _seed_base(pg_state)
    _seed_resume_pipeline(pg_state, "generation")
    _exec(pg_state, "UPDATE runtime_settings SET replica_pipeline_enabled = true")
    _exec(pg_state, "UPDATE generation_tasks SET error_code = 'REPLICA_PIPELINE_SUSPENDED'")
    _exec(
        pg_state,
        "INSERT INTO generation_tasks (id, batch_id, generation_mode, provider, model, "
        "status, archive_status, quality_status, prompt_version_id, prompt_snapshot_json) "
        "SELECT 'uncertain-sibling', batch_id, generation_mode, provider, model, "
        "'SUBMISSION_UNCERTAIN', archive_status, quality_status, prompt_version_id, "
        "prompt_snapshot_json FROM generation_tasks WHERE id = 'resume-child'",
    )
    _exec(
        pg_state,
        "UPDATE replica_pipeline_tasks SET suspended_at = now(), stage_detail = %s::jsonb",
        (json.dumps({"uncertain": parent_flag}),),
    )
    assert _sweep_resume(monkeypatch)["resumed"] == 1
    assert _one(pg_state, "SELECT suspended_at FROM replica_pipeline_tasks") is None
    assert _claim_resume_child("generation") is None
    # 父标志可能滞后；真实子任务仍未知时，重复扫描也不能解除 sibling 的 hold。
    assert _sweep_resume(monkeypatch)["resumed"] == 0
    _exec(pg_state, "UPDATE generation_tasks SET status = 'FAILED' WHERE id = 'uncertain-sibling'")
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        lease = rp.acquire_replica_pipeline(conn, worker_id="observe-reconciled")
        assert lease is not None
        assert drive_pipeline_once(conn, lease) == "waiting"
    assert _sweep_resume(monkeypatch)["resumed"] == 1
    assert _claim_resume_child("generation") == "resume-child"
    assert _task_status(pg_state, "generation_tasks", "uncertain-sibling") == "FAILED"
    assert _one(pg_state, "SELECT COUNT(*) FROM replica_pipeline_submit_intents") == 0


@pytest.mark.parametrize("domain", ["analysis", "first_frame", "generation"])
def test_worker_resume_draining_cancels_held_children_without_submission(
    pg_state: str, monkeypatch: pytest.MonkeyPatch, domain: str
) -> None:
    from app import generation_worker as worker

    _seed_base(pg_state)
    table = _seed_resume_pipeline(pg_state, domain)
    _exec(pg_state, "UPDATE runtime_settings SET replica_pipeline_enabled = true")
    _exec(pg_state, f"UPDATE {table} SET error_code = 'REPLICA_PIPELINE_SUSPENDED'")
    _exec(
        pg_state,
        "UPDATE replica_pipeline_tasks SET status = 'DRAINING', suspended_at = now(), "
        'stage_detail = \'{"uncertain":true,"revokedReason":"user_cancelled"}\'',
    )
    monkeypatch.setattr(worker, "_last_replica_pipeline_sweep_at", 0.0)
    assert _run_worker("resume-drain", max_tasks=2) == 2
    row = _rows(pg_state, f"SELECT status, error_code FROM {table}")[0]
    assert row == {
        "status": "CANCELLED" if domain == "generation" else "FAILED",
        "error_code": "REPLICA_PIPELINE_DRAIN_CANCELLED",
    }
    assert _one(pg_state, "SELECT COUNT(*) FROM replica_pipeline_submit_intents") == 0
    assert _cursor_count(pg_state, "u1") in (0, -1)


def test_resume_scan_limit_skips_locked_rows_and_accounts_time_once(pg_state: str) -> None:
    from app import replica_pipeline as rp
    from app.replica_pipeline_confirm import resume_suspended_pipelines

    _seed_base(pg_state)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        for number in range(1, 4):
            rp.enqueue_replica_pipeline(
                conn,
                owner_user_id=f"u{number}",
                platform="douyin",
                video_id="v1",
                character_version_id="cv1",
                idempotency_key=f"resume-page-{number}",
                request_hash="hash",
                pipeline_id=f"resume-page-{number}",
            )
        conn.execute(
            "UPDATE replica_pipeline_tasks SET suspended_at = now() - interval '10 minutes', "
            "suspended_seconds_total = 20"
        )
        assert resume_suspended_pipelines(conn, limit=0) == 0
    # 三个独立事务同时持锁：每次限领一条，后到扫描跳过前一个扫描未提交的行。
    with psycopg.connect(pg_state) as locked, psycopg.connect(pg_state) as second:
        locked.execute("SELECT id FROM replica_pipeline_tasks WHERE id='resume-page-1' FOR UPDATE")
        assert resume_suspended_pipelines(BusinessConnection.postgres(second), limit=1) == 1
        with psycopg.connect(pg_state) as third:
            third.execute("SET LOCAL lock_timeout = '2s'")
            assert resume_suspended_pipelines(BusinessConnection.postgres(third), limit=1) == 1
            resumed_ids = third.execute(
                "SELECT id FROM replica_pipeline_tasks WHERE suspended_at IS NULL ORDER BY id"
            ).fetchall()
            assert [row["id"] for row in resumed_ids] == ["resume-page-3"]
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        assert resume_suspended_pipelines(conn, limit=1) == 1
        assert resume_suspended_pipelines(conn, limit=1) == 0
    totals = _rows(
        pg_state, "SELECT suspended_at, suspended_seconds_total FROM replica_pipeline_tasks"
    )
    assert len(totals) == 3
    assert all(row["suspended_at"] is None for row in totals)
    assert all(620 <= row["suspended_seconds_total"] < 625 for row in totals)


@pytest.mark.parametrize("table", ["first_frame_tasks", "character_sheet_tasks"])
def test_image_transition_preserves_receipt_and_fences_stale_busy_retry(pg_state: str, table: str):
    _seed_base(pg_state)
    payload = json.dumps({"execution": {"model": "existing"}, "provider_submission": "unknown"})
    _seed_image_task(pg_state, table=table, task_id="receipt", result_json=payload)
    acquire = (
        acquire_first_frame_task if table == "first_frame_tasks" else acquire_character_sheet_task
    )
    with pg_transaction() as raw:
        lease = acquire(BusinessConnection.postgres(raw), worker_id="original")
    assert lease is not None
    cause = character_error(429, "BUSY", "busy", failure_kind="rate_limited")

    def fail() -> None:
        with pg_transaction() as raw:
            fail_image_task(
                BusinessConnection.postgres(raw),
                table=table,
                lease=lease,
                cause=cause,
                submission_started=True,
            )

    fail()
    with pytest.raises(HTTPException) as conflict:
        fail()
    assert conflict.value.status_code == 409
    assert conflict.value.detail["code"] == "IMAGE_TASK_STATE_CHANGED"
    assert _rows(
        pg_state,
        f"SELECT status,result_json,attempt,locked_by,completed_at FROM {table} WHERE id='receipt'",
    ) == [
        {
            "status": "PENDING",
            "result_json": payload,
            "attempt": 1,
            "locked_by": None,
            "completed_at": None,
        }
    ]


def test_image_receipt_can_link_after_reservation_and_replay_once(pg_state: str):
    from app.operation_costs import begin_operation_cost, complete_operation_cost

    _seed_base(pg_state)
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="late-ff")
    with pg_transaction() as raw:
        record = begin_operation_cost(
            BusinessConnection.postgres(raw),
            source_type="first_frame_task",
            source_id="late-ff:1",
            subject="first_frame_image",
            user_id="u1",
            unit_price_fen=12,
        )
    reserved = _reserve_first_frame_credits(pg_state, "late-ff")
    assert reserved > 0
    for _ in range(2):
        with pg_transaction() as raw:
            complete_operation_cost(
                BusinessConnection.postgres(raw), record_id=record, usage_amount=2
            )
    with pytest.raises(RuntimeError, match="different result"):
        with pg_transaction() as raw:
            complete_operation_cost(
                BusinessConnection.postgres(raw), record_id=record, usage_amount=3
            )
    assert (
        _one(pg_state, "SELECT count(*) FROM billing_attempts WHERE attempt_key='late-ff:1'") == 1
    )
    assert (
        _one(
            pg_state,
            "SELECT count(*) FROM operation_cost_records c JOIN billing_attempts a "
            "ON a.id=c.billing_attempt_id WHERE c.source_id='late-ff:1' "
            "AND c.cost_fen=24 AND a.usage=2 AND a.cost_fen=24",
        )
        == 1
    )
    assert _one(pg_state, "SELECT reserved_credits FROM wallets WHERE user_id='u1'") == reserved


@pytest.mark.parametrize("reclaimed", [False, True])
def test_late_frame_poll_closes_shared_cost_only_for_current_lease(
    pg_state: str, reclaimed: bool
) -> None:
    from app.generation_worker import _ImageAttempt
    from app.operation_costs import begin_operation_cost

    _seed_base(pg_state)
    _seed_image_task(pg_state, table="first_frame_tasks", task_id="late")
    with pg_transaction() as raw:
        record = begin_operation_cost(
            BusinessConnection.postgres(raw),
            source_type="first_frame_task",
            source_id="late:1:1",
            subject="first_frame_image",
            user_id="u1",
            unit_price_fen=12,
        )
    _claim_first_frame_with_receipt(pg_state, "late", record)

    def reclaim(worker_id: str) -> _ImageAttempt:
        _exec(
            pg_state,
            "UPDATE first_frame_tasks SET locked_until=now()-interval '1 minute' WHERE id='late'",
        )
        with pg_transaction() as raw:
            conn = BusinessConnection.postgres(raw)
            lease = acquire_first_frame_task(conn, worker_id=worker_id)
            assert lease is not None
            attempt = _ImageAttempt("first_frame_tasks", lease)
            attempt.resume(conn, {"cost_record_id": record})
            return attempt

    old = reclaim("w2")
    if not reclaimed:
        with pg_transaction() as raw:
            old.fail(BusinessConnection.postgres(raw), TimeoutError("current poll"))
        assert (
            _one(pg_state, "SELECT status FROM operation_cost_records WHERE id=%s", (record,))
            == "UNKNOWN"
        )
        assert _task_status(pg_state, "first_frame_tasks", "late") == "SUBMISSION_UNCERTAIN"
        return
    fresh = reclaim("w3")
    assert old.lease.attempt == 2 and fresh.lease.attempt == 3
    with pg_transaction() as raw:
        old.fail(BusinessConnection.postgres(raw), TimeoutError("late poll"))
    assert (
        _one(pg_state, "SELECT status FROM operation_cost_records WHERE id=%s", (record,))
        == "PENDING"
    )
    assert _one(pg_state, "SELECT locked_by FROM first_frame_tasks WHERE id='late'") == "w3"
    fresh.record_output(1)
    assert (
        _one(pg_state, "SELECT cost_fen FROM operation_cost_records WHERE id=%s", (record,)) == 12
    )


def test_prompt_sources_remain_scoped_ordered_and_fresh(pg_state: str) -> None:
    """优化器与生成共用版本来源，先报前置错误，不能借历史版本跨项目读取。"""
    from app.auth import CurrentUser
    from app.generation import H3_PROMPT_KIND, version_stale_reasons
    from app.h3_prompts import GenerationContext
    from app.prompt_context import context_source_data, resolve_context
    from app.versions import VersionResponse, latest_version, latest_versions

    _seed_base(pg_state)
    actor = CurrentUser(id="u1", username="u1", display_name="User One", role="employee")
    request = GenerationContext(
        project_id="proj-1",
        analysis_version_id="a",
        shot_card_version_id="s",
        script_version_id="t",
    )
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        conn.execute("INSERT INTO projects(id,name,owner_user_id) VALUES('other','other','u2')")
        conn.execute(
            """
            INSERT INTO versions(id,project_id,kind,version_number,payload_json) VALUES
            ('elsewhere','other','analysis',99,'{}'), ('a','proj-1','analysis',2,'{}'),
            ('old','proj-1','analysis',1,'{}'),
            ('s','proj-1','shot_card',1,'{"source_analysis_version_id":"a"}'),
            ('t','proj-1','script',1,'{"shot_card_version_id":"s"}')
            """
        )
        # 批量读取也必须保留确认人的身份和完整版本记录，供人工质检与回放。
        conn.execute("UPDATE versions SET created_by_user_id = 'u1' WHERE id = 's'")
        single = latest_version(conn, "proj-1", "shot_card")
        assert single is not None
        grouped = latest_versions(conn, "proj-1", "shot_card", "script")
        assert VersionResponse.from_row(grouped["shot_card"]) == VersionResponse.from_row(single)
        context = resolve_context(conn, actor=actor, request=request)
        assert context_source_data(conn, context) == {
            "analysis_version_id": {},
            "shot_card_version_id": {"source_analysis_version_id": "a"},
            "script_version_id": {"shot_card_version_id": "s"},
        }
        for vid, status, code in (
            ("elsewhere", 404, "PROMPT_SOURCE_NOT_FOUND"),
            ("t", 404, "PROMPT_SOURCE_NOT_FOUND"),
            ("old", 409, "PROMPT_SOURCE_STALE"),
        ):
            invalid = request.model_copy(
                update={"analysis_version_id": vid, "script_version_id": "bad\x00id"}
            )
            with pytest.raises(HTTPException) as exc:
                resolve_context(conn, actor=actor, request=invalid)
            assert (exc.value.status_code, exc.value.detail["code"]) == (status, code)
        prompt = {
            "id": "p",
            "project_id": "proj-1",
            "kind": H3_PROMPT_KIND,
            "payload_json": json.dumps({"script_version_id": "t", "shot_card_version_id": "s"}),
        }
        assert version_stale_reasons(conn, row=prompt) == [
            "PROMPT_SUPERSEDED",
            "FIRST_FRAME_SUPERSEDED",
        ]
        conn.execute(
            "INSERT INTO versions(id,project_id,kind,version_number,payload_json) "
            "VALUES('new','proj-1','analysis',3,'{}')"
        )
        assert version_stale_reasons(conn, row=prompt) == [
            "PROMPT_SUPERSEDED",
            "ANALYSIS_SUPERSEDED",
            "FIRST_FRAME_SUPERSEDED",
        ]
        with pytest.raises(HTTPException) as exc:
            resolve_context(conn, actor=actor, request=request)
        assert exc.value.status_code == 409
        assert context_source_data(conn, context)["analysis_version_id"] == {}
