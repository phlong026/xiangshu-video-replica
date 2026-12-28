"""CW-010: wallet RESERVE/SETTLE/RELEASE recovery baseline on real PostgreSQL.

Migrated off the ``tmp_path`` SQLite lane onto a dedicated TEST-PG database with
an *independent multi-connection* baseline: every logical write block runs in its
own :func:`pg_transaction` (a separate pooled connection), so per-block
commit/rollback isolation and the RESERVE/SETTLE/RELEASE accounting deltas are
asserted against real PostgreSQL — never SQLite, never a mock-persisted store,
never a missing-PG skip (the CW-007 ``require_pg_or_explicit_skip`` hard gate
fails closed when the fixture is unreachable).

Migration finding (SQLite → PostgreSQL ledger ordering): the SQLite lane stored
``wallet_transactions.created_at`` at coarse precision, so rows written in the same
instant tied and fell back to ``type`` alphabetical ordering — which placed RELEASE
before RESERVE even though a RESERVE always happens first. PostgreSQL keeps that
same TEXT ``created_at`` (a per-transaction constant), so ordering by it plus
``type`` would encode the identical backwards artifact. Every ledger assertion here
instead orders by ``ledger_sequence``: migration 063 installs a BEFORE INSERT
trigger that assigns ``nextval('wallet_ledger_sequence_seq')`` under a
``SELECT 1 FROM wallets WHERE user_id = NEW.user_id FOR UPDATE`` row lock, giving an
immutable database-assigned causal order per user — the same key production
``control_routes`` and ``test_customer_chain_e2e`` already reconstruct balances
with. Same-transaction RESERVE→RELEASE and cross-transaction sweeps therefore both
read in true causal order, so ``[RESERVE, RELEASE]`` is asserted everywhere rather
than the alphabetical ``[RELEASE, RESERVE]`` tiebreak artifact.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator

# Set the audit HMAC key before importing app modules (audit writers require it).
os.environ.setdefault(
    "VIDEO_REPLICA_ADMIN_SESSION_HMAC_KEY",
    "test-key-for-cw010-wallet-billing-tests-minimum-48-bytes-long-12",
)

import psycopg
import pytest
from pg_test_kit import (
    create_test_database,
    drop_test_database,
    require_pg_or_explicit_skip,
    upgrade_test_database_to_head,
)

import app.internal_billing as internal_billing
from app.db_pg import DATABASE_URL_ENV, close_pg_pool, pg_transaction
from app.db_portable import BusinessConnection, IntegrityConstraintError
from app.internal_billing import (
    BillingInvariantError,
    InsufficientCreditsError,
    finalize_internal_billing,
    reconcile_dangling_billing_reservations,
    reserve_internal_billing,
)

CW010_WALLET_DB_NAME = "cw010_wallet_billing_test"

_WALLET_TABLES = (
    "wallet_transactions, assets, generation_tasks, generation_batches, "
    "projects, wallets, runtime_settings, users"
)


@pytest.fixture(scope="module")
def wallet_dsn() -> Iterator[str]:
    """A dedicated migrated PG database for the wallet billing baseline.

    Created through the CW-007 kit helpers so ``assert_safe_test_database``
    guards the ``DROP ... WITH (FORCE)`` against the allowlisted name
    (registered in ``pg_test_kit.RECORDED_TEST_DATABASES``) and the kit resolves
    the admin DSN — no hand-rolled DSN concatenation lives in this file.
    """
    require_pg_or_explicit_skip()
    dsn = create_test_database(CW010_WALLET_DB_NAME)
    upgrade_test_database_to_head(dsn)
    try:
        yield dsn
    finally:
        drop_test_database(CW010_WALLET_DB_NAME)


@pytest.fixture()
def wallet_db(wallet_dsn: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """Point the app PG pool at the wallet database for one test."""
    close_pg_pool()
    monkeypatch.setenv(DATABASE_URL_ENV, wallet_dsn)
    monkeypatch.delenv("VIDEO_REPLICA_CUSTOMER_PRODUCTION", raising=False)
    yield wallet_dsn
    close_pg_pool()


def seed_task(dsn: str, *, available_credits: int = 2) -> None:
    """TRUNCATE and re-seed the single-user wallet scene on real PostgreSQL."""
    with psycopg.connect(dsn, autocommit=True) as pg:
        pg.execute("SET session_replication_role = replica")
        pg.execute(f"TRUNCATE {_WALLET_TABLES} CASCADE")
        pg.execute("SET session_replication_role = DEFAULT")
        # Explicit retail configuration for these positive-reservation scenarios.
        pg.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits) VALUES "
            "('video_768p',true,1),('video_2k',true,1) ON CONFLICT(service) "
            "DO UPDATE SET enabled=true,unit_credits=1"
        )
        pg.execute(
            "INSERT INTO runtime_settings "
            "(id, max_generation_count_per_batch, max_concurrent_h3_tasks, "
            " internal_base_unit_price_fen, min_recharge_fen, recharge_step_fen, "
            " fair_queue_enabled) "
            "VALUES (1, 4, 100, 1000, 10000, 1000, true)"
        )
        pg.execute(
            "INSERT INTO users (id, username, display_name, role) VALUES (%s, %s, %s, %s)",
            ("user_1", "user_1", "User One", "employee"),
        )
        pg.execute(
            "INSERT INTO projects (id, owner_user_id, name) VALUES (%s, %s, %s)",
            ("project_1", "user_1", "Project One"),
        )
        pg.execute(
            "INSERT INTO generation_batches ("
            " id, project_id, created_by_user_id, idempotency_key, "
            " request_hash, request_snapshot_json"
            ") VALUES ('batch_1', 'project_1', 'user_1', 'batch-key', 'hash', '{}')"
        )
        pg.execute(
            "INSERT INTO generation_tasks (id, batch_id, generation_mode, provider, model, status) "
            "VALUES ('task_1', 'batch_1', 'I2V', 'fake_h3', 'MiniMax-H3', 'PENDING')"
        )
        pg.execute(
            "INSERT INTO wallets (user_id, available_credits, reserved_credits) VALUES (%s, %s, 0)",
            ("user_1", available_credits),
        )


def wallet_state() -> tuple[int, int]:
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        row = conn.execute(
            "SELECT available_credits, reserved_credits FROM wallets WHERE user_id = 'user_1'"
        ).fetchone()
    assert row is not None
    return int(row["available_credits"]), int(row["reserved_credits"])


def transaction_types() -> list[tuple[str, int]]:
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        rows = conn.execute(
            "SELECT type, billing_round FROM wallet_transactions "
            "WHERE task_id = 'task_1' ORDER BY ledger_sequence"
        ).fetchall()
    return [(str(row["type"]), int(row["billing_round"])) for row in rows]


def _deltas() -> list[tuple[str, int, int]]:
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        rows = conn.execute(
            "SELECT type, available_delta, reserved_delta FROM wallet_transactions "
            "WHERE task_id = 'task_1' ORDER BY ledger_sequence"
        ).fetchall()
    return [
        (str(row["type"]), int(row["available_delta"]), int(row["reserved_delta"])) for row in rows
    ]


def _terminal_keys() -> list[str]:
    """task_1 的终态入账幂等键（T2b 计费收敛的黄金冻结面）。"""
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        rows = conn.execute(
            "SELECT idempotency_key FROM wallet_transactions "
            "WHERE task_id = 'task_1' AND type IN ('SETTLE', 'RELEASE') "
            "ORDER BY ledger_sequence"
        ).fetchall()
    return [str(row["idempotency_key"]) for row in rows]


def test_reserve_and_finalize_support_multiple_seconds_per_round(wallet_db: str) -> None:
    """W11 按秒计费：预留/结算/释放按提交档位秒数记账（不再固定 1）。"""
    seed_task(wallet_db, available_credits=20)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        reserve_internal_billing(
            conn,
            user_id="user_1",
            task_id="task_1",
            billing_round=1,
            seconds=15,
        )
    assert wallet_state() == (5, 15)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        conn.execute(
            "UPDATE generation_tasks "
            "SET status = 'SUCCEEDED', actual_output_seconds = 15, archive_status = 'DIRECT', "
            "    provider_result_url = 'https://cdn.example/video.mp4' "
            "WHERE id = 'task_1'"
        )
        result = finalize_internal_billing(conn, task_id="task_1", outcome="success")
    assert result.seconds == 15
    assert wallet_state() == (5, 0)
    assert _deltas() == [("RESERVE", -15, 15), ("SETTLE", 0, -15)]


def test_release_returns_all_reserved_seconds(wallet_db: str) -> None:
    seed_task(wallet_db, available_credits=20)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        reserve_internal_billing(
            conn,
            user_id="user_1",
            task_id="task_1",
            billing_round=1,
            seconds=15,
        )
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        conn.execute("UPDATE generation_tasks SET status = 'FAILED' WHERE id = 'task_1'")
        result = finalize_internal_billing(conn, task_id="task_1", outcome="failed")
    assert result.seconds == 15
    assert wallet_state() == (20, 0)


def test_reserve_rejects_zero_or_negative_seconds(wallet_db: str) -> None:
    seed_task(wallet_db, available_credits=20)
    with pytest.raises(BillingInvariantError):
        with pg_transaction() as raw:
            conn = BusinessConnection.postgres(raw)
            reserve_internal_billing(
                conn,
                user_id="user_1",
                task_id="task_1",
                billing_round=1,
                seconds=0,
            )


def test_missing_video_duration_stays_pending_until_verified_evidence(wallet_db: str) -> None:
    from decimal import Decimal

    from app.billing_evidence import record_evidence

    seed_task(wallet_db, available_credits=20)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        reserve_internal_billing(
            conn, user_id="user_1", task_id="task_1", billing_round=1, seconds=15
        )
        conn.execute(
            "UPDATE generation_tasks SET status='SUCCEEDED',archive_status='DIRECT',"
            "provider_result_url='https://example.test/result.mp4' WHERE id='task_1'"
        )
        assert (
            finalize_internal_billing(conn, task_id="task_1", outcome="success").transaction_type
            is None
        )
        operation = str(
            conn.execute("SELECT id FROM billing_operations WHERE source_id='task_1'").fetchone()[0]
        )
        record_evidence(
            conn,
            operation_id=operation,
            actor_id="user_1",
            reference="media-probe-1",
            reason="verified output duration",
            units=Decimal(12),
        )
    assert wallet_state() == (8, 0)
    assert transaction_types() == [("RESERVE", 1), ("SETTLE", 1), ("RELEASE", 1)]


@pytest.mark.parametrize(
    ("outcome", "terminal_prefix"),
    [("success", "settle"), ("failed", "release"), ("cancelled", "release")],
)
def test_finalize_terminal_idempotency_keys_are_frozen(
    wallet_db: str, outcome: str, terminal_prefix: str
) -> None:
    """T2b（internal_billing 入账收敛）的黄金前置：终态幂等键逐字符冻结。

    三条 finalize 腿的键格式 ``{type}:{task_id}:{billing_round}`` 是防双记的
    精确契约——任何实现收敛若改变键（哪怕大小写或分隔符），同键重放语义
    即被破坏；本测试先红是实现漂移的第一道闸。回放恰好一条终态行同时锁定。
    """
    seed_task(wallet_db, available_credits=1)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        reserve_internal_billing(conn, user_id="user_1", task_id="task_1", billing_round=1)
        if outcome == "success":
            conn.execute(
                "INSERT INTO assets ("
                " id, project_id, kind, storage_uri, sha256, size_bytes, content_type, "
                " created_by_user_id"
                ") VALUES ('result_1', 'project_1', 'video', 'cos://bucket/result.mp4', "
                " 'sha', 12, 'video/mp4', 'user_1')"
            )
            conn.execute(
                "UPDATE generation_tasks "
                "SET status = 'SUCCEEDED', actual_output_seconds = 1, archive_status = "
                "'ARCHIVED', result_asset_id = 'result_1' "
                "WHERE id = 'task_1'"
            )
        else:
            conn.execute(
                "UPDATE generation_tasks SET status = %s WHERE id = 'task_1'",
                ("FAILED" if outcome == "failed" else "CANCELLED",),
            )
        first = finalize_internal_billing(conn, task_id="task_1", outcome=outcome)
        replay = finalize_internal_billing(conn, task_id="task_1", outcome=outcome)
    assert first.transaction_type == replay.transaction_type
    # 回放不新增终态行；主路径（经 billing_operations）的终态键契约是
    # usage:{TYPE}:{operation_id}——与悬空预留分支的键格式不同，分开锁定。
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        operation_id = str(
            conn.execute("SELECT id FROM billing_operations WHERE source_id = 'task_1'").fetchone()[
                "id"
            ]
        )
    assert _terminal_keys() == [f"usage:{first.transaction_type}:{operation_id}"]


def test_finalize_dangling_reservation_terminal_key_is_frozen(wallet_db: str) -> None:
    """悬空预留（无 billing_operation）走 internal_billing 自有 INSERT 分支。

    这是 T2b 三处 INSERT 收敛的直接改动面：终态键格式
    ``{type}:{task_id}:{billing_round}`` 逐字符冻结，回放恰好一条终态行。
    """
    seed_task(wallet_db, available_credits=1)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        conn.execute("UPDATE wallets SET reserved_credits = 1 WHERE user_id = 'user_1'")
        conn.execute(
            "INSERT INTO wallet_transactions ("
            " id, user_id, type, available_delta, reserved_delta, "
            " task_id, billing_round, idempotency_key"
            ") VALUES ("
            " 'dangling-reserve-1', 'user_1', 'RESERVE', -1, 1, "
            " 'task_1', 1, 'dangling-reserve-key')"
        )
        conn.execute("UPDATE generation_tasks SET status = 'FAILED' WHERE id = 'task_1'")
        first = finalize_internal_billing(conn, task_id="task_1", outcome="failed")
        replay = finalize_internal_billing(conn, task_id="task_1", outcome="failed")
    assert first.transaction_type == replay.transaction_type == "RELEASE"
    assert _terminal_keys() == ["release:task_1:1"]


def test_legacy_terminal_insert_conflict_rolls_back_wallet(wallet_db: str) -> None:
    seed_task(wallet_db, available_credits=7)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        conn.execute("UPDATE wallets SET reserved_credits=3 WHERE user_id='user_1'")
        conn.execute("UPDATE generation_tasks SET status='FAILED' WHERE id='task_1'")
        conn.execute(
            "INSERT INTO wallet_transactions (id,user_id,type,available_delta,reserved_delta,"
            "task_id,billing_round,idempotency_key) "
            "VALUES ('old','user_1','RESERVE',-3,3,'task_1',2,'release:task_1:2')"
        )
    with pytest.raises(IntegrityConstraintError) as error, pg_transaction() as raw:
        finalize_internal_billing(
            BusinessConnection.postgres(raw), task_id="task_1", outcome="failed"
        )
    assert error.value.sqlstate == "23505"
    assert wallet_state() == (7, 3)
    assert _deltas() == [("RESERVE", -3, 3)]


def test_reserve_moves_one_credit_and_is_idempotent(wallet_db: str) -> None:
    seed_task(wallet_db)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        first_round = reserve_internal_billing(
            conn,
            user_id="user_1",
            task_id="task_1",
            billing_round=1,
        )
        replay_round = reserve_internal_billing(
            conn,
            user_id="user_1",
            task_id="task_1",
            billing_round=1,
        )
    assert first_round == replay_round == 1
    assert wallet_state() == (1, 1)
    assert transaction_types() == [("RESERVE", 1)]


def test_reserve_rejects_insufficient_credits_without_partial_write(wallet_db: str) -> None:
    seed_task(wallet_db, available_credits=0)
    with pytest.raises(InsufficientCreditsError):
        with pg_transaction() as raw:
            conn = BusinessConnection.postgres(raw)
            reserve_internal_billing(
                conn,
                user_id="user_1",
                task_id="task_1",
                billing_round=1,
            )
    assert wallet_state() == (0, 0)
    assert transaction_types() == []


def test_reserve_rejects_a_new_round_while_the_previous_round_is_active(wallet_db: str) -> None:
    seed_task(wallet_db)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        reserve_internal_billing(
            conn,
            user_id="user_1",
            task_id="task_1",
            billing_round=1,
        )
    with pytest.raises(BillingInvariantError):
        with pg_transaction() as raw:
            conn = BusinessConnection.postgres(raw)
            reserve_internal_billing(
                conn,
                user_id="user_1",
                task_id="task_1",
                billing_round=2,
            )
    assert wallet_state() == (1, 1)
    assert transaction_types() == [("RESERVE", 1)]


def test_finalize_success_settles_only_an_archived_result(wallet_db: str) -> None:
    seed_task(wallet_db)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        reserve_internal_billing(
            conn,
            user_id="user_1",
            task_id="task_1",
            billing_round=1,
        )
    with pytest.raises(BillingInvariantError):
        with pg_transaction() as raw:
            conn = BusinessConnection.postgres(raw)
            finalize_internal_billing(conn, task_id="task_1", outcome="success")
    assert wallet_state() == (1, 1)
    assert transaction_types() == [("RESERVE", 1)]

    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        conn.execute(
            "INSERT INTO assets ("
            " id, project_id, kind, storage_uri, sha256, size_bytes, content_type, "
            " created_by_user_id"
            ") VALUES ('result_1', 'project_1', 'video', 'cos://bucket/result.mp4', "
            " 'sha', 12, 'video/mp4', 'user_1')"
        )
        conn.execute(
            "UPDATE generation_tasks "
            "SET status = 'SUCCEEDED', actual_output_seconds = 1, archive_status = "
            "'ARCHIVED', result_asset_id = 'result_1' "
            "WHERE id = 'task_1'"
        )
        first = finalize_internal_billing(conn, task_id="task_1", outcome="success")
        replay = finalize_internal_billing(conn, task_id="task_1", outcome="success")
    assert first.transaction_type == replay.transaction_type == "SETTLE"
    assert first.billing_round == replay.billing_round == 1
    assert wallet_state() == (1, 0)
    assert transaction_types() == [("RESERVE", 1), ("SETTLE", 1)]


def test_real_provider_result_must_be_archived_in_cos(wallet_db: str) -> None:
    seed_task(wallet_db)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        reserve_internal_billing(
            conn,
            user_id="user_1",
            task_id="task_1",
            billing_round=1,
        )
        conn.execute(
            "INSERT INTO assets ("
            " id, project_id, kind, storage_uri, sha256, size_bytes, content_type, "
            " created_by_user_id"
            ") VALUES ('result_local', 'project_1', 'video', 'local://results/task.mp4', "
            " 'sha', 12, 'video/mp4', 'user_1')"
        )
        conn.execute(
            "UPDATE generation_tasks "
            "SET provider = 'metaso', status = 'SUCCEEDED', archive_status = 'ARCHIVED', "
            "    result_asset_id = 'result_local' "
            "WHERE id = 'task_1'"
        )
    with pytest.raises(BillingInvariantError):
        with pg_transaction() as raw:
            conn = BusinessConnection.postgres(raw)
            finalize_internal_billing(conn, task_id="task_1", outcome="success")
    assert wallet_state() == (1, 1)
    assert transaction_types() == [("RESERVE", 1)]


@pytest.mark.parametrize("outcome", ["failed", "cancelled"])
def test_finalize_failure_or_cancellation_releases_credit_once(
    wallet_db: str,
    outcome: str,
) -> None:
    seed_task(wallet_db, available_credits=1)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        reserve_internal_billing(
            conn,
            user_id="user_1",
            task_id="task_1",
            billing_round=1,
        )
        conn.execute(
            "UPDATE generation_tasks SET status = %s WHERE id = 'task_1'",
            ("FAILED" if outcome == "failed" else "CANCELLED",),
        )
        first = finalize_internal_billing(conn, task_id="task_1", outcome=outcome)
        replay = finalize_internal_billing(conn, task_id="task_1", outcome=outcome)
    assert first.transaction_type == replay.transaction_type == "RELEASE"
    assert wallet_state() == (1, 0)
    # 同事务内先 RESERVE 后 RELEASE；ledger_sequence（迁移 063 触发器在 wallets 行锁下
    # nextval 赋值）给出权威因果序，不再依赖 TEXT created_at + type 字母序 tiebreak。
    assert transaction_types() == [("RESERVE", 1), ("RELEASE", 1)]


def test_dangling_reservation_sweep_releases_terminal_failure_once(wallet_db: str) -> None:
    seed_task(wallet_db, available_credits=1)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        reserve_internal_billing(
            conn,
            user_id="user_1",
            task_id="task_1",
            billing_round=1,
        )
        conn.execute("UPDATE generation_tasks SET status = 'FAILED' WHERE id = 'task_1'")
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        first = reconcile_dangling_billing_reservations(conn)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        replay = reconcile_dangling_billing_reservations(conn)
    assert first.scanned == first.released == 1
    assert first.settled == first.failed == 0
    assert replay.scanned == replay.released == replay.settled == replay.failed == 0
    assert wallet_state() == (1, 0)
    # RESERVE（事务 A）先于清扫的 RELEASE（事务 B）；ledger_sequence 权威因果序与
    # 跨事务时间序一致（旧 SQLite lane 靠 type 字母序 tiebreak，此处不再依赖）。
    assert transaction_types() == [("RESERVE", 1), ("RELEASE", 1)]


def test_dangling_reservation_sweep_settles_only_archived_success(wallet_db: str) -> None:
    seed_task(wallet_db)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        reserve_internal_billing(
            conn,
            user_id="user_1",
            task_id="task_1",
            billing_round=1,
        )
        conn.execute(
            "INSERT INTO assets ("
            " id, project_id, kind, storage_uri, sha256, size_bytes, content_type, "
            " created_by_user_id"
            ") VALUES ('result_1', 'project_1', 'video', 'cos://bucket/result.mp4', "
            " 'sha', 12, 'video/mp4', 'user_1')"
        )
        conn.execute(
            "UPDATE generation_tasks "
            "SET status = 'SUCCEEDED', actual_output_seconds = 1, archive_status = "
            "'ARCHIVED', result_asset_id = 'result_1' "
            "WHERE id = 'task_1'"
        )
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        result = reconcile_dangling_billing_reservations(conn)
    assert result.scanned == result.settled == 1
    assert result.released == result.failed == 0
    assert wallet_state() == (1, 0)
    assert transaction_types() == [("RESERVE", 1), ("SETTLE", 1)]


def test_dangling_reservation_sweep_isolates_poisoned_candidate(
    wallet_db: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_task(wallet_db, available_credits=2)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        conn.execute(
            "INSERT INTO generation_tasks ("
            " id, batch_id, generation_mode, provider, model, status"
            ") VALUES ('task_2', 'batch_1', 'I2V', 'fake_h3', 'MiniMax-H3', 'PENDING')"
        )
        reserve_internal_billing(conn, user_id="user_1", task_id="task_1", billing_round=1)
        reserve_internal_billing(conn, user_id="user_1", task_id="task_2", billing_round=1)
        conn.execute(
            "UPDATE generation_tasks SET status = 'FAILED' WHERE id IN ('task_1', 'task_2')"
        )

    original_finalize = internal_billing.finalize_internal_billing

    def poison_first_candidate(
        business_conn: BusinessConnection,
        *,
        task_id: str,
        outcome: internal_billing.BillingOutcome,
    ):
        result = original_finalize(
            business_conn,
            task_id=task_id,
            outcome=outcome,
        )
        if task_id == "task_1":
            raise BillingInvariantError("poisoned candidate")
        return result

    monkeypatch.setattr(internal_billing, "finalize_internal_billing", poison_first_candidate)
    # reconcile isolates each candidate in a SAVEPOINT, so the poisoned task_1
    # rolls back to its savepoint while task_2 still releases (real PG semantics).
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        result = reconcile_dangling_billing_reservations(conn)

    assert result.scanned == 2
    assert result.released == result.failed == 1
    assert result.settled == 0
    assert wallet_state() == (1, 1)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        terminal_rows = conn.execute(
            "SELECT task_id FROM wallet_transactions WHERE type = 'RELEASE' ORDER BY task_id"
        ).fetchall()
    assert [str(row[0]) for row in terminal_rows] == ["task_2"]


def test_released_task_can_reserve_a_new_billing_round(wallet_db: str) -> None:
    seed_task(wallet_db, available_credits=1)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        reserve_internal_billing(
            conn,
            user_id="user_1",
            task_id="task_1",
            billing_round=1,
        )
        conn.execute("UPDATE generation_tasks SET status = 'FAILED' WHERE id = 'task_1'")
        finalize_internal_billing(conn, task_id="task_1", outcome="failed")
        second_round = reserve_internal_billing(
            conn,
            user_id="user_1",
            task_id="task_1",
        )
    assert second_round == 2
    assert wallet_state() == (0, 1)
    # 同事务内因果序：预留(round1) → 释放(round1) → 新预留(round2)；ledger_sequence 权威给出。
    assert transaction_types() == [
        ("RESERVE", 1),
        ("RELEASE", 1),
        ("RESERVE", 2),
    ]


def test_historical_unbilled_task_is_a_noop(wallet_db: str) -> None:
    seed_task(wallet_db)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        conn.execute("UPDATE generation_tasks SET status = 'FAILED' WHERE id = 'task_1'")
        result = finalize_internal_billing(conn, task_id="task_1", outcome="failed")
    assert result.transaction_type is None
    assert result.billing_round is None
    assert wallet_state() == (2, 0)
    assert transaction_types() == []


def test_concurrent_task_reservations_cannot_overspend(wallet_db: str) -> None:
    seed_task(wallet_db, available_credits=1)
    with psycopg.connect(wallet_db, autocommit=True) as pg:
        pg.execute(
            "INSERT INTO generation_tasks "
            "(id, batch_id, generation_mode, provider, model, status) "
            "VALUES ('task_2', 'batch_1', 'I2V', 'fake_h3', 'MiniMax-H3', 'PENDING')"
        )

    barrier = threading.Barrier(2)
    results: list[str] = []
    result_lock = threading.Lock()

    def reserve(task_id: str) -> None:
        # Each thread reserves on its own pooled PG connection; the wallet row
        # lock serializes the two claims so exactly one wins the single credit.
        barrier.wait()
        try:
            with pg_transaction() as raw:
                conn = BusinessConnection.postgres(raw)
                reserve_internal_billing(
                    conn,
                    user_id="user_1",
                    task_id=task_id,
                    billing_round=1,
                )
            outcome = "reserved"
        except InsufficientCreditsError:
            outcome = "insufficient"
        with result_lock:
            results.append(outcome)

    threads = [
        threading.Thread(target=reserve, args=("task_1",)),
        threading.Thread(target=reserve, args=("task_2",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(results) == ["insufficient", "reserved"]
    # T2a 曾把以下两段钱包验证截进后一个测试（r3 评审 C2）：归还本测试——
    # 双连接竞争后恰一次预留，钱包 (0, 1)。
    assert wallet_state() == (0, 1)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        reserve_rows = conn.execute(
            "SELECT COUNT(*) FROM wallet_transactions WHERE type = 'RESERVE'"
        ).fetchone()
    assert reserve_rows is not None
    assert int(reserve_rows[0]) == 1


def test_portable_layer_maps_unique_violation_for_race_backstops(wallet_db: str) -> None:
    """T2a 契约：翻译层把唯一冲突统一抛 IntegrityConstraintError。

    它是 psycopg.IntegrityError 的子类但**不是** UniqueViolation 的子类，
    且携带 sqlstate/constraint_name——业务侧的幂等竞争兜底（充值订单号
    碰撞重试、批次并发回放、口播稿互斥）必须捕它；本测试把类型关系与
    属性载荷一次钉死，防止将来有人「改回」UniqueViolation 而兜底再次失活。
    """
    with psycopg.connect(wallet_db, autocommit=True) as raw:
        conn = BusinessConnection.postgres(raw)
        conn.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits) "
            "VALUES (%s, true, 3) ON CONFLICT (service) DO UPDATE SET unit_credits = 3",
            ("contract-tariff-t2a",),
        )
        with pytest.raises(IntegrityConstraintError) as exc_info:
            conn.execute(
                "INSERT INTO billing_tariffs(service,enabled,unit_credits) VALUES (%s, true, 3)",
                ("contract-tariff-t2a",),
            )
    assert isinstance(exc_info.value, psycopg.IntegrityError)
    assert not isinstance(exc_info.value, psycopg.errors.UniqueViolation)
    assert exc_info.value.sqlstate == "23505"
    assert "billing_tariffs_pkey" in str(exc_info.value.constraint_name)


def test_unique_conflict_discriminator_gates_non_target_constraints() -> None:
    """C1 鉴别闸（r3 评审）：非 23505 / 非目标约束 / 缺约束名都不按竞争处理。"""
    from app.db_portable import is_unique_conflict_on

    def make(sqlstate: str | None, name: str | None) -> IntegrityConstraintError:
        return IntegrityConstraintError("boom", sqlstate=sqlstate, constraint_name=name)

    target = "uq_generation_batches_user_project_key"
    assert is_unique_conflict_on(make("23505", target), target)
    # CHECK 违反（23514）、其他唯一约束、缺约束名：一律不按竞争映射。
    assert not is_unique_conflict_on(make("23514", "ck_something"), target)
    assert not is_unique_conflict_on(make("23505", "some_other_unique"), target)
    assert not is_unique_conflict_on(make("23505", None), target)


# ---------------------------------------------------------------------------
# C3：真库双连接竞争——鉴别闸与账务原子性
# ---------------------------------------------------------------------------


def test_race_backstop_constraint_names_exist_in_schema(wallet_db: str) -> None:
    """C1 应用点（r3 复审）：兜底约束名绑表核实且确为唯一约束。

    约束名写错（拼写/漂移）会让鉴别闸永远不命中——兜底退化为「非目标异常
    原样冒出」，并发竞争从 409/回放/重试退化为 500。本测试按「表 + 名 +
    唯一性」三重绑定查询；recharge_orders 的真实约束名
    recharge_orders_merchant_order_no_key 即由本测试首次核实（旧注释里的
    ..._order_key 是错的，str(exc) 文本匹配侥幸生效）。
    """
    from app.db_pg import pg_transaction

    expected = (
        ("generation_batches", "uq_generation_batches_user_project_key"),
        ("generation_batches", "uq_generation_batches_independent_idempotency"),
        ("script_rewrite_tasks", "uq_script_rewrite_tasks_active_project"),
        ("billing_reconciliation_items", "billing_reconciliation_active_operation"),
        ("billing_reconciliation_items", "billing_reconciliation_legacy_key"),
        ("recharge_orders", "recharge_orders_merchant_order_no_key"),
    )
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        for table, name in expected:
            # 唯一性必须经 pg_index 验证（r3 评审：pg_indexes 分支 + OR 约束
            # 分支，普通同名索引也能混过）。
            as_unique_index = conn.execute(
                "SELECT 1 FROM pg_index ix "
                "JOIN pg_class ic ON ic.oid = ix.indexrelid "
                "WHERE ix.indrelid = %s::regclass AND ic.relname = %s "
                "AND ix.indisunique AND ix.indisvalid",
                (table, name),
            ).fetchone()
            as_constraint = conn.execute(
                "SELECT 1 FROM pg_constraint WHERE conrelid = %s::regclass "
                "AND conname = %s AND contype = 'u'",
                (table, name),
            ).fetchone()
            assert as_unique_index is not None or as_constraint is not None, (
                f"race backstop unique constraint missing on {table}: {name}"
            )


def test_idempotency_race_loser_rolls_back_without_poisoning_winner(wallet_db: str) -> None:
    """C3（r3 复审要求）：双连接同幂等键真并发——恰一个赢家提交，输家
    目标约束拒绝，账务恰好一次预留、零双扣。两笔写都不预提交，靠屏障
    同时进场争抢同一唯一索引。"""
    seed_task(wallet_db, available_credits=2)
    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    lock = threading.Lock()

    def contender(batch_id: str, request_hash: str) -> None:
        barrier.wait()
        try:
            with pg_transaction() as raw:
                conn = BusinessConnection.postgres(raw)
                conn.execute(
                    "INSERT INTO generation_batches "
                    "(id, project_id, created_by_user_id, idempotency_key, "
                    " request_hash, request_snapshot_json, creation_kind, status) "
                    "VALUES (%s, NULL, 'user_1', 'race-key', %s, '{}', 'independent', 'QUEUED')",
                    (batch_id, request_hash),
                )
                # 与批次写同事务的账务操作：赢家应完整提交，输家整体回滚。
                reserve_internal_billing(
                    conn,
                    user_id="user_1",
                    task_id="task_1",
                    billing_round=1,
                )
            with lock:
                outcomes.append("committed:" + batch_id)
        except IntegrityConstraintError as exc:
            with lock:
                outcomes.append("rejected:" + str(exc.constraint_name))

    threads = [
        threading.Thread(target=contender, args=("race-a", "hash-a")),
        threading.Thread(target=contender, args=("race-b", "hash-b")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    winners = [item for item in outcomes if item.startswith("committed:")]
    rejected = [item for item in outcomes if item.startswith("rejected:")]
    assert len(winners) == 1 and len(rejected) == 1
    # NULL project 场景命中的是 075 部分唯一索引。
    assert rejected[0] == "rejected:uq_generation_batches_independent_idempotency"
    # 赢家事务完整提交：批次恰 1 行、恰一次预留、钱包 (1, 1)；输家零残留。
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        batch_rows = conn.execute(
            "SELECT COUNT(*) FROM generation_batches WHERE idempotency_key = 'race-key'"
        ).fetchone()
        reserve_rows = conn.execute(
            "SELECT COUNT(*) FROM wallet_transactions WHERE type = 'RESERVE'"
        ).fetchone()
    assert batch_rows is not None and int(batch_rows[0]) == 1
    assert reserve_rows is not None and int(reserve_rows[0]) == 1
    assert wallet_state() == (1, 1)
