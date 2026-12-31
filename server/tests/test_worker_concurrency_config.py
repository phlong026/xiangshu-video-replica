"""并发改造的配置解析与对账节流（纯单元测试，不依赖数据库）。

覆盖本次改动中不涉及 SQL 的部分：

- ``_worker_concurrency``：CLI 优先 / 环境变量兜底 / 默认串行；
- ``_reconcile_interval_seconds``：默认周期与非法值回退；
- ``_reconcile_due``：进程内节流语义（这是把对账移出 worker 热路径的关键）；
- ``run_forever_pg``：``concurrency<=1`` 时必须走历史串行路径（向后兼容）；
- ``run_forever_pg`` / ``_idle_wait``：优雅停机语义
  （P1-3：SIGTERM 后在途一轮跑完、不再开新一轮，空闲等待小片观察停机标志）。

涉及数据库的两处改动——对账候选 SQL 的放宽与加锁、R1 缺秒数兜底结算——
由 PG 套件覆盖，不在本文件的范围内。
"""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

# 必须在导入 app 模块前设置：审计写入依赖该密钥。
os.environ.setdefault(
    "VIDEO_REPLICA_ADMIN_SESSION_HMAC_KEY",
    "test-key-for-worker-concurrency-tests-minimum-48-bytes-long-0000",
)

import pytest
from fastapi import HTTPException

import app.generation_worker as generation_worker
from app import prompt_optimizer, replica_pipeline, usage_billing, viral_collection
from app.generation_worker import (
    _DEFAULT_RECONCILE_INTERVAL_SECONDS,
    _RECONCILE_INTERVAL_ENV,
    _WORKER_CONCURRENCY_ENV,
)
from app.storage import FakeStorageAdapter


def test_worker_concurrency_defaults_to_serial(monkeypatch: pytest.MonkeyPatch) -> None:
    """既无 CLI 也无环境变量时默认串行，与改造前行为一致。"""
    monkeypatch.delenv(_WORKER_CONCURRENCY_ENV, raising=False)
    assert generation_worker._worker_concurrency() == 1


def test_worker_concurrency_prefers_cli_over_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_WORKER_CONCURRENCY_ENV, "6")
    assert generation_worker._worker_concurrency(3) == 3


def test_worker_concurrency_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_WORKER_CONCURRENCY_ENV, "4")
    assert generation_worker._worker_concurrency() == 4


def test_worker_concurrency_floors_invalid_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """非法值必须回退到 1，而不是让 worker 起不来。"""
    monkeypatch.setenv(_WORKER_CONCURRENCY_ENV, "not-a-number")
    assert generation_worker._worker_concurrency() == 1


@pytest.mark.parametrize("raw", ["0", "-3"])
def test_worker_concurrency_never_below_one(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv(_WORKER_CONCURRENCY_ENV, raw)
    assert generation_worker._worker_concurrency() == 1


def test_reconcile_interval_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_RECONCILE_INTERVAL_ENV, raising=False)
    assert generation_worker._reconcile_interval_seconds() == _DEFAULT_RECONCILE_INTERVAL_SECONDS


def test_reconcile_interval_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_RECONCILE_INTERVAL_ENV, "5")
    assert generation_worker._reconcile_interval_seconds() == 5.0


def test_reconcile_interval_floors_invalid_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_RECONCILE_INTERVAL_ENV, "abc")
    assert generation_worker._reconcile_interval_seconds() == _DEFAULT_RECONCILE_INTERVAL_SECONDS


def test_reconcile_due_throttles_within_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """首次到点放行，窗口内不再放行——旧实现是每轮都跑。"""
    monkeypatch.setattr(generation_worker, "_reconcile_deadline", 0.0)
    monkeypatch.setenv(_RECONCILE_INTERVAL_ENV, "3600")
    assert generation_worker._reconcile_due() is True
    assert generation_worker._reconcile_due() is False


def test_reconcile_due_always_true_at_zero_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    """周期 0 表示每轮都尝试，保留给排障使用。"""
    monkeypatch.setattr(generation_worker, "_reconcile_deadline", 0.0)
    monkeypatch.setenv(_RECONCILE_INTERVAL_ENV, "0")
    assert generation_worker._reconcile_due() is True
    assert generation_worker._reconcile_due() is True


def test_run_forever_pg_keeps_serial_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """concurrency<=1 必须走历史串行循环，不得改变既有部署行为。"""
    seen: list[tuple[str, int, bool]] = []

    def fake_round(*, worker_id: str, viral_collection: bool) -> int:
        seen.append((worker_id, threading.get_ident(), viral_collection))
        return 1

    def fake_pool(**_: object) -> None:
        raise AssertionError("concurrency<=1 时不应进入线程池路径")

    monkeypatch.setattr(generation_worker, "run_pg_worker_round", fake_round)
    monkeypatch.setattr(generation_worker, "ThreadPoolExecutor", fake_pool)

    for n in (1, 0):
        limit = len(seen) + 1
        generation_worker.run_forever_pg(
            worker_id=f"w-{n}",
            idle_seconds=0.0,
            concurrency=n,
            stop_requested=lambda: len(seen) >= limit,
        )
    assert seen == [("w-1", threading.get_ident(), False), ("w-0", threading.get_ident(), False)]


def test_serial_loop_finishes_in_flight_round_then_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-3：停机请求后不再开新一轮，但在途一轮必须照常跑完。"""
    rounds = {"count": 0}

    def fake_round(*, worker_id: str, viral_collection: bool = False) -> int:
        rounds["count"] += 1
        return 1

    monkeypatch.setattr(generation_worker, "run_pg_worker_round", fake_round)
    generation_worker.run_forever_pg(
        worker_id="w-stop",
        idle_seconds=0.0,
        viral_collection=False,
        stop_requested=lambda: rounds["count"] >= 1,
    )
    assert rounds["count"] == 1


def test_concurrent_loop_runs_one_batch_after_stop_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """并发路径同语义：停机前已提交的一批跑完，不再开第二批。"""
    rounds = {"count": 0}

    def fake_round(*, worker_id: str, viral_collection: bool = False) -> int:
        rounds["count"] += 1
        return 1

    monkeypatch.setattr(generation_worker, "run_pg_worker_round", fake_round)
    generation_worker.run_forever_pg(
        worker_id="w-batch",
        idle_seconds=0.0,
        concurrency=3,
        stop_requested=lambda: rounds["count"] >= 3,
    )
    assert rounds["count"] == 3

    # 早已请求停机时，一批也不应启动。
    rounds["count"] = 0
    generation_worker.run_forever_pg(
        worker_id="w-stopped",
        idle_seconds=0.0,
        concurrency=3,
        stop_requested=lambda: True,
    )
    assert rounds["count"] == 0


def test_idle_wait_observes_stop_promptly() -> None:
    """空闲等待切成小片：停机标志不必等满 idle_seconds 才被看到。"""
    deadline = {"stop_at": time.monotonic() + 0.3}
    started = time.monotonic()
    generation_worker._idle_wait(5.0, lambda: time.monotonic() >= deadline["stop_at"])
    assert time.monotonic() - started < 2.0


@pytest.mark.parametrize("concurrency", [1, 3])
@pytest.mark.parametrize("error", [RuntimeError("失联"), HTTPException(503)])
def test_event_loop_recovers_after_failed_round(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    concurrency: int,
    error: Exception,
) -> None:
    rounds: list[tuple[str, int, bool]] = []
    owner = threading.get_ident()

    def run(*, worker_id: str, viral_collection: bool) -> int:
        rounds.append((worker_id, threading.get_ident(), viral_collection))
        if len(rounds) <= concurrency:
            raise error
        return 1

    monkeypatch.setattr(generation_worker, "run_pg_worker_round", run)
    generation_worker.run_forever_pg(
        worker_id="w",
        concurrency=concurrency,
        idle_seconds=0,
        viral_collection=True,
        stop_requested=lambda: len(rounds) >= 2 * concurrency,
    )
    assert len(rounds) == 2 * concurrency
    assert all(viral for _, _, viral in rounds)
    assert all((thread == owner) == (concurrency == 1) for _, thread, _ in rounds)
    assert all(name == "w" if concurrency == 1 else name.startswith("w-") for name, _, _ in rounds)
    assert "generation worker" in caplog.text


# ---------------------------------------------------------------------------
# M3（2026-11-15 审计修复）：待支付订单 sweep 的节流与入口冒烟（纯单元）。
# ---------------------------------------------------------------------------


def test_recharge_sweep_interval_default_override_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(generation_worker._RECHARGE_SWEEP_INTERVAL_ENV, raising=False)
    assert (
        generation_worker._recharge_sweep_interval_seconds()
        == generation_worker._DEFAULT_RECHARGE_SWEEP_INTERVAL_SECONDS
    )
    monkeypatch.setenv(generation_worker._RECHARGE_SWEEP_INTERVAL_ENV, "5")
    assert generation_worker._recharge_sweep_interval_seconds() == 5.0
    monkeypatch.setenv(generation_worker._RECHARGE_SWEEP_INTERVAL_ENV, "bogus")
    assert (
        generation_worker._recharge_sweep_interval_seconds()
        == generation_worker._DEFAULT_RECHARGE_SWEEP_INTERVAL_SECONDS
    )


def test_recharge_sweep_due_throttles(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(generation_worker._RECHARGE_SWEEP_INTERVAL_ENV, "60")
    generation_worker._recharge_sweep_deadline = 0.0
    assert generation_worker._recharge_sweep_due() is True
    # 刚跑过立刻再问：未到点。
    assert generation_worker._recharge_sweep_due() is False
    generation_worker._recharge_sweep_deadline = 0.0
    assert generation_worker._recharge_sweep_due() is True


def test_recharge_sweep_entry_is_safe_on_non_pg_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """评审 P1 回归：入口在任何数据库配置下都不得抛异常打断任务循环。

    旧实现把模式枚举写错（POSTGRES，实际成员是 POSTGRESQL）且判断在
    try 之外——AttributeError 会直接炸掉当轮 worker。
    """
    monkeypatch.setenv("VIDEO_REPLICA_DATABASE_URL", "sqlite:///:memory:")
    # 不得 raise；非 PG 配置下静默返回。
    generation_worker._run_recharge_order_sweep_once()


_CLAIMS = (
    "acquire_replica_pipeline",
    "acquire_viral_import_task",
    "claim_oral_work",
    "acquire_generation_work",
    "acquire_character_generation_task",
    "acquire_analysis_task",
    "acquire_replica_prompt_task",
    "acquire_script_rewrite_task",
    "acquire_script_from_audio_task",
    "acquire_generation_reconcile_operation",
    "_run_pg_source_frame_once",
    "acquire_first_frame_task",
    "acquire_character_sheet_task",
)


@pytest.fixture()
def worker_cycle(monkeypatch: pytest.MonkeyPatch):
    worker = generation_worker
    active = []
    calls = []
    pending = {}

    @contextmanager
    def transaction():
        assert not active
        active.append(SimpleNamespace())
        try:
            yield active[0]
        finally:
            active.pop()

    def claim(name):
        def take(*args, **kwargs):
            assert bool(active) == (name not in {"prompt", "_run_pg_source_frame_once"})
            calls.append(name)
            return pending.pop(name, None)

        return take

    monkeypatch.setattr(worker, "pg_transaction", transaction)
    monkeypatch.setattr(worker, "_input_work", lambda: (True, True))
    monkeypatch.setattr(worker, "_render_work", lambda: (True, True))
    monkeypatch.setattr(worker, "_follow_up_work", lambda: (True, True, True, True))
    monkeypatch.setattr(worker, "_cleanup_audio_objects", lambda *args: None)
    monkeypatch.setattr(worker, "sweep_replica_pipelines", lambda **kwargs: None)
    monkeypatch.setattr(worker, "_reconcile_due", lambda: False)
    monkeypatch.setattr(worker, "_recharge_sweep_due", lambda: False)
    monkeypatch.setattr(prompt_optimizer, "run_prompt_task", claim("prompt"))
    monkeypatch.setattr(replica_pipeline, "acquire_replica_pipeline", claim(_CLAIMS[0]))
    for name in _CLAIMS[1:]:
        monkeypatch.setattr(worker, name, claim(name))

    def run(limit=None):
        count = worker.run_pg_worker_once(
            worker_id="worker",
            storage=FakeStorageAdapter(provider="cos", bucket="qa"),
            max_tasks=limit,
        )
        assert not active
        return count

    return run, calls, pending, active


def test_worker_order_and_limit_even_after_drive_failure(worker_cycle, monkeypatch):
    run, calls, pending, active = worker_cycle
    assert run() == 0
    assert calls == ["prompt", *_CLAIMS]
    calls.clear()
    pending.update(prompt=True, acquire_replica_pipeline=object())

    def fail(*args):
        assert active
        raise RuntimeError("drive failed")

    def logged(lease, exc):
        assert not active and str(exc) == "drive failed"
        calls.append("logged")

    monkeypatch.setattr(generation_worker, "_drive_replica_pipeline", fail)
    monkeypatch.setattr(generation_worker, "_log_replica_drive_failure", logged)
    assert run(2) == 2
    assert calls == ["prompt", _CLAIMS[0], "logged"]


@pytest.mark.parametrize(
    ("outcome", "limit", "claims", "imported"),
    [
        ("advanced", 1, 1, False),
        ("advanced", 2, 2, False),
        ("advanced", 4, 3, True),
        ("waiting", 1, 3, True),
        ("retrying", 2, 1, True),
        ("suspended", 2, 1, True),
        ("failed", 2, 1, True),
    ],
)
def test_pipeline_yields_to_import_within_limit(
    worker_cycle, monkeypatch, outcome, limit, claims, imported
):
    run, calls, pending, active = worker_cycle
    monkeypatch.setattr(generation_worker, "_input_work", lambda: (False, True))
    pending["acquire_viral_import_task"] = "import"

    def acquire(conn, *, worker_id):
        assert active and worker_id == "worker"
        calls.append("pipeline")
        return SimpleNamespace(status=replica_pipeline.STATUS_ANALYZING, sequence=len(calls))

    def drive(conn, lease):
        assert active and lease.sequence == len(calls)
        return outcome

    def publish(lease, storage):
        assert not active and lease == "import"
        calls.append("imported")

    monkeypatch.setattr(replica_pipeline, "acquire_replica_pipeline", acquire)
    monkeypatch.setattr(generation_worker, "_drive_replica_pipeline", drive)
    monkeypatch.setattr(generation_worker, "_run_viral_import", publish)
    assert run(limit) == limit
    assert calls == ["pipeline"] * claims + ([_CLAIMS[1], "imported"] if imported else [])


def test_waiting_pipeline_does_not_hide_next_ready_lease(worker_cycle, monkeypatch):
    run, calls, _, _ = worker_cycle
    leases = iter(["waiting", "advanced"])

    def acquire(conn, *, worker_id):
        lease = next(leases)
        calls.append(lease)
        return SimpleNamespace(status=replica_pipeline.STATUS_ANALYZING, outcome=lease)

    monkeypatch.setattr(replica_pipeline, "acquire_replica_pipeline", acquire)
    monkeypatch.setattr(
        generation_worker, "_drive_replica_pipeline", lambda conn, lease: lease.outcome
    )
    assert run(1) == 1
    assert calls == ["prompt", "waiting", "advanced"]


def test_waiting_pipeline_does_not_trigger_another_scan(worker_cycle, monkeypatch):
    run, calls, pending, _ = worker_cycle
    pending[_CLAIMS[0]] = SimpleNamespace(status=replica_pipeline.STATUS_ANALYZING)
    monkeypatch.setattr(generation_worker, "_drive_replica_pipeline", lambda *_: "waiting")
    assert run() == 0
    assert calls == ["prompt", _CLAIMS[0], *_CLAIMS]


def test_draining_pipeline_keeps_its_turn_before_child_cancellation(worker_cycle, monkeypatch):
    run, calls, pending, _ = worker_cycle
    pending[_CLAIMS[0]] = SimpleNamespace(status=replica_pipeline.STATUS_DRAINING)
    monkeypatch.setattr(generation_worker, "_drive_replica_pipeline", lambda *_: "waiting")
    assert run(1) == 1
    assert calls == ["prompt", _CLAIMS[0]]


def test_empty_inputs_do_not_skip_video_or_preclaim_follow_up(worker_cycle, monkeypatch):
    run, calls, pending, _ = worker_cycle
    monkeypatch.setattr(generation_worker, "_input_work", lambda: (False, False))
    pending["acquire_generation_work"] = {"id": "video", "created_by_user_id": "u", "attempt": 1}
    monkeypatch.setattr(generation_worker, "_run_pg_generation_step", lambda **kwargs: None)
    assert run(1) == 1
    assert calls == ["claim_oral_work", "acquire_generation_work"]


@pytest.mark.parametrize(
    ("status", "platform", "claims"),
    [
        (replica_pipeline.STATUS_ENQUEUED, "douyin", 1),
        (replica_pipeline.STATUS_ENQUEUED, "upload", 2),
        (replica_pipeline.STATUS_IMPORTING, "upload", 1),
        (replica_pipeline.STATUS_COMPOSING, "douyin", 1),
    ],
)
def test_pipeline_hands_off_to_child_before_next_poll(
    worker_cycle, monkeypatch, status, platform, claims
):
    run, calls, pending, active = worker_cycle
    monkeypatch.setattr(generation_worker, "_input_work", lambda: (False, True))
    pending[_CLAIMS[0]] = SimpleNamespace(status=status, platform=platform)
    pending["acquire_generation_work"] = object()

    def drive(*args):
        assert active
        pending["acquire_viral_import_task"] = "import"
        return "advanced"

    def imported(lease, storage):
        assert not active and lease == "import"
        calls.append("imported")

    monkeypatch.setattr(generation_worker, "_drive_replica_pipeline", drive)
    monkeypatch.setattr(generation_worker, "_run_viral_import", imported)
    assert run(2) == 2
    assert calls == [_CLAIMS[0]] * claims + [_CLAIMS[1], "imported"]
    assert set(pending) == {"acquire_generation_work"}


def test_oral_arriving_after_import_precedes_queued_video_at_limit(worker_cycle, monkeypatch):
    run, calls, pending, active = worker_cycle
    pending["acquire_generation_work"] = object()

    def finish_import_scan(*args, **kwargs):
        assert active
        calls.append("acquire_viral_import_task")
        pending["claim_oral_work"] = object()

    monkeypatch.setattr(generation_worker, "acquire_viral_import_task", finish_import_scan)
    monkeypatch.setattr(generation_worker, "_run_oral", lambda *args: True)
    assert run(1) == 1
    assert calls == ["prompt", *_CLAIMS[:3]]
    assert set(pending) == {"acquire_generation_work"}


def test_video_arriving_during_unsuccessful_oral_claim_runs_in_same_cycle(
    worker_cycle, monkeypatch
):
    run, calls, pending, active = worker_cycle
    monkeypatch.setattr(generation_worker, "_render_work", lambda: (True, False))

    def quarantine_expired_oral(*args, **kwargs):
        assert active
        calls.append("claim_oral_work")
        pending["acquire_generation_work"] = {
            "id": "video",
            "created_by_user_id": "owner",
            "attempt": 1,
        }

    monkeypatch.setattr(generation_worker, "claim_oral_work", quarantine_expired_oral)
    monkeypatch.setattr(generation_worker, "_run_pg_generation_step", lambda **kwargs: None)
    assert run(1) == 1
    assert calls == ["prompt", *_CLAIMS[:4]]


def test_oral_preparation_lease_loss_restarts_without_counting(worker_cycle, monkeypatch):
    run, calls, pending, active = worker_cycle
    pending["claim_oral_work"] = SimpleNamespace(record_id="oral", kind="submit")

    def lose(*args):
        assert active
        raise generation_worker.OralLeaseLostError()

    monkeypatch.setattr(generation_worker, "prepare_oral_work", lose)
    assert run(1) == 0
    assert calls == ["prompt", *_CLAIMS[:3], "prompt", *_CLAIMS]


@pytest.mark.parametrize("domain,index", [("analysis", 5), ("generation", 3), ("first_frame", 11)])
@pytest.mark.parametrize("status", ["SUSPENDED", "DRAINING", "DELIVERED"])
def test_submit_denied_is_settled_in_a_new_transaction(
    worker_cycle, monkeypatch, domain, index, status
):
    run, calls, pending, active = worker_cycle
    task = (
        {"id": "sub", "attempt": 2, "status": "SUBMITTING", "created_by_user_id": "u1"}
        if domain == "generation"
        else SimpleNamespace(id="sub", attempt=2)
    )
    pending[_CLAIMS[index]] = task
    transactions = []
    actions = []

    def parent(conn, **kwargs):
        assert kwargs == {"domain": domain, "sub_task_id": "sub"}
        transactions.append(active[0])
        return "pipeline"

    def deny(conn, **kwargs):
        assert kwargs == {
            "domain": domain,
            "sub_task_id": "sub",
            "attempt": 2,
            "pipeline_id": "pipeline",
        }
        assert transactions == active
        return False

    def current(conn, pipeline_id):
        assert pipeline_id == "pipeline" and active[0] is not transactions[0]
        transactions.append(active[0])
        return status

    def stop(conn, *, lease, draining):
        assert active[0] is transactions[1] and lease is task
        actions.append(draining)

    monkeypatch.setattr(replica_pipeline, "pipeline_id_for_sub_task", parent)
    monkeypatch.setattr(replica_pipeline, "issue_submit_intent", deny)
    monkeypatch.setattr(replica_pipeline, "pipeline_status_of", current)
    if domain == "analysis":
        monkeypatch.setattr(generation_worker, "stop_analysis_task_submission", stop)
    else:
        monkeypatch.setattr(
            generation_worker,
            f"cancel_{domain}_task_on_drain",
            lambda conn, lease: stop(conn, lease=lease, draining=True),
        )
        monkeypatch.setattr(
            generation_worker,
            f"hold_{domain}_task_submission",
            lambda conn, lease: stop(conn, lease=lease, draining=False),
        )
    assert run() == 1
    assert actions == [status != "SUSPENDED"]
    first_pass = _CLAIMS if domain == "generation" else _CLAIMS[: index + 1]
    assert calls == ["prompt", *first_pass, "prompt", *_CLAIMS]


@pytest.mark.parametrize("pipeline", [None, "pipeline"])
def test_allowed_analysis_runs_after_intent_commit(worker_cycle, monkeypatch, pipeline):
    run, calls, pending, active = worker_cycle
    pending["acquire_analysis_task"] = SimpleNamespace(id="sub", attempt=1)

    def issue(*args, **kwargs):
        assert active and pipeline
        calls.append("intent")
        return True

    def execute(*args, **kwargs):
        assert not active
        calls.append("paid")

    monkeypatch.setattr(replica_pipeline, "pipeline_id_for_sub_task", lambda *a, **kw: pipeline)
    monkeypatch.setattr(replica_pipeline, "issue_submit_intent", issue)
    monkeypatch.setattr(generation_worker, "_run_video_task", execute)
    assert run(1) == 1
    assert calls == ["prompt", *_CLAIMS[:6], *(["intent"] if pipeline else []), "paid"]


@pytest.fixture()
def execution_trace(monkeypatch):
    events = []
    active = []
    commit_errors = {}

    def read_grant(sql, params):
        assert active and params == ("owner",)
        if "JOIN tenant_memberships" in sql:
            events.append("company")
            return SimpleNamespace(fetchone=lambda: (True, False))
        assert "JOIN sub_account_permissions" in sql
        events.append("feature")
        return SimpleNamespace(
            fetchone=lambda: ("company", ["voice_clone", "avatar_clone", "oral"], False, False)
        )

    @contextmanager
    def transaction():
        assert not active
        conn = SimpleNamespace(rollback=lambda: events.append("rollback"), execute=read_grant)
        active.append(conn)
        try:
            yield conn
            if events[-1] in commit_errors:
                raise commit_errors[events[-1]]
            events.append("commit")
        except Exception:
            events.append("abort")
            raise
        finally:
            active.pop()

    monkeypatch.setattr(generation_worker, "_worker_transaction", transaction)
    return events, active, commit_errors


@pytest.mark.parametrize(
    "kind,outcome,usage",
    [
        ("voice_submit", "submitted", 1),
        ("task_submit", "submitted", "deferred"),
        ("task_submit", "uncertain", None),
        ("avatar_submit", "failed", None),
    ],
)
def test_oral_billing_precedes_delivery(execution_trace, monkeypatch, kind, outcome, usage):
    events, active, _ = execution_trace
    worker = generation_worker
    lease = worker.OralWorkLease(kind, "oral", "worker", "lease", 1, {"owner_user_id": "owner"})
    result = worker.OralWorkResult(outcome)
    vendor = object()

    def prepare(conn, claimed):
        assert active == [conn] and claimed is lease
        events.append("prepare")
        return lease

    def resolve(conn):
        assert active == [conn]
        events.append("resolve")
        return vendor

    def begin(conn, source_id, **kwargs):
        assert active == [conn] and source_id == lease.record_id
        assert kwargs == {"source_kind": lease.billing_service, "user_id": "owner"}
        events.append("begin")
        return "attempt"

    def perform(prepared, **kwargs):
        assert not active and prepared is lease and kwargs["vendor"] is vendor
        events.append("provider")
        return result

    def complete(conn, **kwargs):
        assert active == [conn] and kwargs == {"attempt_id": "attempt", "usage": usage}
        events.append("charge")

    def finalize(conn, **kwargs):
        assert active == [conn] and kwargs == {"lease": lease, "result": result}
        events.append("publish")

    monkeypatch.setattr(worker, "prepare_oral_work", prepare)
    monkeypatch.setattr(worker, "hifly_client_from_settings", resolve)
    monkeypatch.setattr(usage_billing, "begin_source_attempt", begin)
    monkeypatch.setattr(worker, "perform_oral_work", perform)
    monkeypatch.setattr(usage_billing, "complete_attempt", complete)
    monkeypatch.setattr(worker, "finalize_oral_work", finalize)
    assert worker._run_oral(lease, object(), None)
    expected = [
        "prepare",
        "commit",
        "resolve",
        "commit",
        "company",
        "feature",
        "begin",
        "commit",
        "provider",
    ]
    if usage != "deferred":
        expected.extend(["charge", "commit"])
    assert events == [*expected, "publish", "commit"]


@pytest.mark.parametrize("failure", ["prepare", "provider", "publish", "commit"])
def test_oral_discard_only_on_delivery_lease_loss(execution_trace, monkeypatch, failure):
    events, active, commit_errors = execution_trace
    worker = generation_worker
    lease = worker.OralWorkLease(
        "task_archive", "oral", "worker", "lease", 1, {"owner_user_id": "owner"}
    )
    result = worker.OralWorkResult("ready")
    storage = object()
    lost = worker.OralLeaseLostError()

    def prepare(conn, claimed):
        events.append("prepare")
        if failure == "prepare":
            raise lost
        return claimed

    def perform(*args, **kwargs):
        assert not active
        events.append("provider")
        if failure == "provider":
            raise lost
        return result

    def publish(conn, **kwargs):
        events.append("publish")
        if failure == "publish":
            raise lost

    def discard(target, **kwargs):
        assert not active and target is storage
        assert kwargs == {"result": result, "actor_id": "owner"}
        events.append("discard")

    monkeypatch.setattr(worker, "prepare_oral_work", prepare)
    monkeypatch.setattr(worker, "perform_oral_work", perform)
    monkeypatch.setattr(worker, "finalize_oral_work", publish)
    monkeypatch.setattr(worker, "discard_uncommitted_oral_asset", discard)
    if failure == "prepare":
        assert not worker._run_oral(lease, storage, object())
        assert events == ["prepare", "abort"]
        return
    if failure == "commit":
        commit_errors["publish"] = RuntimeError("unknown commit")
    expected = ["prepare", "commit", "commit", "provider"]
    if failure == "publish":
        assert worker._run_oral(lease, storage, object())
        assert events == [*expected, "publish", "abort", "discard"]
    else:
        with pytest.raises(RuntimeError) as raised:
            worker._run_oral(lease, storage, object())
        assert raised.value is (lost if failure == "provider" else commit_errors["publish"])
        assert events == (expected if failure == "provider" else [*expected, "publish", "abort"])


@pytest.mark.parametrize("failure", [None, "provider", "publish", "commit", "lost"])
def test_collection_recovery_after_external_call(execution_trace, monkeypatch, failure):
    events, active, commit_errors = execution_trace
    worker = generation_worker
    lease = worker.ViralRefreshLease("refresh", "worker", "platform", "sort", 1)
    error = RuntimeError("refresh failed")

    def collect(claimed, storage):
        assert not active and claimed is lease
        events.append("provider")
        if failure == "provider":
            raise error

    def complete(conn, **kwargs):
        assert active == [conn] and kwargs == {"lease": lease}
        events.append("publish")
        if failure == "publish":
            raise error

    def fail(conn, **kwargs):
        assert active == [conn] and kwargs == {"lease": lease, "cause": error}
        events.append("fail")
        if failure == "lost":
            raise HTTPException(409, detail={"code": "VIRAL_REFRESH_LEASE_LOST"})

    monkeypatch.setattr(viral_collection, "run_viral_collection", collect)
    monkeypatch.setattr(worker, "complete_viral_refresh_task", complete)
    monkeypatch.setattr(worker, "fail_viral_refresh_task", fail)
    if failure in {"commit", "lost"}:
        commit_errors["publish"] = error
    worker._run_pg_viral_refresh(lease, object())
    expected = ["provider"]
    if failure != "provider":
        expected.extend(["publish", "abort" if failure else "commit"])
    if failure:
        expected.append("fail")
    if failure == "lost":
        expected.append("rollback")
    if failure:
        expected.append("commit")
    assert events == expected


@pytest.mark.parametrize("commit_lost", [False, True])
def test_archiving_wakes_only_after_delivery_commit(execution_trace, monkeypatch, commit_lost):
    events, active, commit_errors = execution_trace
    worker = generation_worker
    lease = {
        "status": "ARCHIVING",
        "project_id": "project",
        "batch_id": "batch",
        "provider_result_url": "https://example.com/video",
        "actual_output_seconds": 7,
    }

    def publish(conn, **kwargs):
        assert active == [conn]
        assert kwargs == {
            "lease": lease,
            "result_url": lease["provider_result_url"],
            "output_seconds": 7,
        }
        events.append("publish")

    def wake(project, batch):
        assert not active and (project, batch) == ("project", "batch")
        events.append("wake")

    monkeypatch.setattr(worker, "finalize_generation_direct_result", publish)
    monkeypatch.setattr(worker, "_wake_replica_parent", wake)
    if commit_lost:
        commit_errors["publish"] = RuntimeError("unknown commit")
        with pytest.raises(RuntimeError, match="unknown commit"):
            worker._run_pg_generation_step(lease=lease, first_frame_storage=object())
        assert events == ["publish", "abort"]
    else:
        worker._run_pg_generation_step(lease=lease, first_frame_storage=object())
        assert events == ["publish", "commit", "wake"]
