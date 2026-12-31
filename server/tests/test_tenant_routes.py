"""白标管理双会话、权限与账务边界。只使用测试夹具创建的独立 PostgreSQL 库。"""

import base64
import secrets
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import psycopg
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pg_test_kit import (
    create_test_database,
    drop_test_database,
    password_admin_session,
    require_pg_or_explicit_skip,
    upgrade_test_database_to_head,
)

from app.admin_auth_routes import ADMIN_SESSION_HMAC_KEY_ENV
from app.admin_customer_benefit_routes import router as benefits_router
from app.admin_customer_routes import router as customer_router
from app.admin_refund_routes import router as refund_router
from app.db_pg import DATABASE_URL_ENV, close_pg_pool
from app.settings import SETTINGS_KEY_ENV
from app.tenant_guard import company_scope
from app.tenant_routes import router

DB = "tenant_management_test"
PLATFORM = "/api/control/platform/tenants"
SESSION = "/api/company/session"
MEMBERS = "/api/company/members"
BRAND = "/api/company/brand"
WEB = {"X-Company-Web": "1"}
PASS = secrets.token_urlsafe(20)
REASON = {"confirm": True, "reason": "隔离测试"}
TERM = "2099-01-01T00:00:00Z"


@pytest.fixture(scope="module")
def dsn() -> Iterator[str]:
    require_pg_or_explicit_skip()
    url = create_test_database(DB)
    try:
        upgrade_test_database_to_head(url)
        yield url
    finally:
        close_pg_pool()
        drop_test_database(DB)


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, dsn: str) -> Iterator[TestClient]:
    close_pg_pool()
    monkeypatch.setenv(DATABASE_URL_ENV, dsn)
    monkeypatch.setenv(SETTINGS_KEY_ENV, Fernet.generate_key().decode())
    monkeypatch.setenv(ADMIN_SESSION_HMAC_KEY_ENV, secrets.token_urlsafe(48))
    monkeypatch.setenv("VIDEO_REPLICA_DEVICE_FINGERPRINT_HMAC_KEY", secrets.token_urlsafe(48))
    with psycopg.connect(dsn) as conn:
        conn.execute("SET LOCAL session_replication_role = replica")
        conn.execute("TRUNCATE users, security_rate_limit_counters, security_auth_failures CASCADE")
        conn.execute("SET LOCAL session_replication_role = DEFAULT")
        conn.execute(
            "INSERT INTO users (id,username,display_name,role,is_super_admin) VALUES "
            "('platform','platform','平台','admin',1), ('operator','operator','普通','admin',0)"
        )
    app = FastAPI()
    app.include_router(router)
    app.include_router(benefits_router)
    app.include_router(customer_router)
    app.include_router(refund_router)
    with TestClient(app) as http:
        yield http
    close_pg_pool()


def _platform(client, actor="platform"):
    response = password_admin_session(client, actor)
    return {"X-Admin-CSRF": response.json()["csrf_token"], "Idempotency-Key": uuid4().hex}


def _opening(slug):
    return {
        **REASON,
        "slug": slug,
        "name": slug,
        "username": slug + "boss",
        "password": PASS,
        "valid_until": TERM,
        "reference": slug + "-01",
    }


def _open(client, headers, slug):
    result = client.post(
        PLATFORM, headers={**headers, "Idempotency-Key": uuid4().hex}, json=_opening(slug)
    )
    assert result.status_code == 201, result.text
    return result.json()["id"]


def _login(client, username):
    return client.post(SESSION, headers=WEB, json={"username": username, "password": PASS})


def _headers(result):
    assert result.is_success, result.text
    return {**WEB, "X-Company-CSRF": result.json()["csrf_token"], "Idempotency-Key": uuid4().hex}


def test_atomic_opening_two_writers_no_ghost_and_no_password(client, dsn):
    assert client.get(PLATFORM, headers=_platform(client, "operator")).status_code == 403
    headers = _platform(client)
    body = _opening("alpha")
    assert (
        client.post(PLATFORM, headers=headers, json={**body, "confirm": False}).status_code == 400
    )

    def open_company(_):
        return client.post(PLATFORM, headers=headers, json=body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        left, right = pool.map(open_company, [0, 1])
    assert left.status_code == right.status_code == 201
    assert left.json() == right.json()
    assert PASS not in left.text
    assert (
        client.post(
            PLATFORM, headers=headers, json={**body, "password": secrets.token_urlsafe(22)}
        ).status_code
        == 409
    )
    assert (
        client.post(
            PLATFORM,
            headers={**headers, "Idempotency-Key": uuid4().hex},
            json={**_opening("bravo"), "reference": body["reference"]},
        ).status_code
        == 409
    )
    with psycopg.connect(dsn) as conn:
        company_scope(conn, left.json()["id"])
        assert conn.execute(
            "SELECT (SELECT COUNT(*) FROM tenants),(SELECT COUNT(*) FROM tenant_memberships),"
            "(SELECT COUNT(*) FROM wallets),(SELECT COUNT(*) FROM users WHERE role='customer'),"
            "(SELECT COUNT(*) FROM tenant_renewals),(SELECT COUNT(*) FROM recharge_orders)"
        ).fetchone() == (1, 1, 1, 2, 1, 0)
        assert PASS not in str(
            conn.execute(
                "SELECT response_body FROM admin_write_idempotency UNION ALL "
                "SELECT metadata_json FROM audit_logs"
            ).fetchall()
        )


def test_company_isolation_csrf_and_explicit_grants(client, dsn):
    headers = _platform(client)
    aid = _open(client, headers, "alpha")
    _open(client, headers, "bravo")
    assert client.get(SESSION, headers=WEB).status_code == 401
    session = _login(client, "alphaboss")
    auth = _headers(session)
    assert "Path=/api/company" in session.headers["set-cookie"]
    assert "HttpOnly" in session.headers["set-cookie"]
    assert session.json()["tenant"]["id"] == aid
    assert session.json()["members"][0]["businesses"] == []
    payload = {**REASON, "username": "alice", "display_name": "甲员工", "password": PASS}
    assert (
        client.post(MEMBERS, headers={**auth, "X-Company-CSRF": "wrong"}, json=payload).status_code
        == 403
    )
    member = client.post(MEMBERS, headers=auth, json=payload)
    assert member.status_code == 201, member.text
    uid = member.json()["user_id"]
    assert client.post(MEMBERS, headers=auth, json=payload).json() == member.json()
    assert _login(client, "alice").status_code == 401
    change = {
        **REASON,
        "is_active": True,
        "businesses": ["video"],
        "allow_api_keys": False,
        "allow_publish_accounts": False,
        "monthly_quota_credits": 50,
    }
    assert client.post(f"{MEMBERS}/{uid}", headers=auth, json=change).is_success
    bravo = _login(client, "bravoboss")
    assert "alice" not in bravo.text
    assert client.post(f"{MEMBERS}/{uid}", headers=_headers(bravo), json=change).status_code == 404
    assert client.post(MEMBERS, headers=auth, json=payload).status_code == 403
    client.cookies.delete("admin_session")
    assert client.get(PLATFORM).status_code == 401
    with psycopg.connect(dsn) as conn:
        assert conn.execute(
            "SELECT allowed_businesses, allow_api_keys FROM "
            "sub_account_permissions WHERE user_id = %s",
            (uid,),
        ).fetchone() == ('["video"]', False)


def test_renew_revoke_handoff_and_suspension(client, dsn):
    headers = _platform(client)
    aid = _open(client, headers, "alpha")
    path = f"{PLATFORM}/{aid}"
    session = _login(client, "alphaboss")
    auth = _headers(session)
    assert client.post(
        path + "/status", headers=headers, json={**REASON, "status": "SUSPENDED"}
    ).is_success
    assert client.get(SESSION, headers=WEB).status_code == 401
    assert _login(client, "alphaboss").status_code == 401
    assert client.post(
        path + "/status",
        headers={**headers, "Idempotency-Key": uuid4().hex},
        json={**REASON, "status": "ACTIVE"},
    ).is_success
    assert client.get(SESSION, headers=WEB).status_code == 401
    auth = _headers(_login(client, "alphaboss"))
    with psycopg.connect(dsn) as conn:
        conn.execute("UPDATE tenants SET valid_until=now()-interval '1 day' WHERE id=%s", (aid,))
    expired = client.get(SESSION, headers=WEB).json()
    assert client.post("/api/company/renewal-request", headers=auth, json=REASON).is_success
    assert client.get(SESSION, headers=WEB).json()["tenant"]["renewal_requested_at"]
    assert expired["members"] == [] and expired["tenant"]["status"] == "EXPIRED"
    assert (
        client.post(
            MEMBERS,
            headers=auth,
            json={**REASON, "username": "alice", "display_name": "甲", "password": PASS},
        ).status_code
        == 403
    )
    assert client.post(
        path + "/renew",
        headers=headers,
        json={**REASON, "valid_until": "2100-01-01T00:00:00Z", "reference": "alpha-02"},
    ).is_success
    assert client.get(SESSION, headers=WEB).status_code == 401
    _headers(_login(client, "alphaboss"))
    assert client.post(
        path + "/admin", headers=headers, json={**REASON, "username": "nextboss", "password": PASS}
    ).is_success
    assert client.get(SESSION, headers=WEB).status_code == 401
    assert _login(client, "alphaboss").status_code == 401
    successor = _login(client, "nextboss")
    assert successor.json()["tenant"]["id"] == aid
    assert successor.json()["tenant"]["renewal_requested_at"] is None
    assert len(successor.json()["members"]) == 1
    assert client.delete(SESSION, headers=_headers(successor)).is_success
    assert client.get(SESSION, headers=WEB).status_code == 401


def test_company_brand_login_and_credential_rotation(client, dsn):
    import cv2
    import numpy as np

    _open(client, _platform(client), "alpha")
    assert client.post(SESSION, json={"username": "alphaboss", "password": PASS}).status_code == 403
    session = _login(client, "alphaboss")
    auth = _headers(session)
    photo = cv2.imencode(".png", np.zeros((12, 16, 3), dtype=np.uint8))[1].tobytes()
    body = {
        **REASON,
        "name": "甲",
        "primary_color": "#010203",
        "login_title": "甲入口",
        "login_description": None,
        "logo_png": base64.b64encode(photo).decode(),
    }
    assert (
        client.post(
            BRAND, headers=auth, json={**body, "logo_png": base64.b64encode(b"<svg/>").decode()}
        ).status_code
        == 422
    )
    assert client.post(BRAND, headers=auth, json=body).is_success
    tenant = client.get(SESSION, headers=WEB).json()["tenant"]
    assert tenant["logo_url"] == "/api/branding/alpha/logo?v=2"
    body.pop("logo_png")
    auth["Idempotency-Key"] = uuid4().hex
    assert client.post(BRAND, headers=auth, json=body).is_success
    assert client.post(BRAND, headers=auth, json={**body, "logo_png": None}).status_code == 409
    assert client.get(SESSION, headers=WEB).json()["tenant"]["logo_url"]
    with psycopg.connect(dsn) as conn:
        from app.password_hashing import hash_password

        conn.execute(
            "UPDATE users SET password_hash=%s WHERE username='alphaboss'",
            (hash_password(secrets.token_urlsafe(20)),),
        )
    assert client.get(SESSION, headers=WEB).status_code == 401


def test_offline_cash_receipt_and_source_refund(client, dsn):
    headers = _platform(client)
    aid = _open(client, headers, "alpha")
    bid = _open(client, headers, "bravo")
    path = f"{PLATFORM}/{aid}/recharge"
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "INSERT INTO runtime_settings (id,max_generation_count_per_batch,"
            "max_concurrent_h3_tasks,"
            "internal_base_unit_price_fen,min_recharge_fen,recharge_step_fen) "
            "VALUES (1,4,2,1000,50000,10000) ON CONFLICT (id) DO NOTHING"
        )
    body = {**REASON, "amount_fen": 100000, "reference": "bank-01"}
    receipt = client.post(path, headers=headers, json=body)
    assert receipt.status_code == 201, receipt.text
    data = receipt.json()
    assert data["credits"] > 0
    headers["Idempotency-Key"] = uuid4().hex
    assert client.post(path, headers=headers, json=body).json() == data
    headers["Idempotency-Key"] = uuid4().hex
    assert (
        client.post(path, headers=headers, json={**body, "amount_fen": 200000}).status_code == 409
    )
    assert client.post(f"{PLATFORM}/{bid}/recharge", headers=headers, json=body).status_code == 409
    results = client.get(PLATFORM, headers=headers).json()["tenants"]
    company = next(r for r in results if r["id"] == aid)
    assert company["paid_fen"] == 100000
    assert company["balance_credits"] == data["credits"]
    assert company["reconciliation_count"] == 0
    with psycopg.connect(dsn) as conn:
        assert conn.execute(
            "SELECT l.amount_fen,l.remaining_credits FROM billing_credit_lots l WHERE l.user_id=%s",
            (aid,),
        ).fetchall() == [(100000, data["credits"])]
    refund = {
        **REASON,
        "source_document_type": "REFUND_APPROVAL",
        "source_document_ref": "refund-1",
        "credits": -1,
        "original_recharge_order_no": data["order_no"],
    }
    wrong = client.post(
        f"/api/control/customers/{bid}/source-refunds", headers=headers, json=refund
    )
    assert wrong.status_code == 422
    answer = client.post(
        f"/api/control/customers/{aid}/source-refunds", headers=headers, json=refund
    )
    assert answer.status_code == 201, answer.text
    logged_in = _login(client, "alphaboss")
    assert logged_in.is_success, logged_in.text
    pending = logged_in.json()["tenant"]
    assert pending["pending_refund_count"] == 1 and pending["refunded_credits"] == 1
    assert pending["paid_fen"] == 100000 and pending["balance_credits"] == data["credits"] - 1
    assert "known_cost_fen" not in pending
    adjustment = answer.json()["adjustment_id"]
    execution = client.post(
        f"/api/control/refunds/{adjustment}/execution",
        headers=headers,
        json={**REASON, "channel": "offline_transfer", "provider_ref": "bank-02"},
    )
    assert execution.is_success, execution.text
    assert client.get(SESSION, headers=WEB).json()["tenant"]["pending_refund_count"] == 0


def test_legacy_package_grant_and_company_receipt_race(client, dsn):
    headers = _platform(client)
    aid = _open(client, headers, "alpha")
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "INSERT INTO users(id,username,display_name,role) VALUES "
            "('legacy','legacy','老客户','customer')"
        )
        conn.execute("INSERT INTO wallets(user_id) VALUES ('legacy')")
        conn.execute(
            "INSERT INTO recharge_packages(id,name,amount_fen,credits,version,is_active) "
            "VALUES ('p','测试',100000,120,0,true)"
        )
        conn.execute(
            "INSERT INTO runtime_settings (id,max_generation_count_per_batch,"
            "max_concurrent_h3_tasks,internal_base_unit_price_fen,min_recharge_fen,"
            "recharge_step_fen) VALUES (1,4,2,1000,50000,10000) ON CONFLICT (id) DO NOTHING"
        )
    path = f"{PLATFORM}/{aid}/recharge"
    old = "/api/control/customers/legacy/package-grants"
    grant = {**REASON, "package_id": "p", "package_version": 0, "source_document_ref": "bank-03"}
    receipt = {**REASON, "amount_fen": 100000, "reference": "bank-03"}
    denied = client.post(
        f"/api/control/customers/{aid}/package-grants", headers=headers, json=grant
    )
    assert (
        denied.status_code == 409 and denied.json()["detail"]["code"] == "TENANT_RECHARGE_REQUIRED"
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(client.post, path, headers=headers, json=receipt)
        second = pool.submit(client.post, old, headers=headers, json=grant)
        answers = [first.result(), second.result()]
    assert sorted(item.status_code for item in answers) == [201, 409], [a.text for a in answers]
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT count(*) FROM recharge_orders").fetchone() == (1,)
        assert conn.execute("SELECT count(*) FROM billing_credit_lots").fetchone() == (1,)


def test_cost_includes_manual_evidence_and_flags_missing_call(client, dsn):
    headers = _platform(client)
    aid = _open(client, headers, "alpha")
    _open(client, headers, "bravo")
    with psycopg.connect(dsn) as conn:
        for oid in ("unmetered", "counted", "unknown"):
            conn.execute(
                """
                INSERT INTO billing_operations
                (id,user_id,payer_user_id,service,module,source_id,pricing_snapshot_json,unit,
                 budget_units,actual_units,reserved_credits,charged_credits,state,completed_at)
                SELECT %s,id,%s,'analysis','analysis',%s,'{}','call',1,1,1,1,'SUCCEEDED',now()
                FROM users WHERE username='alphaboss'
            """,
                (oid, aid, oid),
            )
        conn.execute("""
            INSERT INTO billing_attempts (id,operation_id,attempt_key,service,provider,unit,state)
            VALUES ('first','counted','a','analysis','test','call','UNKNOWN'),
                   ('second','unknown','b','analysis','test','call','UNKNOWN')
        """)
        conn.execute("""
            INSERT INTO billing_evidence
            (id,operation_id,attempt_id,cost_fen,reference,reason,actor_user_id)
            VALUES ('e','counted','first',623,'ref','核实成本','platform')
        """)
    all_rows = client.get(PLATFORM, headers=headers).json()["tenants"]
    a = next(r for r in all_rows if r["id"] == aid)
    b = next(r for r in all_rows if r["id"] != aid)
    assert int(float(a["known_cost_fen"])) == 623
    assert int(a["unresolved_cost_count"]) == 2
    assert int(b["unresolved_cost_count"]) == 0 and int(float(b["known_cost_fen"])) == 0
    assert a["charged_credits"] == 3 and b["charged_credits"] == 0
    assert "known_cost_fen" not in _login(client, "alphaboss").text


def test_disable_and_reenable_employee_never_revives_credentials(client, dsn, monkeypatch):
    from app.api_key_service import API_KEY_HMAC_KEY_ENV, authenticate_api_key, create_api_key
    from app.customer_auth import SessionFencingError, verify_session_context
    from app.customer_auth_routes import CustomerPasswordLoginRequest, _password_device
    from app.customer_session_service import login_session

    monkeypatch.setenv(API_KEY_HMAC_KEY_ENV, secrets.token_urlsafe(48))
    tenant = _open(client, _platform(client), "alpha")
    auth = _headers(_login(client, "alphaboss"))
    body = {
        **REASON,
        "username": "alice",
        "display_name": "甲",
        "password": PASS,
        "allow_api_keys": True,
    }
    uid = client.post(MEMBERS, headers=auth, json=body).json()["user_id"]
    with psycopg.connect(dsn) as conn:
        plaintext, _ = create_api_key(conn, user_id=uid)
        device, _ = _password_device(
            conn,
            user_id=uid,
            parent_user_id=tenant,
            body=CustomerPasswordLoginRequest(
                username="alice", password=PASS, device_fingerprint=uuid4().hex
            ),
        )
        login = login_session(
            conn,
            user_id=uid,
            activation_code_id=None,
            device_id=device,
            presentation_session_token=None,
            request_id=uuid4().hex,
            now=conn.execute("SELECT clock_timestamp()").fetchone()[0],
        )
    # 另起事务，避免误测到登录自己留下的锁。业务提交前公司、成员和会话均不可被改写。
    assert login.session_token is not None
    with psycopg.connect(dsn) as conn, psycopg.connect(dsn) as other:
        context = verify_session_context(conn, presentation_session_token=login.session_token)
        assert context.user_id == uid
        for sql, key in (
            ("SELECT id FROM tenants WHERE id=%s FOR NO KEY UPDATE NOWAIT", tenant),
            ("SELECT id FROM users WHERE id=%s FOR NO KEY UPDATE NOWAIT", uid),
            ("SELECT user_id FROM customer_session_state WHERE user_id=%s FOR SHARE NOWAIT", uid),
        ):
            with pytest.raises(psycopg.errors.LockNotAvailable), other.transaction():
                other.execute(sql, (key,))
    for enabled in (False, True):
        updated = client.post(
            f"{MEMBERS}/{uid}",
            headers={**auth, "Idempotency-Key": uuid4().hex},
            json={
                **REASON,
                "businesses": ["analysis"],
                "allow_api_keys": True,
                "allow_publish_accounts": False,
                "monthly_quota_credits": 100,
                "is_active": enabled,
            },
        )
        assert updated.is_success, updated.text
    with psycopg.connect(dsn) as conn:
        assert authenticate_api_key(conn, plaintext) is None
        with pytest.raises(SessionFencingError):
            verify_session_context(conn, presentation_session_token=login.session_token)
        assert conn.execute(
            "SELECT d.status,s.lease_until::timestamptz<=clock_timestamp() "
            "FROM customer_devices d JOIN customer_session_state s ON s.device_id=d.id "
            "WHERE d.user_id=%s",
            (uid,),
        ).fetchone() == ("REVOKED", True)


def test_ten_companies_and_transaction_scoped_renewals(client, dsn):
    """十家并发开通演练，仅验证隔离及基数，不作为容量承诺。"""
    headers = _platform(client)
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(lambda i: _open(client, headers, f"org{i}"), range(10)))
    assert len(set(ids)) == 10
    data = client.get(PLATFORM, headers=headers).json()
    assert {row["id"] for row in data["tenants"]} == set(ids)
    assert not any(row["reconciliation_count"] for row in data["tenants"])
    with psycopg.connect(dsn, autocommit=True) as conn:
        if conn.execute(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
        ).fetchone()[0]:
            conn.execute("SET ROLE pg_read_all_data")
        for scope in [ids[0], ids[-1], None, ids[0]]:
            with conn.transaction():
                if scope:
                    company_scope(conn, scope)
                rows = conn.execute("SELECT tenant_id FROM tenant_renewals").fetchall()
                assert rows == ([(scope,)] if scope else [])
        with pytest.raises(RuntimeError), conn.transaction():
            company_scope(conn, ids[1])
            raise RuntimeError("回滚公司上下文")
        assert conn.execute("SELECT count(*) FROM tenant_renewals").fetchone()[0] == 0


def test_recent_charges_match_original_payer_and_hide_non_charges(client, dsn, monkeypatch):
    """同一笔积分从预留到实扣只显示一次，持钥员工不是付款公司。"""
    from datetime import datetime

    from app.api_key_service import API_KEY_HMAC_KEY_ENV, create_api_key
    from app.db_portable import BusinessConnection
    from app.usage_billing import accept_operation, finish_operation

    monkeypatch.setenv(API_KEY_HMAC_KEY_ENV, secrets.token_urlsafe(48))
    headers = _platform(client)
    aid = _open(client, headers, "alpha")
    _open(client, headers, "bravo")
    session = _login(client, "alphaboss")
    assert session.json()["recent_charges"] == []
    opened = client.post(
        MEMBERS,
        headers=_headers(session),
        json={
            **REASON,
            "username": "alice",
            "display_name": "甲员工",
            "password": PASS,
            "allow_api_keys": True,
            "businesses": ["analysis"],
        },
    )
    uid = opened.json()["user_id"]
    with psycopg.connect(dsn) as conn:
        _, key = create_api_key(conn, user_id=uid)
        conn.execute("UPDATE wallets SET available_credits=100 WHERE user_id=%s", (aid,))
        conn.execute(
            "INSERT INTO billing_tariffs (service,enabled,unit_credits) "
            "VALUES ('analysis',true,2) ON CONFLICT (service) DO UPDATE "
            "SET enabled=true,unit_credits=2"
        )
        db = BusinessConnection.postgres(conn)
        db.api_key_id = key.id
        db.auth_source = "api_key"
        for i in range(14):
            oid = accept_operation(
                db, user_id=uid, service="analysis", source_id=f"private-{i}", units=1
            )
            if i < 13:
                finish_operation(db, operation_id=oid, units=1, succeeded=i < 12)
    with psycopg.connect(dsn) as conn:
        posted = conn.execute(
            "SELECT o.id,o.completed_at,-t.reserved_delta FROM wallet_transactions t "
            "JOIN billing_operations o ON o.id=t.billing_operation_id "
            "WHERE t.type='SETTLE' AND t.user_id=%s AND o.payer_user_id=%s "
            "ORDER BY o.completed_at DESC,o.id DESC",
            (uid, aid),
        ).fetchall()
    assert len(posted) == 12
    result = client.get(SESSION, headers=WEB).json()
    assert result["tenant"]["charged_credits"] == sum(p[2] for p in posted)
    for item in result["recent_charges"]:
        item["completed_at"] = datetime.fromisoformat(item["completed_at"]).isoformat()
    assert result["recent_charges"] == [
        {
            "operation_id": oid,
            "completed_at": when.isoformat(),
            "service": "视频分析",
            "display_name": "甲员工",
            "charged_credits": charged,
        }
        for oid, when, charged in posted[:10]
    ]
    assert _login(client, "bravoboss").json()["recent_charges"] == []
    assert len(_login(client, "alphaboss").json()["recent_charges"]) == 10
    with psycopg.connect(dsn) as conn:
        conn.execute("UPDATE tenants SET valid_until=now()-interval '1 second' WHERE id=%s", (aid,))
    assert client.get(SESSION, headers=WEB).json()["recent_charges"] == []


def test_company_charge_pages_export_and_switch_are_scoped(client, dsn, monkeypatch):
    """A 两人、B 一人，验证已结算分页、个人筛选、CSV、跨标签换号与到期。"""
    import csv
    import io

    from app.db_portable import BusinessConnection
    from app.security_rate_limit import RATE_LIMIT_CONTROL_EXPORT_ACCOUNT_ENV
    from app.usage_billing import accept_operation, finish_operation

    path = "/api/company/charges"
    export = path + ".csv"
    platform = _platform(client)
    aid = _open(client, platform, "alpha")
    bid = _open(client, platform, "bravo")

    def create_employee(headers, username, display):
        body = {
            **REASON,
            "username": username,
            "display_name": display,
            "password": PASS,
            "businesses": ["analysis"],
        }
        created = client.post(
            MEMBERS, headers={**headers, "Idempotency-Key": uuid4().hex}, json=body
        )
        assert created.status_code == 201, created.text
        return created.json()["user_id"]

    first = _headers(_login(client, "alphaboss"))
    alice = create_employee(first, "alice", "=A1+1")
    amy = create_employee(first, "amy", "甲员工")
    second = _headers(_login(client, "bravoboss"))
    bob = create_employee(second, "bob", "乙员工")
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "UPDATE wallets SET available_credits=100 WHERE user_id=ANY(%s)", ([aid, bid],)
        )
        conn.execute(
            "INSERT INTO billing_tariffs (service,enabled,unit_credits) "
            "VALUES ('analysis',true,2) ON CONFLICT (service) DO UPDATE "
            "SET enabled=true,unit_credits=2"
        )
        db = BusinessConnection.postgres(conn)
        operations = {alice: [], amy: [], bob: []}
        for user_id, count in ((alice, 13), (amy, 4), (bob, 5)):
            for index in range(count + 2):
                oid = accept_operation(
                    db, user_id=user_id, service="analysis", source_id=f"private-{index}", units=1
                )
                if index < count + 1:
                    finish_operation(db, operation_id=oid, units=1, succeeded=index < count)
                if index < count:
                    operations[user_id].append(oid)
    for url in (path, export):
        assert (
            client.get(url, headers={**second, "Origin": "https://hostile.test"}).status_code == 403
        )
        assert (
            client.get(url, headers={**second, "Sec-Fetch-Site": "cross-site"}).status_code == 403
        )
        assert client.get(url, headers={**second, "X-Company-Web": "0"}).status_code == 403
        assert client.get(url, headers=WEB).status_code == 403
        assert client.get(url, headers=first).status_code == 403
        assert client.get(url, headers=second, params={"user_id": alice}).status_code == 404
        assert client.get(url, headers=second, params={"tenant_id": aid}).status_code == 422
    listing = client.get(path, headers=second)
    assert listing.headers["cache-control"] == "no-store"
    result = listing.json()
    assert result["total_count"] == 5 and result["total_credits"] == 10
    assert {r["operation_id"] for r in result["items"]} == set(operations[bob])
    a_session = _login(client, "alphaboss")
    assert a_session.headers["cache-control"] == "no-store"
    assert client.get(SESSION, headers=WEB).headers["cache-control"] == "no-store"
    auth = _headers(a_session)
    expected = sorted(operations[alice] + operations[amy], reverse=True)
    assert client.get(path, headers=auth, params={"limit": 101}).status_code == 422
    results = [
        client.get(path, headers=auth, params={"limit": 6, "offset": offset}).json()
        for offset in [0, 6, 12, 18]
    ]
    for page in results:
        assert page["total_count"] == 17 and page["total_credits"] == 34
    assert [r["operation_id"] for page in results for r in page["items"]] == expected
    assert results[-1]["items"] == []
    assert results[0]["items"] == a_session.json()["recent_charges"][:6]
    filtered = client.get(path, headers=auth, params={"user_id": amy}).json()
    assert filtered["total_count"] == 4 and filtered["total_credits"] == 8
    assert {r["operation_id"] for r in filtered["items"]} == set(operations[amy])
    assert "private-" not in str(filtered) and "cost_fen" not in str(filtered)

    monkeypatch.setenv(RATE_LIMIT_CONTROL_EXPORT_ACCOUNT_ENV, "2")
    for args, expected_ids in [
        ({}, expected),
        ({"user_id": alice}, sorted(operations[alice], reverse=True)),
    ]:
        response = client.get(export, headers=auth, params=args)
        assert response.status_code == 200, response.text
        assert response.content.startswith(b"\xef\xbb\xbf")
        assert response.headers["content-type"].startswith("text/csv")
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-export-total"] == str(len(expected_ids))
        rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
        assert rows[0] == ["结算时间（北京时间）", "业务类型", "员工姓名", "实扣积分", "业务流水号"]
        assert [r[4] for r in rows[1:]] == expected_ids
        assert all(r[2] in ("'=A1+1", "甲员工") and r[3] == "2" for r in rows[1:])
        assert "private-" not in response.text and "乙员工" not in response.text
    assert client.get(export, headers=auth).status_code == 429
    with psycopg.connect(dsn) as conn:
        assert conn.execute(
            "SELECT count(*) FROM audit_logs WHERE entity_id=%s "
            "AND action='company.charges.export'",
            (aid,),
        ).fetchone() == (2,)
        conn.execute("UPDATE tenants SET valid_until=now()-interval '1 second' WHERE id=%s", (aid,))
    for url in (path, export):
        assert client.get(url, headers=auth).status_code == 403


def test_keyed_video_settlement_preserves_employee_and_frozen_wallet(client, dsn, monkeypatch):
    """旧视频授权按冻结钱包解析。流水归持钥人，更正钥匙或计费轮次需重新核验。"""
    from app.api_key_service import API_KEY_HMAC_KEY_ENV, create_api_key

    monkeypatch.setenv(API_KEY_HMAC_KEY_ENV, secrets.token_urlsafe(48))
    company = _open(client, _platform(client), "alpha")
    employee = client.post(
        MEMBERS,
        headers=_headers(_login(client, "alphaboss")),
        json={
            **REASON,
            "username": "alice",
            "display_name": "甲员工",
            "password": PASS,
            "allow_api_keys": True,
            "businesses": ["analysis"],
        },
    ).json()["user_id"]
    with psycopg.connect(dsn) as conn:
        _, key = create_api_key(conn, user_id=employee)
        _, other = create_api_key(conn, user_id=employee)
        conn.execute(
            """INSERT INTO billing_operations
               (id,user_id,payer_user_id,api_key_id,auth_source,service,module,source_id,
                pricing_snapshot_json,unit,budget_units,reserved_credits,charged_credits,
                state,completed_at)
               VALUES ('video',%s,%s,%s,'api_key','viral_detail','viral',%s,
                       '{}','call',1,3,3,'SUCCEEDED',now())""",
            (employee, company, key.id, f"viral-detail:{company}:douyin:a:b"),
        )
        settle = """INSERT INTO wallet_transactions
               (id,user_id,type,available_delta,reserved_delta,billing_operation_id,
                billing_round,idempotency_key,auth_source,api_key_id)
               VALUES ('tx',%s,'SETTLE',0,-3,'video',%s,'tx','api_key',%s)"""
        grants = """
            SELECT w.user_id,a.actor_user_id,a.wallet_owner_id,a.video_id
            FROM wallet_transactions w JOIN admin_video_authorizations a
              ON w.billing_operation_id=a.operation_id WHERE w.id='tx'
        """
        expected = [(employee, employee, company, "a:b")]
        with conn.transaction(force_rollback=True):
            conn.execute(settle, (employee, 2, key.id))
            assert conn.execute(grants).fetchall() == []
        conn.execute(settle, (employee, 1, key.id))
        assert conn.execute(grants).fetchall() == expected
        change = "UPDATE wallet_transactions SET api_key_id=%s WHERE id='tx'"
        conn.execute(change, (other.id,))
        assert conn.execute(grants).fetchall() == []
        conn.execute(change, (key.id,))
        assert conn.execute(grants).fetchall() == expected
        change_round = "UPDATE wallet_transactions SET billing_round=%s WHERE id='tx'"
        conn.execute(change_round, (2,))
        assert conn.execute(grants).fetchall() == []
        conn.execute(change_round, (1,))
        assert conn.execute(grants).fetchall() == expected
