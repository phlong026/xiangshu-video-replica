"""请求路径基准（PERF-BASELINE-20261225）。

量的是「工作台一个标签页每轮刷新会打到的只读接口」：每个接口的 SQL 语句数、
事务数、PG 执行毫秒，以及进程内墙钟时间（含 ASGI 测试客户端自身开销，
只用于同机前后对比，不代表生产绝对延迟）。

用法（仓库 server/ 目录）::

    python benchmarks/bench_api.py --iterations 200 --out benchmarks/results/api-baseline.json
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import bench_kit as bk  # noqa: E402

# 工作台 20 秒轮询（钱包/任务列表/编排列表/口播列表/统计）、消息角标、
# 项目列表、计费目录（前端进入充值页时拉取）。
ENDPOINTS: tuple[tuple[str, str], ...] = (
    ("GET", "/health"),
    ("GET", "/ready"),
    ("GET", "/api/customer/wallet"),
    ("GET", "/api/studio/stats"),
    ("GET", "/api/generation-batches?limit=20"),
    ("GET", "/api/viral/replica-pipelines?limit=20"),
    ("GET", "/api/oral/tasks?limit=20"),
    ("GET", "/api/studio/messages/summary"),
    ("GET", "/api/projects"),
    ("GET", "/api/customer/billing/catalog"),
)


def run(iterations: int, warmup: int, out: Path | None, top_limit: int) -> dict[str, Any]:
    dsn = bk.prepare_bench_database()
    bk.BenchKeys().apply(dsn=dsn)
    results: dict[str, Any] = {"meta": _meta(iterations, warmup), "endpoints": {}}
    with bk.full_app_client() as client:
        customer = bk.activate_customer(client, label="api")
        for method, path in ENDPOINTS:
            anonymous = path in {"/health", "/ready"}
            kwargs: dict[str, Any] = {} if anonymous else {"headers": customer["headers"]}
            for _ in range(warmup):
                client.request(method, path, **kwargs)
            samples = [bk.timed_request(client, method, path, **kwargs) for _ in range(iterations)]
            failures = [s for s in samples if s["status"] >= 400]
            entry: dict[str, Any] = bk.summarize(samples)
            if failures:
                entry["error_sample"] = failures[0]["response"].text[:300]
            # 逐条 SQL 明细：语句数是确定性的，再打一次专门留明细即可。
            with bk.stat_window(top=top_limit) as detail:
                client.request(method, path, **kwargs)
            entry["statements_detail"] = detail["tally"]
            results["endpoints"][path] = entry
            print(
                f"{entry['status']} n={entry['n']:>4} median={entry['wall_ms_median']:>8.2f}ms "
                f"p95={entry['wall_ms_p95']:>8.2f}ms stmts={entry['statements_min']}-"
                f"{entry['statements_max']} pg_exec={entry['exec_ms_median']:.3f}ms "
                f"tx={entry['transactions_median']:.0f} {path}",
                flush=True,
            )
    if out is not None:
        bk.write_result(out, results)
    return results


def _meta(iterations: int, warmup: int) -> dict[str, Any]:
    import platform

    import psycopg

    with psycopg.connect(bk.bench_dsn(), connect_timeout=5) as conn:
        version = conn.execute("SELECT version()").fetchone()[0]
        settings = conn.execute(
            "SELECT name, setting, unit FROM pg_settings WHERE name IN "
            "('shared_buffers','fsync','synchronous_commit','max_connections','work_mem')"
        ).fetchall()
    return {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "postgres": version,
        "settings": {f"{name}{unit or ''}": setting for name, setting, unit in settings},
        "iterations": iterations,
        "warmup": warmup,
        "dsn": bk.bench_dsn().rsplit("@", 1)[-1],
        "git_head": _git_head(),
    }


def _git_head() -> str:
    import subprocess

    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=bk.SERVER_DIR, text=True
        ).strip()
    except Exception:  # noqa: BLE001 - 基准元数据拿不到提交号不致命
        return "unknown"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", type=int, default=200)
    parser.add_argument("--warmup", type=int, default=20)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--top-limit", type=int, default=15)
    args = parser.parse_args()
    run(args.iterations, args.warmup, args.out, args.top_limit)


if __name__ == "__main__":
    main()
