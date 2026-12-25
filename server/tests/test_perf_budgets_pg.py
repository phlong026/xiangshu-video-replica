"""性能预算回归（PERF-BASELINE-20261225）。

钉住三个与机器快慢无关的硬指标，防止悄悄回退（毫秒级耗时在不同机器上不稳，
不进断言；要量耗时用 ``server/benchmarks`` 下的基准脚本）：

- 工作台轮询会打到的只读接口：单个请求的 SQL 语句数上限；
- 生成 Worker 空闲一轮的 SQL 语句数上限——生产常驻 4 个 Worker、每秒各一轮，
  空闲成本按这个数线性放大；
- 一键复刻编排等待子任务时的轮询退避上限——每次阶段交接的空等时间。

语句在游标处计数（``benchmarks.bench_kit.counting_execute``），不依赖服务端
扩展，CI 的 PG 夹具同样成立。预算只能随优化下调；要上调必须在评审里说明
多出来的每一条查询为什么必要。

专属库 ``perf_budgets_test``，migrated to head；真实 ``app.main:app`` 与真实
客户会话，不覆写任何依赖。
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from pg_test_kit import (
    create_test_database,
    drop_test_database,
    require_pg_or_explicit_skip,
    resolve_test_dsn,
    upgrade_test_database_to_head,
)

from app.db_pg import close_pg_pool

PERF_DB = "perf_budgets_test"

# 工作台 20 秒轮询、消息角标、项目列表、充值页计费目录：一个标签页空闲时
# 每分钟会打到的全部只读接口。
READ_ENDPOINT_BUDGETS: tuple[tuple[str, int], ...] = (
    ("/health", 0),
    ("/api/studio/stats", 13),
    ("/api/generation-batches?limit=20", 13),
    ("/api/viral/replica-pipelines?limit=20", 13),
    ("/api/oral/tasks?limit=20", 13),
    ("/api/studio/messages/summary", 18),
    ("/api/projects", 12),
    ("/api/customer/wallet", 16),
    ("/api/customer/billing/catalog", 13),
)
IDLE_ROUND_STATEMENT_BUDGET = 71
POLL_BACKOFF_SECONDS_BUDGET = 30


@pytest.fixture(scope="module", autouse=True)
def _require_pg() -> None:
    require_pg_or_explicit_skip()


@pytest.fixture(scope="module")
def perf_env(monkeypatch_module: Any) -> Iterator[dict[str, Any]]:
    """专属库 + 基准 kit 指向测试夹具所在实例 + 完整应用 + 一个真实客户会话。"""
    from benchmarks import bench_kit as bk

    admin = resolve_test_dsn().rsplit("/", 1)[0] + "/postgres"
    dsn = create_test_database(PERF_DB, admin_dsn=admin)
    upgrade_test_database_to_head(dsn)
    saved = dict(os.environ)
    monkeypatch_module.setattr(bk, "BENCH_DB", PERF_DB)
    monkeypatch_module.setenv(bk.ADMIN_DSN_ENV, admin)
    try:
        bk.BenchKeys().apply(dsn=dsn)
        with bk.full_app_client() as client:
            customer = bk.activate_customer(client, label="perf")
            yield {
                "dsn": dsn,
                "client": client,
                "headers": customer["headers"],
                "user_id": customer["user_id"],
            }
    finally:
        close_pg_pool()
        # Windows 重新写入空值会删除子进程所需的 Git 配置，只还原发生变化的变量。
        for key in os.environ.keys() - saved.keys():
            del os.environ[key]
        for key, value in saved.items():
            if os.environ.get(key) != value:
                os.environ[key] = value
        drop_test_database(PERF_DB, admin_dsn=admin)


@pytest.fixture(scope="module")
def monkeypatch_module() -> Any:
    """模块级环境改动需要跨用例存活到模块结束才还原。"""
    from _pytest.monkeypatch import MonkeyPatch

    patch = MonkeyPatch()
    yield patch
    patch.undo()


@pytest.fixture(autouse=True)
def _count_statements(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from benchmarks import bench_kit as bk

    monkeypatch.setattr(psycopg.Cursor, "execute", bk.counting_execute())
    yield


def _measure(perf_env: dict[str, Any], method: str, path: str) -> dict[str, Any]:
    from benchmarks import bench_kit as bk

    kwargs = {} if path == "/health" else {"headers": perf_env["headers"]}
    perf_env["client"].request(method, path, **kwargs)  # 预热：惰性导入与连接建立不计入
    with bk.stat_window() as window:
        response = perf_env["client"].request(method, path, **kwargs)
    assert response.status_code == 200, response.text
    return window


@pytest.mark.parametrize(("path", "budget"), READ_ENDPOINT_BUDGETS)
def test_read_endpoint_statement_budget(perf_env: dict[str, Any], path: str, budget: int) -> None:
    window = _measure(perf_env, "GET", path)
    assert window["statements"] <= budget, (
        f"GET {path} 用了 {window['statements']} 条 SQL，超过预算 {budget}：\n"
        + "\n".join(f"  x{item['calls']} {item['query']}" for item in window["tally"])
    )


def test_quote_uses_one_price_for_total_and_unit(perf_env: dict[str, Any]) -> None:
    from app.billing_routes import _billing_quote_result
    from benchmarks import bench_kit as bk

    with psycopg.connect(perf_env["dsn"]) as raw, raw.transaction(force_rollback=True):
        raw.execute(
            "INSERT INTO billing_tariffs(service, enabled, unit_credits, unit_rounding) "
            "VALUES ('asr', true, 2.5, 'exact') ON CONFLICT(service) DO UPDATE "
            "SET enabled=true, unit_credits=2.5, unit_rounding='exact'"
        )
        with bk.stat_window() as window:
            quote = _billing_quote_result(
                raw,
                service="asr",
                units=Decimal("0.4"),
                user_id=perf_env["user_id"],
                request_id="quote-budget",
            )
    assert quote["credits"] == "1"
    assert quote["final_unit_credits"] == "3"
    assert window["statements"] <= 5, window["tally"]


def test_idle_worker_round_statement_budget(
    perf_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """空库上跑一轮生产 Worker 轮次：找不到任何任务也要发的 SQL 有上限。"""
    from app import generation_worker
    from app.storage import FakeStorageAdapter
    from benchmarks import bench_kit as bk

    close_pg_pool()
    # 空库没有对象存储配置；用内存替身，保留每轮读配置的那一个事务。
    storage = FakeStorageAdapter(provider="cos", bucket="perf-idle")
    monkeypatch.setattr(generation_worker, "get_media_storage", lambda conn: storage)
    generation_worker.run_pg_worker_round(worker_id="perf-idle-warmup")  # 让各节流扫描先到期一轮
    with bk.stat_window() as window:
        processed = generation_worker.run_pg_worker_round(worker_id="perf-idle")
    close_pg_pool()
    assert processed == 0
    assert window["statements"] <= IDLE_ROUND_STATEMENT_BUDGET, (
        f"空闲一轮用了 {window['statements']} 条 SQL，超过预算 {IDLE_ROUND_STATEMENT_BUDGET}：\n"
        + "\n".join(f"  x{item['calls']} {item['query']}" for item in window["tally"])
    )


def test_pipeline_poll_backoff_within_budget() -> None:
    from app.replica_pipeline import POLL_BACKOFF_INITIAL_SECONDS, _backoff_seconds

    assert POLL_BACKOFF_INITIAL_SECONDS <= POLL_BACKOFF_SECONDS_BUDGET
    # 驱动器等待子任务时固定按 wait_failures=1 退避，即每次阶段交接的空等上限。
    assert _backoff_seconds(1) <= POLL_BACKOFF_SECONDS_BUDGET
