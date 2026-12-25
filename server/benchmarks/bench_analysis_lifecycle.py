"""真实 PG 任务领取、发布、计费基准。模型和存储为本地替身，建库和造数不计时。"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from unittest.mock import patch

import psycopg

from benchmarks import bench_kit as kit


def run(samples: int) -> dict:
    from test_replica_prompt_tasks import _ledger, _wallet, seed_worker_video_task

    from app import generation_worker as worker
    from app.analysis import FakeGemini
    from app.db_pg import close_pg_pool
    from app.storage import FakeStorageAdapter

    kit.quiet_logging()
    if kit.ADMIN_DSN_ENV not in os.environ:
        raise ValueError("请显式指定本机隔离基准集群")
    dsn = kit.prepare_bench_database()
    kit.BenchKeys().apply(dsn=dsn)
    model = FakeGemini()
    storage = FakeStorageAdapter(provider="cos", bucket="bucket")
    results = {}
    try:
        with (
            patch("app.replica_prompt.build_long_video_provider", return_value=model),
            patch.object(worker, "_reconcile_due", return_value=False),
            patch.object(worker, "_recharge_sweep_due", return_value=False),
        ):
            for kind in ("analysis", "replica_prompt"):
                timings = []
                for index in range(samples + 2):
                    seed_worker_video_task(dsn, kind)
                    with kit.stat_window() as window:
                        cpu_started = time.process_time()
                        started = time.perf_counter()
                        processed = worker.run_pg_worker_once(
                            worker_id="worker-a",
                            storage=storage,
                            analysis_provider=model,
                            max_tasks=1,
                        )
                        wall_ms = (time.perf_counter() - started) * 1000
                        cpu_ms = (time.process_time() - cpu_started) * 1000
                    assert processed == 1
                    assert _wallet(dsn) == (9, 0)
                    assert _ledger(dsn) == ["RESERVE", "SETTLE"]
                    with psycopg.connect(dsn) as pg:
                        assert pg.execute(
                            f"SELECT status, result_version_id IS NOT NULL FROM {kind}_tasks"
                        ).fetchall() == [("SUCCEEDED", True)]
                        assert pg.execute(
                            "SELECT status, usage_amount, cost_fen FROM operation_cost_records"
                        ).fetchall() == [("ACTUAL", 1, 9)]
                    if index >= 2:
                        timings.append(
                            {
                                "status": "SUCCEEDED",
                                "wall_ms": wall_ms,
                                "cpu_ms": cpu_ms,
                                "exec_ms": window["exec_ms"],
                                "statements": window["statements"],
                                "transactions": window["transactions"],
                                "cost_updates": sum(
                                    entry["calls"]
                                    for entry in window["tally"]
                                    if entry["query"].startswith(
                                        "UPDATE operation_cost_records SET usage_amount"
                                    )
                                ),
                            }
                        )
                results[kind] = {
                    "summary": kit.summarize(timings),
                    "samples": timings,
                    "sql": window["tally"],
                }
    finally:
        close_pg_pool()
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples 必须为正整数")
    data = run(args.samples)
    args.output.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
