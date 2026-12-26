"""隔离 PG16 客户经营列表 HTTP 基准。--lifecycle 单测生命周期与留存。"""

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
from bench_generation_records import seed  # noqa: E402

PATH = "/api/control/customers"


def run(out: Path, lifecycle: bool = False) -> None:
    from app.admin_auth_routes import hash_admin_password
    from app.admin_auth_routes import router as auth_router
    from app.admin_customer_lifecycle_routes import router as lifecycle_router
    from app.admin_customer_routes import router
    from app.db_pg import close_pg_pool

    if bk.ADMIN_DSN_ENV not in os.environ:
        raise ValueError("请显式指定本机隔离基准集群")
    dsn = bk.prepare_bench_database()
    bk.BenchKeys().apply(dsn=dsn)
    seed(dsn, 5000)
    password = secrets.token_urlsafe(32)
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        conn.execute(
            "INSERT INTO admin_password_credentials (user_id,password_hash) VALUES ('admin_u',%s)",
            (hash_admin_password(password),),
        )
        conn.execute("""
            INSERT INTO users (id,username,display_name,role,registration_source,created_at)
            SELECT 'u'||i,'u'||i,'公司'||i,'customer','activation_code','2025-01-01T00:00:00Z'
            FROM generate_series(1,500) i;
            INSERT INTO wallets (user_id,available_credits,reserved_credits)
            SELECT 'u'||i,i,0 FROM generate_series(1,500) i;
            UPDATE users SET registration_source='activation_code',
                created_at='2025-01-01T00:00:00Z' WHERE id='owner';
        """)
        if lifecycle:
            # 相同健康分按注册时间排序，固定到日界线保证跨轮响应可比较。
            conn.execute("""
                UPDATE users SET created_at = date_trunc('day', now()) - interval '20 days'
                    + substring(id from 2)::integer * interval '1 minute'
                WHERE id ~ '^u[0-9]+$';
                INSERT INTO wallet_transactions
                    (id, user_id, type, available_delta, reserved_delta, idempotency_key,
                     auth_source, created_at)
                SELECT 'tx'||i, 'owner', 'REFUND', -10, 0, 'tx'||i, 'internal',
                       date_trunc('month', now()) - i * interval '1 month'
                FROM generate_series(0,1) i;
            """)
        conn.execute("ANALYZE")
    bk.quiet_logging()
    app = FastAPI()
    app.include_router(auth_router)
    app.include_router(router)
    app.include_router(lifecycle_router)
    cases = {
        "first": "?limit=20",
        "deep": "?limit=50&offset=450&sort=last_active",
        "filtered": "?username=公司&balance_min=25&attention=low_balance&sort=recharge",
        "empty": "?offset=9999&attention=inactive",
        "single": "?user_id=owner",
        "export": ".csv?attention=low_balance&sort=month_consumed",
    }
    if lifecycle:
        cases = {
            "life_first": "/lifecycle?limit=20",
            "life_stage": "/lifecycle?stage=active&limit=20&offset=1",
            "life_empty": "/lifecycle?offset=9999",
            "retention": "/retention?months=6",
        }
    result = {"meta": _meta(15, 3), "customers": 501, "tasks_per_source": 5000, "cases": {}}
    try:
        with TestClient(app, base_url="https://testserver") as client:
            assert client.get(PATH).status_code in (401, 403)
            client.post(
                "/api/control/admin/session/password",
                json={"username": "admin_u", "password": password},
            ).raise_for_status()
            for name, query in cases.items():
                path = PATH + query
                for _ in range(3):
                    client.get(path).raise_for_status()
                samples = []
                digests = set()
                for _ in range(15):
                    sample = bk.timed_request(client, "GET", path)
                    response = sample.pop("response").raise_for_status()
                    if name == "first":
                        assert response.json()["total"] == 501
                    if name == "empty":
                        assert response.json()["items"] == [] and response.json()["total"] > 0
                    if name == "single":
                        assert response.json()["items"][0]["generation_total"] == 10000
                    if name == "export":
                        assert len(response.text.splitlines()) > 1
                    if name.startswith("life_"):
                        body = response.json()
                        assert sum(row["count"] for row in body["distribution"]) == 501
                        assert len(body["items"]) == (0 if name == "life_empty" else 20)
                    if name == "retention":
                        cohorts = response.json()["cohorts"]
                        assert [row["size"] for row in cohorts] == [500, 1]
                        assert len(cohorts[1]["activeByMonth"]) >= 2
                    digests.add(hashlib.sha256(response.content).hexdigest())
                    samples.append(sample)
                assert len(digests) == 1
                summary = bk.summarize(samples)
                assert summary["exec_ms_median"] > 0
                result["cases"][name] = {
                    **summary,
                    "response_sha256": digests.pop(),
                    "samples": samples,
                }
    finally:
        close_pg_pool()
    bk.write_result(out, result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--lifecycle", action="store_true")
    args = parser.parse_args()
    run(args.out, args.lifecycle)
