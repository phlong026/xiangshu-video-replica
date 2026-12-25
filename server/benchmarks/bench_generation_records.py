"""生成记录的真实 PG + 控制端 HTTP 基准。仅在本机隔离集群重建 perf_bench_test。

在 server/ 下执行 python benchmarks/bench_generation_records.py --out baseline.json。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import secrets
import sys
from pathlib import Path

import psycopg
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))

import bench_kit as bk  # noqa: E402
from bench_api import _meta  # noqa: E402

PATH = "/api/control/generation-records"


def seed(dsn: str, size: int) -> None:
    """每类同量，按 20 条一组共享时间戳，跨来源交错。"""
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        conn.execute("""
            INSERT INTO users (id,username,display_name,role) VALUES
                ('admin_u','admin_u','管理员','admin'),
                ('auditor_u','auditor_u','审计员','auditor'),
                ('owner','owner','甲公司','customer');
            INSERT INTO projects (id,owner_user_id,name) VALUES ('p','owner','复刻项目');
            INSERT INTO person_identities (id,owner_user_id,display_name,authorization_status,
                source_quality_status,status,created_by)
                VALUES ('person','owner','人物','AUTHORIZED','PASSED','ACTIVE','owner');
            INSERT INTO character_personas (id,identity_id,name) VALUES ('persona','person','人物');
            INSERT INTO character_versions (id,persona_id,version_number)
                VALUES ('version','persona',1);
            INSERT INTO assets (id,project_id,kind,storage_uri,sha256,size_bytes,content_type)
                VALUES ('asset','p','reference_video','fake://asset',repeat('a',64),100,'video/mp4');
            INSERT INTO generation_batches (id,project_id,created_by_user_id,idempotency_key,
                request_hash,request_snapshot_json,status)
                VALUES ('batch','p','owner','batch','batch','{}','QUEUED');
        """)
        conn.execute(
            """
            CREATE TEMP TABLE samples AS
            SELECT lpad(i::text,6,'0') AS n,
                   to_char(timestamp '2026-01-01' + (i/20)*interval '1 minute',
                           'YYYY-MM-DD HH24:MI:SS') AS ts,
                   CASE WHEN i %% 10 = 0 THEN 'FAILED' ELSE 'SUCCEEDED' END AS state
            FROM generate_series(1,%s) AS i
        """,
            (size,),
        )
        conn.execute("""
            INSERT INTO generation_tasks (id,batch_id,generation_mode,provider,model,status,
                archive_status,quality_status,created_at,error_message_redacted)
                SELECT n||'-v','batch','I2V','demo','demo',state,'PENDING','PENDING',ts,
                    CASE WHEN state='FAILED' THEN '测试错误' END FROM samples;
            INSERT INTO first_frame_tasks (id,created_by_user_id,project_id,idempotency_key,
                request_hash,request_json,status,created_at)
                SELECT n||'-f','owner','p',n,n,'{}',state,ts FROM samples;
            INSERT INTO character_sheet_tasks (id,created_by_user_id,identity_id,idempotency_key,
                request_hash,request_json,operation,source_storage_uri,source_content_type,
                source_sha256,source_size_bytes,status,created_at)
                SELECT n||'-s','owner','person',n,n,'{}','CREATE','fake://sheet','image/png',
                    repeat('b',64),9,state,ts FROM samples;
            INSERT INTO character_generation_tasks (id,character_version_id,view_type,provider,
                model,idempotency_key,request_hash,candidate_number,status,created_by,created_at)
                SELECT n||'-c','version','FRONT_FACE','demo','demo',n,n,n::integer,state,'owner',ts
                FROM samples;
            INSERT INTO source_frame_tasks (id,project_id,asset_id,created_by_user_id,
                idempotency_key,request_hash,request_json,status,created_at)
                SELECT n||'-p','p','asset','owner',n,n,'{}',state,ts FROM samples;
            INSERT INTO audit_logs (id,action,entity_type,entity_id,metadata_json)
                SELECT n||'-audit','source_frame.semantic_quality_started','source_frame_task',
                    n||'-p','{"model":"demo"}' FROM samples WHERE n::integer % 2 = 0;
            INSERT INTO oral_avatars (id,identity_id,owner_user_id,title,status,source_kind,
                source_asset_id,created_at,updated_at)
                SELECT n||'-a','person','owner','分身','READY','IMAGE','asset',ts,ts FROM samples;
            INSERT INTO oral_voices (id,identity_id,owner_user_id,title,status,source_asset_id,
                created_at,updated_at)
                SELECT n||'-w','person','owner','声音','READY','asset',ts,ts FROM samples;
            INSERT INTO oral_tasks (id,owner_user_id,identity_id,avatar_id,mode,title,status,
                estimated_cost_fen,idempotency_key,created_at,updated_at)
                SELECT n||'-o','owner','person',n||'-a','TTS','口播',state,100,n,ts,ts FROM samples;
            INSERT INTO analysis_tasks (id,project_id,asset_id,created_by_user_id,duration_seconds,
                status,attempt,error_code,failure_phase,created_at,completed_at)
                SELECT n||'-n','p','asset','owner',8,state,1,
                    CASE WHEN state='FAILED' THEN 'ANALYSIS_PROVIDER_FAILED' END,
                    CASE WHEN state='FAILED' THEN 'http' END,ts,ts FROM samples;
            UPDATE generation_record_status_events SET occurred_at='2026-01-02 00:00:00+00';
            ANALYZE;
        """)


def run(size: int, iterations: int, warmup: int, out: Path) -> None:
    from app.admin_auth_routes import hash_admin_password
    from app.admin_auth_routes import router as admin_router
    from app.control_routes import router
    from app.db_pg import close_pg_pool

    if bk.ADMIN_DSN_ENV not in os.environ:
        raise ValueError("请显式指定本机隔离基准集群")
    dsn = bk.prepare_bench_database()
    bk.BenchKeys().apply(dsn=dsn)
    os.environ["VIDEO_REPLICA_CUSTOMER_PRODUCTION"] = "true"
    os.environ.pop("VIDEO_REPLICA_AUTH_MODE", None)
    os.environ.pop("VIDEO_REPLICA_ALLOW_DEV_IDENTITY_HEADER", None)
    seed(dsn, size)
    password = secrets.token_urlsafe(32)
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        conn.execute(
            "INSERT INTO admin_password_credentials (user_id,password_hash) "
            "SELECT id,%s FROM users WHERE role IN ('admin','auditor')",
            (hash_admin_password(password),),
        )
    bk.quiet_logging()
    result = {"meta": _meta(iterations, warmup), "size_per_source": size, "cases": {}}
    app = FastAPI()
    app.include_router(admin_router)
    app.include_router(router)
    cases = {
        "first": "?limit=50",
        "deep": f"?limit=50&offset={size * 8}",
        "filtered": "?username=甲&user_id=owner&project_name=复刻&status_group=failed",
        "summary": "/summary",
        "diagnostics": "?diagnostics=true",
        "diagnostic_deep": f"?diagnostics=true&offset={size // 2}",
        "diagnostic_category": "?diagnostics=true&failure_category=UNCLASSIFIED&limit=20",
        "source_summary": "/summary?record_type=SOURCE_FRAME_AI_SCORE",
        "source": "?record_type=SOURCE_FRAME_AI_SCORE&offset=25",
        "empty": "?offset=999999",
        "category": "?failure_category=UNCLASSIFIED",
        "auditor": "?record_type=VIDEO&status=FAILED",
    }
    try:
        with TestClient(app, base_url="https://testserver") as client:
            assert client.get(PATH).status_code in (401, 403)
            client.post(
                "/api/control/admin/session/password",
                json={"username": "admin_u", "password": password},
            ).raise_for_status()
            for name, query in cases.items():
                if name == "auditor":
                    client.post(
                        "/api/control/admin/session/password",
                        json={"username": "auditor_u", "password": password},
                    ).raise_for_status()
                path = PATH + query
                for _ in range(warmup):
                    client.get(path).raise_for_status()
                samples = []
                digests = set()
                for _ in range(iterations):
                    sample = bk.timed_request(client, "GET", path)
                    response = sample.pop("response")
                    response.raise_for_status()
                    body = response.json()
                    if name in {"first", "deep", "summary"}:
                        assert body["total"] == 9 * size
                    if name == "empty":
                        assert body["total"] == 9 * size and body["items"] == []
                    if name == "diagnostic_category":
                        assert body["items"] and all(
                            row["failure_category"] in (None, "UNCLASSIFIED")
                            for row in body["items"]
                        )
                    if name == "auditor":
                        assert body["items"] and all(
                            item["error_message"] is None and not item["has_preview"]
                            for item in body["items"]
                        )
                    digests.add(hashlib.sha256(response.content).hexdigest())
                    samples.append(sample)
                assert len(digests) == 1
                result["cases"][name] = {
                    **bk.summarize(samples),
                    "response_sha256": digests.pop(),
                    "total": body["total"],
                    "samples": samples,
                }
    finally:
        close_pg_pool()
    bk.write_result(out, result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, default=500)
    parser.add_argument("--iterations", type=int, default=15)
    parser.add_argument("--warmup", type=int, default=3)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.size < 50 or args.iterations < 1 or args.warmup < 0:
        parser.error("每类至少 50 条，至少测量一次，预热次数不能为负")
    run(args.size, args.iterations, args.warmup, args.out)
