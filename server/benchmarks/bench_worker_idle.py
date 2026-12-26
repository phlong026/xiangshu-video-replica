"""生成 Worker 空转成本基准（PERF-BASELINE-20261225）。

生产常驻 4 个生成 Worker，空闲时每秒各跑一整轮 ``run_pg_worker_round``：读存储
配置 → 节流扫描 → 依次到 13 条任务车道上找活。系统完全空闲时这些轮次全是无效
功，却按「Worker 数 × 每秒」线性放大。本基准在空库上连续跑 N 轮，量出：

- 稳态每轮的 SQL 语句数与耗时（机器无关的硬指标是语句数）；
- 首轮（各节流扫描都到期）的语句数；
- 按调用次数排序的语句明细——哪条车道最费。

用法（仓库 server/ 目录）::

    python benchmarks/bench_worker_idle.py --rounds 200
        --out benchmarks/results/worker-idle-baseline.json
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))

import bench_kit as bk  # noqa: E402


def run(rounds: int, out: Path | None, *, fair_pool: bool = False) -> dict[str, Any]:
    from app import generation_worker
    from app.db_pg import close_pg_pool
    from app.storage import FakeStorageAdapter

    dsn = bk.prepare_bench_database()
    bk.BenchKeys().apply(dsn=dsn)
    close_pg_pool()
    bk.quiet_logging()
    if fair_pool:
        # 八个最近活跃、暂无任务的客户，触发整轮游标轮转，不连接供应商。
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            conn.execute("UPDATE runtime_settings SET fair_queue_enabled = true WHERE id = 1")
            conn.execute(
                "INSERT INTO h3_provider_accounts "
                "(id, name, encrypted_api_key, key_digest, concurrency_limit) "
                "VALUES ('bench', 'bench', '', '', 2)"
            )
            conn.execute(
                "INSERT INTO users (id, username, display_name, role) "
                "SELECT 'idle-'||i, 'idle-'||i, 'idle-'||i, 'customer' FROM generate_series(1,8) i"
            )
            conn.execute(
                "INSERT INTO user_queue_cursors (user_id, last_dispatched_at, running_tasks_count) "
                "SELECT id, now() - row_number() OVER (ORDER BY id) * interval '1 second', 0 "
                "FROM users WHERE id LIKE 'idle-%'"
            )
    # 空库没有对象存储配置；用内存替身，保留每轮读配置的那一个事务。
    storage = FakeStorageAdapter(provider="cos", bucket="bench-idle")

    samples: list[dict[str, Any]] = []
    with patch.object(generation_worker, "get_media_storage", lambda conn: storage):
        for index in range(rounds):
            with bk.stat_window(top=60) as window:
                started = time.perf_counter()
                processed = generation_worker.run_pg_worker_round(worker_id=f"bench-idle-{index}")
                wall_ms = (time.perf_counter() - started) * 1000.0
            assert processed == 0
            samples.append(
                {
                    "round": index,
                    "processed": processed,
                    "wall_ms": wall_ms,
                    "statements": window["statements"],
                    "exec_ms": window["exec_ms"],
                }
            )
    close_pg_pool()

    steady = samples[1:]
    statements = sorted(sample["statements"] for sample in steady)
    result: dict[str, Any] = {
        "meta": {"rounds": rounds, "fair_pool": fair_pool, "git_head": _git_head()},
        "first_round": samples[0],
        "steady": {
            "statements_min": statements[0],
            "statements_median": statements[len(statements) // 2],
            "statements_max": statements[-1],
            "wall_ms_median": bk.percentile([s["wall_ms"] for s in steady], 0.5),
            "pg_exec_ms_median": bk.percentile([s["exec_ms"] for s in steady], 0.5),
        },
        # 生产：4 个 Worker、空闲 1 秒一轮。
        "production_idle": {
            "workers": 4,
            "rounds_per_second": 4.0,
            "statements_per_second": 4.0 * statements[len(statements) // 2],
            "statements_per_day": 4.0 * statements[len(statements) // 2] * 86400,
        },
        "samples": samples,
    }
    with (
        patch.object(generation_worker, "get_media_storage", lambda conn: storage),
        bk.stat_window(top=60) as window,
    ):
        generation_worker.run_pg_worker_round(worker_id="bench-idle-detail")
    result["statement_detail"] = window["tally"]
    median = statements[len(statements) // 2]
    print(
        f"first round: {samples[0]['statements']} stmts {samples[0]['wall_ms']:.1f}ms; "
        f"steady: {statements[0]}-{statements[-1]} (median {median}) stmts, "
        f"{result['steady']['wall_ms_median']:.1f}ms/round, "
        f"pg {result['steady']['pg_exec_ms_median']:.2f}ms/round",
        flush=True,
    )
    print(
        f"production idle (4 workers @1Hz): "
        f"{result['production_idle']['statements_per_second']:.0f} stmts/s, "
        f"{result['production_idle']['statements_per_day'] / 1e6:.1f}M stmts/day",
        flush=True,
    )
    print("top statements by calls (one steady round):", flush=True)
    for item in result["statement_detail"][:45]:
        print(f"  x{item['calls']:<3} {item['query'][:150]!r}", flush=True)
    if out is not None:
        bk.write_result(out, result)
    return result


def _git_head() -> str:
    import subprocess

    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=bk.SERVER_DIR, text=True
        ).strip()
    except Exception:  # noqa: BLE001 - 基准元数据拿不到提交号不致命
        return "unknown"


def main() -> None:
    parser = argparse.ArgumentParser(description="生成 Worker 空转成本基准")
    parser.add_argument("--rounds", type=int, default=200)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--fair-pool", action="store_true")
    args = parser.parse_args()
    run(args.rounds, args.out, fair_pool=args.fair_pool)


if __name__ == "__main__":
    main()
