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
from collections.abc import Callable, Iterator
from contextlib import contextmanager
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

from app import generation, generation_routes
from app.auth import CurrentUser
from app.customer_fence import BusinessDb
from app.db_portable import BusinessConnection
from app.internal_billing import finalize_internal_billing
from app.operation_costs import begin_operation_cost
from app.permissions import AuditedSecurityDenial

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
            "billing_tariffs,runtime_settings CASCADE"
        )
        raw.execute("SET LOCAL session_replication_role = DEFAULT")
        seed_paid_account(raw, 100)
    return gate_dsn


@pytest.mark.parametrize(
    ("route", "action", "empty_code"),
    [
        (generation_routes.retry_task, "retry", "RETRY_REQUEST_REQUIRED"),
        (generation_routes.regenerate_task, "regenerate", "PAID_REGENERATION_REQUEST_REQUIRED"),
        (
            generation_routes.confirm_task_not_charged,
            "confirm_not_charged",
            "CONFIRM_NOT_CHARGED_REQUEST_REQUIRED",
        ),
        (generation_routes.reconcile_uncertain_task, "reconcile", "RECONCILE_REQUEST_REQUIRED"),
    ],
)
def test_task_write_checks_before_empty_body(
    paid_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
    route: Callable[[str, BusinessDb], object],
    action: str,
    empty_code: str,
) -> None:
    db = BusinessDb(snapshot=None, authorization=None, dev_user_id=None)
    with psycopg.connect(paid_dsn) as raw:
        seed_paid_source(raw, "project")
        seed_paid_source(raw, "independent", project_id=None)
        conn = BusinessConnection.postgres(raw)

        @contextmanager
        def write(_: BusinessDb) -> Iterator[tuple[BusinessConnection, CurrentUser]]:
            yield conn, actor

        monkeypatch.setattr(BusinessDb, "write", write)
        auditor = CurrentUser("paid-other", "paid-other", "审计员", "auditor")
        actor = auditor
        with pytest.raises(HTTPException) as missing:
            route("missing", db)
        assert missing.value.status_code == 404
        assert isinstance(missing.value.detail, dict)
        assert missing.value.detail == {"code": "TASK_NOT_FOUND"}

        attempted = f"generation_task.{action}"
        for actor in (auditor, OWNER) if action == "confirm_not_charged" else (auditor,):
            with pytest.raises(AuditedSecurityDenial) as forbidden:
                route("project-1", db)
            assert forbidden.value.status_code == 403
            audit = forbidden.value.audit
            assert (audit.action, audit.entity_type, audit.entity_id) == (
                "security.role_denied",
                "generation_task",
                "project-1",
            )
            assert json.loads(audit.metadata_json)["attempted_action"] == attempted

        if action != "confirm_not_charged":
            actor = CurrentUser("paid-other", "paid-other", "其他客户", "customer")
            with pytest.raises(AuditedSecurityDenial) as denied:
                route("project-1", db)
            assert denied.value.status_code == 404
            assert denied.value.audit.action == "security.project_denied"
            assert json.loads(denied.value.audit.metadata_json)["attempted_action"] == attempted
            with pytest.raises(HTTPException) as foreign:
                route("independent-1", db)
            assert foreign.value.status_code == 404
            actor = OWNER
        else:
            actor = ADMIN

        for task in ("project-1", "independent-1"):
            with pytest.raises(HTTPException) as empty:
                route(task, db)
            assert isinstance(empty.value.detail, dict)
            assert (empty.value.status_code, empty.value.detail) == (422, {"code": empty_code})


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
        frozen = raw.execute(
            """
            SELECT t.prompt_snapshot_json = source.prompt_snapshot_json, t.billed_seconds,
                   t.cost_rate_subject_snapshot, t.cost_unit_price_fen_snapshot,
                   t.external_unit_price_fen_snapshot, t.cost_status,
                   t.retry_requested_by_user_id, t.retry_requested_at IS NOT NULL
            FROM generation_tasks t JOIN generation_tasks source ON t.retry_of_task_id = source.id
            WHERE t.batch_id = %s AND source.superseded_by_task_id = t.id
            """,
            (result.id,),
        ).fetchall()
        assert (
            frozen
            == [(True, 8, "video_generation_768p", 3, 0, "PENDING", actor.id, True)] * quantity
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


@pytest.mark.parametrize("kind", ["task", "batch"])
def test_paid_regeneration_rechecks_eligibility_when_replacing(paid_dsn: str, kind: Kind) -> None:
    with psycopg.connect(paid_dsn) as raw:
        seed_paid_source(raw, "source")
        request = paid_request(BusinessConnection.postgres(raw), kind, "source", OWNER)

    def race(sql: str) -> None:
        if "INSERT INTO generation_batches" in sql:
            # 模拟另一个事务在准入后、替换前将末条任务转入待对账。
            with psycopg.connect(paid_dsn, connect_timeout=5) as other:
                other.execute("SET LOCAL lock_timeout = '3s'")
                other.execute(
                    "UPDATE generation_tasks SET status='SUBMISSION_UNCERTAIN' WHERE id=%s",
                    ("source-2" if kind == "batch" else "source-1",),
                )

    with pytest.raises(HTTPException) as error, psycopg.connect(paid_dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        conn.set_trace_callback(race)
        submit_paid(conn, kind, "source", OWNER, request)
    assert error.value.status_code == 409
    assert error.value.detail["code"] == "MUST_RECONCILE_SUBMISSION"
    with psycopg.connect(paid_dsn) as raw:
        assert raw.execute("SELECT available_credits,reserved_credits FROM wallets").fetchone() == (
            100,
            0,
        )
        assert raw.execute(
            "SELECT count(*), count(superseded_by_task_id), "
            "count(*) FILTER (WHERE status='SUBMISSION_UNCERTAIN') FROM generation_tasks"
        ).fetchone() == (2, 0, 1)
        for table in ("billing_operations", "wallet_transactions", "audit_logs"):
            assert raw.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)  # noqa: S608


WORKER_FAILURES = {
    "settings": ("H3_SETTINGS_UNAVAILABLE", "视频生成服务配置不可用，请到技术配置检查后重试。"),
    "sign": ("FIRST_FRAME_URL_SIGN_FAILED", "First-frame download URL could not be signed."),
    "contract": (
        "PROVIDER_REQUEST_CONTRACT",
        "Generation parameters violate the provider contract.",
    ),
    "rejected": ("H3_SUBMISSION_REJECTED", "视频生成服务暂时不可用，本次未扣费，请稍后重试。"),
    "failed": ("H3_PROVIDER_FAILED", "视频生成服务返回失败：服务异常"),
}


def prepare_worker_failure(raw: psycopg.Connection, case: str, batch_id: str) -> dict[str, object]:
    conn = BusinessConnection.postgres(raw)
    seed_paid_source(raw, batch_id)
    request = paid_request(conn, "task", batch_id, OWNER)
    task = submit_paid(conn, "task", batch_id, OWNER, request).tasks[0]
    raw.execute(
        "UPDATE generation_tasks SET status=%s, provider_task_id=%s, attempt=1, "
        "submitted_at=now(), locked_by='worker', locked_until=now()+interval '1 minute' "
        "WHERE id=%s",
        (
            "RUNNING" if case == "failed" else "SUBMITTING",
            "provider-id" if case == "failed" else None,
            task.id,
        ),
    )
    raw.execute("UPDATE user_queue_cursors SET running_tasks_count=1 WHERE user_id=%s", (OWNER.id,))
    if case in {"rejected", "failed"}:
        begin_operation_cost(
            conn,
            source_type="generation_task",
            source_id=f"{task.id}:1",
            subject="video_generation_768p",
            generation_task_id=task.id,
        )
    return generation.load_worker_task(conn, task.id)


def fail_worker_task(conn: BusinessConnection, case: str, lease: dict[str, object]) -> None:
    if case == "settings":
        generation.mark_task_provider_settings_unavailable(conn, lease=lease)
    elif case == "sign":
        generation.mark_task_first_frame_url_sign_failed(conn, lease=lease)
    elif case == "contract":
        generation.mark_task_provider_request_contract_failed(conn, lease=lease)
    else:
        generation.mark_task_provider_failed(
            conn,
            lease=lease,
            provider_task_id="provider-id" if case == "failed" else None,
            provider_reason="服务异常",
            submission_rejected=case == "rejected",
        )


@pytest.mark.parametrize("case", WORKER_FAILURES)
def test_worker_failure_preserves_cost_billing_and_lease(paid_dsn: str, case: str) -> None:
    with psycopg.connect(paid_dsn) as raw:
        lease = prepare_worker_failure(raw, case, "source")
    for stale in ({"locked_by": "other"}, {"locked_until": "2000-01-01"}, {"status": "PENDING"}):
        with (
            pytest.raises(generation.GenerationTaskSupersededError),
            psycopg.connect(paid_dsn) as raw,
        ):
            fail_worker_task(BusinessConnection.postgres(raw), case, {**lease, **stale})
    with psycopg.connect(paid_dsn) as raw:
        raw.execute(
            "UPDATE generation_tasks SET superseded_by_task_id='source-2' WHERE id=%s",
            (lease["id"],),
        )
        with pytest.raises(generation.GenerationTaskSupersededError):
            fail_worker_task(BusinessConnection.postgres(raw), case, lease)
        raw.rollback()
    with psycopg.connect(paid_dsn) as raw:
        assert raw.execute("SELECT available_credits,reserved_credits FROM wallets").fetchone() == (
            92,
            8,
        )
        assert raw.execute("SELECT running_tasks_count FROM user_queue_cursors").fetchone() == (1,)
        assert raw.execute(
            "SELECT status FROM generation_batches WHERE id=%s", (lease["batch_id"],)
        ).fetchone() == ("QUEUED",)
        assert raw.execute("SELECT state FROM billing_operations").fetchone() == ("PENDING",)
        fail_worker_task(BusinessConnection.postgres(raw), case, lease)
    with pytest.raises(generation.GenerationTaskSupersededError), psycopg.connect(paid_dsn) as raw:
        fail_worker_task(BusinessConnection.postgres(raw), case, lease)
    with psycopg.connect(paid_dsn) as raw:
        called = case == "failed"
        submitted = case in {"failed", "rejected"}
        cost = ("UNKNOWN", None, None) if called else ("ACTUAL", 0, 0)
        assert raw.execute(
            "SELECT status,error_code,error_message_redacted,provider_task_id,"
            "submitted_at IS NOT NULL,completed_at IS NOT NULL,locked_by,locked_until,"
            "cost_status,actual_output_seconds,actual_cost "
            "FROM generation_tasks WHERE id=%s",
            (lease["id"],),
        ).fetchone() == (
            "FAILED",
            *WORKER_FAILURES[case],
            "provider-id" if called else None,
            submitted,
            submitted,
            None,
            None,
            *cost,
        )
        assert raw.execute(
            "SELECT status,usage_amount,cost_fen FROM operation_cost_records"
        ).fetchall() == ([cost] if submitted else [])
        assert raw.execute("SELECT state,charged_credits FROM billing_operations").fetchone() == (
            "FAILED",
            0,
        )
        assert raw.execute("SELECT available_credits,reserved_credits FROM wallets").fetchone() == (
            100,
            0,
        )
        assert raw.execute("SELECT running_tasks_count FROM user_queue_cursors").fetchone() == (0,)
        assert raw.execute(
            "SELECT status FROM generation_batches WHERE id=%s", (lease["batch_id"],)
        ).fetchone() == ("COMPLETED_WITH_FAILURES",)
        assert raw.execute(
            "SELECT type,count(*) FROM wallet_transactions GROUP BY type ORDER BY type"
        ).fetchall() == [
            ("RELEASE", 1),
            ("RESERVE", 1),
        ]


def test_worker_failure_settlement_error_rolls_back(
    paid_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with psycopg.connect(paid_dsn) as raw:
        lease = prepare_worker_failure(raw, "rejected", "source")

    def fail_refresh(*args: object, **kwargs: object) -> None:
        raise RuntimeError("batch refresh failed")

    monkeypatch.setattr(generation, "_refresh_batch_status_in_transaction", fail_refresh)
    with (
        pytest.raises(RuntimeError, match="batch refresh failed"),
        psycopg.connect(paid_dsn) as raw,
    ):
        fail_worker_task(BusinessConnection.postgres(raw), "rejected", lease)
    with psycopg.connect(paid_dsn) as raw:
        assert raw.execute(
            "SELECT status,locked_by,cost_status FROM generation_tasks WHERE id=%s", (lease["id"],)
        ).fetchone() == ("SUBMITTING", "worker", "PENDING")
        assert raw.execute("SELECT status FROM operation_cost_records").fetchone() == ("PENDING",)
        assert raw.execute(
            "SELECT status FROM generation_batches WHERE id=%s", (lease["batch_id"],)
        ).fetchone() == ("QUEUED",)
        assert raw.execute("SELECT state FROM billing_operations").fetchone() == ("PENDING",)
        assert raw.execute("SELECT available_credits,reserved_credits FROM wallets").fetchone() == (
            92,
            8,
        )
        assert raw.execute("SELECT running_tasks_count FROM user_queue_cursors").fetchone() == (1,)


def test_paid_regeneration_batch_limit_and_single_task_precision(paid_dsn: str) -> None:
    with psycopg.connect(paid_dsn) as raw:
        seed_paid_source(raw, "source")
        conn = BusinessConnection.postgres(raw)
        batch = paid_request(conn, "batch", "source", OWNER)
        request = paid_request(conn, "task", "source", OWNER).model_copy(
            update={"estimated_cost_snapshot": 9.50000049}
        )
        raw.execute(
            "INSERT INTO runtime_settings (id,max_generation_count_per_batch) VALUES (1,1) "
            "ON CONFLICT(id) DO UPDATE SET max_generation_count_per_batch=1"
        )
    with pytest.raises(HTTPException) as exc, psycopg.connect(paid_dsn) as raw:
        submit_paid(BusinessConnection.postgres(raw), "batch", "source", OWNER, batch)
    assert isinstance(exc.value.detail, dict)
    assert (exc.value.status_code, exc.value.detail["code"]) == (422, "QUANTITY_EXCEEDS_LIMIT")
    with psycopg.connect(paid_dsn) as raw:
        assert raw.execute("SELECT count(*) FROM billing_operations").fetchone() == (0,)
        result = submit_paid(BusinessConnection.postgres(raw), "task", "source", OWNER, request)
    with psycopg.connect(paid_dsn) as raw:
        assert raw.execute(
            "SELECT estimated_cost FROM generation_tasks WHERE batch_id=%s", (result.id,)
        ).fetchone() == (9.50000049,)
        assert raw.execute("SELECT available_credits,reserved_credits FROM wallets").fetchone() == (
            92,
            8,
        )


@pytest.mark.parametrize(
    ("status", "archive", "replaced", "expected", "terminal", "action"),
    [
        ("PENDING", "PENDING", False, "QUEUED", 0, None),
        ("SUBMITTING", "PENDING", False, "RUNNING", 0, None),
        ("QUEUED", "PENDING", False, "RUNNING", 0, None),
        ("RUNNING", "PENDING", False, "RUNNING", 0, None),
        ("ARCHIVING", "ARCHIVING", False, "RUNNING", 0, None),
        ("SUBMISSION_UNCERTAIN", "PENDING", False, "NEEDS_ATTENTION", 0, "RECONCILE"),
        ("SUBMISSION_UNCERTAIN", "PENDING", True, "QUEUED", 0, None),
        ("SUCCEEDED", "ARCHIVE_FAILED", False, "NEEDS_ATTENTION", 0, "RETRY"),
        ("SUCCEEDED", "DIRECT", False, "SUCCEEDED", 2, "REGENERATE"),
        ("SUCCEEDED", "ARCHIVED", False, "SUCCEEDED", 2, "REGENERATE"),
        ("FAILED", "PENDING", False, "COMPLETED_WITH_FAILURES", 2, "REGENERATE"),
        ("CANCELLED", "PENDING", False, "CANCELLED", 2, None),
    ],
)
def test_task_lifecycle_agrees_across_storage_and_customer_views(
    paid_dsn: str,
    status: str,
    archive: str,
    replaced: bool,
    expected: str,
    terminal: int,
    action: str | None,
) -> None:
    with psycopg.connect(paid_dsn, connect_timeout=5) as raw:
        seed_paid_source(raw, "batch", project_id=None)
        conn = BusinessConnection.postgres(raw)
        raw.execute(
            """UPDATE generation_tasks SET status=%s, archive_status=%s,
               provider_result_url=CASE WHEN %s THEN 'fake://private' END,
               quality_issue_codes='["AUDIO_QUALITY_FAILED"]'""",
            (status, archive, archive == "ARCHIVE_FAILED"),
        )
        if replaced:
            raw.execute(
                "UPDATE generation_tasks SET superseded_by_task_id='batch-2' WHERE id='batch-1'"
            )
            raw.execute("UPDATE generation_tasks SET status='PENDING' WHERE id='batch-2'")
        generation.refresh_batch_status(conn, batch_id="batch")
        assert tuple(raw.execute("SELECT status FROM generation_batches").fetchone()) == (expected,)
        detail = generation.get_generation_batch(conn, batch_id="batch", actor=OWNER)
        [listed] = generation.list_generation_batches(conn, actor=OWNER).items
        assert detail.status == listed.status == expected
        assert detail.progress == listed.progress
        assert detail.progress.terminal_count == terminal
        assert detail.progress.counts["needs_attention"] == (
            2 if expected == "NEEDS_ATTENTION" else 0
        )
        assert detail.progress.historical_counts["audio_quality_failed"] == 2
        assert detail.progress.historical_counts["superseded"] == int(replaced)
        assert [task.id for task in listed.tasks] == ["batch-1", "batch-2"]
        task = generation.get_task_result(conn, "batch-1")
        assert task == detail.tasks[0]
        assert task.available_actions == ([action] if action else [])
        assert listed.tasks[0].model_dump() == task.model_dump(exclude={"prompt_snapshot"})
        assert "fake://private" not in detail.model_dump_json()
        other = CurrentUser("paid-other", "paid-other", "其他客户", "customer")
        assert not generation.list_generation_batches(conn, actor=other).items
        with pytest.raises(HTTPException) as denial:
            generation.get_generation_batch(conn, batch_id="batch", actor=other)
        assert denial.value.status_code == 404
        assert tuple(
            raw.execute("SELECT available_credits,reserved_credits FROM wallets").fetchone()
        ) == (
            100,
            0,
        )
        assert tuple(raw.execute("SELECT count(*) FROM wallet_transactions").fetchone()) == (0,)


@pytest.mark.parametrize("column", ["prompt_snapshot_json", "quality_issue_codes"])
def test_refresh_does_not_publish_progress_with_invalid_task_json(
    paid_dsn: str, column: str
) -> None:
    with psycopg.connect(paid_dsn, connect_timeout=5) as raw:
        seed_paid_source(raw, "bad")
        raw.execute(
            psycopg.sql.SQL("UPDATE generation_tasks SET {}='{{'").format(
                psycopg.sql.Identifier(column)
            )
        )
        with pytest.raises(json.JSONDecodeError):
            generation.refresh_batch_status(BusinessConnection.postgres(raw), batch_id="bad")
        assert tuple(raw.execute("SELECT status FROM generation_batches").fetchone()) == ("FAILED",)


def prepare_reconcile(raw: psycopg.Connection) -> generation.PreparedReconcileOperation:
    seed_paid_source(raw, "source")
    raw.execute("UPDATE generation_tasks SET status='SUBMISSION_UNCERTAIN' WHERE id='source-1'")
    conn = BusinessConnection.postgres(raw)
    request = generation.ReconcileGenerationTaskRequest(idempotency_key="one-receipt")

    def enqueue() -> str:
        return str(
            generation.enqueue_generation_reconcile_operation(
                conn,
                task_id="source-1",
                batch_id="source",
                project_id="paid-project",
                actor=OWNER,
                request=request,
                commit=False,
            )["id"]
        )

    operation = enqueue()
    assert enqueue() == operation
    first = generation.acquire_generation_reconcile_operation(conn, worker_id="same")
    assert first is not None
    return generation.prepare_generation_reconcile_operation(
        conn, lease=first, provider_factory=lambda *_: generation.FakeH3Provider()
    )


def test_reconcile_takeover_fences_old_query_and_result(paid_dsn: str) -> None:
    with psycopg.connect(paid_dsn, connect_timeout=5) as raw:
        work = prepare_reconcile(raw)
        assert work.created_by_user_id == OWNER.id
        first = work.lease
        conn = BusinessConnection.postgres(raw)
        raw.execute("UPDATE generation_task_operations SET locked_until='2000-01-01 00:00:00'")
        second = generation.acquire_generation_reconcile_operation(conn, worker_id="same")
        assert second is not None and second.attempt == first.attempt + 1
        with pytest.raises(HTTPException) as stale_query:
            generation.prepare_generation_reconcile_operation(
                conn, lease=first, provider_factory=lambda *_: pytest.fail("旧尝试不能再查询回执")
            )
        with pytest.raises(HTTPException) as stale_result:
            generation.complete_generation_reconcile_operation(
                conn, work=work, outcome=generation.ReconcileOperationOutcome(status="FAILED")
            )
        for error in (stale_query, stale_result):
            assert error.value.status_code == 409
            assert error.value.detail["code"] == "RECONCILE_RESERVATION_LOST"
        assert (
            raw.execute("SELECT status FROM generation_tasks WHERE id='source-1'").fetchone()[0]
            == "SUBMISSION_UNCERTAIN"
        )
        assert (
            raw.execute("SELECT result_status FROM generation_task_operations").fetchone()[0]
            == "PENDING"
        )
        assert raw.execute("SELECT count(*) FROM wallet_transactions").fetchone()[0] == 0


def test_reconcile_takeover_before_receipt_rolls_back_settlement(paid_dsn: str) -> None:
    with psycopg.connect(paid_dsn, connect_timeout=5) as raw:
        work = prepare_reconcile(raw)
        generation.reserve_internal_billing(
            BusinessConnection.postgres(raw),
            user_id=OWNER.id,
            task_id=work.lease.task_id,
            seconds=8,
        )

    charged = []

    def takeover(sql: str) -> None:
        if "UPDATE generation_task_operations" in sql:
            billed = raw.execute("SELECT state,charged_credits FROM billing_operations").fetchone()
            assert billed is not None
            charged.append(tuple(billed))
        if "UPDATE generation_tasks" not in sql or "archive_status = 'DIRECT'" not in sql:
            return
        # 读完租约、锁住任务行之前接管。旧事务仍会结算，直到写回执时才能发现接管。
        with psycopg.connect(paid_dsn, connect_timeout=5) as other:
            other.execute("SET LOCAL lock_timeout = '2s'")
            other.execute("UPDATE generation_task_operations SET locked_until='2000-01-01'")
            winner = generation.acquire_generation_reconcile_operation(
                BusinessConnection.postgres(other), worker_id="winner"
            )
            assert winner is not None and winner.attempt == work.lease.attempt + 1

    with pytest.raises(HTTPException) as stale, psycopg.connect(paid_dsn, connect_timeout=5) as raw:
        conn = BusinessConnection.postgres(raw)
        conn.set_trace_callback(takeover)
        generation.complete_generation_reconcile_operation(
            conn,
            work=work,
            outcome=generation.ReconcileOperationOutcome(
                status="SUCCEEDED", result_url="fake://result", output_seconds=6
            ),
        )
    assert charged == [("SUCCEEDED", 6)]
    assert stale.value.status_code == 409
    assert stale.value.detail["code"] == "RECONCILE_RESERVATION_LOST"
    with psycopg.connect(paid_dsn, connect_timeout=5) as raw:
        assert raw.execute(
            "SELECT status,provider_result_url,actual_output_seconds FROM generation_tasks "
            "WHERE id='source-1'"
        ).fetchone() == ("SUBMISSION_UNCERTAIN", None, None)
        assert raw.execute("SELECT status FROM generation_batches").fetchone() == ("FAILED",)
        assert raw.execute("SELECT state FROM billing_operations").fetchone() == ("PENDING",)
        assert raw.execute("SELECT available_credits,reserved_credits FROM wallets").fetchone() == (
            92,
            8,
        )
        assert raw.execute("SELECT type FROM wallet_transactions").fetchall() == [("RESERVE",)]
        assert not raw.execute(
            "SELECT 1 FROM audit_logs WHERE action='generation_task.reconcile_direct'"
        ).fetchall()
        assert raw.execute(
            "SELECT result_status,locked_by,attempt FROM generation_task_operations"
        ).fetchone() == ("PENDING", "winner", work.lease.attempt + 1)


@pytest.mark.parametrize("target", ["video", "image", "cost"])
def test_same_source_does_not_move_another_operation(paid_dsn: str, target: str) -> None:
    from app.internal_billing import reserve_internal_billing
    from app.usage_billing import accept_operation, finish_source

    with psycopg.connect(paid_dsn) as raw, raw.cursor(row_factory=psycopg.rows.tuple_row) as check:
        seed_paid_source(raw, "same")
        check.execute("""
            INSERT INTO wallets(user_id,available_credits,reserved_credits)
                VALUES ('paid-other',100,0);
            INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen)
                VALUES ('first_frame',true,2,20),('character',true,3,30)
        """)
        conn = BusinessConnection.postgres(raw)
        ref = "same-1"
        foreign = accept_operation(
            conn, user_id="paid-other", service="character", source_id=ref, units=1, billing_round=3
        )
        frame = accept_operation(
            conn, user_id=OWNER.id, service="first_frame", source_id=ref, units=1, billing_round=2
        )
        own = accept_operation(conn, user_id=OWNER.id, service="character", source_id=ref, units=1)
        if target == "cost":
            # 旧账没有类别，必须由唯一的实际人物任务确认。不能用异主同号或视频代替。
            check.execute("""
                INSERT INTO person_identities(id,owner_user_id,display_name,authorization_status,
                    source_quality_status,status,created_by)
                VALUES ('i','paid-owner','人物','AUTHORIZED','PASSED','ACTIVE','paid-owner');
                INSERT INTO character_sheet_tasks(id,created_by_user_id,identity_id,idempotency_key,
                    request_hash,request_json,operation,source_storage_uri,source_content_type,
                    source_sha256,source_size_bytes,status)
                VALUES ('same-1','paid-owner','i','ik','rh','{}','CREATE','fake://photo.png',
                    'image/png',repeat('f',64),9,'RUNNING')
            """)
            record_id = begin_operation_cost(
                conn,
                source_type="character_sheet_task",
                source_id=ref + ":1",
                subject="character_sheet_image",
                user_id=OWNER.id,
            )
            assert check.execute(
                "SELECT a.operation_id FROM billing_attempts a JOIN operation_cost_records c "
                "ON c.billing_attempt_id=a.id WHERE c.id=%s",
                (record_id,),
            ).fetchone() == (own,)
        elif target == "image":
            assert (
                finish_source(
                    conn, ref, service="character", user_id=OWNER.id, units=1, succeeded=True
                )
                == 3
            )
            assert check.execute(
                "SELECT charged_credits FROM billing_operations WHERE id=%s", (own,)
            ).fetchone() == (3,)
        else:
            assert reserve_internal_billing(conn, user_id=OWNER.id, task_id=ref, seconds=8) == 1
            result = finalize_internal_billing(conn, task_id=ref, outcome="failed")
            assert result.billing_round == 1
            assert check.execute(
                "SELECT reserved_credits FROM wallets WHERE user_id=%s", (OWNER.id,)
            ).fetchone() == (5,)
        assert check.execute(
            "SELECT count(*) FROM billing_operations WHERE id IN (%s,%s) AND state='PENDING'",
            (foreign, frame),
        ).fetchone() == (2,)
        assert check.execute(
            "SELECT available_credits,reserved_credits FROM wallets WHERE user_id='paid-other'"
        ).fetchone() == (97, 3)
