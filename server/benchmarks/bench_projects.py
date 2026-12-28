"""工作台项目读模型。只在隔离集群重建 perf_bench_test，走真实激活、鉴权和 HTTP 路由。"""

from __future__ import annotations

import argparse
import os
import sys
import traceback
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))

import bench_kit as bk  # noqa: E402
from bench_api import _meta  # noqa: E402


def seed(owner: str, size: int) -> None:
    with psycopg.connect(bk.bench_dsn(), connect_timeout=5) as conn:
        conn.execute(
            """
            CREATE TEMP TABLE samples AS
            SELECT i, 'p'||lpad(i::text,8,'0') AS p,
                   CASE WHEN i %% 2 = 0 THEN %s::text ELSE 'admin_u' END AS owner,
                   to_char(timestamp '2026-01-01'+(i/20)*interval '1 minute',
                           'YYYY-MM-DD HH24:MI:SS') AS ts
            FROM generate_series(1, %s) AS i
            """,
            (owner, 2 * size),
        )
        conn.execute("""
            INSERT INTO projects(id,owner_user_id,name,created_at)
                SELECT p,owner,p,ts FROM samples;
            INSERT INTO assets(id,project_id,kind,storage_uri,sha256,size_bytes,
                               content_type,created_at)
                SELECT p||suffix,p,kind,'fake://'||p||suffix,repeat('a',64),100,mime,ts
                FROM samples CROSS JOIN (VALUES ('-a','reference_audio','audio/mpeg'),
                    ('-v1','reference_video','video/mp4'),('-v2','reference_video','video/mp4'))
                    AS media(suffix,kind,mime);
            INSERT INTO analysis_tasks(id,project_id,asset_id,created_by_user_id,duration_seconds,
                status,attempt,created_at)
                SELECT p||'-t',p,p||'-v2',owner,8,'PENDING',0,ts FROM samples;
            INSERT INTO versions(id,project_id,asset_id,kind,version_number,payload_json,
                created_by_user_id)
                SELECT p||'-n',p,p||'-v2','analysis',1,'{}',owner FROM samples WHERE i % 4 = 0;
            ANALYZE;
        """)


def run(size: int, iterations: int, warmup: int, out: Path) -> None:
    bk.BenchKeys().apply(dsn=bk.prepare_bench_database())
    meta = _meta(iterations, warmup)
    meta.pop("dsn")
    cases = {}
    with bk.full_app_client() as client:
        session = bk.activate_customer(client, label="projects")
        owner = session["user_id"]
        seed(owner, size)
        ids = [f"p{i:08}" for i in range(2 * size, 0, -2)]
        for name, suffix, expected in (
            ("first", "?limit=20", ids[:20]),
            ("deep", f"?limit=20&offset={size - 20}", ids[-20:]),
            ("detail", f"/{ids[0]}", ids[:1]),
            ("all", "", ids),
        ):
            samples = []
            for index in range(warmup + iterations):
                sample = bk.timed_request(
                    client, "GET", "/api/projects" + suffix, headers=session["headers"]
                )
                response = sample.pop("response")
                assert response.status_code == 200 and sample["statements"] > 0
                rows = [response.json()] if name == "detail" else response.json()
                assert [row["id"] for row in rows] == expected
                for row in rows:
                    project = row["id"]
                    assert row["owner_user_id"] == owner
                    assert row["reference_asset_id"] == project + "-v2"
                    assert row["analysis_task_id"] == project + "-t"
                    assert row["analysis_status"] == (
                        "READY" if int(project[1:]) % 4 == 0 else "PENDING"
                    )
                    assert row["script_source_asset_id"] == project + "-a"
                if index >= warmup:
                    samples.append(sample)
            cases[name] = {**bk.summarize(samples), "samples": samples}
    bk.write_result(out, {"meta": meta, "projects_per_owner": size, "cases": cases})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, default=600)
    parser.add_argument("--iterations", type=int, default=20)
    parser.add_argument("--warmup", type=int, default=3)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if not os.environ.get(bk.ADMIN_DSN_ENV) or not 20 <= args.size <= 100000:
        parser.error(f"请指定隔离集群 {bk.ADMIN_DSN_ENV}，每个用户 20 至 100000 个项目")
    if args.iterations < 1 or args.warmup < 0:
        parser.error("至少测量一次，预热次数不能为负")
    try:
        run(args.size, args.iterations, args.warmup, args.out)
    except Exception as exc:
        line = traceback.extract_tb(exc.__traceback__)[-1].lineno
        raise SystemExit(f"项目基准失败（{type(exc).__name__}，第 {line} 行）") from None
