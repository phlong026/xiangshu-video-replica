"""管理端公告写入基准。仅在显式指定的本机集群重建 perf_bench_test。

在 server/ 下执行：
python benchmarks/bench_admin_write.py --iterations 30 --warmup 5 --out result.json
"""

from __future__ import annotations

import argparse
import os
import secrets
import traceback
import uuid
from pathlib import Path
from typing import Any

import bench_kit as bk
import psycopg
from bench_api import _meta
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.admin_auth_routes import ADMIN_CSRF_HEADER, hash_admin_password
from app.admin_auth_routes import router as auth_router
from app.admin_write_contract import (
    IDEMPOTENCY_KEY_HEADER,
    REPLAY_HEADER,
    REQUEST_ID_HEADER,
    idempotency_key_digest,
)
from app.announcement_routes import router as announcement_router
from app.db_pg import close_pg_pool

PATH = "/api/control/announcements"


def login(client: TestClient, conn: psycopg.Connection) -> str:
    password = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO users (id, username, display_name, role) "
        "VALUES ('admin_u', 'admin_u', 'Admin', 'admin')"
    )
    conn.execute(
        "INSERT INTO admin_password_credentials (user_id, password_hash) VALUES ('admin_u', %s)",
        (hash_admin_password(password),),
    )
    response = client.post(
        "/api/control/admin/session/password", json={"username": "admin_u", "password": password}
    )
    assert response.status_code == 201
    return str(response.json()["csrf_token"])


def verify_rows(
    conn: psycopg.Connection, expected: int, title: str, key: str, payload: dict[str, str]
) -> None:
    counts = conn.execute(
        "SELECT (SELECT count(*) FROM announcements), "
        "(SELECT count(*) FROM audit_logs WHERE action = 'announcement.create'), "
        "(SELECT count(*) FROM admin_write_idempotency)"
    ).fetchone()
    assert counts == (expected, expected, expected)
    row = conn.execute(
        "SELECT a.title, a.body, a.created_by_user_id, l.actor_user_id, "
        "l.metadata_json::jsonb ->> 'request_id', i.response_status, i.response_body::jsonb "
        "FROM announcements a JOIN audit_logs l ON l.entity_id = a.id "
        "JOIN admin_write_idempotency i ON i.actor_user_id = a.created_by_user_id "
        "WHERE a.id = %s AND l.action = 'announcement.create' AND l.entity_type = 'announcement' "
        "AND i.route = %s AND i.idempotency_key_digest = %s",
        (payload["id"], f"POST {PATH}", idempotency_key_digest(key)),
    ).fetchone()
    assert row == (title, "例行维护", "admin_u", "admin_u", payload["request_id"], 201, payload)


def run(iterations: int, warmup: int, out: Path) -> None:
    # Alembic 优先读取运行时数据库地址，先锁定目标再迁移。
    bk.BenchKeys().apply(dsn=bk.bench_dsn())
    dsn = bk.prepare_bench_database()
    bk.quiet_logging()
    app = FastAPI()
    app.include_router(auth_router)
    app.include_router(announcement_router)
    samples: dict[str, list[dict[str, Any]]] = {"create": [], "replay": [], "conflict": []}
    try:
        with (
            psycopg.connect(dsn, autocommit=True, connect_timeout=5) as conn,
            TestClient(app, base_url="https://testserver") as client,
        ):
            csrf = login(client, conn)
            for index in range(warmup + iterations):
                key = str(uuid.uuid4())
                headers = {ADMIN_CSRF_HEADER: csrf, IDEMPOTENCY_KEY_HEADER: key}
                title = f"维护公告 {index}"
                body = {
                    "title": title,
                    "body": "例行维护",
                    "confirm": True,
                    "reason": "发布维护公告",
                }
                for name in samples:
                    data = body | {"title": "冲突标题"} if name == "conflict" else body
                    sample = bk.timed_request(client, "POST", PATH, headers=headers, json=data)
                    response = sample.pop("response")
                    assert sample["statements"] > 0
                    if name == "conflict":
                        assert response.status_code == 409
                        assert response.json()["detail"]["code"] == "IDEMPOTENCY_CONFLICT"
                    else:
                        # 首次响应沿用路由默认的 200，重放读取快照保存的 201。
                        assert response.status_code == (200 if name == "create" else 201)
                        if name == "create":
                            payload = response.json()
                            assert payload["id"] and payload["request_id"]
                            assert REPLAY_HEADER not in response.headers
                        else:
                            assert response.headers[REPLAY_HEADER] == "true"
                            assert response.json() == payload
                        assert response.headers[REQUEST_ID_HEADER] == payload["request_id"]
                    # 校验在计时窗口之外，重放和冲突各自都必须保持原行与计数。
                    verify_rows(conn, index + 1, title, key, payload)
                    if index >= warmup:
                        samples[name].append(sample)
    finally:
        close_pg_pool()
    meta = _meta(iterations, warmup)
    meta.pop("dsn")
    bk.write_result(
        out,
        {
            "meta": meta,
            "path": f"POST {PATH}",
            "verified_rows_per_table": iterations + warmup,
            "cases": {
                name: {**bk.summarize(rows), "samples": rows} for name, rows in samples.items()
            },
        },
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", type=int, default=30)
    parser.add_argument("--warmup", type=int, default=5)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if not os.environ.get(bk.ADMIN_DSN_ENV, "").strip():
        parser.error(f"请显式指定 {bk.ADMIN_DSN_ENV}")
    if args.iterations < 1 or args.warmup < 0:
        parser.error("至少测量一次，预热次数不能为负")
    try:
        run(args.iterations, args.warmup, args.out)
    except Exception as exc:
        # 连接异常和响应对象的原文可能含凭据。
        line = traceback.extract_tb(exc.__traceback__)[-1].lineno
        raise SystemExit(f"公告基准失败（{type(exc).__name__}，第 {line} 行）") from None
