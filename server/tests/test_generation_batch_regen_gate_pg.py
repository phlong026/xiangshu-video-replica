"""R0 真库回滚验证（深审 2026-10-31 唯一 P0 的收尾条件）。

编排层断言（409 / 不提交 / 回滚）由假连接用例承担（``test_quote_admission.py``
的 ``write_rowcount`` 用例）；本套件在真实 PostgreSQL 上验证批级重生成写序列
的数据库语义——Mimosa 候选扫描误报测试替身 ``execute`` 重载之后选定的真库方案：

- 批级流程的写序列：新批次 INSERT → 每源任务「替换任务 INSERT + CAS supersede
  （``WHERE superseded_by_task_id IS NULL``，与任务级逐字同构）」；
- 第二个源任务被并发赢家抢先 supersede 时，其 CAS 在 READ COMMITTED 下返回
  ``rowcount=0``，流程按 409 语义整单回滚；
- 回滚后：新批次 / 替换任务不落库，任务 1 的 supersede 一并不留——多任务
  原子性在真库成立；并发赢家的替换关系正常持久。

需要 PG 夹具（``scripts/pg-fixture.sh start``）；夹具不可达时按 kit 约定
显式跳过，跳过不计入验收证据。
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Literal

import psycopg
import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from pg_test_kit import (
    create_test_database,
    drop_test_database,
    require_pg_or_explicit_skip,
    upgrade_test_database_to_head,
)

from app import generation
from app.auth import CurrentUser
from app.db_portable import BusinessConnection
from app.internal_billing import finalize_internal_billing

R0_DB_NAME = "r0_batch_regen_gate_test"

# 与 app/generation.py 批级/任务级流程逐字同构的三类写（占位符参数化）。
_INSERT_BATCH = """
    INSERT INTO generation_batches (
        id, project_id, created_by_user_id, idempotency_key,
        request_hash, request_snapshot_json, creation_kind, status,
        source_batch_id, source_task_id, generation_reason
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s, 'QUEUED', %s, NULL, %s)
"""
_INSERT_REPLACEMENT = """
    INSERT INTO generation_tasks (
        id, batch_id, generation_mode, provider, model,
        status, archive_status, quality_status,
        prompt_version_id, prompt_snapshot_json, next_poll_at,
        estimated_cost, retry_of_task_id, retry_reason,
        retry_requested_by_user_id, retry_requested_at, billed_seconds
    )
    VALUES (%s, %s, %s, %s, %s, 'PENDING', 'PENDING', 'PENDING',
            %s, %s, CURRENT_TIMESTAMP, %s, %s, %s, %s, CURRENT_TIMESTAMP, %s)
"""
_CAS_SUPERSEDE = """
    UPDATE generation_tasks
    SET superseded_by_task_id = %s, superseded_at = CURRENT_TIMESTAMP,
        updated_at = CURRENT_TIMESTAMP
    WHERE id = %s AND superseded_by_task_id IS NULL
"""


@pytest.fixture(scope="module")
def gate_dsn() -> Iterator[str]:
    require_pg_or_explicit_skip()
    dsn = create_test_database(R0_DB_NAME)
    upgrade_test_database_to_head(dsn)
    try:
        yield dsn
    finally:
        drop_test_database(R0_DB_NAME)


def _seed_source(dsn: str) -> None:
    """种子：一个用户 + 源批次 + 两个未被替代的源任务。"""
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO users (id, username, display_name, role) VALUES "
            "(%s, %s, %s, %s) ON CONFLICT (id) DO NOTHING",
            ("r0-user", "r0-user", "R0 Gate User", "customer"),
        )
        conn.execute(
            _INSERT_BATCH,
            (
                "source-batch",
                None,
                "r0-user",
                "seed-source-batch-key",
                "seed-source-batch-hash",
                '{"quantity": 2, "resolution": "768P"}',
                "replica",
                None,
                "回归",
            ),
        )
        for task_id in ("r0-task-1", "r0-task-2"):
            conn.execute(
                "INSERT INTO generation_tasks (id, batch_id, provider, model) "
                "VALUES (%s, 'source-batch', 'fake_h3', 'test-model') "
                "ON CONFLICT (id) DO NOTHING",
                (task_id,),
            )


def test_cas_conflict_rolls_back_whole_write_sequence(gate_dsn: str) -> None:
    _seed_source(gate_dsn)

    # 批级流程事务：新批次 -> 任务 1 的替换+CAS（成功）-> 任务 2 的 CAS（冲突）。
    with psycopg.connect(gate_dsn) as flow:
        flow.execute(
            _INSERT_BATCH,
            (
                "new-batch",
                None,
                "r0-user",
                "racing-key",
                "racing-hash",
                '{"quantity": 2, "resolution": "768P"}',
                "replica",
                "source-batch",
                "回归",
            ),
        )
        flow.execute(
            _INSERT_REPLACEMENT,
            (
                "replacement-1",
                "new-batch",
                "I2V",
                "fake_h3",
                "test-model",
                None,
                '{"resolution": "768P", "output_duration_seconds": 8}',
                8,
                "r0-task-1",
                "回归",
                "r0-user",
                8,
            ),
        )
        assert flow.execute(_CAS_SUPERSEDE, ("replacement-1", "r0-task-1")).rowcount == 1

        # 并发赢家在流程事务外抢先 supersede 任务 2（模拟真实竞争窗口）。
        with psycopg.connect(gate_dsn, autocommit=True) as winner:
            assert winner.execute(_CAS_SUPERSEDE, ("winner-replacement", "r0-task-2")).rowcount == 1

        # 流程事务内的任务 2 CAS 必须看到已替代行：READ COMMITTED 下逐语句
        # 取新快照，superseded_by_task_id 空值条件不再命中。
        assert flow.execute(_CAS_SUPERSEDE, ("replacement-2", "r0-task-2")).rowcount == 0
        flow.rollback()

    # 整单回滚：新批次 / 替换任务 / 任务 1 的 supersede 全部不落库；
    # 并发赢家的替换关系正常持久。
    with psycopg.connect(gate_dsn, autocommit=True) as verify:
        assert verify.execute(
            "SELECT count(*) FROM generation_batches WHERE id = 'new-batch'"
        ).fetchone() == (0,)
        assert verify.execute(
            "SELECT count(*) FROM generation_tasks WHERE id = 'replacement-1'"
        ).fetchone() == (0,)
        row = verify.execute(
            "SELECT superseded_by_task_id FROM generation_tasks WHERE id = 'r0-task-1'"
        ).fetchone()
        assert row is not None and row[0] is None
        row = verify.execute(
            "SELECT superseded_by_task_id FROM generation_tasks WHERE id = 'r0-task-2'"
        ).fetchone()
        assert row is not None and row[0] == "winner-replacement"


Kind = Literal["batch", "task"]
OWNER = CurrentUser("paid-owner", "paid-owner", "客户", "customer")
ADMIN = CurrentUser("paid-admin", "paid-admin", "管理员", "admin")


def seed_paid_account(conn: psycopg.Connection, credits: int) -> None:
    conn.execute("""
        INSERT INTO users (id,username,display_name,role) VALUES
            ('paid-owner','paid-owner','客户','customer'),
            ('paid-admin','paid-admin','管理员','admin'),
            ('paid-other','paid-other','其他客户','customer');
        INSERT INTO projects (id,owner_user_id,name) VALUES ('paid-project','paid-owner','项目');
        INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen)
            VALUES ('video_768p',true,1,3);
    """)
    conn.execute(
        "INSERT INTO wallets (user_id,available_credits,reserved_credits) "
        "VALUES ('paid-owner',%s,0)",
        (credits,),
    )


def seed_paid_source(
    conn: psycopg.Connection, batch_id: str, *, project_id: str | None = "paid-project"
) -> None:
    snapshot = {"resolution": "768P", "output_duration_seconds": 8, "quantity": 2}
    conn.execute(
        "INSERT INTO generation_batches (id,project_id,created_by_user_id,idempotency_key,"
        "request_hash,request_snapshot_json,creation_kind,status) "
        "VALUES (%s,%s,'paid-owner',%s,'source',%s,'independent','FAILED')",
        (batch_id, project_id, batch_id, json.dumps(snapshot)),
    )
    for index in (1, 2):
        task_id = f"{batch_id}-{index}"
        conn.execute(
            "INSERT INTO generation_tasks (id,batch_id,generation_mode,provider,model,"
            "status,provider_task_id,prompt_snapshot_json) "
            "VALUES (%s,%s,'I2V','fake_h3','test-model','FAILED',%s,%s)",
            (task_id, batch_id, task_id, json.dumps({**snapshot, "prompt_text": task_id})),
        )


def paid_request(
    conn: BusinessConnection, kind: Kind, batch_id: str, actor: CurrentUser
) -> generation.PaidRegenerationRequest:
    quote = generation.generation_regeneration_price_quote(
        conn,
        actor=actor,
        source_kind=kind,
        source_id=batch_id if kind == "batch" else f"{batch_id}-1",
    )
    assert quote.max_credits == (16 if kind == "batch" else 8)
    return generation.PaidRegenerationRequest(
        idempotency_key=f"paid-{batch_id}",
        generation_reason="重新生成",
        estimated_cost_snapshot=9.5,
        quote_token=quote.quote_token,
        max_credits=quote.max_credits,
    )


def submit_paid(
    conn: BusinessConnection,
    kind: Kind,
    batch_id: str,
    actor: CurrentUser,
    request: generation.PaidRegenerationRequest,
) -> generation.BatchResult:
    if kind == "batch":
        return generation.regenerate_generation_batch(
            conn, batch_id=batch_id, actor=actor, request=request
        )
    return generation.regenerate_generation_task(
        conn, task_id=f"{batch_id}-1", actor=actor, request=request
    )


@pytest.fixture
def paid_dsn(gate_dsn: str, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("VIDEO_REPLICA_SETTINGS_KEY", Fernet.generate_key().decode())
    with psycopg.connect(gate_dsn, connect_timeout=5) as raw:
        raw.execute("SET LOCAL session_replication_role = replica")
        raw.execute(
            "TRUNCATE users,projects,wallets,wallet_transactions,billing_operations,"
            "generation_batches,generation_tasks,audit_logs,user_queue_cursors,"
            "billing_tariffs CASCADE"
        )
        raw.execute("SET LOCAL session_replication_role = DEFAULT")
        seed_paid_account(raw, 100)
    return gate_dsn


@pytest.mark.parametrize("kind", ["batch", "task"])
@pytest.mark.parametrize(("project_id", "actor"), [("paid-project", ADMIN), (None, OWNER)])
def test_paid_regeneration_persists_once_and_settles(
    paid_dsn: str, kind: Kind, project_id: str | None, actor: CurrentUser
) -> None:
    quantity = 2 if kind == "batch" else 1
    with psycopg.connect(paid_dsn) as raw:
        seed_paid_source(raw, "source", project_id=project_id)
        conn = BusinessConnection.postgres(raw)
        request = paid_request(conn, kind, "source", actor)
        result = submit_paid(conn, kind, "source", actor, request)
    assert result.quantity == quantity
    assert result.source_batch_id == "source"
    assert result.source_task_id == (None if kind == "batch" else "source-1")
    assert result.creation_kind == ("independent" if kind == "batch" else "replica")
    with psycopg.connect(paid_dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        replay = request.model_copy(update={"quote_token": None, "max_credits": None})
        assert submit_paid(conn, kind, "source", actor, replay) == result
    for changed, code in [
        (request.model_copy(update={"generation_reason": "另一原因"}), "IDEMPOTENCY_CONFLICT"),
        (
            request.model_copy(update={"idempotency_key": "another"}),
            "SOURCE_TASK_ALREADY_SUPERSEDED",
        ),
    ]:
        with pytest.raises(HTTPException) as exc, psycopg.connect(paid_dsn) as raw:
            submit_paid(BusinessConnection.postgres(raw), kind, "source", actor, changed)
        assert isinstance(exc.value.detail, dict)
        assert (exc.value.status_code, exc.value.detail["code"]) == (409, code)
    with psycopg.connect(paid_dsn) as raw:
        assert raw.execute("SELECT available_credits,reserved_credits FROM wallets").fetchone() == (
            100 - 8 * quantity,
            8 * quantity,
        )
        assert raw.execute("SELECT count(*) FROM generation_batches").fetchone() == (2,)
        assert raw.execute("SELECT user_id FROM user_queue_cursors").fetchall() == [(OWNER.id,)]
        assert (
            raw.execute(
                "SELECT type,available_delta,reserved_delta FROM wallet_transactions"
            ).fetchall()
            == [("RESERVE", -8, 8)] * quantity
        )
        audit = raw.execute(
            "SELECT actor_user_id,action,entity_type,entity_id,metadata_json FROM audit_logs"
        ).fetchone()
        assert audit is not None
        assert audit[:4] == (
            actor.id,
            f"generation_{kind}.regenerate",
            f"generation_{kind}",
            result.id if kind == "batch" else result.tasks[0].id,
        )
        metadata = json.loads(audit[4])
        assert metadata["billed_user_id"] == OWNER.id
        assert metadata["requested_by_user_id"] == actor.id
        assert metadata["source_batch_id"] == "source"
        if kind == "batch":
            assert metadata["source_task_ids"] == ["source-1", "source-2"]
            assert metadata["quantity"] == 2
        else:
            assert metadata["source_task_id"] == "source-1"
            assert metadata["replacement_batch_id"] == result.id
        rows = raw.execute(
            """
            SELECT source.id,task.id,task.prompt_snapshot_json=source.prompt_snapshot_json,
                   task.estimated_cost,task.retry_requested_by_user_id,task.billed_seconds,
                   task.cost_unit_price_fen_snapshot,op.user_id,op.reserved_credits,
                   op.pricing_snapshot_json
            FROM generation_tasks source
            JOIN generation_tasks task ON source.superseded_by_task_id=task.id
                AND task.retry_of_task_id=source.id
            JOIN billing_operations op ON op.source_id=task.id
            WHERE task.batch_id=%s ORDER BY source.id
        """,
            (result.id,),
        ).fetchall()
        assert len(rows) == quantity
        replacements = {task.retry_of_task_id: task.id for task in result.tasks}
        for index, row in enumerate(rows):
            assert row[:9] == (
                f"source-{index + 1}",
                replacements[row[0]],
                True,
                9.5 / quantity,
                actor.id,
                8,
                3,
                OWNER.id,
                8,
            )
            price = json.loads(row[9])
            assert price["quote_wallet_owner_id"] == OWNER.id
            assert price["quote_max_credits"] == 8 * quantity
            assert price["quote_quantity"] == quantity
        raw.execute("UPDATE billing_tariffs SET unit_credits=5 WHERE service='video_768p'")
        for task in result.tasks:
            raw.execute(
                "UPDATE generation_tasks SET status='SUCCEEDED',archive_status='DIRECT',"
                "provider_result_url='fake://result',actual_output_seconds=6 WHERE id=%s",
                (task.id,),
            )
            for _ in range(2):
                finalize_internal_billing(
                    BusinessConnection.postgres(raw), task_id=task.id, outcome="success"
                )
    with psycopg.connect(paid_dsn) as raw:
        assert raw.execute("SELECT available_credits,reserved_credits FROM wallets").fetchone() == (
            100 - 6 * quantity,
            0,
        )
        assert (
            raw.execute("SELECT state,charged_credits FROM billing_operations").fetchall()
            == [("SUCCEEDED", 6)] * quantity
        )
        assert raw.execute(
            "SELECT type,count(*) FROM wallet_transactions GROUP BY type ORDER BY type"
        ).fetchall() == [("RELEASE", quantity), ("RESERVE", quantity), ("SETTLE", quantity)]


@pytest.mark.parametrize("kind", ["batch", "task"])
@pytest.mark.parametrize(
    ("project_id", "code"), [("paid-project", "PROJECT_NOT_FOUND"), (None, "BATCH_NOT_FOUND")]
)
def test_paid_regeneration_rejects_foreign_customer(
    paid_dsn: str, kind: Kind, project_id: str | None, code: str
) -> None:
    with psycopg.connect(paid_dsn) as raw:
        seed_paid_source(raw, "source", project_id=project_id)
        request = paid_request(BusinessConnection.postgres(raw), kind, "source", OWNER)
    other = CurrentUser("paid-other", "paid-other", "其他客户", "customer")
    with pytest.raises(HTTPException) as exc, psycopg.connect(paid_dsn) as raw:
        submit_paid(BusinessConnection.postgres(raw), kind, "source", other, request)
    assert isinstance(exc.value.detail, dict)
    assert (exc.value.status_code, exc.value.detail["code"]) == (404, code)
    with psycopg.connect(paid_dsn) as raw:
        assert raw.execute("SELECT available_credits,reserved_credits FROM wallets").fetchone() == (
            100,
            0,
        )
        assert raw.execute("SELECT count(*) FROM billing_operations").fetchone() == (0,)


@pytest.mark.parametrize("kind", ["batch", "task"])
def test_paid_regeneration_insufficient_credit_rolls_back(paid_dsn: str, kind: Kind) -> None:
    credits = 8 if kind == "batch" else 7
    with psycopg.connect(paid_dsn) as raw:
        raw.execute("UPDATE wallets SET available_credits=%s", (credits,))
        seed_paid_source(raw, "source")
        request = paid_request(BusinessConnection.postgres(raw), kind, "source", OWNER)
    with pytest.raises(HTTPException) as exc, psycopg.connect(paid_dsn) as raw:
        submit_paid(BusinessConnection.postgres(raw), kind, "source", OWNER, request)
    assert isinstance(exc.value.detail, dict)
    assert (exc.value.status_code, exc.value.detail["code"]) == (402, "INSUFFICIENT_CREDITS")
    with psycopg.connect(paid_dsn) as raw:
        assert raw.execute("SELECT available_credits,reserved_credits FROM wallets").fetchone() == (
            credits,
            0,
        )
        assert raw.execute("SELECT count(*) FROM generation_batches").fetchone() == (1,)
        assert raw.execute("SELECT superseded_by_task_id FROM generation_tasks").fetchall() == [
            (None,),
            (None,),
        ]
        assert raw.execute("SELECT count(*) FROM billing_operations").fetchone() == (0,)
        assert raw.execute("SELECT count(*) FROM wallet_transactions").fetchone() == (0,)
        assert raw.execute("SELECT count(*) FROM audit_logs").fetchone() == (0,)
