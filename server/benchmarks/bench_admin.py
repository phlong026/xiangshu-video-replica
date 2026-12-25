"""后台管理读路径对照。隔离 PostgreSQL，真实管理员登录，固定合成业务数据。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import psycopg
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))

import bench_kit as bk  # noqa: E402
from bench_api import _meta  # noqa: E402

VIDEOS = "/viral/videos"
CASES = {
    "library": VIDEOS,
    "usage": VIDEOS + "?sort=usage",
    "used": VIDEOS + "?has_usage=true&offset=10",
    "details": VIDEOS + "/douyin/v:1/details",
    "estimate": "/viral/operations/estimate",
    "customers": "/customers?limit=20",
    "failures": "/customers?attention=recent_failure&sort=last_active&offset=10",
    "single": "/customers?user_id=u1",
    "lifecycle": "/customers/lifecycle?stage=active&limit=20",
    "retention": "/customers/retention",
    "devices": "/devices?limit=20",
    "dashboard": "/dashboard/summary",
}


def seed(dsn: str, size: int, password: str, settled: bool) -> None:
    from app.admin_auth_routes import hash_admin_password

    with psycopg.connect(dsn, connect_timeout=5) as conn:
        conn.execute(
            "INSERT INTO users (id,username,display_name,role) "
            "VALUES ('admin_u','admin_u','管理员','admin')"
        )
        conn.execute(
            "INSERT INTO admin_password_credentials (user_id,password_hash) VALUES ('admin_u',%s)",
            (hash_admin_password(password),),
        )
        # 所有可见时间固定在当日零点之前，便于同日跨进程逐字段对照。
        conn.execute(
            """CREATE TEMP TABLE sample AS
               SELECT n, 'u'||n AS uid, 'v:'||n AS vid,
                      date_trunc('day',now()) - interval '2 days' - n*interval '1 second' AS ts
               FROM generate_series(1,%s) AS n""",
            (size,),
        )
        conn.execute("""
            INSERT INTO users(id,username,display_name,role,registration_source,created_at)
              SELECT uid,uid,'客户'||n,'customer','activation_code',ts-interval '60 days'
              FROM sample;
            INSERT INTO wallets(user_id,available_credits)
              SELECT uid,n%200 FROM sample;
            INSERT INTO projects(id,owner_user_id,name) SELECT uid,uid,uid FROM sample;
            INSERT INTO generation_batches(id,project_id,created_by_user_id,idempotency_key,
                request_hash,request_snapshot_json)
              SELECT uid,uid,uid,uid,uid,'{}' FROM sample;
            INSERT INTO generation_tasks(id,batch_id,provider,model,status,
                archive_status,created_at)
              SELECT uid||'-'||i,uid,'demo','demo',
                     CASE WHEN i=1 AND n%2=1 THEN 'FAILED' ELSE 'SUCCEEDED' END,
                     CASE WHEN i=1 AND n%2=1 THEN 'PENDING' ELSE 'ARCHIVED' END,
                     ts - (i-1)*interval '9 days'
              FROM sample CROSS JOIN generate_series(1,5) AS i;
            INSERT INTO customer_devices(id,user_id,slot_no,display_name,platform,status,
                fingerprint_hmac,fingerprint_key_version,token_digest,token_key_version,
                bound_at,created_at)
              SELECT uid,uid,1,uid,'windows','BOUND',uid,1,uid,1,ts,ts FROM sample;
            INSERT INTO customer_session_events(id,event,user_id,device_id,session_id,
                session_epoch,created_at)
              SELECT uid||'-'||i,'HEARTBEAT',uid,uid,uid,1,ts+i*interval '1 minute'
              FROM sample CROSS JOIN generate_series(1,10) AS i;
            INSERT INTO viral_videos(platform,video_id,title,created_at,updated_at)
              SELECT 'douyin',vid,vid,ts,ts FROM sample;
            INSERT INTO viral_content_sources(batch_id,source_kind,platform,video_id,keyword)
              SELECT uid,'admin_upload','douyin',vid,'' FROM sample;
            INSERT INTO viral_video_favorites(user_id,platform,video_id)
              SELECT uid,'douyin',vid FROM sample WHERE n%4=0;
            INSERT INTO billing_operations(id,user_id,service,module,source_id,
                pricing_snapshot_json,unit,budget_units,actual_units,reserved_credits,
                charged_credits,revenue_fen,state,completed_at,created_at)
              SELECT uid,uid,'viral_detail','viral','viral-detail:'||uid||':douyin:v:1',
                     '{}'::jsonb,'call',1,1,3,3,10,'SUCCEEDED',ts,ts FROM sample
              UNION ALL
              SELECT 'copy-'||uid,uid,'viral_copy','viral','viral-copy:'||uid||':douyin:'||vid,
                     '{}'::jsonb,'call',1,1,3,3,NULL,'SUCCEEDED',ts,ts FROM sample WHERE n%2=0;
        """)
        if settled:
            conn.execute("""
                INSERT INTO wallet_transactions(id,user_id,type,available_delta,reserved_delta,
                    billing_operation_id,billing_round,idempotency_key,auth_source,created_at)
                  SELECT id,user_id,'SETTLE',0,-3,id,1,id,'internal',created_at
                  FROM billing_operations
            """)
        conn.execute("ANALYZE")


def check(name: str, body: dict[str, Any], size: int) -> None:
    if name in {"usage", "library", "used"}:
        assert body["total"] == (size // 2 + 1 if name == "used" else size)
        assert body["items"]
        if name != "used":
            assert body["items"][0]["usage_detail_count"] == size
    elif name == "details":
        business = body["business"]
        assert business["customerTotal"] == size and business["chargedCredits"] == 3 * size
        assert business["knownRevenueFen"] == 10 * size and len(business["customers"]) == 20
    elif name == "estimate":
        assert body["mediaDownloadsMax"] == 50 and body["customerCredits"] == 0
    elif name == "dashboard":
        assert body["today"]["active_customers"] == size and len(body["trend"]) == 7
    elif name == "retention":
        assert sum(item["size"] for item in body["cohorts"]) == size
    else:
        expected = {"single": 1, "failures": (size + 1) // 2}.get(name, size)
        assert body["total"] == expected and body["items"]


def concurrent_case(
    args: argparse.Namespace,
    name: str,
    sessions: list[tuple[TestClient, str]],
    csrf_header: str,
) -> dict[str, Any]:
    path = "/api/control" + CASES[name]
    method = "POST" if name == "estimate" else "GET"
    parallel = args.concurrency > 1

    def collect(worker: int, count: int) -> list[dict[str, Any]]:
        client, csrf_token = sessions[worker]
        kwargs: dict[str, Any] = {}
        if name == "estimate":
            kwargs["headers"] = {csrf_header: csrf_token}
            kwargs["json"] = {
                "action": "prepare",
                "items": [{"platform": "douyin", "video_id": f"v:{n}"} for n in range(1, 51)],
            }
        samples = []
        for _ in range(count):
            started = time.perf_counter()
            sample: dict[str, Any] = {"worker": worker, "status": None, "error": None}
            try:
                if parallel:
                    # bench_kit 的 SQL 计数窗口是进程共享的，不能归属到并发请求。
                    response = client.request(method, path, **kwargs)
                    sample["wall_ms"] = (time.perf_counter() - started) * 1000
                    sample["status"] = response.status_code
                else:
                    sample = bk.timed_request(client, method, path, **kwargs)
                    response = sample.pop("response")
                response.raise_for_status()
                body = response.json()
                check(name, body, args.size)
                digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
                sample["response_sha256"] = digest
            except Exception as exc:
                if not parallel:
                    raise
                # 请求异常可能包含 Cookie 或响应正文，只保留类型。
                sample.setdefault("wall_ms", (time.perf_counter() - started) * 1000)
                sample["error"] = type(exc).__name__
            samples.append(sample)
        return samples

    if parallel:
        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:

            def batch(count: int) -> list[dict[str, Any]]:
                tasks = [pool.submit(collect, i, count) for i in range(args.concurrency)]
                return [sample for task in tasks for sample in task.result()]

            warmup = batch(args.warmup)
            started = time.perf_counter()
            samples = batch(args.iterations)
            elapsed = time.perf_counter() - started
    else:
        warmup = collect(0, args.warmup)
        samples = collect(0, args.iterations)

    all_samples = warmup + samples
    digests = {s["response_sha256"] for s in all_samples if "response_sha256" in s}
    if not parallel:
        assert len(digests) == 1, (name, digests)
        for sample in samples:
            sample.pop("response_sha256")
        return {**bk.summarize(samples), "response_sha256": digests.pop(), "samples": samples}

    errors = sum(s["error"] is not None for s in all_samples)
    walls = [s["wall_ms"] for s in samples]
    return {
        "n": len(samples),
        "status": sorted({s["status"] for s in samples if s["status"] is not None}),
        "wall_ms_median": round(bk.percentile(walls, 0.5), 3),
        "wall_ms_p95": round(bk.percentile(walls, 0.95), 3),
        "wall_ms_min": round(min(walls), 3),
        "batch_wall_ms": elapsed * 1000,
        "rps": round(len(samples) / elapsed, 3),
        "errors": errors + int(len(digests) > 1),
        "response_sha256": digests.pop() if len(digests) == 1 and not errors else None,
        "samples": samples,
    }


def run(args: argparse.Namespace) -> None:
    from app import (
        admin_auth_routes,
        admin_customer_lifecycle_routes,
        admin_customer_routes,
        admin_dashboard_routes,
        admin_device_routes,
        admin_runtime_routes,
    )
    from app.db_pg import close_pg_pool

    if bk.ADMIN_DSN_ENV not in os.environ:
        raise ValueError("请显式指定本机隔离基准集群")
    dsn = bk.prepare_bench_database()
    bk.BenchKeys().apply(dsn=dsn)
    os.environ["VIDEO_REPLICA_CUSTOMER_PRODUCTION"] = "true"
    os.environ.pop("VIDEO_REPLICA_AUTH_MODE", None)
    os.environ.pop("VIDEO_REPLICA_ALLOW_DEV_IDENTITY_HEADER", None)
    password = secrets.token_urlsafe(32)
    seed(dsn, args.size, password, args.settled)
    app = FastAPI()
    for module in (
        admin_auth_routes,
        admin_customer_routes,
        admin_customer_lifecycle_routes,
        admin_dashboard_routes,
        admin_device_routes,
        admin_runtime_routes,
    ):
        app.include_router(module.router)
    bk.quiet_logging()
    result = {
        "meta": _meta(args.iterations, args.warmup),
        "size": args.size,
        "settled": args.settled,
        "cases": {},
    }
    if args.concurrency > 1:
        result["meta"]["concurrency"] = args.concurrency
    try:
        with ExitStack() as stack:
            sessions = []
            session_ids = set()
            for _ in range(args.concurrency):
                client = stack.enter_context(TestClient(app, base_url="https://testserver"))
                assert client.get("/api/control/viral/videos").status_code in (401, 403)
                login = (
                    client.post(
                        "/api/control/admin/session/password",
                        json={"username": "admin_u", "password": password},
                    )
                    .raise_for_status()
                    .json()
                )
                session_ids.add(login["session_id"])
                sessions.append((client, login["csrf_token"]))
            assert len(session_ids) == args.concurrency
            for name in args.cases:
                entry = concurrent_case(args, name, sessions, admin_auth_routes.ADMIN_CSRF_HEADER)
                result["cases"][name] = entry
                bk.write_result(args.out, result)
                if entry.get("errors"):
                    raise RuntimeError(f"{name} 并发请求或校验失败，详见结果文件")
    finally:
        close_pg_pool()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, default=400)
    parser.add_argument("--settled", action="store_true", help="为授权写入结算流水，默认走历史回退")
    parser.add_argument("--warmup", type=int, default=3)
    parser.add_argument("--iterations", type=int, default=15)
    parser.add_argument("--concurrency", type=int, default=1, help="独立管理员会话数")
    parser.add_argument("--cases", nargs="+", choices=CASES, default=list(CASES))
    parser.add_argument("--out", type=Path, required=True)
    options = parser.parse_args()
    if options.size < 50 or options.warmup < 0 or options.iterations < 1:
        parser.error("至少 50 个客户和视频，预热次数非负，采样次数为正")
    if options.concurrency < 1:
        parser.error("并发数须为正整数")
    run(options)
