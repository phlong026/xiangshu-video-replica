"""全自动复刻编排器 M2 驱动核心：幂等受理、租约领取、状态机迁移与期限.

验收基线（docs/复刻全自动链路实施任务清单-2026-11-11.md M2）：转换表逐行、
崩溃恢复复用同 retry_no（操作键稳定性）、假时钟期限触发、失租写入被拒、
挂起行不被领取、等待期退避后可领。全部真 PG 执行（隔离迁移库）。
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from pg_test_kit import (
    create_test_database,
    drop_test_database,
    require_pg_or_explicit_skip,
    upgrade_test_database_to_head,
)

from app import replica_pipeline as rp
from app.db_portable import BusinessConnection

DATABASE = "rplc_pipeline_driver_test"

_INSERT_SQL = (
    "INSERT INTO replica_pipeline_tasks ("
    "id, owner_user_id, project_id, platform, video_id, request_hash,"
    " status, stage, character_version_id, project_fingerprint,"
    " idempotency_key, next_poll_at, created_at, updated_at"
    ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())"
)


def _seed_user(conn: BusinessConnection, user_id: str) -> None:
    conn.execute(
        "INSERT INTO users (id, username, display_name, role) VALUES (%s, %s, %s, 'customer') "
        "ON CONFLICT (id) DO NOTHING",
        (user_id, user_id, user_id),
    )


def _seed(
    conn: BusinessConnection,
    *,
    status: str = rp.STATUS_ENQUEUED,
    slot: str = "seed",
    poll_offset_seconds: int = -10,
    created_offset_seconds: int = -60,
    suspended_seconds_total: int = 0,
    suspended: bool = False,
) -> str:
    _seed_user(conn, f"u-{slot}")
    pipeline_id = f"rplc-drv-{slot}"
    next_poll = datetime.now(UTC) + timedelta(seconds=poll_offset_seconds)
    created = datetime.now(UTC) + timedelta(seconds=created_offset_seconds)
    conn.execute(
        _INSERT_SQL,
        (
            pipeline_id,
            f"u-{slot}",
            f"p-{slot}",
            "douyin",
            "v1",
            "hash-1",
            status,
            rp.STAGE_INITIATED,
            "char-1",
            "fp-1",
            f"idem-{slot}",
            next_poll,
            created,
        ),
    )
    if suspended:
        conn.execute(
            "UPDATE replica_pipeline_tasks SET suspended_at = now() WHERE id = %s",
            (pipeline_id,),
        )
    if suspended_seconds_total:
        conn.execute(
            "UPDATE replica_pipeline_tasks SET suspended_seconds_total = %s WHERE id = %s",
            (suspended_seconds_total, pipeline_id),
        )
    return pipeline_id


@pytest.fixture(scope="module", autouse=True)
def _require_pg() -> None:
    require_pg_or_explicit_skip()


@pytest.fixture(scope="module")
def dsn() -> Iterator[str]:
    dsn = create_test_database(DATABASE)
    upgrade_test_database_to_head(dsn)
    try:
        yield dsn
    finally:
        drop_test_database(DATABASE)


@pytest.fixture()
def biz(dsn: str) -> Iterator[BusinessConnection]:
    with psycopg.connect(dsn) as raw:
        yield BusinessConnection.postgres(raw)


def test_enqueue_creates_project_and_pipeline(biz: BusinessConnection) -> None:
    _seed_user(biz, "u-enc")
    result = rp.enqueue_replica_pipeline(
        biz,
        owner_user_id="u-enc",
        platform="douyin",
        video_id="v1",
        character_version_id="char-1",
        idempotency_key="client-key-1",
        request_hash="hash-1",
    )
    assert result["replay"] is False
    row = biz.execute(
        "SELECT status, stage, project_id, character_version_id FROM replica_pipeline_tasks "
        "WHERE id = %s",
        (result["id"],),
    ).fetchone()
    assert row is not None
    assert row["status"] == rp.STATUS_ENQUEUED
    # project 同事务创建（project_id NOT NULL 落库；IMPORTING 挂既有项目）
    project = biz.execute(
        "SELECT owner_user_id, name FROM projects WHERE id = %s",
        (row["project_id"],),
    ).fetchone()
    assert project is not None and project["owner_user_id"] == "u-enc"


def test_enqueue_replays_same_key_and_params(biz: BusinessConnection) -> None:
    _seed_user(biz, "u-replay")
    first = rp.enqueue_replica_pipeline(
        biz,
        owner_user_id="u-replay",
        platform="douyin",
        video_id="v1",
        character_version_id="char-1",
        idempotency_key="client-key-2",
        request_hash="hash-1",
    )
    second = rp.enqueue_replica_pipeline(
        biz,
        owner_user_id="u-replay",
        platform="douyin",
        video_id="v1",
        character_version_id="char-1",
        idempotency_key="client-key-2",
        request_hash="hash-1",
    )
    assert second["replay"] is True and second["id"] == first["id"]
    # 重放必须携带 projectId（评审 B-r4#1：路由人物预检依赖它）。
    assert second["projectId"] == first["projectId"]


def test_enqueue_rejects_same_key_with_different_params(biz: BusinessConnection) -> None:
    _seed_user(biz, "u-conflict")
    rp.enqueue_replica_pipeline(
        biz,
        owner_user_id="u-conflict",
        platform="douyin",
        video_id="v1",
        character_version_id="char-1",
        idempotency_key="client-key-3",
        request_hash="hash-1",
    )
    with pytest.raises(rp.ReplicaPipelineError) as excinfo:
        rp.enqueue_replica_pipeline(
            biz,
            owner_user_id="u-conflict",
            platform="douyin",
            video_id="v1",
            character_version_id="char-1",
            idempotency_key="client-key-3",
            request_hash="hash-DIFFERENT",
        )
    assert excinfo.value.code == "REPLICA_PIPELINE_IDEMPOTENCY_CONFLICT"


def test_acquire_respects_poll_predicate_and_suspension(biz: BusinessConnection) -> None:
    # 全库视角断言：先清场，排除其他用例遗留行对「领完即无」的污染。
    biz.execute("DELETE FROM replica_pipeline_tasks")
    # 可领：ENQUEUED 且 next_poll_at 已过。
    due_id = _seed(biz, slot="due")  # noqa: SLF001
    # 不可领：next_poll_at 在未来。
    _seed(biz, slot="future", poll_offset_seconds=3600)
    # 不可领：挂起中。
    _seed(biz, slot="susp", suspended=True)
    # 不可领：AWAIT_CONFIRM 不在轮询白名单（独立过期扫描驱动）。
    _seed(biz, status=rp.STATUS_AWAIT_CONFIRM, slot="await")
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None and lease.id == due_id
    assert lease.attempt == 1
    # 领完即无（future/susp/await 均不满足谓词）。
    assert rp.acquire_replica_pipeline(biz, worker_id="w2") is None


def test_acquire_recovers_expired_lease(biz: BusinessConnection) -> None:
    pipeline_id = _seed(biz, slot="recover")
    first = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert first is not None and first.id == pipeline_id
    # 模拟租约过期：locked_until 拨回过去，其他 worker 可重新领取（attempt 递增）。
    biz.execute(
        "UPDATE replica_pipeline_tasks SET locked_until = now() - interval '1 minute' "
        "WHERE id = %s",
        (pipeline_id,),
    )
    second = rp.acquire_replica_pipeline(biz, worker_id="w2")
    assert second is not None and second.id == pipeline_id
    assert second.attempt == first.attempt + 1
    assert second.worker_id == "w2"


def test_advance_follows_transition_table_and_rejects_illegal(biz: BusinessConnection) -> None:
    pipeline_id = _seed(biz, slot="trans")
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None and lease.id == pipeline_id
    rp.advance_status(biz, lease, rp.STATUS_IMPORTING, sub_task_id="imp-1")
    row = biz.execute(
        "SELECT status, stage, import_task_id, locked_by FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    assert row["status"] == rp.STATUS_IMPORTING and row["stage"] == rp.STAGE_IMPORT
    assert row["import_task_id"] == "imp-1" and row["locked_by"] is None
    # 非法直跳（ENQUEUED→COMPOSING 不在转换表）被拒绝——但该行已在 IMPORTING，
    # 用 IMPORTING→COMPOSING（跳过 ANALYZING）验证同一语义。
    lease2 = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease2 is not None
    with pytest.raises(rp.ReplicaPipelineError) as excinfo:
        rp.advance_status(biz, lease2, rp.STATUS_COMPOSING)
    assert excinfo.value.code == "REPLICA_PIPELINE_ILLEGAL_TRANSITION"


def test_advance_rejects_failure_and_unrelated_reference(biz: BusinessConnection) -> None:
    pipeline_id = _seed(biz, status=rp.STATUS_ANALYZING, slot="wrong-target")
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None and lease.id == pipeline_id
    for status in (rp.STATUS_FAILED, rp.STATUS_SCRIPT_VERSIONING):
        with pytest.raises(rp.ReplicaPipelineError) as excinfo:
            rp.advance_status(biz, lease, status, sub_task_id="unrelated")
        assert excinfo.value.code == "REPLICA_PIPELINE_ADVANCE_MISUSE"
    rp.advance_status(biz, lease, rp.STATUS_SCRIPT_VERSIONING)
    row = biz.execute(
        "SELECT status, stage, analysis_task_id FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None and row["analysis_task_id"] is None
    assert row["status"] == rp.STATUS_SCRIPT_VERSIONING and row["stage"] == rp.STAGE_SCRIPT


def test_set_next_poll_backs_off_and_releases_lease(biz: BusinessConnection) -> None:
    pipeline_id = _seed(biz, slot="backoff")
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None
    rp.set_next_poll(biz, lease, wait_failures=1)
    row = biz.execute(
        "SELECT next_poll_at, locked_by, locked_until FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None and row["locked_by"] is None
    # 首次退避 = 30s（30→60→120→240→300 封顶）。
    gap = row["next_poll_at"] - datetime.now(UTC)
    assert 25 <= gap.total_seconds() <= 35


def test_settled_recovery_checks_less_often_than_active_work(biz: BusinessConnection) -> None:
    pipeline_id = _seed(biz, slot="settled-backoff", status=rp.STATUS_NEEDS_REVIEW_SETTLED)
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None and lease.id == pipeline_id
    rp.set_next_poll(biz, lease)
    row = biz.execute(
        "SELECT next_poll_at, locked_by FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None and row["locked_by"] is None
    gap = (row["next_poll_at"] - datetime.now(UTC)).total_seconds()
    assert abs(gap - rp.POLL_BACKOFF_CAP_SECONDS) < 5


def test_set_next_poll_rejects_stale_worker(biz: BusinessConnection) -> None:
    pipeline_id = _seed(biz, slot="stale")
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None
    # 其他 worker 重新领取（attempt 变化）→ 旧 worker 的等待写入必须被拒。
    biz.execute(
        "UPDATE replica_pipeline_tasks SET locked_until = now() - interval '1 minute' "
        "WHERE id = %s",
        (pipeline_id,),
    )
    newer = rp.acquire_replica_pipeline(biz, worker_id="w2")
    assert newer is not None
    with pytest.raises(rp.ReplicaPipelineError) as excinfo:
        rp.set_next_poll(biz, lease, wait_failures=1)
    assert excinfo.value.code == "REPLICA_PIPELINE_LEASE_LOST"


def test_settle_failure_lands_failed_and_stamps_finished(biz: BusinessConnection) -> None:
    pipeline_id = _seed(biz, status=rp.STATUS_IMPORTING, slot="fail")
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None and lease.id == pipeline_id
    target = rp.settle_failure(biz, lease, code="IMPORT_FAILED", message="导入失败", retryable=True)
    assert target == rp.STATUS_FAILED
    row = biz.execute(
        "SELECT status, stage, finished_at, stage_detail FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    assert row["status"] == rp.STATUS_FAILED and row["finished_at"] is not None
    detail = row["stage_detail"]
    assert isinstance(detail, dict) and detail["failureCode"] == "IMPORT_FAILED"


def test_check_deadlines_uses_effective_elapsed(biz: BusinessConnection) -> None:
    # 未超期：created 1 小时前。
    _seed(biz, slot="fresh", created_offset_seconds=-3600)
    # 超期：created 25 小时前（无挂起补偿）。
    overdue_id = _seed(biz, slot="overdue", created_offset_seconds=-25 * 3600)
    # 挂起补偿：created 30 小时前，但累计挂起 8 小时 → 有效 22 小时未超期。
    compensated_id = _seed(
        biz,
        slot="compensated",
        created_offset_seconds=-30 * 3600,
        suspended_seconds_total=8 * 3600,
    )
    now = datetime.now(UTC)
    fresh = biz.execute(
        "SELECT * FROM replica_pipeline_tasks WHERE id = %s",
        (_seed(biz, slot="fresh2", created_offset_seconds=-3600),),
    ).fetchone()
    assert fresh is not None
    assert rp.check_deadlines(biz, fresh, now=now) is False
    overdue = biz.execute(
        "SELECT * FROM replica_pipeline_tasks WHERE id = %s", (overdue_id,)
    ).fetchone()
    assert overdue is not None
    assert rp.check_deadlines(biz, overdue, now=now) is True
    compensated = biz.execute(
        "SELECT * FROM replica_pipeline_tasks WHERE id = %s", (compensated_id,)
    ).fetchone()
    assert compensated is not None
    assert rp.check_deadlines(biz, compensated, now=now) is False
    # AWAIT_CONFIRM 恒不触发执行期限（确认期限由独立过期扫描驱动）。
    awaiting = biz.execute(
        "SELECT * FROM replica_pipeline_tasks WHERE id = %s",
        (_seed(biz, status=rp.STATUS_AWAIT_CONFIRM, slot="await2"),),
    ).fetchone()
    assert awaiting is not None
    assert rp.check_deadlines(biz, awaiting, now=now) is False


def test_suspend_resume_accumulates_seconds(biz: BusinessConnection) -> None:
    pipeline_id = _seed(
        biz,
        slot="suspend",
        suspended_seconds_total=100,
        suspended=True,
    )
    # 挂起起点拨回 10 分钟前，恢复后累计 = 100 + 600±。
    biz.execute(
        "UPDATE replica_pipeline_tasks SET suspended_at = now() - interval '10 minutes' "
        "WHERE id = %s",
        (pipeline_id,),
    )
    rp.resume_from_suspension(biz, pipeline_id)
    row = biz.execute(
        "SELECT suspended_at, suspended_seconds_total FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    assert row["suspended_at"] is None
    assert 690 <= int(row["suspended_seconds_total"]) <= 700


def test_stage_operation_key_stable_per_retry_no() -> None:
    assert (
        rp.stage_operation_key("p1", rp.STAGE_IMPORT, 0)
        == rp.stage_operation_key("p1", rp.STAGE_IMPORT, 0)
        == "pipeline:p1:import:0"
    )
    assert rp.stage_operation_key("p1", rp.STAGE_IMPORT, 1) != rp.stage_operation_key(
        "p1", rp.STAGE_IMPORT, 0
    )


def test_backoff_caps_at_five_minutes() -> None:
    assert rp._backoff_seconds(1) == 30
    assert rp._backoff_seconds(2) == 60
    assert rp._backoff_seconds(4) == 240
    assert rp._backoff_seconds(5) == 300
    assert rp._backoff_seconds(9) == 300


def _wait_for_lock_waiter(dsn: str, *, timeout: float) -> None:
    """轮询直到出现等待行锁的会话（确定性竞争同步，m2-r2#3）.

    没有它，赢家 commit 时机与输家 INSERT 时机无因果保证——输家可能走前置
    重放命中而非唯一冲突回滚路径，测试将测不到要保护的分支。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        with psycopg.connect(dsn) as raw:
            row = raw.execute(
                "SELECT count(*) AS n FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            ).fetchone()
        if row is not None and int(row[0]) >= 1:
            return
        time.sleep(0.1)
    pytest.fail("输家未在超时内进入锁等待——竞争路径未发生")


# ================= m2-r1 修复验证（并发/交错/DRAINING/豁免） =================


def _enqueue_args(owner: str, key: str, request_hash: str) -> dict[str, object]:
    return {
        "owner_user_id": owner,
        "platform": "douyin",
        "video_id": "v1",
        "character_version_id": "char-1",
        "idempotency_key": key,
        "request_hash": request_hash,
    }


def test_concurrent_enqueue_race_resolves_to_replay(dsn: str) -> None:
    """双连接真实竞争（m2-r1#2）：赢家受理、输家经唯一冲突重读后重放同 id."""

    # 预建 user（独立连接立即提交，避免竞争线程里的 FK 依赖）。
    with psycopg.connect(dsn) as raw:
        _seed_user(BusinessConnection.postgres(raw), "u-race")
    a_started = threading.Event()
    go_commit = threading.Event()
    outcome: dict[str, object] = {}

    def run_winner() -> None:
        with psycopg.connect(dsn) as raw:
            biz = BusinessConnection.postgres(raw)
            outcome["winner"] = rp.enqueue_replica_pipeline(
                biz, **_enqueue_args("u-race", "race-key", "hash-1")
            )
            a_started.set()
            # 保持事务开启（行锁持有）。等主线程通过 pg_stat_activity 确认输家
            # 真的阻塞在唯一索引上（异常恢复路径确实发生）才 commit——
            # 否则输家可能走前置重放命中，测不到冲突回滚路径（m2-r2#3）。
            assert go_commit.wait(timeout=10)
        # with 退出 → commit → 输家解除阻塞并走冲突重读路径。

    def run_loser() -> None:
        a_started.wait(timeout=10)
        with psycopg.connect(dsn) as raw:
            biz = BusinessConnection.postgres(raw)
            outcome["loser"] = rp.enqueue_replica_pipeline(
                biz, **_enqueue_args("u-race", "race-key", "hash-1")
            )

    winner_thread = threading.Thread(target=run_winner)
    loser_thread = threading.Thread(target=run_loser)
    winner_thread.start()
    a_started.wait(timeout=10)
    loser_thread.start()
    _wait_for_lock_waiter(dsn, timeout=10)
    go_commit.set()
    loser_thread.join(timeout=15)
    winner_thread.join(timeout=15)
    winner = outcome["winner"]
    loser = outcome["loser"]
    assert isinstance(winner, dict) and isinstance(loser, dict)
    assert winner["replay"] is False and loser["replay"] is True
    assert winner["id"] == loser["id"]
    # 输家的多余 project 已随事务回滚：该 user 只应有一个项目。
    with psycopg.connect(dsn) as raw:
        biz = BusinessConnection.postgres(raw)
        count = biz.execute(
            "SELECT count(*) AS n FROM projects WHERE owner_user_id = %s", ("u-race",)
        ).fetchone()
    assert count is not None and int(count["n"]) == 1


def test_concurrent_enqueue_race_with_different_params_rejects(dsn: str) -> None:
    """同键异参竞争（m2-r1#2）：输家重读后按参数一致性给出 422 而非静默重放."""

    with psycopg.connect(dsn) as raw:
        _seed_user(BusinessConnection.postgres(raw), "u-race2")
    a_started = threading.Event()
    go_commit = threading.Event()
    outcome: dict[str, object] = {}

    def run_winner() -> None:
        with psycopg.connect(dsn) as raw:
            biz = BusinessConnection.postgres(raw)
            outcome["winner"] = rp.enqueue_replica_pipeline(
                biz, **_enqueue_args("u-race2", "race-key-2", "hash-1")
            )
            a_started.set()
            assert go_commit.wait(timeout=10)

    def run_loser() -> None:
        a_started.wait(timeout=10)
        with psycopg.connect(dsn) as raw:
            biz = BusinessConnection.postgres(raw)
            try:
                outcome["loser"] = rp.enqueue_replica_pipeline(
                    biz, **_enqueue_args("u-race2", "race-key-2", "hash-DIFFERENT")
                )
            except rp.ReplicaPipelineError as exc:
                outcome["loser"] = exc

    winner_thread = threading.Thread(target=run_winner)
    loser_thread = threading.Thread(target=run_loser)
    winner_thread.start()
    a_started.wait(timeout=10)
    loser_thread.start()
    _wait_for_lock_waiter(dsn, timeout=10)
    go_commit.set()
    loser_thread.join(timeout=15)
    winner_thread.join(timeout=15)
    loser = outcome["loser"]
    assert isinstance(loser, rp.ReplicaPipelineError)
    assert loser.code == "REPLICA_PIPELINE_IDEMPOTENCY_CONFLICT"


def test_stale_worker_write_rejected_after_real_takeover(dsn: str, biz: BusinessConnection) -> None:
    """真交错（m2-r1#3）：w1 租约过期回收后，w1 的等待写入在另一连接上被拒."""
    # 连接 A：清场（排除其他用例遗留可领行对 SKIP LOCKED 选择序的污染）
    # + 种子 + w1 领取（租约落库，块退出即提交）。
    with psycopg.connect(dsn) as raw_a:
        conn_a = BusinessConnection.postgres(raw_a)
        conn_a.execute("DELETE FROM replica_pipeline_tasks")
        pipeline_id = _seed(conn_a, slot="takeover")
        lease_w1 = rp.acquire_replica_pipeline(conn_a, worker_id="w1")
        assert lease_w1 is not None
        conn_a.execute(
            "UPDATE replica_pipeline_tasks SET locked_until = now() - interval '1 minute' "
            "WHERE id = %s",
            (pipeline_id,),
        )
    # 连接 B：独立事务抢租成功（attempt 递增）——真实交错，非同连接模拟。
    with psycopg.connect(dsn) as raw_b:
        conn_b = BusinessConnection.postgres(raw_b)
        lease_w2 = rp.acquire_replica_pipeline(conn_b, worker_id="w2")
        assert lease_w2 is not None and lease_w2.id == pipeline_id
        assert lease_w2.attempt == lease_w1.attempt + 1
    # 连接 C：旧 worker w1 的等待写入必须被拒（条件 UPDATE 影响 0 行）。
    with psycopg.connect(dsn) as raw_c:
        conn_c = BusinessConnection.postgres(raw_c)
        with pytest.raises(rp.ReplicaPipelineError) as excinfo:
            rp.set_next_poll(conn_c, lease_w1, wait_failures=1)
    assert excinfo.value.code == "REPLICA_PIPELINE_LEASE_LOST"


def test_backoff_window_fully_gates_and_reopens(biz: BusinessConnection) -> None:
    """退避窗口完整断言（m2-r1#5）：置退避后窗口内不可领、到期后可领."""
    biz.execute("DELETE FROM replica_pipeline_tasks")
    pipeline_id = _seed(biz, slot="gate")
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None
    rp.set_next_poll(biz, lease, wait_failures=1)
    row = biz.execute(
        "SELECT next_poll_at, locked_by, locked_until FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    assert row["locked_by"] is None and row["locked_until"] is None
    # 窗口内：不可领取。
    assert rp.acquire_replica_pipeline(biz, worker_id="w2") is None
    # 到期后：可领取（attempt 续增）。
    biz.execute(
        "UPDATE replica_pipeline_tasks SET next_poll_at = now() - interval '1 second' "
        "WHERE id = %s",
        (pipeline_id,),
    )
    again = rp.acquire_replica_pipeline(biz, worker_id="w3")
    assert again is not None and again.id == pipeline_id


def _seed_open_import_subtask(biz: BusinessConnection, pipeline_id: str, *, status: str) -> None:
    """构造未收口/已收口的导入子任务挂到 pipeline（DRAINING 出口的真库前提）。"""
    # viral_import_tasks.project_id 有 FK——先补 projects 行（幂等）。
    proj_row = biz.execute(
        "SELECT owner_user_id, project_id FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert proj_row is not None
    biz.execute(
        "INSERT INTO projects (id, owner_user_id, name) VALUES (%s, %s, %s) "
        "ON CONFLICT (id) DO NOTHING",
        (proj_row["project_id"], proj_row["owner_user_id"], "drain-fixture"),
    )
    row = biz.execute(
        "SELECT owner_user_id, project_id, platform, video_id FROM replica_pipeline_tasks "
        "WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    biz.execute(
        """
        INSERT INTO viral_import_tasks (
            id, owner_user_id, project_id, platform, video_id, purpose,
            idempotency_key, request_hash, request_json, status
        ) VALUES (%s, %s, %s, %s, %s, 'replica', %s, 'h', '{}', %s)
        """,
        (
            f"imp-{pipeline_id}",
            row["owner_user_id"],
            row["project_id"],
            row["platform"],
            row["video_id"],
            f"idem-{pipeline_id}",
            status,
        ),
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET import_task_id = %s WHERE id = %s",
        (f"imp-{pipeline_id}", pipeline_id),
    )


def test_settle_failure_with_open_subtask_drains_then_fails(biz: BusinessConnection) -> None:
    """DRAINING 出口（m2-r1#1）：开放子任务 → DRAINING（撤销推进权）；
    子任务收口后观察轮询经 DRAINING→FAILED 释放资格。"""
    pipeline_id = _seed(biz, status=rp.STATUS_IMPORTING, slot="drain")
    _seed_open_import_subtask(biz, pipeline_id, status="RUNNING")
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None
    target = rp.settle_failure(biz, lease, code="IMPORT_TIMEOUT", message="导入超时")
    assert target == rp.STATUS_DRAINING
    row = biz.execute(
        "SELECT status, finished_at FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    assert row["status"] == rp.STATUS_DRAINING and row["finished_at"] is None
    # 子任务收口后：观察轮询可领取 DRAINING 行（无付费动作），落终态释放资格。
    biz.execute(
        "UPDATE viral_import_tasks SET status = 'FAILED' WHERE id = %s",
        (f"imp-{pipeline_id}",),
    )
    drain_lease = rp.acquire_replica_pipeline(biz, worker_id="w2")
    assert drain_lease is not None and drain_lease.id == pipeline_id
    final = rp.settle_failure(biz, drain_lease, code="IMPORT_FAILED", message="导入失败")
    assert final == rp.STATUS_FAILED


def _seed_first_frame_subtask(biz: BusinessConnection, pipeline_id: str, *, status: str) -> str:
    """把一条首帧任务挂到 pipeline（运行中/待核对），用于失败出口与排空裁决。"""
    row = biz.execute(
        "SELECT owner_user_id, project_id FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    # first_frame_tasks.project_id 有外键——先补 projects 行（幂等）。
    biz.execute(
        "INSERT INTO projects (id, owner_user_id, name) VALUES (%s, %s, %s) "
        "ON CONFLICT (id) DO NOTHING",
        (row["project_id"], row["owner_user_id"], "first-frame-fixture"),
    )
    task_id = f"ff-{pipeline_id}"
    biz.execute(
        "INSERT INTO first_frame_tasks ("
        " id, created_by_user_id, project_id, idempotency_key, request_hash,"
        " request_json, status"
        ") VALUES (%s, %s, %s, %s, %s, '{}', %s)",
        (task_id, row["owner_user_id"], row["project_id"], f"ik-{task_id}", "h-1", status),
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET first_frame_task_id = %s WHERE id = %s",
        (task_id, pipeline_id),
    )
    return task_id


def test_settle_failure_does_not_drain_behind_uncertain_first_frame_task(
    biz: BusinessConnection,
) -> None:
    """待核对的首帧任务已停止调用供应商：父任务直接落终态并释放在途名额。

    2026-12 生产上两条复刻任务因为这条裁决永久停在排空态，客户在此期间
    无法再发起一键复刻。
    """
    biz.execute("DELETE FROM replica_pipeline_tasks")
    pipeline_id = _seed(biz, status=rp.STATUS_FIRST_FRAMING, slot="uncertain-ff")
    _seed_first_frame_subtask(biz, pipeline_id, status="SUBMISSION_UNCERTAIN")
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None and lease.id == pipeline_id

    target = rp.settle_failure(
        biz, lease, code="FIRST_FRAME_SUBMISSION_UNCERTAIN", message="首帧生成中断且结果待核对。"
    )

    assert target == rp.STATUS_FAILED
    row = biz.execute(
        "SELECT status, finished_at FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None
    assert row["status"] == rp.STATUS_FAILED and row["finished_at"] is not None
    # 子任务原样保留：它的费用由管理员核对流程独立结算。
    task = biz.execute(
        "SELECT status FROM first_frame_tasks WHERE id = %s", (f"ff-{pipeline_id}",)
    ).fetchone()
    assert task is not None and task["status"] == "SUBMISSION_UNCERTAIN"


def test_settle_failure_still_drains_behind_running_first_frame_task(
    biz: BusinessConnection,
) -> None:
    """仍在运行的首帧任务照旧先排空：它还可能产生费用，父任务不能抢先落终态。"""
    biz.execute("DELETE FROM replica_pipeline_tasks")
    pipeline_id = _seed(biz, status=rp.STATUS_FIRST_FRAMING, slot="running-ff")
    _seed_first_frame_subtask(biz, pipeline_id, status="RUNNING")
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None and lease.id == pipeline_id

    target = rp.settle_failure(biz, lease, code="SOME_FAILURE", message="阶段失败。")

    assert target == rp.STATUS_DRAINING
    row = biz.execute(
        "SELECT status, finished_at, stage_detail FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    assert row["status"] == rp.STATUS_DRAINING and row["finished_at"] is None
    assert row["stage_detail"]["failureCode"] == "SOME_FAILURE"
    assert row["stage_detail"]["drainingSince"]


def test_draining_over_limit_settles_even_if_subtask_never_closes(
    biz: BusinessConnection,
) -> None:
    """排空有上限：子任务始终不收口时，父任务到点落终态并保留原失败原因。"""
    from app import replica_pipeline_stages as stages

    biz.execute("DELETE FROM replica_pipeline_tasks")
    pipeline_id = _seed(biz, status=rp.STATUS_FIRST_FRAMING, slot="drain-cap")
    task_id = _seed_first_frame_subtask(biz, pipeline_id, status="RUNNING")
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None
    assert (
        rp.settle_failure(biz, lease, code="ORIGINAL_CAUSE", message="原始失败原因。")
        == rp.STATUS_DRAINING
    )

    # 未超限：只观察，不改状态。
    observing = rp.acquire_replica_pipeline(biz, worker_id="w2")
    assert observing is not None and observing.id == pipeline_id
    assert stages.run_pipeline_stage(biz, observing) == stages.WAITING
    # 测试不等退避：模拟退避到期，直接让这一行可领。
    biz.execute(
        "UPDATE replica_pipeline_tasks SET next_poll_at = now(), "
        "locked_by = NULL, locked_until = NULL WHERE id = %s",
        (pipeline_id,),
    )

    stale = (datetime.now(UTC) - timedelta(seconds=rp.DRAINING_MAX_SECONDS + 60)).isoformat()
    biz.execute(
        "UPDATE replica_pipeline_tasks "
        "SET stage_detail = stage_detail || jsonb_build_object('drainingSince', %s::text) "
        "WHERE id = %s",
        (stale, pipeline_id),
    )
    over = rp.acquire_replica_pipeline(biz, worker_id="w3")
    assert over is not None and over.id == pipeline_id

    assert stages.run_pipeline_stage(biz, over) == stages.ADVANCED

    row = biz.execute(
        "SELECT status, finished_at, stage_detail FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    assert row["status"] == rp.STATUS_FAILED and row["finished_at"] is not None
    assert row["stage_detail"]["failureCode"] == "ORIGINAL_CAUSE"
    assert row["stage_detail"]["failureMessage"] == "原始失败原因。"
    # 兜底只动父任务：子任务留给它自己的租约回收与对账流程。
    task = biz.execute("SELECT status FROM first_frame_tasks WHERE id = %s", (task_id,)).fetchone()
    assert task is not None and task["status"] == "RUNNING"


def test_draining_without_start_point_records_it_and_keeps_waiting(
    biz: BusinessConnection,
) -> None:
    """上线前已经停在排空态的旧任务没有起点：先补记起点，从这一轮开始计时。"""
    from app import replica_pipeline_stages as stages

    biz.execute("DELETE FROM replica_pipeline_tasks")
    pipeline_id = _seed(biz, status=rp.STATUS_DRAINING, slot="drain-legacy")
    _seed_first_frame_subtask(biz, pipeline_id, status="RUNNING")
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage = 'import:failed', "
        "stage_detail = %s::jsonb WHERE id = %s",
        (
            json.dumps({"failureCode": "IMPORT_FAILED", "failureMessage": "导入失败。"}),
            pipeline_id,
        ),
    )
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None and lease.id == pipeline_id

    assert stages.run_pipeline_stage(biz, lease) == stages.WAITING

    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None
    assert row["status"] == rp.STATUS_DRAINING
    assert row["stage_detail"]["drainingSince"]
    assert row["stage_detail"]["failureCode"] == "IMPORT_FAILED"


def test_composing_can_return_to_first_framing(biz: BusinessConnection) -> None:
    """转换表允许合成阶段回到首帧阶段（已选首帧失效时的回退出口）。"""
    biz.execute("DELETE FROM replica_pipeline_tasks")
    pipeline_id = _seed(biz, status=rp.STATUS_COMPOSING, slot="compose-return")
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None and lease.id == pipeline_id

    rp.advance_status(biz, lease, rp.STATUS_FIRST_FRAMING)

    row = biz.execute(
        "SELECT status, stage, stage_retry_no FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    assert row["status"] == rp.STATUS_FIRST_FRAMING
    assert row["stage"] == rp.STAGE_FIRST_FRAME
    # 其余状态仍然不能回到首帧阶段：回退出口只开给合成阶段。
    assert rp.STATUS_FIRST_FRAMING not in rp.TRANSITIONS[rp.STATUS_AWAIT_CONFIRM]
    assert rp.STATUS_FIRST_FRAMING not in rp.TRANSITIONS[rp.STATUS_GENERATING]


def _mark_waiting_for_first_frame_choice(biz: BusinessConnection, pipeline_id: str) -> None:
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail = %s::jsonb WHERE id = %s",
        (
            json.dumps(
                {"firstFrame": {"review": {"candidatesVersionId": "ffc-1", "assetIds": ["a-1"]}}}
            ),
            pipeline_id,
        ),
    )


@pytest.mark.parametrize(
    ("status", "column"),
    [
        (rp.STATUS_IMPORTING, "import_task_id"),
        (rp.STATUS_ANALYZING, "analysis_task_id"),
        (rp.STATUS_FIRST_FRAMING, "first_frame_task_id"),
        (rp.STATUS_GENERATING, "batch_id"),
    ],
)
def test_child_completion_only_schedules_the_current_parent(
    biz: BusinessConnection, status: str, column: str
) -> None:
    biz.execute("DELETE FROM replica_pipeline_tasks")
    key = _seed(biz, status=status, slot="wake", poll_offset_seconds=300)
    biz.execute(f"UPDATE replica_pipeline_tasks SET {column} = 'child' WHERE id = %s", (key,))
    assert rp.wake_for_completed_task(biz, project_id="other", task_id="child") == 0
    assert rp.wake_for_completed_task(biz, project_id="p-wake", task_id="old") == 0
    assert rp.wake_for_completed_task(biz, project_id="p-wake", task_id="child") == 1
    assert rp.wake_for_completed_task(biz, project_id="p-wake", task_id="child") == 0
    lease = rp.acquire_replica_pipeline(biz, worker_id="next")
    assert lease and lease.id == key and lease.status == status and lease.attempt == 1


@pytest.mark.parametrize("notify_current", [True, False])
def test_child_finishes_between_observation_and_backoff(
    dsn: str, monkeypatch: pytest.MonkeyPatch, notify_current: bool
) -> None:
    from app import replica_pipeline_stages as stages

    with psycopg.connect(dsn) as raw:
        biz = BusinessConnection.postgres(raw)
        biz.execute("DELETE FROM replica_pipeline_tasks")
        key = _seed(biz, status=rp.STATUS_IMPORTING, slot=f"race-{notify_current}")
        _seed_open_import_subtask(biz, key, status="RUNNING")
        lease = rp.acquire_replica_pipeline(biz, worker_id="parent")
        assert lease and lease.id == key
    observe = stages.run_pipeline_stage
    task_id = f"imp-{key}"

    def finish_after_read(
        conn: BusinessConnection, active: rp.ReplicaPipelineLease
    ) -> stages.StageResult:
        result = observe(conn, active)
        assert result.kind == "waiting"
        with psycopg.connect(dsn) as raw:
            child = BusinessConnection.postgres(raw)
            assert (
                child.execute(
                    "UPDATE viral_import_tasks SET status='SUCCEEDED' WHERE id=%s", (task_id,)
                ).rowcount
                == 1
            )
            raw.commit()
            rp.wake_for_completed_task(
                child, project_id=active.project_id, task_id=task_id if notify_current else "old"
            )
            if notify_current:
                rp.wake_for_completed_task(child, project_id=active.project_id, task_id=task_id)
            assert rp.acquire_replica_pipeline(child, worker_id="other") is None
        return result

    monkeypatch.setattr(rp, "pipeline_enabled", lambda _: True)
    monkeypatch.setattr(stages, "run_pipeline_stage", finish_after_read)
    with psycopg.connect(dsn) as raw:
        assert stages.drive_pipeline_once(BusinessConnection.postgres(raw), lease) == "waiting"
    with psycopg.connect(dsn) as raw:
        next_lease = rp.acquire_replica_pipeline(BusinessConnection.postgres(raw), worker_id="next")
    if notify_current:
        assert next_lease and next_lease.id == key and next_lease.attempt == lease.attempt + 1
    else:
        assert next_lease is None


def test_child_notification_after_committed_backoff(dsn: str) -> None:
    with psycopg.connect(dsn) as raw:
        biz = BusinessConnection.postgres(raw)
        biz.execute("DELETE FROM replica_pipeline_tasks")
        key = _seed(biz, status=rp.STATUS_IMPORTING, slot="after-poll")
        _seed_open_import_subtask(biz, key, status="RUNNING")
        lease = rp.acquire_replica_pipeline(biz, worker_id="parent")
        assert lease and lease.id == key
        rp.set_next_poll(biz, lease)

    with psycopg.connect(dsn) as raw:
        child = BusinessConnection.postgres(raw)
        assert rp.acquire_replica_pipeline(child, worker_id="early") is None
        task_id = f"imp-{key}"
        assert (
            child.execute(
                "UPDATE viral_import_tasks SET status='SUCCEEDED' WHERE id=%s", (task_id,)
            ).rowcount
            == 1
        )
        raw.commit()
        assert rp.wake_for_completed_task(child, project_id=lease.project_id, task_id=task_id) == 1
        assert rp.wake_for_completed_task(child, project_id=lease.project_id, task_id=task_id) == 0

    with psycopg.connect(dsn) as raw:
        next_lease = rp.acquire_replica_pipeline(BusinessConnection.postgres(raw), worker_id="next")
        assert next_lease and next_lease.id == key and next_lease.attempt == lease.attempt + 1


def test_source_wake_respects_fallback_review_lease_and_suspension(biz: BusinessConnection) -> None:
    biz.execute("DELETE FROM replica_pipeline_tasks")
    key = _seed(biz, status=rp.STATUS_FIRST_FRAMING, slot="source", poll_offset_seconds=300)
    biz.execute(
        """UPDATE replica_pipeline_tasks SET stage_detail =
           '{"firstFrame":{"sourceFrameTaskId":"src","sourceFrameFallbackTaskId":"new"}}'
           WHERE id = %s""",
        (key,),
    )
    assert rp.wake_for_completed_task(biz, project_id="p-source", task_id="src") == 0
    assert rp.wake_for_completed_task(biz, project_id="p-source", task_id="new") == 1
    for guard in (
        "suspended_at = now()",
        "locked_by = 'busy', locked_until = now() + interval '5 minutes'",
        """stage_detail = '{"firstFrame":{"sourceFrameTaskId":"new","review":{}}}'""",
        "status = 'AWAIT_CONFIRM'",
    ):
        biz.execute(
            f"UPDATE replica_pipeline_tasks SET next_poll_at = now() + interval '5 minutes', "
            f"{guard} WHERE id = %s",
            (key,),
        )
        assert rp.wake_for_completed_task(biz, project_id="p-source", task_id="new") == 0
        biz.execute(
            """UPDATE replica_pipeline_tasks SET suspended_at = NULL, locked_by = NULL,
               locked_until = NULL, stage_detail = '{"firstFrame":{"sourceFrameTaskId":"new"}}'
               WHERE id = %s""",
            (key,),
        )


def test_wake_first_frame_review_pulls_only_review_waiters_forward(
    biz: BusinessConnection,
) -> None:
    """客户选定首帧后只唤醒「正在等选图」的那一条，其余任务的下一次轮询时间不动。"""
    biz.execute("DELETE FROM replica_pipeline_tasks")
    waiting = _seed(biz, status=rp.STATUS_FIRST_FRAMING, slot="wake-wait", poll_offset_seconds=300)
    _mark_waiting_for_first_frame_choice(biz, waiting)
    busy = _seed(biz, status=rp.STATUS_FIRST_FRAMING, slot="wake-busy", poll_offset_seconds=300)
    composing = _seed(biz, status=rp.STATUS_COMPOSING, slot="wake-compose", poll_offset_seconds=300)
    # 同项目之外的等选图任务、以及别的状态即便带着同样的标记，也不该被唤醒。
    _mark_waiting_for_first_frame_choice(biz, composing)

    assert rp.wake_first_frame_review(biz, project_id="p-wake-wait") == 1

    # 与库内时钟比较，避免测试机与数据库时钟有偏差时误判。
    woken = biz.execute(
        "SELECT next_poll_at <= clock_timestamp() AS due FROM replica_pipeline_tasks WHERE id = %s",
        (waiting,),
    ).fetchone()
    untouched = biz.execute(
        "SELECT next_poll_at > clock_timestamp() + interval '4 minutes' AS deferred "
        "FROM replica_pipeline_tasks WHERE id = ANY(%s)",
        ([busy, composing],),
    ).fetchall()
    assert woken is not None and woken["due"]
    assert len(untouched) == 2
    assert all(row["deferred"] for row in untouched)
    # 已经唤醒过的不重复改写。
    assert rp.wake_first_frame_review(biz, project_id="p-wake-wait") == 0
    assert rp.wake_first_frame_review(biz, project_id="p-without-pipeline") == 0


def test_enqueued_timeout_exits_failed_directly(biz: BusinessConnection) -> None:
    """排队超时（m2-r1#1）：ENQUEUED 无子任务时经 FAILED 直落（转换表出口）。"""
    pipeline_id = _seed(biz, slot="queue-timeout", created_offset_seconds=-25 * 3600)
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None
    row = biz.execute(
        "SELECT * FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None
    assert rp.check_deadlines(biz, row, now=datetime.now(UTC)) is True
    target = rp.settle_failure(biz, lease, code="QUEUE_TIMEOUT", message="排队超时")
    assert target == rp.STATUS_FAILED


def test_effective_elapsed_accepts_naive_timestamps() -> None:
    """无时区的时间字面量按 UTC 处理：带时区的 now 直接相减会抛 TypeError，
    而 drive 异常会被 worker 吞掉重试，任务会永远打转。"""
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    plain = {
        "created_at": datetime(2026, 12, 24, 11, 0),
        "suspended_seconds_total": 0,
        "suspended_at": None,
        "stage_detail": {},
    }
    assert rp.effective_elapsed_seconds(plain, now=now) == 3600.0
    with_suspension = {
        "created_at": "2026-12-24T11:00:00",
        "suspended_seconds_total": 600,
        "suspended_at": datetime(2026, 12, 24, 11, 30),
        "stage_detail": {"storyboardReviewWaitSeconds": 300},
    }
    assert rp.effective_elapsed_seconds(with_suspension, now=now) == 900.0


def test_worker_drive_failure_log_identifies_pipeline(caplog: pytest.LogCaptureFixture) -> None:
    """编排推进异常日志要带任务号、状态与阶段，便于运维定位。"""
    from types import SimpleNamespace

    from app import generation_worker as worker

    lease = SimpleNamespace(id="rplc-log", status="FIRST_FRAMING", stage="first_frame")
    with caplog.at_level("WARNING"):
        worker._log_replica_drive_failure(lease, RuntimeError("boom"))

    assert "pipeline=rplc-log" in caplog.text
    assert "status=FIRST_FRAMING" in caplog.text
    assert "stage=first_frame" in caplog.text
    assert "RuntimeError: boom" in caplog.text


def test_deadline_exempts_post_confirm_stages(biz: BusinessConnection) -> None:
    """晚确认豁免（m2-r1#4）：确认点之后（GENERATING/观察态）不受执行期限约束."""
    late_generate = _seed(
        biz, status=rp.STATUS_GENERATING, slot="late-gen", created_offset_seconds=-48 * 3600
    )
    late_review = _seed(
        biz,
        status=rp.STATUS_NEEDS_REVIEW,
        slot="late-review",
        created_offset_seconds=-48 * 3600,
    )
    row_generate = biz.execute(
        "SELECT * FROM replica_pipeline_tasks WHERE id = %s", (late_generate,)
    ).fetchone()
    row_review = biz.execute(
        "SELECT * FROM replica_pipeline_tasks WHERE id = %s", (late_review,)
    ).fetchone()
    assert row_generate is not None and row_review is not None
    assert rp.check_deadlines(biz, row_generate, now=datetime.now(UTC)) is False
    assert rp.check_deadlines(biz, row_review, now=datetime.now(UTC)) is False


@pytest.mark.parametrize(
    "writer",
    ["release_lease", "set_next_poll", "advance_status", "settle_failure", "defer_review"],
)
def test_lease_expiry_enforced_across_transaction_boundary(
    biz: BusinessConnection, writer: str
) -> None:
    """租约过期判定用 clock_timestamp（m2-r2#2）：同事务跨过到期点后，
    各写入口的预检查/条件 UPDATE 都必须拒绝，且数据库保持不变（m2-r2#4）."""
    biz.execute("DELETE FROM replica_pipeline_tasks")
    status = rp.STATUS_GENERATING if writer == "defer_review" else rp.STATUS_IMPORTING
    pipeline_id = _seed(biz, status=status, slot="expiry")
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None
    # 租约拨到 1.5 秒后：预检查此刻通过，pg_sleep(2) 跨过到期点后判定必须翻转。
    biz.execute(
        "UPDATE replica_pipeline_tasks SET locked_until = clock_timestamp() "
        "+ interval '1.5 seconds' WHERE id = %s",
        (pipeline_id,),
    )
    before = biz.execute(
        "SELECT status, locked_by, attempt FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    biz.execute("SELECT pg_sleep(2)")
    with pytest.raises(rp.ReplicaPipelineError) as excinfo:
        if writer == "release_lease":
            rp.release_lease(biz, lease)
        elif writer == "set_next_poll":
            rp.set_next_poll(biz, lease, wait_failures=1)
        elif writer == "defer_review":
            rp.defer_generation_review(biz, lease, code="GENERATION_BATCH_MISSING")
        elif writer == "advance_status":
            rp.advance_status(biz, lease, rp.STATUS_ANALYZING)
        else:
            rp.settle_failure(biz, lease, code="X", message="x")
    assert excinfo.value.code == "REPLICA_PIPELINE_LEASE_LOST"
    # 数据库状态不变（条件 UPDATE 未生效）。_NamedRow 无值相等语义，
    # 提取字段值比较（m2-r2 复审：身份比较恒假）。
    after = biz.execute(
        "SELECT status, locked_by, attempt FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert after is not None and before is not None
    assert (
        after["status"],
        after["locked_by"],
        after["attempt"],
    ) == (
        before["status"],
        before["locked_by"],
        before["attempt"],
    )
