"""管理端「放弃并释放」入口（POST /api/control/generation-records/{id}/abandon）。

针对没有任何服务商回执、也无法再对账的
``SUBMISSION_UNCERTAIN`` 僵尸任务：管理员确认放弃 → 任务 CANCELLED、
预占全额释放、公平队列槽归还、批次状态收口、审计留痕。有回执的任务必须
走对账（reconcile），这里一律拒绝。
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any

os.environ.setdefault(
    "VIDEO_REPLICA_ADMIN_SESSION_HMAC_KEY",
    "test-key-for-admin-generation-abandon-tests-minimum-48-by",
)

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

from app.admin_auth_routes import AdminActor, get_admin_writer
from app.admin_generation_routes import router as admin_generation_router
from app.db_pg import DATABASE_URL_ENV, close_pg_pool

ABANDON_DB_NAME = "admin_generation_abandon_test"
ABANDON_URL = "/api/control/generation-records/{task}/abandon"

_RESET_TABLES = (
    "audit_logs, generation_tasks, generation_batches, billing_operations, "
    "wallet_transactions, wallets, projects, users, user_queue_cursors, "
    "generation_task_operations, recharge_orders"
)


def _dsn() -> str:
    return os.environ.get(
        "TEST_POSTGRESQL_URL", "postgresql://testuser:testpass@localhost:5433/customer_v3_test"
    )


@pytest.fixture(scope="module")
def abandon_dsn() -> Iterator[str]:
    require_pg_or_explicit_skip(_dsn())
    dsn = create_test_database(ABANDON_DB_NAME)
    upgrade_test_database_to_head(dsn)
    try:
        yield dsn
    finally:
        drop_test_database(ABANDON_DB_NAME)


def _reset(dsn: str) -> None:
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        # Append-only audit triggers refuse TRUNCATE; the T19 fixture precedent
        # bypasses triggers for the isolated fixture database only.
        conn.execute("SET session_replication_role = replica")
        conn.execute(f"TRUNCATE {_RESET_TABLES} CASCADE")
        conn.execute("SET session_replication_role = DEFAULT")
        conn.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits) VALUES "
            "('video_768p',true,1),('video_768p_long',true,1),('video_2k',true,1)"
        )
        conn.execute(
            "INSERT INTO users (id, username, display_name, role) VALUES "
            "('u-owner', 'u-owner', 'Owner', 'user'), "
            "('admin_u', 'admin_u', 'Admin', 'admin')"
        )
        conn.execute(
            "INSERT INTO projects (id, name, owner_user_id) VALUES ('p-1', 'P', 'u-owner')"
        )
        conn.execute(
            "INSERT INTO generation_batches ("
            " id, project_id, created_by_user_id, idempotency_key, request_hash,"
            " request_snapshot_json, status"
            ") VALUES ('b-1', 'p-1', 'u-owner', 'ik-b1', 'rh-b1', '{}', 'NEEDS_ATTENTION')"
        )
        conn.execute(
            "INSERT INTO wallets (user_id, available_credits, reserved_credits)"
            " VALUES ('u-owner', 100, 0)"
        )
        conn.execute(
            "INSERT INTO user_queue_cursors (user_id, running_tasks_count) VALUES ('u-owner', 1)"
        )


@pytest.fixture()
def api(abandon_dsn: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    close_pg_pool()
    monkeypatch.setenv(DATABASE_URL_ENV, abandon_dsn)
    monkeypatch.setenv("VIDEO_REPLICA_SETTINGS_KEY", Fernet.generate_key().decode())
    _reset(abandon_dsn)
    app = FastAPI()
    app.include_router(admin_generation_router)
    admin_actor = AdminActor(
        user_id="admin_u",
        username="admin_u",
        display_name="Admin",
        role="admin",
        is_super_admin=False,
        auth_method="password",
        session_id="sess-1",
        session_expires_at="2030-01-01T00:00:00Z",
        last_activity_at="2030-01-01T00:00:00Z",
    )
    app.dependency_overrides[get_admin_writer] = lambda: admin_actor
    with TestClient(app) as test_client:
        yield test_client
    close_pg_pool()


def _seed_uncertain(
    dsn: str,
    task_id: str,
    *,
    with_provider_id: bool,
    units: int = 2,
    service: str = "video_768p",
    user_id: str = "u-owner",
) -> None:
    """插入一条 SUBMISSION_UNCERTAIN 任务并按真实路径预占费用。"""
    import psycopg

    from app.db_portable import BusinessConnection
    from app.usage_billing import accept_operation

    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        conn.execute(
            "INSERT INTO generation_tasks ("
            " id, batch_id, generation_mode, provider, model, status, archive_status,"
            " quality_status, provider_task_id"
            ") VALUES (%s, 'b-1', 'I2V', 'metaso', 'MiniMax-H3', 'SUBMISSION_UNCERTAIN',"
            " 'PENDING', 'PENDING', %s)",
            (task_id, "vendor-task-1" if with_provider_id else None),
        )
        accept_operation(
            conn,
            user_id=user_id,
            service=service,
            source_id=task_id,
            units=units,
        )
        raw.commit()


def _wallet(dsn: str) -> tuple[int, int]:
    import psycopg

    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT available_credits, reserved_credits FROM wallets WHERE user_id = 'u-owner'"
        ).fetchone()
    assert row is not None
    return int(row[0]), int(row[1])


def _task(dsn: str, task_id: str) -> dict[str, Any]:
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        row = conn.execute(
            "SELECT status, error_code, error_message_redacted FROM generation_tasks WHERE id = %s",
            (task_id,),
        ).fetchone()
    assert row is not None
    return row


def _batch_status(dsn: str) -> str:
    import psycopg

    with psycopg.connect(dsn) as conn:
        row = conn.execute("SELECT status FROM generation_batches WHERE id = 'b-1'").fetchone()
    assert row is not None
    return str(row[0])


def _queue_slot(dsn: str) -> int:
    import psycopg

    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT running_tasks_count FROM user_queue_cursors WHERE user_id = 'u-owner'"
        ).fetchone()
    assert row is not None
    return int(row[0])


def _abandon(client: TestClient, task_id: str, **overrides: Any) -> Any:
    headers = {"Idempotency-Key": f"abandon-{task_id}"}
    body: dict[str, Any] = {"confirm": True, "reason": "客户报障：生成结果未知，放弃并退费"}
    body.update(overrides)
    if body.get("_drop_reason"):
        body.pop("reason")
        body.pop("_drop_reason")
    return client.post(ABANDON_URL.format(task=task_id), headers=headers, json=body)


def test_abandon_releases_uncertain_task_without_receipt(api: TestClient, abandon_dsn: str) -> None:
    _seed_uncertain(abandon_dsn, "t-abandon", with_provider_id=False)

    response = _abandon(api, "t-abandon")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "CANCELLED"
    assert payload["released_credits"] == 2
    assert payload["batch_status"] == "CANCELLED"
    task = _task(abandon_dsn, "t-abandon")
    assert task["status"] == "CANCELLED"
    assert task["error_code"] == "GENERATION_TASK_ABANDONED"
    # 预占全额释放：钱包回到预占前，保留位清零。
    assert _wallet(abandon_dsn) == (100, 0)
    assert _batch_status(abandon_dsn) == "CANCELLED"
    assert _queue_slot(abandon_dsn) == 0
    import psycopg

    with psycopg.connect(abandon_dsn) as conn:
        operation = conn.execute(
            "SELECT state, actual_units FROM billing_operations WHERE source_id = 't-abandon'"
        ).fetchone()
        audit = conn.execute(
            "SELECT count(*) FROM audit_logs WHERE action = 'generation_task.abandon'"
            " AND entity_id = 't-abandon'"
        ).fetchone()
    assert operation is not None and operation[0] == "FAILED" and int(operation[1]) == 0
    assert audit is not None and int(audit[0]) == 1


def test_abandon_reports_released_credits_for_long_tier(api: TestClient, abandon_dsn: str) -> None:
    """16–30 秒的任务走 video_768p_long 长档科目，释放金额不能报成 0."""
    _seed_uncertain(
        abandon_dsn, "t-long", with_provider_id=False, units=3, service="video_768p_long"
    )

    response = _abandon(api, "t-long")

    assert response.status_code == 200, response.text
    assert response.json()["released_credits"] == 3
    assert _wallet(abandon_dsn) == (100, 0)
    import psycopg

    with psycopg.connect(abandon_dsn) as conn:
        audit = conn.execute(
            "SELECT metadata_json FROM audit_logs WHERE action = 'generation_task.abandon'"
            " AND entity_id = 't-long'"
        ).fetchone()
    assert audit is not None and '"released_credits": 3' in str(audit[0])


def test_abandon_and_batch_credits_exclude_other_actors_with_same_source(
    api: TestClient, abandon_dsn: str
) -> None:
    import psycopg

    from app.db_portable import BusinessConnection
    from app.generation import batch_tasks_and_credits
    from app.usage_billing import accept_operation, finish_operation

    with psycopg.connect(abandon_dsn) as raw:
        raw.execute(
            "INSERT INTO users (id,username,display_name,role) VALUES ('other','other','O','user')"
        )
        raw.execute(
            "INSERT INTO wallets (user_id,available_credits,reserved_credits) "
            "VALUES ('other',100,0)"
        )
    _seed_uncertain(abandon_dsn, "t-shared", with_provider_id=False, units=9, user_id="other")
    with psycopg.connect(abandon_dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        foreign = raw.execute("SELECT id FROM billing_operations WHERE user_id='other'").fetchone()
        assert foreign is not None
        finish_operation(conn, operation_id=foreign[0], units=7, succeeded=True)
        accept_operation(
            conn, user_id="u-owner", service="video_768p_long", source_id="t-shared", units=3
        )
        from app.usage_billing import begin_source_attempt, complete_attempt

        attempt = begin_source_attempt(
            conn, "t-shared", user_id="u-owner", source_kind="video", service="quality_inspection"
        )
        assert attempt is not None
        complete_attempt(conn, attempt_id=attempt, usage=1)
        assert tuple(
            raw.execute(
                "SELECT o.user_id,o.service FROM billing_attempts a JOIN billing_operations o "
                "ON o.id=a.operation_id WHERE a.id=%s",
                (attempt,),
            ).fetchone()
        ) == ("u-owner", "video_768p_long")
    response = _abandon(api, "t-shared")
    assert response.status_code == 200, response.text
    assert _wallet(abandon_dsn) == (100, 0)
    with psycopg.connect(abandon_dsn) as raw:
        assert raw.execute(
            "SELECT available_credits,reserved_credits FROM wallets WHERE user_id='other'"
        ).fetchone() == (93, 0)
        totals = batch_tasks_and_credits(BusinessConnection.postgres(raw), ["b-1"])[1]["b-1"]
    assert (totals.charged_credits, totals.refunded_credits) == (0, 3)
    assert response.json()["released_credits"] == 3


def test_abandon_replays_original_response_for_same_idempotency_key(
    api: TestClient, abandon_dsn: str
) -> None:
    """响应丢失后重放同一请求：原样返回第一次的结果，不重复释放，也不报 409."""
    _seed_uncertain(abandon_dsn, "t-replay", with_provider_id=False)

    first = _abandon(api, "t-replay")
    assert first.status_code == 200, first.text

    replay = _abandon(api, "t-replay")

    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    assert _wallet(abandon_dsn) == (100, 0)
    import psycopg

    with psycopg.connect(abandon_dsn) as conn:
        audit = conn.execute(
            "SELECT count(*) FROM audit_logs WHERE action = 'generation_task.abandon'"
            " AND entity_id = 't-replay'"
        ).fetchone()
    assert audit is not None and int(audit[0]) == 1
    # 同一把钥匙换了理由：不是重放，如实报冲突。
    changed_reason = _abandon(api, "t-replay", reason="换个理由再试")
    assert changed_reason.status_code == 409, changed_reason.text
    assert changed_reason.json()["detail"]["code"] == "IDEMPOTENCY_CONFLICT"
    # 换一把钥匙再来是一次新的放弃：任务已收口，如实拒绝。
    other_key = api.post(
        ABANDON_URL.format(task="t-replay"),
        headers={"Idempotency-Key": "abandon-other"},
        json={"confirm": True, "reason": "客户报障：生成结果未知，放弃并退费"},
    )
    assert other_key.status_code == 409, other_key.text
    assert other_key.json()["detail"]["code"] == "TASK_NOT_ABANDONABLE"
    assert _wallet(abandon_dsn) == (100, 0)


def test_abandon_rejects_task_with_provider_receipt(api: TestClient, abandon_dsn: str) -> None:
    """有回执的任务必须走对账（reconcile），放弃入口一律拒绝。"""
    _seed_uncertain(abandon_dsn, "t-receipt", with_provider_id=True)

    response = _abandon(api, "t-receipt")

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "TASK_NOT_ABANDONABLE"
    assert _task(abandon_dsn, "t-receipt")["status"] == "SUBMISSION_UNCERTAIN"
    assert _wallet(abandon_dsn) == (98, 2)


def test_abandon_rejects_terminal_or_running_task(api: TestClient, abandon_dsn: str) -> None:
    import psycopg

    with psycopg.connect(abandon_dsn, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO generation_tasks (id, batch_id, generation_mode, provider, model,"
            " status, archive_status, quality_status)"
            " VALUES ('t-failed', 'b-1', 'I2V', 'metaso', 'MiniMax-H3', 'FAILED',"
            " 'PENDING', 'PENDING')"
        )

    response = _abandon(api, "t-failed")

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "TASK_NOT_ABANDONABLE"
    assert _task(abandon_dsn, "t-failed")["status"] == "FAILED"


def test_abandon_requires_write_contract(api: TestClient, abandon_dsn: str) -> None:
    _seed_uncertain(abandon_dsn, "t-contract", with_provider_id=False)

    missing_key = api.post(
        ABANDON_URL.format(task="t-contract"), json={"confirm": True, "reason": "r"}
    )
    assert missing_key.status_code == 400
    assert missing_key.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    missing_confirm = _abandon(api, "t-contract", confirm=False)
    assert missing_confirm.status_code == 400

    missing_reason = _abandon(api, "t-contract", **{"_drop_reason": True})
    assert missing_reason.status_code == 400

    assert _task(abandon_dsn, "t-contract")["status"] == "SUBMISSION_UNCERTAIN"
    assert _wallet(abandon_dsn) == (98, 2)
