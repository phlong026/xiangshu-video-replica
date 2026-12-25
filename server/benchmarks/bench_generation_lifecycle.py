"""在独立本机 PG 上回放批次进度与异步对账。外部查询只返回固定回执。"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from time import perf_counter

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))

import bench_kit as bk  # noqa: E402
from bench_api import _meta  # noqa: E402
from bench_generation_records import seed  # noqa: E402

from app import generation as g  # noqa: E402
from app.auth import CurrentUser  # noqa: E402
from app.db_portable import BusinessConnection  # noqa: E402
from app.storage import FakeStorageAdapter  # noqa: E402


class Receipt(g.H3Provider):
    def query_image_to_video(self, provider_task_id: str) -> g.H3QueryResult:
        assert provider_task_id == "known"
        return g.H3QueryResult(status="SUCCEEDED", result_url="fake://result", output_seconds=8)


def run(size: int, iterations: int, warmup: int, out: Path) -> None:
    if bk.ADMIN_DSN_ENV not in os.environ or size < 1 or iterations < 1 or warmup < 0:
        raise ValueError("请显式指定隔离集群、正任务数与有效轮数")
    dsn = bk.prepare_bench_database()
    bk.BenchKeys().apply(dsn=dsn)
    seed(dsn, size)
    owner = CurrentUser("owner", "owner", "甲公司", "customer")
    result = {"meta": _meta(iterations, warmup), "size": size, "cases": {}}
    with psycopg.connect(dsn, connect_timeout=5) as raw:
        raw.execute("""
            UPDATE generation_tasks SET archive_status='DIRECT',
                prompt_snapshot_json=json_build_object('prompt_text',repeat('x',1024))::text;
            UPDATE generation_tasks SET status='SUBMISSION_UNCERTAIN',archive_status='PENDING',
                provider_task_id='known' WHERE id='000001-v'
        """)
        conn = BusinessConnection.postgres(raw)
        g.enqueue_generation_reconcile_operation(
            conn,
            task_id="000001-v",
            batch_id="batch",
            project_id="p",
            actor=owner,
            request=g.ReconcileGenerationTaskRequest(idempotency_key="bench"),
        )
        raw.commit()
        storage = FakeStorageAdapter(provider="fake", bucket="generation-results")

        def observe(case: str) -> None:
            if case == "refresh":
                g.refresh_batch_status(conn, batch_id="batch")
            elif case == "detail":
                detail = g.get_generation_batch(conn, batch_id="batch", actor=owner)
                assert detail.status == "NEEDS_ATTENTION" and len(detail.tasks) == size
            else:
                lease = g.acquire_generation_reconcile_operation(conn, worker_id="probe")
                assert lease is not None and lease.attempt == 1
                work = g.prepare_generation_reconcile_operation(
                    conn, lease=lease, provider_factory=lambda *_: Receipt()
                )
                outcome = g.perform_generation_reconcile_operation(work, storage=storage)
                task = g.complete_generation_reconcile_operation(conn, work=work, outcome=outcome)
                assert task.status == "SUCCEEDED" and task.archive_status == "DIRECT"

        for case in ("refresh", "detail", "reconcile"):
            samples = []
            for i in range(-warmup, iterations):
                # 只测业务 SQL 和应用计算。回滚相同夹具，不包含连接、事务边界和回执校验查询。
                with raw.transaction(force_rollback=True):
                    with bk.stat_window() as window:
                        start = perf_counter()
                        observe(case)
                        elapsed = 1000 * (perf_counter() - start)
                    if case == "refresh":
                        assert tuple(
                            raw.execute("SELECT status FROM generation_batches").fetchone()
                        ) == ("NEEDS_ATTENTION",)
                    if i >= 0:
                        samples.append(dict(window, wall_ms=elapsed, status="ok"))
            result["cases"][case] = {**bk.summarize(samples), "ms": [s["wall_ms"] for s in samples]}
    bk.write_result(out, result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, default=20)
    parser.add_argument("--iterations", type=int, default=60)
    parser.add_argument("--warmup", type=int, default=10)
    parser.add_argument("--out", type=Path, required=True)
    run(**vars(parser.parse_args()))
