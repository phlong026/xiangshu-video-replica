"""付费重生成及 worker 失败结算基准。仅在本机隔离集群重建 perf_bench_test。

在 server/ 下执行 python benchmarks/bench_regeneration.py --out baseline.json。
计时包含受理、事务提交和返回结果，报价、种子和独立连接复读在窗口外。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import time
from pathlib import Path
from typing import Any, cast

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))

import bench_kit as bk  # noqa: E402
from bench_api import _meta  # noqa: E402
from code_metrics import python_lines  # noqa: E402
from test_generation_batch_regen_gate_pg import (  # noqa: E402
    OWNER,
    WORKER_FAILURES,
    Kind,
    fail_worker_task,
    paid_request,
    prepare_worker_failure,
    seed_paid_account,
    seed_paid_source,
    submit_paid,
)

from app.db_portable import BusinessConnection  # noqa: E402


def measure(raw: psycopg.Connection, kind: Kind, index: int) -> dict[str, Any]:
    batch_id = f"{kind}-{index}"
    conn = BusinessConnection.postgres(raw)
    with raw.transaction():
        seed_paid_source(raw, batch_id)
        request = paid_request(conn, kind, batch_id, OWNER)
    with bk.stat_window() as window:
        started = time.perf_counter_ns()
        with raw.transaction():
            result = submit_paid(conn, kind, batch_id, OWNER, request)
        elapsed_ms = (time.perf_counter_ns() - started) / 1e6
    assert result.quantity == (2 if kind == "batch" else 1)
    assert result.source_batch_id == batch_id
    return {
        "wall_ms": elapsed_ms,
        "statements": window["statements"],
        "exec_ms": window["exec_ms"],
        "status": result.status,
        "sql_order": list(bk._records),
    }


def verify(dsn: str, count: int) -> dict[str, Any]:
    quantity = count * 3
    with psycopg.connect(dsn, connect_timeout=5) as raw:
        wallet = raw.execute(
            "SELECT available_credits,reserved_credits FROM wallets WHERE user_id=%s",
            (OWNER.id,),
        ).fetchone()
        operations = raw.execute(
            """
            SELECT count(*),sum(reserved_credits) FROM billing_operations
            WHERE state='PENDING' AND user_id=%s
        """,
            (OWNER.id,),
        ).fetchone()
        ledger = raw.execute("""
            SELECT count(*),sum(available_delta),sum(reserved_delta)
            FROM wallet_transactions WHERE type='RESERVE'
        """).fetchone()
        links = raw.execute("""
            SELECT count(*) FROM generation_tasks source JOIN generation_tasks replacement
            ON source.superseded_by_task_id=replacement.id
            AND replacement.retry_of_task_id=source.id
        """).fetchone()
    assert wallet == (100, quantity * 8)
    assert operations == (quantity, quantity * 8)
    assert ledger == (quantity, -quantity * 8, quantity * 8)
    assert links == (quantity,)
    return {"wallet": wallet, "operations": operations, "ledger": ledger, "links": links}


def measure_failure(raw: psycopg.Connection, case: str, index: int) -> dict[str, Any]:
    with raw.transaction():
        lease = prepare_worker_failure(raw, case, f"{case}-{index}")
    conn = BusinessConnection.postgres(raw)
    with bk.stat_window() as window:
        started = time.perf_counter_ns()
        with raw.transaction():
            fail_worker_task(conn, case, lease)
        elapsed_ms = (time.perf_counter_ns() - started) / 1e6
    return {
        "wall_ms": elapsed_ms,
        "statements": window["statements"],
        "exec_ms": window["exec_ms"],
        "status": "FAILED",
        "sql_order": list(bk._records),
    }


def verify_failures(dsn: str, count: int) -> dict[str, Any]:
    total = count * len(WORKER_FAILURES)
    with psycopg.connect(dsn, connect_timeout=5) as raw:
        wallet = raw.execute("SELECT available_credits,reserved_credits FROM wallets").fetchone()
        slots = raw.execute("SELECT running_tasks_count FROM user_queue_cursors").fetchone()
        ledger = raw.execute(
            "SELECT type,count(*),sum(available_delta),sum(reserved_delta) "
            "FROM wallet_transactions GROUP BY type ORDER BY type"
        ).fetchall()
        outcomes = raw.execute("""
            SELECT t.error_code,t.cost_status,count(*)
            FROM generation_tasks t
            JOIN generation_batches b ON b.id=t.batch_id
            JOIN billing_operations op ON op.source_id=t.id
            WHERE t.status='FAILED' AND t.locked_by IS NULL AND t.locked_until IS NULL
              AND b.status='COMPLETED_WITH_FAILURES' AND op.state='FAILED' AND op.charged_credits=0
            GROUP BY t.error_code,t.cost_status ORDER BY t.error_code
        """).fetchall()
    assert wallet == (100, 0)
    assert slots == (0,)
    assert ledger == [
        ("RELEASE", total, 8 * total, -8 * total),
        ("RESERVE", total, -8 * total, 8 * total),
    ]
    assert outcomes == sorted(
        (error[0], "UNKNOWN" if case == "failed" else "ACTUAL", count)
        for case, error in WORKER_FAILURES.items()
    )
    return {"wallet": wallet, "slots": slots, "ledger": ledger, "outcomes": outcomes}


def run(iterations: int, warmup: int, *, worker_failures: bool = False) -> dict[str, Any]:
    if bk.ADMIN_DSN_ENV not in os.environ:
        raise ValueError("请显式指定本机隔离基准集群")
    count = iterations + warmup
    dsn = bk.prepare_bench_database()
    bk.BenchKeys().apply(dsn=dsn)
    source = bk.SERVER_DIR / "app" / "generation.py"
    physical, blank, comment = python_lines(source)
    meta = _meta(iterations, warmup)
    meta["source_sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
    meta["physical_lines"] = physical
    meta["code_lines"] = physical - blank - comment
    result: dict[str, Any] = {"meta": meta, "paths": {}}
    with psycopg.connect(dsn, connect_timeout=5, autocommit=True) as raw:
        with raw.transaction():
            seed_paid_account(raw, 100 if worker_failures else 100 + count * 24)
        for case in WORKER_FAILURES if worker_failures else ("batch", "task"):
            if worker_failures:
                samples = [measure_failure(raw, case, i) for i in range(count)]
            else:
                samples = [measure(raw, cast(Kind, case), i) for i in range(count)]
            order = samples[0]["sql_order"]
            for sample in samples:
                assert sample.pop("sql_order") == order
                assert sample["status"] == ("FAILED" if worker_failures else "QUEUED")
            measured = samples[warmup:]
            result["paths"][case] = {
                "samples": measured,
                "sql_order": order,
                "median_ms": bk.percentile([s["wall_ms"] for s in measured], 0.5),
                "p95_ms": bk.percentile([s["wall_ms"] for s in measured], 0.95),
            }
    result["persisted"] = verify_failures(dsn, count) if worker_failures else verify(dsn, count)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", type=int, default=30)
    parser.add_argument("--warmup", type=int, default=5)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--worker-failures", action="store_true")
    args = parser.parse_args()
    if args.iterations < 1 or args.warmup < 0:
        parser.error("迭代次数必须为正，预热次数不能为负")
    bk.write_result(
        args.out, run(args.iterations, args.warmup, worker_failures=args.worker_failures)
    )
