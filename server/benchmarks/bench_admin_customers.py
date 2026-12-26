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


def run(
    out: Path, lifecycle: bool = False, orders: bool = False, adjustments: bool = False
) -> None:
    from app.admin_auth_routes import hash_admin_password
    from app.admin_auth_routes import router as auth_router
    from app.admin_customer_lifecycle_routes import router as lifecycle_router
    from app.admin_customer_routes import router
    from app.db_pg import close_pg_pool

    if bk.ADMIN_DSN_ENV not in os.environ:
        raise ValueError("请显式指定本机隔离基准集群")
    dsn = bk.prepare_bench_database()
    bk.BenchKeys().apply(dsn=dsn)
    # 两组导出各 18 次，隔离基准仍执行限流和审计。
    os.environ["VIDEO_REPLICA_RATE_LIMIT_CONTROL_EXPORT"] = "40"
    if adjustments:
        orders = True
    seed(dsn, 0 if adjustments else 5000)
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
        if orders:
            # 每户 8 笔实付、2 笔待支付、2 笔无现金凭据调账。后两类均应排除。
            conn.execute("""
                INSERT INTO recharge_orders
                    (id, user_id, merchant_order_no, status, amount_fen, credits, provider,
                     transaction_id, paid_at, created_at, base_unit_price_fen_snapshot,
                     charged_unit_price_fen_snapshot, min_recharge_fen_snapshot,
                     recharge_step_fen_snapshot)
                SELECT order_id, user_id, order_id, CASE WHEN n IN (9,10) THEN 'PENDING'
                                                        ELSE 'PAID' END,
                       10000, 1000, CASE WHEN n <= 10 THEN 'wechat_native'
                                         ELSE 'admin_adjustment' END,
                       CASE WHEN n <= 8 THEN order_id END,
                       CASE WHEN n NOT IN (9,10) THEN day END, day, 10, 10, 100, 100
                FROM (
                    SELECT id AS user_id, n, 'order-'||id||'-'||n AS order_id,
                           date_trunc('day', now()) - n * interval '1 day' AS day
                    FROM users CROSS JOIN generate_series(1,12) n
                    WHERE role = 'customer' AND is_active = 1
                ) orders
            """)
        if adjustments:
            conn.execute("""
                INSERT INTO admin_adjustments
                    (id, recharge_order_id, target_user_id, admin_user_id, source_document_type,
                     source_document_ref, reason, request_id, created_at)
                SELECT id, id, user_id, 'admin_u', 'CS_TICKET', id, '对账', id, created_at
                FROM recharge_orders WHERE provider='admin_adjustment'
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
        "quiet": "?user_id=u1",
        "missing": "?user_id=missing",
        "export": ".csv?attention=low_balance&sort=month_consumed",
        "quiet_export": ".csv?username=公司1&balance_max=1",
        "overview": "/u1/overview",
    }
    if lifecycle:
        cases = {
            "life_first": "/lifecycle?limit=20",
            "life_stage": "/lifecycle?stage=active&limit=20&offset=1",
            "life_empty": "/lifecycle?offset=9999",
            "retention": "/retention?months=6",
        }
    if adjustments:
        filters = "?actor_username=admin&target_username=公司&source_document_type=CS_TICKET"
        cases = {
            "adjustments": "/adjustments" + filters,
            "adjustments_csv": "/adjustments.csv" + filters,
            "customer_adjustments": "/customers/u1/adjustments?sort=desc",
        }
    result = {
        "meta": _meta(15, 3),
        "customers": 501,
        "tasks_per_source": 0 if adjustments else 5000,
        "cases": {},
    }
    if orders:
        result["orders_per_customer"] = 12
    try:
        with TestClient(app, base_url="https://testserver") as client:
            assert client.get(PATH).status_code in (401, 403)
            client.post(
                "/api/control/admin/session/password",
                json={"username": "admin_u", "password": password},
            ).raise_for_status()
            for name, query in cases.items():
                path = ("/api/control" if adjustments else PATH) + query
                for _ in range(3):
                    client.get(path).raise_for_status()
                samples = []
                digests = set()
                for _ in range(15):
                    sample = bk.timed_request(client, "GET", path)
                    response = sample.pop("response").raise_for_status()
                    if name == "first":
                        assert response.json()["total"] == 501
                        if orders:
                            assert all(
                                row["total_recharge_fen"] == 80000
                                for row in response.json()["items"]
                            )
                    if name == "empty":
                        assert response.json()["items"] == [] and response.json()["total"] > 0
                    if name == "single":
                        assert response.json()["items"][0]["generation_total"] == 10000
                    if name == "quiet":
                        assert response.json()["items"][0]["generation_total"] == 0
                    if name == "missing":
                        assert response.json()["total"] == 0 and not response.json()["items"]
                    if name == "quiet_export":
                        assert len(response.text.splitlines()) == 2
                    if name == "overview":
                        assert len(response.json()["daily_consumption"]) == 30
                        assert len(response.json()["timeline"]) == (5 if orders else 0)
                    if name == "export":
                        assert len(response.text.splitlines()) > 1
                    if name == "adjustments":
                        assert response.json()["total"] == 1002
                    if name == "adjustments_csv":
                        assert len(response.text.splitlines()) == 1003
                    if name == "customer_adjustments":
                        assert response.json()["total"] == 2
                    if name.startswith("life_"):
                        body = response.json()
                        assert sum(row["count"] for row in body["distribution"]) == 501
                        assert len(body["items"]) == (0 if name == "life_empty" else 20)
                        if orders:
                            assert all(row["recharge_total_fen"] == 80000 for row in body["items"])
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
    parser.add_argument("--orders", action="store_true", help="每户增加 12 笔混合状态充值单")
    parser.add_argument("--adjustments", action="store_true", help="测试调账列表与导出")
    args = parser.parse_args()
    run(args.out, args.lifecycle, args.orders, args.adjustments)
