"""Itemized prices and settlement: real PostgreSQL, no paid provider calls."""

# ruff: noqa: F811
import csv
import io
import json
from datetime import date
from decimal import Decimal

import psycopg
import pytest
from test_customer_pricing import (  # noqa: F401
    account,
    admin_login,
    client,
    pricing_client,
    registration_client,
    registration_dsn,
    route_state,
)

from app.billing_catalog import SERVICES, Tariff, calculate_credits
from app.billing_reports import date_bounds, operation_rows, statistics
from app.db_portable import BusinessConnection
from app.usage_billing import (
    accept_operation,
    begin_attempt,
    complete_attempt,
    finish_operation,
)


def record_attempt(
    conn,
    *,
    operation_id: str,
    attempt_key: str,
    usage,
    service: str | None = None,
) -> str:
    """测试播种辅助：begin+complete 一步落一条 attempt（原生产函数已删，
    语义即 begin_attempt + complete_attempt 的组合）。"""
    attempt_id = begin_attempt(
        conn, operation_id=operation_id, attempt_key=attempt_key, service=service
    )
    complete_attempt(conn, attempt_id=attempt_id, usage=usage)
    return attempt_id


def backfill_admin_actor(raw: psycopg.Connection) -> str:
    """新增资金修复脚本须将审计归因到管理角色，不能伪造为客户。"""
    actor_id = "usage-backfill-admin"
    raw.execute(
        "INSERT INTO users(id,username,display_name,role) "
        "VALUES(%s,'usage-backfill-admin','补录管理员','admin')",
        (actor_id,),
    )
    return actor_id


def test_panorama_name_and_stable_id_filter_match_operations(pricing_client, route_state):
    from app.billing_routes import router

    pricing_client.app.include_router(router)
    _, uid = account(pricing_client)
    other = "panorama-other"
    with psycopg.connect(route_state) as raw:
        raw.execute("UPDATE users SET display_name='精准A公司' WHERE id=%s", (uid,))
        raw.execute(
            "INSERT INTO users(id,username,display_name,role) "
            "VALUES (%s,'same-ab','精准B公司','user')",
            (other,),
        )
        raw.execute(
            "INSERT INTO wallets(user_id,available_credits,reserved_credits) VALUES (%s,100,0)",
            (other,),
        )
        raw.execute("UPDATE wallets SET available_credits=100 WHERE user_id=%s", (uid,))
        conn = BusinessConnection.postgres(raw)
        for owner in [uid, other]:
            accept_operation(
                conn, user_id=owner, service="analysis", source_id="same-action", units=1
            )
        accept_operation(
            conn, user_id=uid, service="analysis", source_id="unrelated-action", units=1
        )
    admin = admin_login(pricing_client, route_state)
    for name, expected in [("精准A公司", uid), ("精准B公司", other)]:
        params = {"start": "2000-01-01", "end": "2099-01-01", "username": name}
        details = pricing_client.get(
            "/api/control/billing/operations", headers=admin, params=params
        )
        panorama = pricing_client.get(
            "/api/control/billing/source-actions", headers=admin, params=params
        )
        assert details.status_code == panorama.status_code == 200
        assert {row["user_id"] for row in details.json()["items"]} == {expected}
        assert {row["user_id"] for row in panorama.json()["items"]} == {expected}
    exact = pricing_client.get(
        "/api/control/billing/source-actions",
        headers=admin,
        params={"start": "2000-01-01", "end": "2099-01-01", "user_id": uid},
    )
    assert {row["user_id"] for row in exact.json()["items"]} == {uid}
    for owner in [uid, other, "missing-owner"]:
        scoped = pricing_client.get(
            "/api/control/billing/source-actions",
            headers=admin,
            params={
                "start": "2000-01-01",
                "end": "2099-01-01",
                "user_id": owner,
                "source_id": "same-action",
            },
        )
        assert scoped.status_code == 200, scoped.text
        assert scoped.json()["total"] == (0 if owner == "missing-owner" else 1)
        assert all(
            row["user_id"] == owner
            and row["source_id"] == "same-action"
            and row["business_label"] == SERVICES["analysis"].name
            for row in scoped.json()["items"]
        )
    missing = pricing_client.get(
        "/api/control/billing/source-actions",
        headers=admin,
        params={"start": "2000-01-01", "end": "2099-01-01", "source_id": "missing-action"},
    )
    assert missing.status_code == 200 and missing.json()["total"] == 0


def test_admin_catalog_money_and_margin_require_known_cost_and_positive_price(
    pricing_client, route_state
):
    from app.billing_routes import router

    pricing_client.app.include_router(router)
    with psycopg.connect(route_state) as raw:
        raw.execute(
            "UPDATE customer_credit_pricing SET config_json=%s WHERE id=1",
            (json.dumps({"points_per_yuan": 100}),),
        )
        for service, price, cost in [
            ("analysis", 100, 25),
            ("rewrite", 100, None),
            ("first_frame", 100, 0),
            ("oral", 0, 0),
        ]:
            raw.execute(
                "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
                "VALUES (%s,true,%s,%s)",
                (service, price, cost),
            )
    headers = admin_login(pricing_client, route_state)
    response = pricing_client.get("/api/control/billing/catalog", headers=headers)
    assert response.status_code == 200, response.text
    services = {item["service"]: item for item in response.json()["services"]}
    assert Decimal(services["analysis"]["unit_price_fen"]) == 100
    assert Decimal(services["analysis"]["gross_margin_percent"]) == 75
    assert services["rewrite"]["gross_margin_percent"] is None
    assert Decimal(services["first_frame"]["gross_margin_percent"]) == 100
    assert services["oral"]["gross_margin_percent"] is None


@pytest.mark.parametrize("shared_source", [False, True])
def test_panorama_attention_combines_scope_before_aggregation_and_export(
    pricing_client, route_state, shared_source
):
    from app.billing_routes import router

    pricing_client.app.include_router(router)
    _, uid = account(pricing_client)
    with psycopg.connect(route_state) as raw:
        raw.execute("UPDATE users SET display_name='队列核对公司' WHERE id=%s", (uid,))
        raw.execute("UPDATE wallets SET available_credits=100 WHERE user_id=%s", (uid,))
        conn = BusinessConnection.postgres(raw)
        raw.execute("INSERT INTO billing_tariffs(service,unit_cost_fen) VALUES ('analysis',2.5)")
        ids = {}
        for index, state in enumerate(["pending", "known", "unknown"], 1):
            if state == "unknown":
                raw.execute("DELETE FROM billing_tariffs WHERE service='analysis'")
            operation = accept_operation(
                conn,
                user_id=uid,
                service="analysis",
                source_id="mixed" if shared_source else state,
                units=1,
                billing_round=index,
            )
            ids[state] = operation
            if state != "pending":
                record_attempt(conn, operation_id=operation, attempt_key="a", usage=1)
                finish_operation(conn, operation_id=operation, units=1, succeeded=True)
        second = accept_operation(
            conn,
            user_id=uid,
            service="analysis",
            source_id="second-unknown",
            units=1,
        )
        record_attempt(conn, operation_id=second, attempt_key="a", usage=1)
        finish_operation(conn, operation_id=second, units=1, succeeded=True)
        module = raw.execute(
            "SELECT module FROM billing_operations WHERE id=%s", (ids["pending"],)
        ).fetchone()[0]
    admin = admin_login(pricing_client, route_state)
    scope = {
        "start": "2000-01-01",
        "end": "2099-01-01",
        "user_id": uid,
        "username": "队列核对公司",
        "module": module,
    }
    for attention, expected in [
        ("pending", {ids["pending"]}),
        ("unknown_cost", {ids["unknown"], second}),
    ]:
        params = {**scope, "attention": attention}
        detail = pricing_client.get("/api/control/billing/operations", headers=admin, params=params)
        panorama = pricing_client.get(
            "/api/control/billing/source-actions", headers=admin, params=params
        )
        exported = pricing_client.get("/api/control/billing/export", headers=admin, params=params)
        assert detail.status_code == panorama.status_code == exported.status_code == 200
        assert {row["id"] for row in detail.json()["items"]} == expected
        assert {
            row["id"] for row in csv.DictReader(io.StringIO(exported.text.lstrip("\ufeff")))
        } == expected
        actions = panorama.json()["items"]
        assert panorama.json()["total"] == len(expected)
        assert sum(row["operation_count"] for row in actions) == len(expected)
        assert all(row["operation_count"] == 1 for row in actions)
        pages = [
            pricing_client.get(
                "/api/control/billing/source-actions",
                headers=admin,
                params={**params, "limit": 1, "offset": offset},
            ).json()
            for offset in range(len(expected))
        ]
        assert all(page["total"] == len(expected) for page in pages)
        assert [page["items"][0]["source_id"] for page in pages] == [
            row["source_id"] for row in actions
        ]
        for mismatch in [
            {"module": "no-such-module"},
            {"user_id": "no-such-customer"},
            {"username": "别的公司"},
            {"start": "2098-01-01"},
        ]:
            rejected_scope = {**params, **mismatch}
            assert (
                pricing_client.get(
                    "/api/control/billing/source-actions", headers=admin, params=rejected_scope
                ).json()["items"]
                == []
            )
            assert (
                pricing_client.get(
                    "/api/control/billing/operations", headers=admin, params=rejected_scope
                ).json()["items"]
                == []
            )
            exported_empty = pricing_client.get(
                "/api/control/billing/export", headers=admin, params=rejected_scope
            )
            assert list(csv.DictReader(io.StringIO(exported_empty.text.lstrip("\ufeff")))) == []
    invalid = pricing_client.get(
        "/api/control/billing/source-actions",
        headers=admin,
        params={**scope, "attention": "everything"},
    )
    assert invalid.status_code == 422


def test_billing_export_allows_auditor_but_audits_and_rate_limits(
    pricing_client, route_state, monkeypatch
):
    """T19（决策 D2）：审计员可导出计费明细；每次导出留 control.export 审计，且过限流。"""
    from uuid import uuid4

    from app.admin_auth_routes import hash_admin_password
    from app.billing_routes import router

    pricing_client.app.include_router(router)
    auditor_id = str(uuid4())
    with psycopg.connect(route_state) as raw:
        raw.execute(
            "INSERT INTO users (id, username, display_name, role) VALUES (%s, "
            "'export_auditor', 'Export Auditor', 'auditor')",
            (auditor_id,),
        )
        raw.execute(
            "INSERT INTO admin_password_credentials (user_id, password_hash, "
            "credential_version, password_changed_at) VALUES (%s, %s, 1, CURRENT_TIMESTAMP)",
            (auditor_id, hash_admin_password("Auditor-test-2026!")),
        )
    login = pricing_client.post(
        "/api/control/admin/session/password",
        json={"username": "export_auditor", "password": "Auditor-test-2026!"},
    )
    assert login.status_code == 201, login.text
    params = {"start": "2000-01-01", "end": "2099-01-01"}

    monkeypatch.setenv("VIDEO_REPLICA_RATE_LIMIT_CONTROL_EXPORT", "2")
    first = pricing_client.get("/api/control/billing/export", params=params)
    assert first.status_code == 200, first.text
    assert pricing_client.get("/api/control/billing/export", params=params).status_code == 200
    limited = pricing_client.get("/api/control/billing/export", params=params)
    assert limited.status_code == 429
    assert limited.json()["detail"]["code"] == "CONTROL_EXPORT_RATE_LIMITED"
    assert "Retry-After" in limited.headers

    with psycopg.connect(route_state) as raw:
        audited = raw.execute(
            "SELECT count(*) FROM audit_logs WHERE action = 'control.export' "
            "AND actor_user_id = %s AND entity_id = 'billing_operations'",
            (auditor_id,),
        ).fetchone()
    # 被限流的那次不留审计（它没有真的导出）。
    assert audited == (2,)


def test_customer_and_admin_ledgers_share_causal_order_and_pagination(pricing_client, route_state):
    from app.account_admin_routes import router as account_admin_router

    customer, uid = account(pricing_client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute("UPDATE wallets SET available_credits=100 WHERE user_id=%s", (uid,))
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES('asr',true,2,1)"
        )
        op = accept_operation(conn, user_id=uid, service="asr", source_id="ordering", units=3)
        finish_operation(conn, operation_id=op, units=2, succeeded=True)
        # Same-timestamp settlements must follow the database sequence, not random UUID order.
        for kind, row_id in (
            ("RESERVE", "z-reserve"),
            ("SETTLE", "m-settle"),
            ("RELEASE", "a-release"),
        ):
            raw.execute(
                "UPDATE wallet_transactions SET id=%s, created_at='2026-01-01T00:00:00+00:00' "
                "WHERE billing_operation_id=%s AND type=%s",
                (row_id, op, kind),
            )
    pricing_client.app.include_router(account_admin_router)
    admin = admin_login(pricing_client, route_state)
    expected = ["a-release", "m-settle", "z-reserve"]
    for endpoint, headers in (
        ("/api/customer/wallet/transactions", customer),
        (f"/api/control/customers/{uid}/wallet-transactions", admin),
    ):
        response = pricing_client.get(endpoint, headers=headers)
        assert response.status_code == 200, response.text
        assert [row["id"] for row in response.json()["items"]] == expected
        paged = pricing_client.get(endpoint + "?limit=1&offset=1", headers=headers)
        assert paged.status_code == 200, paged.text
        assert paged.json()["total"] == 3
        assert [row["id"] for row in paged.json()["items"]] == ["m-settle"]
    filtered = pricing_client.get(
        "/api/customer/wallet/transactions?business=asr&transaction_type=RELEASE", headers=customer
    )
    assert filtered.status_code == 200, filtered.text
    assert [row["id"] for row in filtered.json()["items"]] == ["a-release"]


def test_image_billing_and_customer_service_filter_share_settled_evidence(
    pricing_client, route_state
):
    from app.control_routes import _task_billing

    def image_task_billing(conn, *, task_id, user_id):
        key = (task_id, user_id, "CHARACTER_SHEET_IMAGE")
        return _task_billing(conn, {key}).get(key, (0, None, None))[:2]

    customer, uid = account(pricing_client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute("UPDATE wallets SET available_credits=100 WHERE user_id=%s", (uid,))
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES('character',true,5,1)"
        )
        op = accept_operation(
            conn,
            user_id=uid,
            service="character",
            source_id="image-task",
            units=1,
            source_kind="character_sheet_task",
        )
        record_attempt(conn, operation_id=op, attempt_key="first", usage=1)
        record_attempt(conn, operation_id=op, attempt_key="retry", usage=1)
        finish_operation(conn, operation_id=op, units=1, succeeded=True)
        assert image_task_billing(conn, task_id="image-task", user_id=uid) == (5, 0.02)
        assert image_task_billing(conn, task_id="image-task", user_id="other-user") == (0, None)
        record_attempt(conn, operation_id=op, attempt_key="unknown", usage=None)
        assert image_task_billing(conn, task_id="image-task", user_id=uid) == (5, None)
    response = pricing_client.get(
        "/api/customer/wallet/transactions?business=character", headers=customer
    )
    assert response.status_code == 200, response.text
    rows = response.json()["items"]
    assert len(rows) == 2
    assert {row["billing_operation_id"] for row in rows} == {op}
    assert {row["service"] for row in rows} == {"character"}
    assert sum(-row["reserved_delta"] for row in rows if row["type"] == "SETTLE") == 5
    assert (
        pricing_client.get(
            "/api/customer/wallet/transactions?business=asr", headers=customer
        ).json()["total"]
        == 0
    )
    from app.account_admin_routes import router as account_admin_router

    pricing_client.app.include_router(account_admin_router)
    admin = admin_login(pricing_client, route_state)
    admin_response = pricing_client.get(
        f"/api/control/customers/{uid}/wallet-transactions", headers=admin
    )
    assert admin_response.status_code == 200, admin_response.text
    admin_rows = admin_response.json()["items"]
    assert {row["id"] for row in admin_rows} == {row["id"] for row in rows}
    assert {row["source_id"] for row in admin_rows} == {"image-task"}
    assert {row["service_name"] for row in admin_rows} == {SERVICES["character"].name}
    assert {row["billing_operation_id"] for row in admin_rows} == {op}


def test_source_action_panorama_groups_operations_attempts_and_inspection_cost(
    pricing_client, route_state
):
    """P1-5：业务动作全景 —— 同一 source_id 的请求、调用与质检成本聚合成一行。

    客户看到的是「这一次动作被扣了多少」，管理员还要能同时看到背后的每个科目
    请求、每次供应商调用与质检成本；成本证据不齐时整行成本保持 None，不允许
    把缺证据当零成本（沿用 ``operation_rows`` 口径）。
    """
    from app.billing_reports import source_action_detail, source_action_rows
    from app.billing_routes import router

    pricing_client.app.include_router(router)
    _, uid = account(pricing_client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute("UPDATE wallets SET available_credits=100 WHERE user_id=%s", (uid,))
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES('first_frame',true,5,2),('quality_inspection',false,NULL,7),"
            "('analysis_repair',false,NULL,3)"
        )
        primary = accept_operation(
            conn, user_id=uid, service="first_frame", source_id="action-1", units=1
        )
        record_attempt(conn, operation_id=primary, attempt_key="primary", usage=1)
        record_attempt(
            conn,
            operation_id=primary,
            attempt_key="inspection",
            usage=1,
            service="quality_inspection",
        )
        finish_operation(conn, operation_id=primary, units=1, succeeded=True)
        # 同一动作下的第二个科目请求（内部修复）也必须并进同一行。
        repair = accept_operation(
            conn, user_id=uid, service="analysis_repair", source_id="action-1", units=1
        )
        record_attempt(conn, operation_id=repair, attempt_key="repair", usage=1)
        finish_operation(conn, operation_id=repair, units=1, succeeded=True)
        filters = dict(start=date(2000, 1, 1), end=date(2099, 1, 1))
        actions = [
            row for row in source_action_rows(conn, **filters) if row["source_id"] == "action-1"
        ]
        assert len(actions) == 1, "same-source requests must fold into one action row"
        action = actions[0]
        assert action["user_id"] == uid
        assert action["operation_count"] == 2
        assert action["attempt_count"] == 3
        # 只有 first_frame 是用户科目：应扣 5 积分；内部科目不向客户收费。
        assert action["charged_credits"] == 5
        assert Decimal(str(action["known_cost_fen"])) == Decimal(2 + 7 + 3)
        assert Decimal(str(action["cost_fen"])) == Decimal(12)
        assert Decimal(str(action["inspection_cost_fen"])) == Decimal(7)
        assert action["inspection_attempt_count"] == 1
        assert action["unknown_cost_count"] == 0
        assert action["pending_count"] == 0
        assert set(action["services"]) == {"first_frame", "analysis_repair"}
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        detail = source_action_detail(conn, source_id="action-1", user_id=uid)
        assert len(statements) == 3
        assert detail is not None
        assert {op["id"] for op in detail["operations"]} == {primary, repair}
        assert all(
            attempt["operation_id"] == op["id"]
            for op in detail["operations"]
            for attempt in op["attempts"]
        )
        assert {row["service"] for row in detail["operations"]} == {
            "first_frame",
            "analysis_repair",
        }
        primary_row = next(row for row in detail["operations"] if row["service"] == "first_frame")
        assert {item["service"] for item in primary_row["attempts"]} == {
            "first_frame",
            "quality_inspection",
        }
        assert detail["action"]["source_id"] == "action-1"
        assert source_action_detail(conn, source_id="missing", user_id=uid) is None
    admin = admin_login(pricing_client, route_state)
    listed = pricing_client.get(
        "/api/control/billing/source-actions?start=2000-01-01&end=2099-01-01",
        headers=admin,
    )
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["total"] >= 1
    item = next(row for row in body["items"] if row["source_id"] == "action-1")
    assert item["charged_credits"] == 5
    assert Decimal(str(item["inspection_cost_fen"])) == Decimal(7)
    fetched = pricing_client.get(
        f"/api/control/billing/source-actions/action-1?user_id={uid}", headers=admin
    )
    assert fetched.status_code == 200, fetched.text
    assert {row["service"] for row in fetched.json()["operations"]} == {
        "first_frame",
        "analysis_repair",
    }
    # 作用域必须明确：不指明用户或平台时拒绝，而不是悄悄跨账号合并。
    assert (
        pricing_client.get("/api/control/billing/source-actions/missing", headers=admin).status_code
        == 422
    )
    assert (
        pricing_client.get(
            "/api/control/billing/source-actions/missing?platform=true", headers=admin
        ).status_code
        == 404
    )


def test_collection_meter_counts_actual_calls_and_preserves_batch(client, route_state):
    from app.billing_meter import collection_billing_context, meter_call
    from app.viral_collection_billing import create_collection_batch

    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute("INSERT INTO billing_tariffs(service,unit_cost_fen) VALUES ('viral_data',2)")
        batch = create_collection_batch(
            conn, platform="douyin", config={"keywords": ["别墅"]}, user_ids=[]
        )
    with collection_billing_context(batch):
        with meter_call("viral_data"):
            pass
        with pytest.raises(RuntimeError), meter_call("viral_data"):
            raise RuntimeError("transport uncertain")
        with meter_call("viral_data"):
            pass
    with psycopg.connect(route_state) as raw:
        rows = raw.execute(
            "SELECT o.actual_units,a.usage,a.cost_fen FROM billing_operations o "
            "JOIN billing_attempts a ON a.operation_id=o.id WHERE o.collection_batch_id=%s",
            (batch,),
        ).fetchall()
        assert len(rows) == 3
        assert sum(row[0] for row in rows) == 2
        assert sum(row[2] or 0 for row in rows) == 4
        assert sum(row[1] is None for row in rows) == 1


def test_collection_meter_records_supplier_usage_without_customer_success(
    client, route_state, monkeypatch
):
    from app.billing_meter import collection_billing_context
    from app.viral_collection_billing import create_collection_batch, settle_collection_charges
    from app.viral_tikhub import ViralSourceClient, ViralSourceError

    user = account(client, "failed_collection_response")[1]
    with psycopg.connect(route_state) as raw:
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES ('viral_data',true,3,2)"
        )
        credit_lot(raw, user, key="failed-collection-funds", credits=100, amount_fen=100)
        batch = create_collection_batch(
            BusinessConnection.postgres(raw), platform="douyin", config={}, user_ids=[user]
        )

    class FailedBusinessResponseTransport:
        def request(self, method, url, *, headers, body=None):
            return json.dumps({"code": 429, "message": "rate limited"}).encode()

    monkeypatch.setattr("app.viral_tikhub.time.sleep", lambda _seconds: None)
    source = ViralSourceClient(api_key="test-key", transport=FailedBusinessResponseTransport())
    with collection_billing_context(batch), pytest.raises(ViralSourceError):
        source.douyin_search(keyword="别墅")

    assert settle_collection_charges() == 0
    with psycopg.connect(route_state) as raw:
        operations = raw.execute(
            "SELECT state,actual_units FROM billing_operations WHERE collection_batch_id=%s",
            (batch,),
        ).fetchall()
        attempts = raw.execute(
            "SELECT a.state,a.usage,a.cost_fen FROM billing_attempts a "
            "JOIN billing_operations o ON o.id=a.operation_id WHERE o.collection_batch_id=%s",
            (batch,),
        ).fetchall()
        assert operations == [("FAILED", 0)] * 3
        assert attempts == [("ACTUAL", 1, 2)] * 3
        assert (
            raw.execute(
                "SELECT count(*) FROM viral_collection_charges WHERE request_id IN "
                "(SELECT id FROM billing_operations WHERE collection_batch_id=%s)",
                (batch,),
            ).fetchone()[0]
            == 0
        )


def test_expired_collection_call_becomes_unknown_and_late_response_cannot_charge(
    client, route_state, monkeypatch
):
    import app.viral_collection_billing as collection
    from app.billing_meter import collection_billing_context, meter_call
    from app.db_pg import pg_transaction

    user = account(client, "expired_collection")[1]
    with psycopg.connect(route_state) as raw:
        batch = collection.create_collection_batch(
            BusinessConnection.postgres(raw), platform="douyin", config={}, user_ids=[user]
        )
    with collection_billing_context(batch), pytest.raises(RuntimeError, match="计量已超时"):
        with meter_call("viral_data"):
            monkeypatch.setattr(collection, "COLLECTION_REQUEST_DEADLINE_SECONDS", 0)
            with pg_transaction() as raw:
                assert (
                    collection.reconcile_collection_requests(BusinessConnection.postgres(raw)) == 1
                )
    assert collection.settle_collection_charges() == 0
    with psycopg.connect(route_state) as raw:
        assert raw.execute(
            "SELECT state,actual_units FROM billing_operations WHERE collection_batch_id=%s",
            (batch,),
        ).fetchone() == ("FAILED", 0)
        assert raw.execute(
            "SELECT a.state,a.usage,a.cost_fen FROM billing_attempts a JOIN billing_operations "
            "o ON o.id=a.operation_id WHERE o.collection_batch_id=%s",
            (batch,),
        ).fetchone() == ("UNKNOWN", None, None)


def test_activation_suspension_is_serialized_with_collection_charge(
    client, route_state, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    import app.viral_collection_billing as collection
    from app.billing_meter import collection_billing_context, meter_call

    user = account(client, "activation_collection")[1]
    with psycopg.connect(route_state) as raw:
        credit_lot(
            raw,
            user,
            key="activation-collection-funds",
            credits=100,
            amount_fen=100,
            provider="admin_adjustment",
        )
        raw.execute(
            "INSERT INTO "
            "activation_code_batches(id,name,face_value_fen,unit_price_fen_sna"
            "pshot,credits_snapshot,quantity,activation_expires_at,status,crea"
            "ted_by_user_id)"
            " VALUES('collection-code-batch','test',1000,10,100,1,'2099-01-01','OPEN',%s)",
            (user,),
        )
        raw.execute(
            "INSERT INTO "
            "activation_codes(id,batch_id,code_digest,digest_key_version,maske"
            "d_code,status,issued_at,bound_user_id,activated_at)"
            " "
            "VALUES('collection-code','collection-code-batch','collection-dige"
            "st',1,'TEST-****','ACTIVE','2026-01-01',%s,'2026-01-01')",
            (user,),
        )
        raw.execute(
            "INSERT INTO "
            "activation_code_activations(id,code_id,user_id,first_device_id,recharge_order_id) "
            "VALUES('collection-binding','collection-code',%s,NULL,'activation-collection-funds')",
            (user,),
        )
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits) VALUES('viral_data',true,3)"
        )
        batch = collection.create_collection_batch(
            BusinessConnection.postgres(raw), platform="douyin", config={}, user_ids=[user]
        )
    with collection_billing_context(batch), meter_call("viral_data"):
        pass
    checked = Event()
    eligible = collection.eligible_collection_users

    def check(*args, **kwargs):
        result = eligible(*args, **kwargs)
        checked.set()
        return result

    monkeypatch.setattr(collection, "eligible_collection_users", check)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with psycopg.connect(route_state) as wallet_lock:
            wallet_lock.execute("SELECT user_id FROM wallets WHERE user_id=%s FOR UPDATE", (user,))
            pending = pool.submit(collection.settle_collection_charges)
            assert checked.wait(5)
            with (
                pytest.raises(psycopg.errors.LockNotAvailable),
                psycopg.connect(route_state) as admin,
            ):
                admin.execute("SET LOCAL lock_timeout='200ms'")
                admin.execute(
                    "UPDATE activation_codes SET "
                    "status='SUSPENDED',suspended_at=CURRENT_TIMESTAMP WHERE "
                    "id='collection-code'"
                )
        assert pending.result(timeout=5) == 1
    with psycopg.connect(route_state) as raw:
        raw.execute(
            "UPDATE activation_codes SET status='SUSPENDED',suspended_at=CURRENT_TIMESTAMP "
            "WHERE id='collection-code'"
        )
    with collection_billing_context(batch), meter_call("viral_data"):
        pass
    assert collection.settle_collection_charges() == 1
    with psycopg.connect(route_state) as raw:
        assert (
            raw.execute(
                "SELECT available_credits FROM wallets WHERE user_id=%s", (user,)
            ).fetchone()[0]
            == 97
        )
        assert (
            raw.execute(
                "SELECT count(*) FROM viral_collection_charges WHERE user_id=%s AND "
                "state='SKIPPED_INACTIVE'",
                (user,),
            ).fetchone()[0]
            == 1
        )


def test_shared_collection_reports_count_cost_once_and_freeze_per_request_price(
    client, route_state
):
    from app.billing_meter import collection_billing_context, meter_call
    from app.billing_reports import source_action_rows
    from app.viral_collection_billing import collection_batch_rows, create_collection_batch

    users = [account(client, "collection_one")[1], account(client, "collection_two")[1]]
    with psycopg.connect(route_state) as raw:
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES ('viral_data',true,0.25,2)"
        )
        for index, user in enumerate(users):
            credit_lot(raw, user, key=f"collection-credit-{index}", credits=100, amount_fen=100)
        conn = BusinessConnection.postgres(raw)
        batch = create_collection_batch(conn, platform="douyin", config={}, user_ids=users)
        snapshot = json.loads(
            raw.execute(
                "SELECT pricing_snapshot_json FROM viral_collection_batches WHERE id=%s", (batch,)
            ).fetchone()[0]
        )
        raw.execute("UPDATE billing_tariffs SET unit_credits=99 WHERE service='viral_data'")
    with collection_billing_context(batch):
        for _ in range(2):
            with meter_call("viral_data"):
                pass
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        requests = raw.execute(
            "SELECT id FROM billing_operations WHERE collection_batch_id=%s AND user_id IS NULL",
            (batch,),
        ).fetchall()
        for request in requests:
            for user in users:
                operation = accept_operation(
                    conn,
                    user_id=user,
                    service="viral_data",
                    source_id=request[0],
                    units=1,
                    collection_batch_id=batch,
                    pricing_snapshot=snapshot,
                )
                assert finish_operation(conn, operation_id=operation, units=1, succeeded=True) == 1
                raw.execute(
                    "INSERT INTO viral_collection_charges(request_id,user_id,operation_id,"
                    "state,due_credits) VALUES(%s,%s,%s,'SUCCEEDED',1)",
                    (request[0], user, operation),
                )
        filters = dict(
            start=date(2000, 1, 1), end=date(2099, 1, 1), module="viral", provider="tikhub"
        )
        totals = statistics(conn, **filters)["totals"]
        assert totals["provider_call_count"] == 2
        assert totals["charged_credits"] == 4
        assert totals["known_cost_fen"] == 4
        assert totals["known_revenue_fen"] == 4
        assert totals["profit_fen"] == 0
        assert statistics(conn, **filters, user_id=users[0])["totals"]["profit_fen"] is None
        customer_rows = operation_rows(conn, **filters, user_id=users[0])
        assert len(customer_rows) == 2
        assert all(
            row["profit_fen"] is None and row["shared_cost_unallocated"] for row in customer_rows
        )
        # 供应商来自平台父操作。三种报表都应保留子操作，并只归集本人的收费。
        scoped = {**filters, "username": " collection_one "}
        actions = source_action_rows(conn, **scoped)
        assert {row["source_id"] for row in actions} == {row["source_id"] for row in customer_rows}
        assert sum(row["operation_count"] for row in actions) == 2
        assert statistics(conn, **scoped)["totals"]["charged_credits"] == 2
        assert source_action_rows(conn, **scoped, platform=True) == []
        assert operation_rows(conn, **scoped, operation_id=customer_rows[0]["id"]) == [
            {**customer_rows[0], "total_count": 1}
        ]
        assert (
            statistics(conn, **{**scoped, "provider": "absent"})["totals"]["operation_count"] == 0
        )
        batch_report = next(
            row
            for row in collection_batch_rows(conn, start=date(2000, 1, 1), end=date(2099, 1, 1))
            if row["id"] == batch
        )
        assert batch_report["confirmed_count"] == 2
        assert batch_report["customer_count"] == 2
        assert batch_report["pending_charges"] == 0
        assert batch_report["profit_fen"] == 0


def test_catalog_matches_business_units_and_separates_video_tiers():
    expected = {
        "video_768p": "second",
        "video_2k": "second",
        "oral": "second",
        "analysis": "call",
        "first_frame": "image",
        "character": "image",
        "rewrite": "call",
        "asr": "second",
        "viral_data": "call",
        "link_resolution": "call",
    }
    assert {key: SERVICES[key].unit for key in expected} == expected
    assert SERVICES["cos"].customer_charge_allowed is False
    assert SERVICES["zpay"].customer_charge_allowed is False
    assert SERVICES["cos"].zero_cost_platform and SERVICES["zpay"].zero_cost_platform
    # Quality inspection has real call sites, so its supplier cost stays editable.
    assert not SERVICES["quality_inspection"].zero_cost_platform


def test_collection_settlement_recovers_once_and_never_retries_insufficient_balance(
    client, route_state
):
    from concurrent.futures import ThreadPoolExecutor

    from app.billing_meter import collection_billing_context, meter_call
    from app.viral_collection_billing import (
        create_collection_batch,
        eligible_collection_users,
        settle_collection_charges,
    )

    rich = account(client, "rich_collection")[1]
    poor = account(client, "poor_collection")[1]
    inactive = account(client, "inactive_collection")[1]
    with psycopg.connect(route_state) as raw:
        raw.execute("UPDATE users SET is_active=0 WHERE id=%s", (inactive,))
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits) VALUES ('viral_data',true,3)"
        )
        credit_lot(raw, rich, key="collection-resume-funds", credits=100, amount_fen=100)
        conn = BusinessConnection.postgres(raw)
        eligible = eligible_collection_users(conn)
        assert set(eligible) == {rich, poor}
        batch = create_collection_batch(conn, platform="douyin", config={}, user_ids=eligible)
    late = account(client, "late_collection")[1]
    with collection_billing_context(batch):
        for _ in range(2):
            with meter_call("viral_data"):
                pass
    # Recovery reads persisted supplier requests; no dependency on the caller surviving.
    assert settle_collection_charges(limit=1) == 1
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(lambda _: settle_collection_charges(), range(2))) == 3
    with psycopg.connect(route_state) as raw:
        assert raw.execute(
            "SELECT available_credits,reserved_credits FROM wallets WHERE user_id=%s", (rich,)
        ).fetchone() == (94, 0)
        assert (
            raw.execute(
                "SELECT count(*) FROM viral_collection_charges WHERE user_id=%s AND "
                "state='INSUFFICIENT_CREDITS'",
                (poor,),
            ).fetchone()[0]
            == 2
        )
        assert (
            raw.execute(
                "SELECT count(*) FROM billing_operations WHERE user_id IN (%s,%s)", (inactive, late)
            ).fetchone()[0]
            == 0
        )
        credit_lot(raw, poor, key="later-poor-funds", credits=100, amount_fen=100)
    assert settle_collection_charges() == 0
    with psycopg.connect(route_state) as raw:
        assert (
            raw.execute(
                "SELECT available_credits FROM wallets WHERE user_id=%s", (poor,)
            ).fetchone()[0]
            == 100
        )


def test_scheduled_collector_records_platform_cost_before_settlement(
    client, route_state, monkeypatch
):
    """采集调度恢复后：显式入队的任务照常消费、供应商成本照记平台单
    （user_id IS NULL）。客户按成员扣费由 ``settle_collection_charges`` 在任务
    完成后结算——本轮结算先于任务执行，故本轮仍无客户扣费（下一轮才结算）。"""
    from app.billing_meter import meter_call
    from app.generation_worker import run_pg_collection_once
    from app.storage import FakeStorageAdapter
    from app.viral_collection import enqueue_due_viral_collections

    user = account(client, "scheduled_collection")[1]
    with psycopg.connect(route_state) as raw:
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) VALUES "
            "('viral_data',true,2,0.5)"
        )
        credit_lot(raw, user, key="scheduled-funds", credits=100, amount_fen=100)
        raw.execute(
            "INSERT INTO viral_runtime_controls(id,collection_enabled,keywords_json) "
            "VALUES(1,1,%s) ON CONFLICT(id) DO UPDATE SET "
            "collection_enabled=1,keywords_json=excluded.keywords_json,next_collection_at=NULL",
            (json.dumps([{"platform": "douyin", "category": "其他", "keyword": "别墅"}]),),
        )
        raw.execute("DELETE FROM viral_refresh_tasks")
        enqueue_due_viral_collections(BusinessConnection.postgres(raw))

    class Source:
        def douyin_search(self, **_kwargs):
            with meter_call("viral_data"):
                return []

    monkeypatch.setattr(
        "app.viral_collection.viral_source_client_from_settings", lambda _: Source()
    )
    assert (
        run_pg_collection_once(
            worker_id="billing-integration",
            storage=FakeStorageAdapter(provider="cos", bucket="test"),
        )
        == 1
    )
    with psycopg.connect(route_state) as raw:
        assert raw.execute("SELECT status FROM viral_refresh_tasks").fetchone()[0] == "SUCCEEDED"
        assert (
            raw.execute(
                "SELECT available_credits FROM wallets WHERE user_id=%s", (user,)
            ).fetchone()[0]
            == 100
        )
        config = json.loads(
            raw.execute("SELECT collection_config_json FROM viral_refresh_tasks").fetchone()[0]
        )
        assert (
            raw.execute(
                "SELECT count(*) FROM billing_operations WHERE collection_batch_id=%s "
                "AND user_id IS NULL AND state='SUCCEEDED'",
                (config["billing_batch_id"],),
            ).fetchone()[0]
            == 1
        )
        assert (
            raw.execute(
                "SELECT count(*) FROM billing_operations WHERE collection_batch_id=%s "
                "AND user_id IS NOT NULL",
                (config["billing_batch_id"],),
            ).fetchone()[0]
            == 0
        )
        assert (
            raw.execute(
                "SELECT count(*) FROM viral_collection_charges c "
                "JOIN billing_operations p ON p.id=c.request_id "
                "WHERE p.collection_batch_id=%s",
                (config["billing_batch_id"],),
            ).fetchone()[0]
            == 0
        )


def test_acquire_no_longer_enqueues_scheduled_collection(client, route_state):
    """P1 停用采集调度：即使运行控制开着、关键词已到期，acquire 也不再自动入队
    （采集任务只能被显式入队——admin 单条归档 / 失败重试）."""
    from app.viral_refresh import acquire_viral_refresh_task

    account(client, "no_auto_enqueue")
    with psycopg.connect(route_state) as raw:
        raw.execute("DELETE FROM viral_refresh_tasks")
        rows_before = raw.execute("SELECT count(*) FROM viral_collection_batches").fetchone()[0]
        raw.execute(
            "INSERT INTO viral_runtime_controls(id,collection_enabled,keywords_json,"
            "next_collection_at) VALUES(1,1,%s,NULL) ON CONFLICT(id) DO UPDATE SET "
            "collection_enabled=1,keywords_json=excluded.keywords_json,next_collection_at=NULL",
            (json.dumps([{"platform": "douyin", "category": "其他", "keyword": "别墅"}]),),
        )
        conn = BusinessConnection.postgres(raw)
        assert acquire_viral_refresh_task(conn, worker_id="disabled-schedule") is None
        assert raw.execute("SELECT count(*) FROM viral_refresh_tasks").fetchone()[0] == 0
        assert (
            raw.execute("SELECT count(*) FROM viral_collection_batches").fetchone()[0]
            == rows_before
        )


def test_collector_settles_legacy_confirmed_collection_requests(client, route_state):
    """恢复采集计费：collector 空轮会结算库中「已确认未结算」的历史平台请求.

    采集调度恢复后，``run_pg_collection_once`` 每轮调用 ``settle_collection_charges``，
    把已确认（SUCCEEDED）的共享采集请求按成员扣费（供应商一次、客户按成员扣）。
    """
    from app.generation_worker import run_pg_collection_once
    from app.storage import FakeStorageAdapter
    from app.viral_collection_billing import create_collection_batch

    user = account(client, "legacy_settlement")[1]
    with psycopg.connect(route_state) as raw:
        credit_lot(
            raw,
            user,
            key="legacy-settlement-funds",
            credits=100,
            amount_fen=100,
            provider="admin_adjustment",
        )
        raw.execute(
            "INSERT INTO "
            "activation_code_batches(id,name,face_value_fen,unit_price_fen_snapshot,"
            "credits_snapshot,quantity,activation_expires_at,status,created_by_user_id) "
            "VALUES('legacy-code-batch','test',1000,10,100,1,'2099-01-01','OPEN',%s)",
            (user,),
        )
        raw.execute(
            "INSERT INTO "
            "activation_codes(id,batch_id,code_digest,digest_key_version,masked_code,status,"
            "issued_at,bound_user_id,activated_at) "
            "VALUES('legacy-code','legacy-code-batch','legacy-digest',1,'TEST-****','ACTIVE',"
            "'2026-01-01',%s,'2026-01-01')",
            (user,),
        )
        raw.execute(
            "INSERT INTO activation_code_activations(id,code_id,user_id,first_device_id,"
            "recharge_order_id) "
            "VALUES('legacy-binding','legacy-code',%s,NULL,'legacy-settlement-funds')",
            (user,),
        )
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES('viral_data',true,2,0.5)"
        )
        raw.execute("DELETE FROM viral_refresh_tasks")
        batch = create_collection_batch(
            BusinessConnection.postgres(raw),
            platform="douyin",
            config={"keywords": ["别墅"]},
            user_ids=[user],
        )
        raw.execute(
            "INSERT INTO billing_operations(id,service,module,source_id,unit,budget_units,"
            "pricing_snapshot_json,collection_batch_id,state,actual_units,completed_at) "
            "VALUES('legacy-request','viral_data','viral','legacy-request','call',1,'{}',%s,"
            "'SUCCEEDED',1,now())",
            (batch,),
        )
    assert (
        run_pg_collection_once(
            worker_id="legacy-settle-check",
            storage=FakeStorageAdapter(provider="cos", bucket="test"),
        )
        == 0
    )
    with psycopg.connect(route_state) as raw:
        assert (
            raw.execute(
                "SELECT count(*) FROM viral_collection_charges c "
                "JOIN billing_operations p ON p.id=c.request_id "
                "WHERE p.collection_batch_id=%s",
                (batch,),
            ).fetchone()[0]
            == 1
        )
        assert (
            raw.execute(
                "SELECT available_credits FROM wallets WHERE user_id=%s", (user,)
            ).fetchone()[0]
            == 98
        )


def test_absent_disabled_zero_and_fractional_tariffs():
    assert calculate_credits(None, "10.8") == 0
    assert calculate_credits(Tariff(unit_credits=Decimal("2")), "10.8") == 0
    enabled = Tariff(enabled=True, unit_credits=Decimal("0.25"))
    assert calculate_credits(enabled, "4.1") == 2
    assert calculate_credits(enabled, "0") == 0
    for invalid in ("NaN", "Infinity", "-1"):
        with pytest.raises(ValueError):
            calculate_credits(enabled, invalid)


def test_free_operation_is_frozen_without_wallet_rows(client, route_state):
    _, user_id = account(client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        operation = accept_operation(
            conn, user_id=user_id, service="analysis", source_id="free", units=1
        )
        raw.execute(
            "INSERT INTO billing_tariffs(service, enabled, unit_credits, unit_cost_fen) "
            "VALUES ('analysis', true, 9, 0.025)"
        )
        assert (
            accept_operation(conn, user_id=user_id, service="analysis", source_id="free", units=1)
            == operation
        )
        record_attempt(conn, operation_id=operation, attempt_key="provider-1", usage=1)
        finish_operation(conn, operation_id=operation, units=1, succeeded=True)
        row = raw.execute(
            "SELECT charged_credits, state FROM billing_operations WHERE id=%s", (operation,)
        ).fetchone()
        assert (row[0], row[1]) == (0, "SUCCEEDED")
        assert (
            raw.execute(
                "SELECT count(*) FROM wallet_transactions WHERE user_id=%s", (user_id,)
            ).fetchone()[0]
            == 0
        )
        assert raw.execute(
            "SELECT cost_fen FROM billing_attempts WHERE operation_id=%s", (operation,)
        ).fetchone()[0] == Decimal("0.025")


def test_full_settlement_requires_reservation_and_survives_retry(client, route_state):
    _, uid = account(client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES('first_frame',true,7,0.001)"
        )
        credit_lot(raw, uid, key="cash", credits=100, amount_fen=50)
        op = accept_operation(conn, user_id=uid, service="first_frame", source_id="full", units=3)
        raw.commit()

        def check(state, reserved, entries):
            assert tuple(
                raw.execute(
                    "SELECT state,available_credits,w.reserved_credits FROM billing_operations b "
                    "JOIN wallets w ON w.user_id=b.user_id WHERE b.id=%s",
                    (op,),
                ).fetchone()
            ) == (state, 79, reserved)
            assert [
                row[0]
                for row in raw.execute(
                    "SELECT type FROM wallet_transactions WHERE billing_operation_id=%s "
                    "ORDER BY ledger_sequence",
                    (op,),
                ).fetchall()
            ] == entries

        raw.execute("UPDATE wallets SET reserved_credits=20 WHERE user_id=%s", (uid,))
        with pytest.raises(RuntimeError, match="钱包预留积分不一致"):
            finish_operation(conn, operation_id=op, units=3, succeeded=True)
        check("PENDING", 20, ["RESERVE"])
        raw.rollback()
        assert finish_operation(conn, operation_id=op, units=3, succeeded=True) == 21
        raw.rollback()
        check("PENDING", 21, ["RESERVE"])
        for _ in range(2):
            assert finish_operation(conn, operation_id=op, units=3, succeeded=True) == 21
            raw.commit()
        check("SUCCEEDED", 0, ["RESERVE", "SETTLE"])


def test_batch_waits_for_wallet_before_assigning_ledger_order(client, route_state):
    _, uid = account(client)
    _, other = account(client, "independent_wallet")
    with psycopg.connect(route_state) as first, psycopg.connect(route_state) as second:
        for owner, start, end in [(uid, 1, 4), (other, 5, 6)]:
            first.execute(
                """
                INSERT INTO billing_operations(id,user_id,service,module,source_id,
                    pricing_snapshot_json,unit,budget_units,state,completed_at)
                SELECT 'batch-'||n,%s,'viral_detail','viral','viral-detail:'||%s||':douyin:'||n,
                    '{}','call',1,'SUCCEEDED',now() FROM generate_series(%s::int,%s::int) n
                """,
                (owner, owner, start, end),
            )
        first.commit()
        insert = """
            INSERT INTO wallet_transactions(id,user_id,type,available_delta,reserved_delta,
                billing_operation_id,billing_round,idempotency_key,auth_source,created_at)
            SELECT 'tx-'||n,%s,'SETTLE',0,-3,'batch-'||n,1,'tx-'||n,'internal',
                '2025-01-23T01:02:03Z' FROM generate_series(%s::int,%s::int) n ORDER BY n
        """
        assert first.execute(insert, (uid, 1, 2)).rowcount == 2
        # 另一钱包的结算应能先提交，不能把行锁扩大成全局串行。
        with second.transaction():
            second.execute("SET LOCAL lock_timeout='1s'")
            assert second.execute(insert, (other, 5, 6)).rowcount == 2
        assert first.execute(
            "SELECT count(*) FROM wallet_transactions WHERE user_id=%s AND type='SETTLE'", (other,)
        ).fetchone() == (2,)
        with pytest.raises(psycopg.errors.LockNotAvailable), second.transaction():
            second.execute("SET LOCAL lock_timeout='150ms'")
            second.execute(insert, (uid, 3, 4))
        first.commit()
        assert second.execute(insert, (uid, 3, 4)).rowcount == 2
        second.rollback()
        assert second.execute(insert, (uid, 3, 4)).rowcount == 2
        second.commit()
        assert first.execute(
            """
            SELECT w.id,s.video_id FROM wallet_transactions w
            JOIN admin_video_settlements s ON s.settlement_id=w.id
            WHERE w.user_id=%s ORDER BY w.ledger_sequence
        """,
            (uid,),
        ).fetchall() == [(f"tx-{i}", str(i)) for i in range(1, 5)]


def test_sub_key_refund_keeps_the_payers_lot_and_the_actors_ledger(client, route_state):
    _, owner = account(client, "lot_owner")
    _, actor = account(client, "lot_actor")
    with psycopg.connect(route_state) as raw:
        raw.execute(
            "UPDATE users SET account_type='SUB',parent_user_id=%s WHERE id=%s", (owner, actor)
        )
        raw.execute(
            "INSERT INTO customer_api_keys(id,user_id,key_prefix,key_digest,key_version,scopes,"
            "label,token_group_id,credential_version,is_default,created_at) "
            "VALUES('sub-key',%s,'sub-key',repeat('a',64),1,'[]','子账号','sub-key',1,1,now())",
            (actor,),
        )
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits) "
            "VALUES ('first_frame',true,7)"
        )
        credit_lot(raw, owner, key="cash", credits=100, amount_fen=50)
        conn = BusinessConnection.postgres(raw)
        conn.api_key_id, conn.auth_source = "sub-key", "api_key"
        op = accept_operation(conn, user_id=actor, service="first_frame", source_id="sub", units=3)
        for _ in range(2):
            assert finish_operation(conn, operation_id=op, units=1, succeeded=True) == 7
        raw.row_factory = psycopg.rows.tuple_row
        assert raw.execute(
            "SELECT available_credits,reserved_credits,remaining_credits FROM wallets "
            "JOIN billing_credit_lots USING(user_id) WHERE user_id=%s",
            (owner,),
        ).fetchall() == [(93, 0, 93)]
        assert raw.execute(
            "SELECT type,user_id,actor_user_id,api_key_id,available_delta,reserved_delta "
            "FROM wallet_transactions WHERE billing_operation_id=%s ORDER BY ledger_sequence",
            (op,),
        ).fetchall() == [
            ("RESERVE", actor, actor, "sub-key", -21, 21),
            ("SETTLE", actor, actor, "sub-key", 0, -7),
            ("RELEASE", actor, actor, "sub-key", 14, -14),
        ]


def test_competing_finishes_preserve_lots_after_rollback(client, route_state):
    _, uid = account(client)
    with psycopg.connect(route_state) as first, psycopg.connect(route_state) as second:
        a, b = BusinessConnection.postgres(first), BusinessConnection.postgres(second)
        first.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES('first_frame',true,7,0.001)"
        )
        credit_lot(first, uid, key="cash", credits=100, amount_fen=50)
        partial, full = [
            accept_operation(a, user_id=uid, service="first_frame", source_id=key, units=3)
            for key in ("partial", "full")
        ]
        first.commit()
        assert finish_operation(a, operation_id=partial, units=1, succeeded=True) == 7
        with pytest.raises(psycopg.errors.LockNotAvailable), second.transaction():
            second.execute("SET LOCAL lock_timeout='150ms'")
            finish_operation(b, operation_id=full, units=3, succeeded=True)
        first.rollback()
        assert finish_operation(b, operation_id=full, units=3, succeeded=True) == 21
        second.commit()
        for _ in range(2):
            assert finish_operation(a, operation_id=partial, units=1, succeeded=True) == 7
        first.row_factory = psycopg.rows.tuple_row
        assert first.execute(
            "SELECT available_credits,reserved_credits FROM wallets WHERE user_id=%s", (uid,)
        ).fetchone() == (72, 0)
        assert first.execute(
            "SELECT remaining_credits FROM billing_credit_lots WHERE user_id=%s", (uid,)
        ).fetchall() == [(72,)]
        assert first.execute(
            "SELECT type,available_delta,reserved_delta FROM wallet_transactions "
            "WHERE user_id=%s AND type IN ('SETTLE','RELEASE') ORDER BY ledger_sequence",
            (uid,),
        ).fetchall() == [("SETTLE", 0, -21), ("SETTLE", 0, -7), ("RELEASE", 14, -14)]


def test_partial_delivery_refunds_budget_once_and_freezes_price(client, route_state):
    _, user_id = account(client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute("UPDATE wallets SET available_credits=100 WHERE user_id=%s", (user_id,))
        raw.execute(
            "INSERT INTO billing_tariffs(service, enabled, unit_credits, unit_cost_fen) "
            "VALUES ('first_frame', true, 7, 0.001)"
        )
        operation = accept_operation(
            conn, user_id=user_id, service="first_frame", source_id="images", units=3
        )
        raw.execute("UPDATE billing_tariffs SET unit_credits=99 WHERE service='first_frame'")
        record_attempt(conn, operation_id=operation, attempt_key="a", usage=3)
        finish_operation(conn, operation_id=operation, units=2, succeeded=True)
        finish_operation(conn, operation_id=operation, units=2, succeeded=True)
        row = raw.execute(
            "SELECT available_credits, reserved_credits FROM wallets WHERE user_id=%s", (user_id,)
        ).fetchone()
        assert (row[0], row[1]) == (86, 0)
        assert (
            raw.execute(
                "SELECT charged_credits FROM billing_operations WHERE id=%s", (operation,)
            ).fetchone()[0]
            == 14
        )


def test_missing_cost_remains_unknown_and_retries_have_separate_costs(client, route_state):
    _, user_id = account(client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        operation = accept_operation(
            conn, user_id=user_id, service="rewrite", source_id="rewrite", units=1
        )
        record_attempt(conn, operation_id=operation, attempt_key="a", usage=1)
        record_attempt(conn, operation_id=operation, attempt_key="a", usage=1)
        record_attempt(conn, operation_id=operation, attempt_key="b", usage=1)
        finish_operation(conn, operation_id=operation, units=0, succeeded=False)
        row = raw.execute(
            "SELECT count(*), count(cost_fen) FROM billing_attempts WHERE operation_id=%s",
            (operation,),
        ).fetchone()
        assert (row[0], row[1]) == (2, 0)


def test_period_statistics_do_not_duplicate_revenue_for_multiple_attempts(client, route_state):
    _, user_id = account(client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute("INSERT INTO billing_tariffs(service, unit_cost_fen) VALUES ('analysis', 2.5)")
        operation = accept_operation(
            conn, user_id=user_id, service="analysis", source_id="stats", units=1
        )
        for key in ("a", "b", "c"):
            record_attempt(conn, operation_id=operation, attempt_key=key, usage=1)
        finish_operation(conn, operation_id=operation, units=1, succeeded=True)
        report = statistics(conn, start=date(2000, 1, 1), end=date(2099, 1, 1), grain="month")
        assert report["totals"]["operation_count"] == 1
        assert report["totals"]["provider_call_count"] == 3
        assert report["totals"]["known_revenue_fen"] == 0
        assert report["totals"]["profit_fen"] == Decimal("-7.5")
        assert report["totals"]["platform_cost_fen"] == Decimal("7.5")


def test_statistics_leave_profit_pending_when_cost_not_configured(client, route_state):
    _, user_id = account(client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        operation = accept_operation(
            conn, user_id=user_id, service="analysis", source_id="unknown", units=1
        )
        record_attempt(conn, operation_id=operation, attempt_key="a", usage=1)
        finish_operation(conn, operation_id=operation, units=1, succeeded=True)
        report = statistics(conn, start=date(2000, 1, 1), end=date(2099, 1, 1), grain="year")
        assert report["totals"]["unknown_cost_count"] == 1
        assert report["totals"]["profit_fen"] is None


def test_operation_attention_filter_matches_dashboard_todo_counts(client, route_state):
    """总览待办「待结算」「成本待核对」点进去的清单必须与计数同口径。"""
    _, user_id = account(client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute("INSERT INTO billing_tariffs(service, unit_cost_fen) VALUES ('analysis', 2.5)")
        pending = accept_operation(
            conn, user_id=user_id, service="analysis", source_id="pending", units=1
        )
        known = accept_operation(
            conn, user_id=user_id, service="analysis", source_id="known", units=1
        )
        record_attempt(conn, operation_id=known, attempt_key="a", usage=1)
        finish_operation(conn, operation_id=known, units=1, succeeded=True)
        unknown = accept_operation(
            conn, user_id=user_id, service="rewrite", source_id="unknown", units=1
        )
        record_attempt(conn, operation_id=unknown, attempt_key="a", usage=1)
        finish_operation(conn, operation_id=unknown, units=1, succeeded=True)
        window = {"start": date(2000, 1, 1), "end": date(2099, 1, 1)}

        pending_ids = {row["id"] for row in operation_rows(conn, **window, attention="pending")}
        unknown_ids = {
            row["id"] for row in operation_rows(conn, **window, attention="unknown_cost")
        }
        all_ids = {row["id"] for row in operation_rows(conn, **window)}

        assert pending_ids == {pending}
        assert unknown_ids == {unknown}
        assert {pending, known, unknown} <= all_ids
        report = statistics(conn, **window, grain="year")
        assert report["totals"]["pending_count"] == len(pending_ids)
        assert report["totals"]["unknown_cost_count"] == len(unknown_ids)
        with pytest.raises(ValueError):
            operation_rows(conn, **window, attention="everything")


def test_operations_route_carries_the_attention_filter(pricing_client, route_state):
    """attention 从 HTTP 层到清单同口径：点「待结算 / 成本待核对」落到这些行。

    函数级用例已锁定 ``operation_rows`` 的口径；这里补路由级：query 参数经
    Literal 校验后落到同一份清单，非法值 422 而不是悄悄算全量。
    """
    from app.billing_routes import router

    pricing_client.app.include_router(router)
    _, user_id = account(pricing_client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute("INSERT INTO billing_tariffs(service, unit_cost_fen) VALUES ('analysis', 2.5)")
        pending = accept_operation(
            conn, user_id=user_id, service="analysis", source_id="route-pending", units=1
        )
        known = accept_operation(
            conn, user_id=user_id, service="analysis", source_id="route-known", units=1
        )
        record_attempt(conn, operation_id=known, attempt_key="a", usage=1)
        finish_operation(conn, operation_id=known, units=1, succeeded=True)
        unknown = accept_operation(
            conn, user_id=user_id, service="rewrite", source_id="route-unknown", units=1
        )
        record_attempt(conn, operation_id=unknown, attempt_key="a", usage=1)
        finish_operation(conn, operation_id=unknown, units=1, succeeded=True)
    admin = admin_login(pricing_client, route_state)
    window = "start=2000-01-01&end=2099-01-01"

    def listed(suffix: str) -> set[str]:
        response = pricing_client.get(
            f"/api/control/billing/operations?{window}{suffix}", headers=admin
        )
        assert response.status_code == 200, response.text
        return {item["id"] for item in response.json()["items"]}

    assert listed("&attention=pending") == {pending}
    assert listed("&attention=unknown_cost") == {unknown}
    assert listed("") == {pending, known, unknown}
    rejected = pricing_client.get(
        f"/api/control/billing/operations?{window}&attention=everything", headers=admin
    )
    assert rejected.status_code == 422


def test_shanghai_range_includes_leap_day_and_has_exclusive_upper_bound():
    lower, upper = date_bounds(date(2024, 2, 29), date(2024, 2, 29))
    assert lower.isoformat() == "2024-02-29T00:00:00+08:00"
    assert upper.isoformat() == "2024-03-01T00:00:00+08:00"


def test_customer_catalog_never_exposes_supplier_costs(client, route_state):
    from app.billing_catalog import retail_snapshot
    from app.billing_routes import router

    client.app.include_router(router)
    assert client.get("/api/customer/billing/catalog").status_code in {401, 403}
    headers, _ = account(client)
    with psycopg.connect(route_state) as raw:
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) VALUES "
            "('analysis',true,7,3.251), ('first_frame',false,17,0), "
            "('character',true,0,0), ('oral',true,1.25,0)"
        )
        conn = BusinessConnection.postgres(raw)
        expected = [
            retail_snapshot(conn, key, 1)
            for key, service in SERVICES.items()
            if service.customer_charge_allowed
        ]
    response = client.get("/api/customer/billing/catalog", headers=headers)
    assert response.status_code == 200, response.text
    assert [item["quote"] for item in response.json()["services"]] == expected
    assert "unit_cost_fen" not in response.text
    assert "3.251" not in response.text
    assert '"provider"' not in response.text
    assert "抖一抖" not in response.text
    assert {item["service"] for item in response.json()["services"]}.isdisjoint(
        {"cos", "zpay", "quality_inspection", "analysis_repair", "analysis_repair_deepseek"}
    )
    from app.customer_pricing_routes import router as pricing_router

    client.app.include_router(pricing_router)
    pricing = client.get("/api/customer/pricing", headers=headers)
    assert pricing.status_code == 200
    assert "抖一抖" not in pricing.text
    assert {item["subject"] for item in pricing.json()["prices"]}.isdisjoint(
        {"cos", "zpay", "quality_inspection", "analysis_repair", "analysis_repair_deepseek"}
    )
    response = client.get("/api/customer/billing/quote?service=analysis&units=2", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["credits"] == 14
    assert client.get("/api/control/billing/catalog", headers=headers).status_code in {401, 403}


def test_customer_quote_uses_the_wallet_owners_discount(client, route_state, monkeypatch):
    from decimal import Decimal
    from types import SimpleNamespace

    from app import discount_service
    from app.billing_routes import router

    client.app.include_router(router)
    _, owner = account(client, "quote_wallet_owner")
    headers, subordinate = account(client, "quote_wallet_sub")
    with psycopg.connect(route_state) as raw:
        raw.execute(
            "UPDATE users SET account_type='SUB',parent_user_id=%s WHERE id=%s",
            (owner, subordinate),
        )
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits) VALUES ('asr',true,1)"
        )
    monkeypatch.setattr(
        discount_service,
        "get_best_discount",
        lambda conn, *, user_id, **kwargs: (
            SimpleNamespace(discount_rate=Decimal("0.5"), source_recharge_order_id=None)
            if user_id == owner
            else None
        ),
    )
    response = client.get("/api/customer/billing/quote?service=asr&units=10", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["credits"] == 5


def test_platform_subjects_accept_supplier_cost_but_never_customer_charges(
    pricing_client, route_state
):
    from uuid import uuid4

    from app.billing_routes import router

    client = pricing_client
    client.app.include_router(router)
    admin = admin_login(client, route_state)
    published = client.get("/api/control/billing/catalog", headers=admin)
    assert published.status_code == 200, published.text
    services = {item["service"]: item for item in published.json()["services"]}
    assert services["quality_inspection"]["zero_cost_platform"] is False
    assert services["cos"]["zero_cost_platform"] is True
    assert services["zpay"]["zero_cost_platform"] is True
    cost_only = {
        "confirm": True,
        "reason": "Quality inspection supplier cost per call",
        "service": "quality_inspection",
        "expected_version": 0,
        "tariff": {"enabled": False, "unit_credits": None, "unit_cost_fen": "0.5"},
    }
    saved = client.put(
        "/api/control/billing/tariff",
        headers={**admin, "Idempotency-Key": str(uuid4())},
        json=cost_only,
    )
    assert saved.status_code == 200, saved.text
    saved_services = {item["service"]: item for item in saved.json()["services"]}
    assert saved_services["quality_inspection"]["tariff"]["enabled"] is False
    assert Decimal(saved_services["quality_inspection"]["tariff"]["unit_cost_fen"]) == Decimal(
        "0.5"
    )
    with psycopg.connect(route_state) as raw:
        assert raw.execute(
            "SELECT enabled,unit_credits,unit_cost_fen FROM billing_tariffs "
            "WHERE service='quality_inspection'"
        ).fetchone() == (False, None, Decimal("0.5"))
    charged = {
        **cost_only,
        "expected_version": 1,
        "tariff": {"enabled": True, "unit_credits": "1", "unit_cost_fen": "0.5"},
    }
    rejected = client.put(
        "/api/control/billing/tariff",
        headers={**admin, "Idempotency-Key": str(uuid4())},
        json=charged,
    )
    assert rejected.status_code == 422
    assert "不允许启用用户收费" in rejected.text
    storage = {
        **cost_only,
        "service": "cos",
        "reason": "Storage must stay platform funded",
        "tariff": {"enabled": False, "unit_credits": None, "unit_cost_fen": "0.01"},
    }
    blocked = client.put(
        "/api/control/billing/tariff",
        headers={**admin, "Idempotency-Key": str(uuid4())},
        json=storage,
    )
    assert blocked.status_code == 422
    assert "零费用核算" in blocked.text


def test_admin_catalog_reports_last_tariff_editor(pricing_client, route_state):
    from uuid import uuid4

    from app.billing_routes import router

    client = pricing_client
    client.app.include_router(router)
    admin = admin_login(client, route_state)
    saved = client.put(
        "/api/control/billing/tariff",
        headers={**admin, "Idempotency-Key": str(uuid4())},
        json={
            "confirm": True,
            "reason": "Per-call inspection cost",
            "service": "quality_inspection",
            "expected_version": 0,
            "tariff": {"enabled": False, "unit_credits": None, "unit_cost_fen": "0.5"},
        },
    )
    assert saved.status_code == 200, saved.text
    services = {item["service"]: item for item in saved.json()["services"]}
    inspection = services["quality_inspection"]
    assert inspection["updated_by"] == "price_admin"
    assert inspection["updated_by_user_id"]
    assert inspection["updated_at"]
    untouched = services["oral"]
    assert untouched["updated_by"] is None
    assert untouched["updated_at"] is None


def credit_lot(raw, user_id, *, key, credits, amount_fen, provider="zpay"):
    raw.execute(
        "INSERT INTO recharge_orders(id,user_id,merchant_order_no,provider,status,pricing_scope,"
        "base_unit_price_fen_snapshot,charged_unit_price_fen_snapshot,min_recharge_fen_snapshot,"
        "recharge_step_fen_snapshot,amount_fen,credits,credit_pricing_snapshot_json,paid_at) "
        "VALUES(%s,%s,%s,%s,%s,'CUSTOMER_STANDARD',1,1,1,1,%s,%s,%s,now())",
        (
            key,
            user_id,
            key,
            provider,
            "PENDING" if provider == "zpay" else "PAID",
            amount_fen,
            credits,
            '{"points_per_yuan":' + str(credits * 100 // amount_fen) + "}" if amount_fen else None,
        ),
    )
    raw.execute(
        "INSERT INTO wallet_transactions(id,user_id,type,available_delta,reserved_delta,"
        "recharge_order_id,idempotency_key) "
        "VALUES(%s,%s,'CHARGE',%s,0,%s,%s)",
        (key, user_id, credits, key, key),
    )
    raw.execute(
        "UPDATE wallets SET available_credits=available_credits+%s WHERE user_id=%s",
        (credits, user_id),
    )


@pytest.fixture()
def refundable_cash(pricing_client, route_state):
    from test_admin_customer_routes import _create_adjustment

    from app.admin_customer_routes import router

    pricing_client.app.include_router(router)
    _, uid = account(pricing_client)
    admin = admin_login(pricing_client, route_state)
    with psycopg.connect(route_state) as raw:
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits) VALUES('first_frame',true,1)"
        )
        credit_lot(raw, uid, key="cash", credits=100, amount_fen=10000)
        raw.execute(
            "UPDATE recharge_orders SET status='PAID',provider_trade_no='fixture-paid' "
            "WHERE id='cash'"
        )

    def refund(credits):
        response = _create_adjustment(
            pricing_client,
            admin,
            user_id=uid,
            credits=-credits,
            original_recharge_order_no="cash",
            source_document_type="REFUND_APPROVAL",
            source_document_ref=f"refund-{credits}",
        )
        assert response.status_code == 201, response.text

    # 从独立连接核对每次提交后可见的余额、来源和流水。
    with psycopg.connect(route_state, autocommit=True) as check:
        yield uid, refund, check


def test_partial_reservation_refund_then_actual_settlement_releases_to_same_source(
    refundable_cash, route_state
):
    uid, refund, check = refundable_cash
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)

        def balances():
            return check.execute(
                "SELECT available_credits,reserved_credits,remaining_credits FROM wallets "
                "JOIN billing_credit_lots USING(user_id) WHERE id='cash'"
            ).fetchone()

        op = accept_operation(
            conn, user_id=uid, service="first_frame", source_id="partial", units=30
        )
        raw.commit()
        refund(60)
        assert balances() == (10, 30, 10)
        assert finish_operation(conn, operation_id=op, units=10, succeeded=True) == 10
        raw.commit()
        assert balances() == (30, 0, 30)
        refund(30)
        assert balances() == (0, 0, 0)
        assert check.execute(
            "SELECT charged_credits,revenue_fen FROM billing_operations WHERE id=%s", (op,)
        ).fetchone() == (10, 1000)
        assert check.execute(
            "SELECT SUM(credits) FROM admin_refund_allocations WHERE credit_lot_id='cash'"
        ).fetchone() == (90,)
        assert check.execute(
            "SELECT type,available_delta,reserved_delta FROM wallet_transactions "
            "WHERE billing_operation_id=%s ORDER BY ledger_sequence",
            (op,),
        ).fetchall() == [("RESERVE", -30, 30), ("SETTLE", 0, -10), ("RELEASE", 20, -20)]


def test_refunded_cash_is_not_available_to_later_gift_funded_revenue(refundable_cash, route_state):
    uid, refund, check = refundable_cash
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)

        def lots():
            return check.execute(
                "SELECT id,remaining_credits FROM billing_credit_lots WHERE user_id=%s ORDER BY id",
                (uid,),
            ).fetchall()

        credit_lot(raw, uid, key="gift", credits=100, amount_fen=0, provider="admin_adjustment")
        raw.commit()
        refund(60)
        assert lots() == [("cash", 40), ("gift", 100)]
        op = accept_operation(
            conn, user_id=uid, service="first_frame", source_id="mixed", units=100
        )
        assert finish_operation(conn, operation_id=op, units=100, succeeded=True) == 100
        raw.commit()
        assert lots() == [("cash", 0), ("gift", 40)]
        assert check.execute(
            "SELECT revenue_fen,available_credits,w.reserved_credits FROM billing_operations "
            "JOIN wallets w USING(user_id) WHERE id=%s",
            (op,),
        ).fetchone() == (4000, 40, 0)
        assert check.execute(
            "SELECT credits FROM admin_refund_allocations WHERE credit_lot_id='cash'"
        ).fetchall() == [(60,)]


def test_recharge_and_gift_consumption_revenue_are_distinct_from_point_face_value(
    client, route_state
):
    _, uid = account(client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute(
            "UPDATE customer_credit_pricing SET config_json=%s", ('{"points_per_yuan":100}',)
        )
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES('character',true,75,10)"
        )
        # Paying 100 fen for 200 credits includes a discount/bonus: each credit carries 0.5 fen.
        credit_lot(raw, uid, key="cash", credits=200, amount_fen=100)
        credit_lot(raw, uid, key="gift", credits=100, amount_fen=0, provider="admin_adjustment")
        first = accept_operation(conn, user_id=uid, service="character", source_id="mixed", units=4)
        record_attempt(conn, operation_id=first, attempt_key="images", usage=3)
        finish_operation(conn, operation_id=first, units=3, succeeded=True)
        row = raw.execute(
            "SELECT charged_credits,revenue_fen,nominal_revenue_fen FROM billing_operations "
            "WHERE id=%s",
            (first,),
        ).fetchone()
        assert tuple(row) == (225, Decimal(100), Decimal(225))
        assert (
            raw.execute(
                "SELECT remaining_credits FROM billing_credit_lots WHERE id='gift'"
            ).fetchone()[0]
            == 75
        )
        second = accept_operation(
            conn, user_id=uid, service="character", source_id="gift-only", units=1
        )
        record_attempt(conn, operation_id=second, attempt_key="image", usage=1)
        finish_operation(conn, operation_id=second, units=1, succeeded=True)
        report = statistics(conn, start=date(2020, 1, 1), end=date(2099, 1, 1))
        assert report["totals"]["known_revenue_fen"] == 100
        assert report["totals"]["known_cost_fen"] == 40
        assert report["totals"]["profit_fen"] == 60


def test_preexisting_unknown_balance_is_not_relabelled_as_new_cash(client, route_state):
    _, uid = account(client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute("UPDATE wallets SET available_credits=10 WHERE user_id=%s", (uid,))
        credit_lot(raw, uid, key="later-cash", credits=20, amount_fen=100)
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES('analysis',true,5,1)"
        )
        operation = accept_operation(
            conn, user_id=uid, service="analysis", source_id="unknown-funds", units=1
        )
        finish_operation(conn, operation_id=operation, units=1, succeeded=True)
        assert (
            raw.execute(
                "SELECT revenue_fen FROM billing_operations WHERE id=%s", (operation,)
            ).fetchone()[0]
            is None
        )
        assert (
            raw.execute(
                "SELECT remaining_credits FROM billing_credit_lots WHERE id='later-cash'"
            ).fetchone()[0]
            == 20
        )


def test_unmetered_charge_predicate_stays_a_constant_safe_to_interpolate() -> None:
    """The one SQL fragment this module builds by interpolation must stay inert.

    ruff's ``S`` ruleset is not enabled here, so S608 never inspects the two
    f-string queries in ``billing_reports``. Pin the properties that make the
    interpolation safe instead of relying on a linter that does not run:
    the fragment takes exactly one placeholder, and a literal ``%`` would be
    re-parsed by psycopg as a parameter marker once embedded next to ``%s``.
    """
    from string import Formatter

    from app.billing_reports import UNMETERED_DELIVERED_CHARGE

    placeholders = {name for _, name, _, _ in Formatter().parse(UNMETERED_DELIVERED_CHARGE) if name}
    assert placeholders == {"calls"}
    assert "%" not in UNMETERED_DELIVERED_CHARGE
    # Both call sites pass a fixed column reference, never caller input.
    for column in ("c.attempt_count", "c.calls"):
        assert "%" not in UNMETERED_DELIVERED_CHARGE.format(calls=column)


def test_delivered_charge_without_provider_attempt_is_unknown_cost_not_free(client, route_state):
    """A delivered paid request ran a provider call; recording none proves nothing.

    Pricing the absence as zero would publish full-margin profit for any subject
    whose metering was never wired, and would do so silently: no unknown-cost
    flag, no pending state, nothing for an operator to reconcile against.
    """
    _, uid = account(client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        credit_lot(raw, uid, key="funded", credits=100, amount_fen=100)
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES('analysis',true,5,3)"
        )
        metered = accept_operation(
            conn, user_id=uid, service="analysis", source_id="metered", units=1
        )
        record_attempt(conn, operation_id=metered, attempt_key="call", usage=1)
        finish_operation(conn, operation_id=metered, units=1, succeeded=True)
        unmetered = accept_operation(
            conn, user_id=uid, service="analysis", source_id="unmetered", units=1
        )
        finish_operation(conn, operation_id=unmetered, units=1, succeeded=True)

        rows = {
            row["source_id"]: row
            for row in operation_rows(
                conn, start=date(2000, 1, 1), end=date(2099, 1, 1), user_id=uid
            )
        }
        assert rows["metered"]["cost_fen"] == Decimal(3)
        assert rows["metered"]["profit_fen"] == Decimal(2)
        assert rows["unmetered"]["attempt_count"] == 0
        assert rows["unmetered"]["cost_fen"] is None
        assert rows["unmetered"]["profit_fen"] is None

        totals = statistics(conn, start=date(2000, 1, 1), end=date(2099, 1, 1), user_id=uid)[
            "totals"
        ]
        assert totals["unknown_cost_count"] == 1
        assert totals["cost_fen"] is None
        assert totals["profit_fen"] is None
        assert totals["profit_margin"] is None


def test_admin_publishes_independent_cost_and_price_with_audit_and_conflict(
    pricing_client, route_state
):
    from uuid import uuid4

    from app.billing_routes import router

    client = pricing_client
    client.app.include_router(router)
    customer, uid = account(client)
    admin = admin_login(client, route_state)
    request_headers = {**admin, "Idempotency-Key": str(uuid4())}
    payload = {
        "confirm": True,
        "reason": "Approved per-second test tariff",
        "service": "oral",
        "expected_version": 0,
        "tariff": {
            "enabled": True,
            "unit_credits": "0.25",
            "unit_cost_fen": "0.000125",
            "unit_rounding": "exact",
        },
    }
    response = client.put("/api/control/billing/tariff", headers=request_headers, json=payload)
    assert response.status_code == 200, response.text
    assert (
        client.put("/api/control/billing/tariff", headers=request_headers, json=payload).json()
        == response.json()
    )
    stale = client.put(
        "/api/control/billing/tariff",
        headers={**admin, "Idempotency-Key": str(uuid4())},
        json=payload,
    )
    assert stale.status_code == 409
    customer_quote = client.get(
        "/api/customer/billing/quote?service=oral&units=5.1", headers=customer
    )
    assert customer_quote.json()["credits"] == 2
    assert "unit_cost_fen" not in customer_quote.text
    with psycopg.connect(route_state) as raw:
        assert (
            raw.execute(
                "SELECT count(*) FROM audit_logs WHERE action='billing.tariff.update'"
            ).fetchone()[0]
            == 1
        )
        conn = BusinessConnection.postgres(raw)
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as insufficient:
            accept_operation(
                conn, user_id=uid, service="oral", source_id="zero-wallet-paid", units=5.1
            )
        assert insufficient.value.status_code == 402


def test_admin_enables_long_duration_tier_and_opens_thirty_second_quotes(
    pricing_client, route_state
):
    """后台启档全链路（16-30 秒长档）：管理端 PUT 启用价目 → capabilities 上限
    放开到 30 → 客户 30 秒报价按长档科目出价并带 16-30s 档标注；15 秒仍走标准档。"""
    from uuid import uuid4

    from app.billing_routes import router
    from app.independent import read_independent_capabilities

    client = pricing_client
    client.app.include_router(router)
    customer, uid = account(client)
    admin = admin_login(client, route_state)

    # 启档前：30 秒报价 fail-closed。
    disabled = client.get(
        "/api/generation/price-quote?resolution=768P&duration_seconds=30&quantity=1",
        headers=customer,
    )
    assert disabled.status_code == 422, disabled.text
    assert disabled.json()["detail"]["code"] == "LONG_DURATION_TIER_DISABLED"

    payload = {
        "confirm": True,
        "reason": "开放 16-30 秒长档（上游长视频规则按基础费用 2 倍计费）",
        "service": "video_768p_long",
        "expected_version": 0,
        "tariff": {
            "enabled": True,
            "unit_credits": "0.5",
            "unit_cost_fen": "0.00025",
            "unit_rounding": "ceil",
        },
    }
    response = client.put(
        "/api/control/billing/tariff",
        headers={**admin, "Idempotency-Key": str(uuid4())},
        json=payload,
    )
    assert response.status_code == 200, response.text

    # 启档后：30 秒按长档出价（ceil(30 × 0.5) = 15 积分）并带档位标注。
    quote = client.get(
        "/api/generation/price-quote?resolution=768P&duration_seconds=30&quantity=1",
        headers=customer,
    )
    assert quote.status_code == 200, quote.text
    body = quote.json()
    assert body["price_tier"] == "16-30s"
    assert body["unit_credits"] == 0.5
    assert body["estimated_credits"] == 15
    standard = client.get(
        "/api/generation/price-quote?resolution=768P&duration_seconds=10&quantity=1",
        headers=customer,
    )
    assert standard.status_code == 200, standard.text
    assert standard.json()["price_tier"] == "4-15s"

    with psycopg.connect(route_state) as raw:
        caps = read_independent_capabilities(BusinessConnection.postgres(raw))
    assert caps.max_output_duration_seconds == 30


def test_core_facts_cannot_be_repriced_or_rewritten(client, route_state):
    _, uid = account(client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        operation = accept_operation(
            conn, user_id=uid, service="analysis", source_id="immutable", units=1
        )
        attempt = record_attempt(conn, operation_id=operation, attempt_key="once", usage=1)
        finish_operation(conn, operation_id=operation, units=1, succeeded=True)
    for sql, value in (
        ("UPDATE billing_operations SET revenue_fen=100 WHERE id=%s", operation),
        ("UPDATE billing_attempts SET unit_cost_fen=999 WHERE id=%s", attempt),
        ("DELETE FROM billing_operations WHERE id=%s", operation),
    ):
        with pytest.raises(psycopg.errors.RaiseException):
            with psycopg.connect(route_state) as raw:
                raw.execute(sql, (value,))


def test_tariff_save_rejects_stale_currency_conversion_without_repricing(
    pricing_client, route_state
):
    from uuid import uuid4

    from app.billing_routes import router

    client = pricing_client
    client.app.include_router(router)
    admin = admin_login(client, route_state)
    published = client.get("/api/control/billing/catalog", headers=admin)
    assert published.status_code == 200
    pricing = published.json()["pricing"]
    payload = {
        "confirm": True,
        "reason": "Currency display conversion test",
        "service": "oral",
        "expected_version": 0,
        "expected_pricing_version": pricing["version"],
        "tariff": {"enabled": True, "unit_credits": "12.5", "unit_cost_fen": "0.000001"},
    }
    with psycopg.connect(route_state) as raw:
        raw.execute("UPDATE customer_credit_pricing SET version=version+1 WHERE id=1")
    key = {**admin, "Idempotency-Key": str(uuid4())}
    stale = client.put("/api/control/billing/tariff", headers=key, json=payload)
    assert stale.status_code == 409
    assert "充值换算已变化" in stale.text
    with psycopg.connect(route_state) as raw:
        assert (
            raw.execute("SELECT count(*) FROM billing_tariffs WHERE service='oral'").fetchone()[0]
            == 0
        )
    payload["expected_pricing_version"] += 1
    saved = client.put("/api/control/billing/tariff", headers=key, json=payload)
    assert saved.status_code == 200, saved.text
    assert (
        client.put("/api/control/billing/tariff", headers=key, json=payload).json() == saved.json()
    )
    with psycopg.connect(route_state) as raw:
        row = raw.execute(
            "SELECT unit_credits,unit_cost_fen FROM billing_tariffs WHERE service='oral'"
        ).fetchone()
        assert row == (Decimal("12.5"), Decimal("0.000001"))


def test_microsecond_usage_and_fractional_cost_replay(client, route_state):
    _, uid = account(client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute("INSERT INTO billing_tariffs(service,unit_cost_fen) VALUES('asr',0.000125)")
        operation = accept_operation(
            conn, user_id=uid, service="asr", source_id="precise", units="6.1234567"
        )
        for _ in range(2):
            record_attempt(
                conn, operation_id=operation, attempt_key="transcribe", usage="6.1234567"
            )
            finish_operation(conn, operation_id=operation, units="6.1234567", succeeded=True)
        assert raw.execute(
            "SELECT cost_fen FROM billing_attempts WHERE operation_id=%s", (operation,)
        ).fetchone()[0] == Decimal("0.00076543")


def test_admin_cost_evidence_resolves_unknown_profit_without_repricing(pricing_client, route_state):
    from uuid import uuid4

    from app.billing_routes import router

    pricing_client.app.include_router(router)
    customer, uid = account(pricing_client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        operation = accept_operation(
            conn, user_id=uid, service="analysis", source_id="bill", units=1
        )
        attempt = record_attempt(conn, operation_id=operation, attempt_key="paid-call", usage=1)
        finish_operation(conn, operation_id=operation, units=1, succeeded=True)
    admin = admin_login(pricing_client, route_state)
    body = {
        "confirm": True,
        "reason": "Supplier bill checked",
        "operation_id": operation,
        "attempt_id": attempt,
        "cost_fen": "0.01234567",
        "reference": "bill-line-1",
    }
    assert (
        pricing_client.post(
            "/api/control/billing/evidence",
            json=body,
            headers={**customer, "Idempotency-Key": str(uuid4())},
        ).status_code
        == 403
    )
    headers = {**admin, "Idempotency-Key": str(uuid4())}
    response = pricing_client.post("/api/control/billing/evidence", json=body, headers=headers)
    assert response.status_code == 200, response.text
    assert (
        pricing_client.post("/api/control/billing/evidence", json=body, headers=headers).json()
        == response.json()
    )
    duplicate = pricing_client.post(
        "/api/control/billing/evidence",
        json=body,
        headers={**admin, "Idempotency-Key": str(uuid4())},
    )
    assert duplicate.status_code == 409
    detail = pricing_client.get(
        f"/api/control/billing/operations/{operation}", headers=admin
    ).json()
    assert Decimal(str(detail["profit_fen"])) == Decimal("-0.01234567")
    assert detail["attempts"][0]["unit_cost_fen"] is None
    assert len(detail["evidence"]) == 1
    with pytest.raises(psycopg.errors.RaiseException):
        with psycopg.connect(route_state) as raw:
            raw.execute("DELETE FROM billing_evidence WHERE operation_id=%s", (operation,))


@pytest.mark.parametrize(
    "grain,periods",
    [
        ("day", ["2024-02-29", "2024-03-01", "2024-03-04"]),
        ("week", ["2024-02-26", "2024-03-04"]),
        ("month", ["2024-02-01", "2024-03-01"]),
        ("year", ["2024-01-01"]),
    ],
)
def test_statistics_use_shanghai_calendar_and_keep_retries_out_of_revenue(
    client, route_state, grain, periods
):
    from uuid import uuid4

    _, uid = account(client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        for timestamp in ("2024-02-29T15:59:59Z", "2024-02-29T16:00:00Z", "2024-03-03T16:00:00Z"):
            op = str(uuid4())
            raw.execute(
                "INSERT INTO billing_operations(id,user_id,service,module,source_id,unit,"
                "budget_units,"
                "pricing_snapshot_json,state,actual_units,revenue_fen,completed_at) "
                "VALUES(%s,%s,'analysis','replica',%s,'call',1,'{}','SUCCEEDED',1,0,%s)",
                (op, uid, op, timestamp),
            )
            for attempt in ("first", "retry"):
                record_attempt(conn, operation_id=op, attempt_key=attempt, usage=0)
        report = statistics(
            conn, start=date(2024, 2, 1), end=date(2024, 3, 31), grain=grain, user_id=uid
        )
        assert [p["period"] for p in report["periods"]] == periods
        assert report["totals"]["operation_count"] == 3
        assert report["totals"]["provider_call_count"] == 6
        assert report["totals"]["profit_fen"] == 0


def test_actual_tikhub_transport_is_attributed_to_user_or_platform(client, route_state):
    from test_viral_tikhub import FakeTransport

    from app.billing_meter import billing_context
    from app.viral_tikhub import ViralSourceClient

    _, uid = account(client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute(
            "INSERT INTO billing_tariffs(service,unit_cost_fen) VALUES('viral_data',0.0125)"
        )
        operation = accept_operation(
            conn, user_id=uid, service="viral_data", source_id="refresh-one", units=1
        )
    transport = FakeTransport([{"code": 200, "data": {}}, {"code": 200, "data": {}}])
    source = ViralSourceClient(api_key="test-key", transport=transport)
    with billing_context("refresh-one"):
        source._request(transport, "/fake/statistics", {})
    source._request(transport, "/fake/background", {})
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        finish_operation(conn, operation_id=operation, units=1, succeeded=True)
        attempts = raw.execute(
            "SELECT o.user_id,a.cost_fen FROM billing_operations o "
            "JOIN billing_attempts a ON a.operation_id=o.id ORDER BY o.user_id NULLS LAST"
        ).fetchall()
        assert [tuple(row) for row in attempts] == [
            (uid, Decimal("0.0125")),
            (None, Decimal("0.0125")),
        ]
        assert raw.execute("SELECT count(*) FROM wallet_transactions").fetchone()[0] == 0


def test_meter_uses_frozen_operation_even_after_retry(client, route_state):
    from app.billing_meter import billing_context, meter_call

    _, uid = account(client, "meter_round")
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute("UPDATE wallets SET available_credits=100 WHERE user_id=%s", (uid,))
        args = dict(user_id=uid, service="viral_data", source_id="round", units=1)
        first = accept_operation(conn, **args)
        finish_operation(conn, operation_id=first, units=0, succeeded=False)
        accept_operation(conn, **args, billing_round=2)
    with billing_context("round", user_id=uid, source_kind="viral_data", operation_id=first):
        with meter_call("viral_data"):
            pass
    with (
        pytest.raises(RuntimeError, match="计费来源"),
        billing_context("round", user_id="other", source_kind="viral_data", operation_id=first),
        meter_call("viral_data"),
    ):
        pytest.fail("异主计费不应发出调用")
    with psycopg.connect(route_state) as raw:
        assert raw.execute("SELECT operation_id FROM billing_attempts").fetchall() == [(first,)]


def test_douyin_refresh_records_metered_provider_call(client, route_state):
    """刷新走统一请求层：留下 api_type=douyin_search 的供应商调用记录.

    修复前 douyin_refresh 手工拼请求、绕过 meter_call，这条记录是空缺的。
    """
    from test_viral_tikhub import FakeTransport, _douyin_search_payload

    from app.billing_meter import billing_context
    from app.viral_tikhub import ViralSourceClient

    _, uid = account(client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute(
            "INSERT INTO billing_tariffs(service,unit_cost_fen) VALUES('viral_data',0.0125)"
        )
        operation = accept_operation(
            conn, user_id=uid, service="viral_data", source_id="refresh-metered", units=1
        )
    transport = FakeTransport([_douyin_search_payload("777")])
    source = ViralSourceClient(api_key="test-key", transport=transport)

    with billing_context("refresh-metered"):
        videos = source.douyin_refresh(platform="douyin", video_id="777")

    assert [video.video_id for video in videos] == ["777"]
    with psycopg.connect(route_state) as raw:
        rows = raw.execute(
            "SELECT o.api_metadata->>'api_type' AS api_type, a.usage, a.cost_fen "
            "FROM billing_attempts a JOIN billing_operations o ON o.id=a.operation_id "
            "WHERE o.id=%s",
            (operation,),
        ).fetchall()
    assert [tuple(row) for row in rows] == [
        ("douyin_search", Decimal(1), Decimal("0.0125")),
    ]


def test_failover_charges_customer_only_for_the_successful_channel(client, route_state):
    """主通道失败自动切备用：客户侧只认成功那一次，失败尝试不产生客户用量.

    供应商侧另算：物理外呼拿到了响应（哪怕是失败信封）就据实确认供应商成本，
    与 429/5xx 原地重试的口径一致（每次物理外呼独立过一次计量）。
    """
    from test_viral_tikhub import FakeTransport, _douyin_search_payload

    from app.billing_meter import collection_billing_context
    from app.viral_collection_billing import create_collection_batch
    from app.viral_tikhub import ViralSourceClient, _reset_channel_cooldowns

    # 冷却表按"入口+凭据"指纹跨用例共享：同进程里前面的失败用例会把主通道
    # 打进 120s 冷却，本轮就会只剩备用通道可试（失效的不是本用例要测的择优）。
    _reset_channel_cooldowns()
    _, uid = account(client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute("INSERT INTO billing_tariffs(service,unit_cost_fen) VALUES('viral_data',0.5)")
        batch = create_collection_batch(conn, platform="douyin", config={}, user_ids=[uid])
    transport = FakeTransport([{"code": 502}, _douyin_search_payload("777")])
    source = ViralSourceClient(
        api_key="test-key", transport=transport, backup_base_url="https://backup.source.test"
    )

    with collection_billing_context(batch):
        videos = source.douyin_search(keyword="乡墅")

    assert [video.video_id for video in videos] == ["777"]
    assert len(transport.requests) == 2
    with psycopg.connect(route_state) as raw:
        rows = raw.execute(
            "SELECT o.state AS operation_state, o.actual_units, a.usage, a.cost_fen "
            "FROM billing_operations o JOIN billing_attempts a ON a.operation_id=o.id "
            "WHERE o.collection_batch_id=%s",
            (batch,),
        ).fetchall()
    attempts = {str(row[0]): row for row in rows}
    assert set(attempts) == {"FAILED", "SUCCEEDED"}
    failed = attempts["FAILED"]
    # 客户侧：失败尝试 0 单位（预留全额释放）。
    assert failed[1] == Decimal(0)
    # 供应商侧：主通道确实回了一个失败信封，按物理外呼据实计入平台成本。
    assert (failed[2], failed[3]) == (Decimal(1), Decimal("0.5"))
    succeeded = attempts["SUCCEEDED"]
    assert (succeeded[2], succeeded[3], succeeded[1]) == (
        Decimal(1),
        Decimal("0.5"),
        Decimal(1),
    )


@pytest.mark.parametrize("status", ["REQUEST_SENT", "FAILED_SAFE", "UNCERTAIN"])
def test_undelivered_link_receipts_recover_reserved_credits(client, route_state, status):
    from app.usage_billing import begin_source_attempt, reconcile_operations
    from app.viral_import_routes import _claim_link_receipt, _mark_link_request_sent

    _, uid = account(client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute("UPDATE wallets SET available_credits=20 WHERE user_id=%s", (uid,))
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits) "
            "VALUES('link_resolution',true,5)"
        )
        receipt, claimed = _claim_link_receipt(
            conn,
            owner_user_id=uid,
            idempotency_key="crashed",
            normalized_url="https://v.douyin.com/test",
            purpose="replica",
        )
        assert claimed
        op = accept_operation(
            conn, user_id=uid, service="link_resolution", source_id=str(receipt["id"]), units=1
        )
        _mark_link_request_sent(
            conn, receipt_id=str(receipt["id"]), lease_owner=str(receipt["lease_owner"])
        )
        begin_source_attempt(conn, str(receipt["id"]))
        raw.execute(
            "UPDATE viral_link_resolution_receipts SET "
            "status=%s,lease_expires_at='2000-01-01T00:00:00Z' WHERE id=%s",
            (status, receipt["id"]),
        )
        assert reconcile_operations(conn) == 1
        assert reconcile_operations(conn) == 0
        assert tuple(
            raw.execute(
                "SELECT available_credits,reserved_credits FROM wallets WHERE user_id=%s", (uid,)
            ).fetchone()
        ) == (20, 0)
        assert (
            raw.execute(
                "SELECT charged_credits FROM billing_operations WHERE id=%s", (op,)
            ).fetchone()[0]
            == 0
        )
        assert (
            raw.execute(
                "SELECT cost_fen FROM billing_attempts WHERE operation_id=%s", (op,)
            ).fetchone()[0]
            is None
        )
        replay, claimed_again = _claim_link_receipt(
            conn,
            owner_user_id=uid,
            idempotency_key="crashed",
            normalized_url="https://v.douyin.com/test",
            purpose="replica",
        )
        assert claimed_again is False
        assert replay["id"] == receipt["id"]


@pytest.mark.parametrize(
    ("scenario", "recovered"),
    [
        ("succeeded", True),
        ("failed", True),
        ("active_operation", False),
        ("running_task", False),
        ("uncertain_task", False),
        ("task_owner", False),
        ("task_deadline", False),
        ("recent_attempt", False),
        ("recent_operation", False),
        ("recent_task", False),
        ("missing_task", False),
        ("primary_attempt", False),
        ("actual_attempt", False),
        ("unknown_attempt", False),
        ("concurrent_reopen", False),
        ("concurrent_completion", False),
        ("batch_limit", True),
    ],
)
def test_terminal_first_frame_auxiliary_cost_recovery(client, route_state, scenario, recovered):
    from app.usage_billing import begin_attempt, complete_attempt, reconcile_operations

    _, uid = account(client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute("UPDATE wallets SET available_credits=100 WHERE user_id=%s", (uid,))
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES('first_frame',true,5,2),('quality_inspection',false,NULL,7)"
        )
        raw.execute(
            "INSERT INTO projects(id,owner_user_id,name) VALUES('aux-project',%s,'aux')", (uid,)
        )
        task_status = (
            "RUNNING"
            if scenario in {"active_operation", "running_task"}
            else "SUBMISSION_UNCERTAIN"
            if scenario == "uncertain_task"
            else "FAILED"
            if scenario == "failed"
            else "SUCCEEDED"
        )
        if scenario != "missing_task":
            raw.execute(
                "INSERT INTO first_frame_tasks(id,created_by_user_id,project_id,"
                "idempotency_key,request_hash,request_json,status,completed_at,updated_at) "
                "VALUES('aux-task',%s,'aux-project','aux-key','aux-hash','{}',%s,"
                "(now()-interval '2 hours')::text,(now()-interval '2 hours')::text)",
                (uid, task_status),
            )
        operation = accept_operation(
            conn, user_id=uid, service="first_frame", source_id="aux-task", units=1
        )
        attempt = begin_attempt(
            conn,
            operation_id=operation,
            attempt_key="interrupted-check",
            service="first_frame" if scenario == "primary_attempt" else "quality_inspection",
        )
        if scenario != "active_operation":
            finish_operation(
                conn,
                operation_id=operation,
                units=0 if scenario == "failed" else 1,
                succeeded=scenario != "failed",
            )
        # Age fixture facts only; production immutable-fact triggers are restored
        # before reconciliation or any assertions execute.
        raw.execute("SET LOCAL session_replication_role=replica")
        raw.execute(
            "UPDATE billing_attempts SET created_at=now()-interval '2 hours' WHERE id=%s",
            (attempt,),
        )
        if scenario != "active_operation":
            raw.execute(
                "UPDATE billing_operations SET completed_at=now()-interval '2 hours' WHERE id=%s",
                (operation,),
            )
        if scenario == "task_owner":
            raw.execute("UPDATE first_frame_tasks SET locked_by='active-worker'")
        elif scenario == "task_deadline":
            raw.execute("UPDATE first_frame_tasks SET locked_until=(now()+interval '1 hour')::text")
        elif scenario == "recent_attempt":
            raw.execute("UPDATE billing_attempts SET created_at=now() WHERE id=%s", (attempt,))
        elif scenario == "recent_operation":
            raw.execute(
                "UPDATE billing_operations SET completed_at=now() WHERE id=%s", (operation,)
            )
        elif scenario == "recent_task":
            raw.execute("UPDATE first_frame_tasks SET updated_at=now()::text")
        raw.execute("SET LOCAL session_replication_role=origin")
        if scenario == "batch_limit":
            raw.execute(
                "INSERT INTO billing_attempts(id,operation_id,attempt_key,service,provider,"
                "unit,unit_cost_fen,created_at) SELECT a.id||'-'||n,a.operation_id,"
                "a.attempt_key||'-'||n,a.service,a.provider,a.unit,a.unit_cost_fen,"
                "a.created_at+interval '1 minute' FROM billing_attempts a "
                "CROSS JOIN generate_series(1,2) n WHERE a.id=%s",
                (attempt,),
            )
        if scenario in {"actual_attempt", "unknown_attempt"}:
            complete_attempt(
                conn, attempt_id=attempt, usage=1 if scenario == "actual_attempt" else None
            )

        def snapshot(sql, params=()):
            return [tuple(row) for row in raw.execute(sql, params).fetchall()]

        before_attempt = snapshot("SELECT * FROM billing_attempts WHERE id=%s", (attempt,))
        before_operations = snapshot("SELECT * FROM billing_operations ORDER BY id")
        before_wallets = snapshot("SELECT * FROM wallets ORDER BY user_id")
        before_ledger = snapshot("SELECT * FROM wallet_transactions ORDER BY id")
        before_tasks = snapshot("SELECT * FROM first_frame_tasks ORDER BY id")
        before_audits = snapshot("SELECT * FROM audit_logs ORDER BY id")
        if scenario in {"concurrent_reopen", "concurrent_completion"}:
            raw.commit()
            with psycopg.connect(route_state) as concurrent:
                if scenario == "concurrent_reopen":
                    concurrent.execute(
                        "UPDATE first_frame_tasks SET status='RUNNING',locked_by='new-worker',"
                        "locked_until=(now()+interval '1 hour')::text WHERE id='aux-task'"
                    )
                else:
                    complete_attempt(
                        BusinessConnection.postgres(concurrent), attempt_id=attempt, usage=1
                    )
                raw.execute("SET LOCAL lock_timeout='1s'")
                assert reconcile_operations(conn) == 0
                assert (
                    snapshot("SELECT * FROM billing_attempts WHERE id=%s", (attempt,))
                    == before_attempt
                )
                raw.commit()
            before_attempt = snapshot("SELECT * FROM billing_attempts WHERE id=%s", (attempt,))
            before_tasks = snapshot("SELECT * FROM first_frame_tasks ORDER BY id")
        assert reconcile_operations(conn, limit=0) == 0
        assert snapshot("SELECT * FROM billing_attempts WHERE id=%s", (attempt,)) == before_attempt
        # This returns settled operations, not the number of recovered auxiliary costs.
        assert reconcile_operations(conn, limit=1) == 0
        after_attempt = snapshot("SELECT * FROM billing_attempts WHERE id=%s", (attempt,))
        if scenario == "batch_limit":
            assert snapshot(
                "SELECT state,count(*) FROM billing_attempts GROUP BY state ORDER BY state"
            ) == [
                ("PENDING", 2),
                ("UNKNOWN", 1),
            ]
        if recovered:
            assert snapshot(
                "SELECT state,usage,cost_fen,unit_cost_fen,completed_at IS NOT NULL "
                "FROM billing_attempts WHERE id=%s",
                (attempt,),
            ) == [("UNKNOWN", None, None, Decimal(7), True)]
            # A stale response cannot rewrite an unknown observation into guessed cost.
            with pytest.raises(RuntimeError, match="用量"):
                complete_attempt(conn, attempt_id=attempt, usage=1)
        else:
            assert after_attempt == before_attempt
        assert reconcile_operations(conn) == 0
        if scenario == "batch_limit":
            assert snapshot("SELECT state,count(*) FROM billing_attempts GROUP BY state") == [
                ("UNKNOWN", 3)
            ]
        assert snapshot("SELECT * FROM billing_attempts WHERE id=%s", (attempt,)) == after_attempt
        assert snapshot("SELECT * FROM billing_operations ORDER BY id") == before_operations
        assert snapshot("SELECT * FROM wallets ORDER BY user_id") == before_wallets
        assert snapshot("SELECT * FROM wallet_transactions ORDER BY id") == before_ledger
        assert snapshot("SELECT * FROM first_frame_tasks ORDER BY id") == before_tasks
        assert snapshot("SELECT * FROM audit_logs ORDER BY id") == before_audits


def test_reconcile_releases_stale_search_operations(client, route_state):
    """崩溃残留的搜索预留：超时后按未交付释放（FAILED），重试开新轮次."""
    from app.usage_billing import reconcile_operations
    from app.viral_search import reserve_search_operation

    _, uid = account(client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute("UPDATE wallets SET available_credits=10 WHERE user_id=%s", (uid,))
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits) "
            "VALUES('viral_search',true,1) ON CONFLICT (service) "
            "DO UPDATE SET enabled=true, unit_credits=1"
        )
        stale = reserve_search_operation(
            conn, user_id=uid, source_id="stale-search-1", request_fingerprint="fp-stale"
        )
        fresh = reserve_search_operation(
            conn, user_id=uid, source_id="fresh-search-1", request_fingerprint="fp-fresh"
        )
        assert tuple(
            raw.execute(
                "SELECT available_credits,reserved_credits FROM wallets WHERE user_id=%s", (uid,)
            ).fetchone()
        ) == (8, 2)
        # 模拟"预留后、页面事务提交前"崩溃：把预留老化到窗口之外。
        # billing_operations 的不可变事实触发器拒绝改 created_at；
        # session_replication_role=replica 只用于老化夹具事实，与既有用例同款。
        raw.execute("SET LOCAL session_replication_role=replica")
        raw.execute(
            "UPDATE billing_operations SET created_at=now()-interval '31 minutes' WHERE id=%s",
            (stale,),
        )
        raw.execute("SET LOCAL session_replication_role=origin")
        assert reconcile_operations(conn) == 1
        assert reconcile_operations(conn) == 0
        assert tuple(
            raw.execute(
                "SELECT available_credits,reserved_credits FROM wallets WHERE user_id=%s", (uid,)
            ).fetchone()
        ) == (9, 1)
        # BusinessConnection 会把 raw 的 row_factory 换成 _NamedRow，
        # _NamedRow == tuple 设计上恒为 False（镜像 sqlite3.Row），显式转 tuple 比较。
        assert tuple(
            raw.execute(
                "SELECT state,actual_units FROM billing_operations WHERE id=%s", (stale,)
            ).fetchone()
        ) == ("FAILED", 0)
        assert tuple(
            raw.execute("SELECT state FROM billing_operations WHERE id=%s", (fresh,)).fetchone()
        ) == ("PENDING",)
        # 释放后的重试开新轮次：同一 source_id 重新预留，billing_round 升到 2。
        retry = reserve_search_operation(
            conn, user_id=uid, source_id="stale-search-1", request_fingerprint="fp-stale"
        )
        assert retry != stale
        assert tuple(
            raw.execute(
                "SELECT billing_round FROM billing_operations WHERE id=%s", (retry,)
            ).fetchone()
        ) == (2,)
        assert tuple(
            raw.execute(
                "SELECT available_credits,reserved_credits FROM wallets WHERE user_id=%s", (uid,)
            ).fetchone()
        ) == (8, 2)


def test_backfill_operation_costs_fills_unknown_internal_costs(pricing_client, route_state, capsys):
    """M2（2026-11-15 审计修复）：目录配好单价后，历史 UNKNOWN 调用可批量补录。

    - dry-run（默认）只报规模，不写任何行；
    - --apply 按 usage × unit_cost_fen 补记 billing_evidence + 审计，与人工
      单条补录同表同审计动作；
    - usage 为空的调用只计数不代答；已有成本的调用天然幂等跳过。
    """
    from scripts.backfill_operation_costs import main as backfill_main

    _, uid = account(pricing_client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        actor_id = backfill_admin_actor(raw)
        raw.execute("UPDATE wallets SET available_credits=100 WHERE user_id=%s", (uid,))
        # 质检目录先不配单价：begin_attempt 快照到 NULL，complete_attempt 落 UNKNOWN。
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES('first_frame',true,5,2),('quality_inspection',false,NULL,NULL)"
        )
        op = accept_operation(
            conn, user_id=uid, service="first_frame", source_id="bfill-1", units=1
        )
        record_attempt(conn, operation_id=op, attempt_key="primary", usage=1)
        insp_unknown = record_attempt(
            conn,
            operation_id=op,
            attempt_key="insp-unknown",
            usage=1,
            service="quality_inspection",
        )
        # usage 为空的 UNKNOWN 调用：无法推算，脚本只报告。
        insp_unmetered = begin_attempt(
            conn, operation_id=op, attempt_key="insp-null", service="quality_inspection"
        )
        complete_attempt(conn, attempt_id=insp_unmetered, usage=None)
        finish_operation(conn, operation_id=op, units=1, succeeded=True)
        # 配单价后的新调用走运行时快照路径，成本已知，脚本不得碰它。
        raw.execute("UPDATE billing_tariffs SET unit_cost_fen=7 WHERE service='quality_inspection'")
        op2 = accept_operation(
            conn, user_id=uid, service="first_frame", source_id="bfill-2", units=1
        )
        record_attempt(
            conn,
            operation_id=op2,
            attempt_key="insp-known",
            usage=1,
            service="quality_inspection",
        )
        finish_operation(conn, operation_id=op2, units=1, succeeded=True)
        # 业务已交付时，辅助质检仍可能在途，等待调用结束后才能核对成本。
        begin_attempt(
            conn, operation_id=op2, attempt_key="insp-in-flight", service="quality_inspection"
        )
        # 在途请求：质检 attempt 挂在未完成的 operation 上，统计应单独计数。
        op3 = accept_operation(
            conn, user_id=uid, service="first_frame", source_id="bfill-3", units=1
        )
        record_attempt(
            conn,
            operation_id=op3,
            attempt_key="insp-pending",
            usage=1,
            service="quality_inspection",
        )

    base_args = [
        "--service",
        "quality_inspection",
        "--actor-user-id",
        actor_id,
        "--reason",
        "按原始质检账单补录",
        "--database-url",
        route_state,
    ]

    # dry-run（默认）：零写入；统计里在途请求单独计数，不混进可补桶。
    assert backfill_main(base_args) == 0
    captured = capsys.readouterr()
    assert "backfillable=1" in captured.out
    assert "unmetered=1" in captured.out
    assert "pending=1" in captured.out
    assert "total_finished=4" in captured.out
    with psycopg.connect(route_state) as raw:
        assert raw.execute("SELECT count(*) FROM billing_evidence").fetchone()[0] == 0

    with pytest.raises(SystemExit) as failure:
        backfill_main([*base_args, "--apply"])
    assert failure.value.code == 2
    # 历史单价为 5 分，当前目录为 7 分，批量写入使用原凭证。
    apply_args = [
        *base_args,
        "--apply",
        "--attempt-id",
        insp_unknown,
        "--attempt-id",
        insp_unmetered,
        "--reference",
        "历史质检账单",
        "--verified-unit-cost-fen",
        "5",
    ]
    assert backfill_main(apply_args) == 0
    with psycopg.connect(route_state) as raw:
        rows = raw.execute("SELECT attempt_id, cost_fen FROM billing_evidence").fetchall()
        assert len(rows) == 1
        assert rows[0][0] == insp_unknown
        assert rows[0][1] == Decimal(5)
        assert (
            raw.execute(
                "SELECT count(*) FROM audit_logs WHERE "
                "action='billing.evidence.append' AND "
                "metadata_json::text LIKE '%backfill_operation_costs%'"
            ).fetchone()[0]
            == 1
        )

    # 幂等重跑：没有可补的行。
    assert backfill_main(apply_args) == 0
    with psycopg.connect(route_state) as raw:
        assert raw.execute("SELECT count(*) FROM billing_evidence").fetchone()[0] == 1


def test_backfill_attempt_usage_costs_recovers_call_usage_once_per_operation(
    pricing_client, route_state, capsys
):
    """已成功交付的按次 UNKNOWN 调用可回填，且同一操作的重试 attempt 只计一次。

    覆盖 CLI 的 dry-run、失败请求跳过、实际写入、指定 reference、项目行映射连接和重跑幂等，
    防止维护脚本只通过导入/命令登记测试却在生产实跑时崩溃。
    """
    from scripts.backfill_attempt_usage_costs import main as backfill_main

    _, uid = account(pricing_client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        actor_id = backfill_admin_actor(raw)
        raw.execute("UPDATE wallets SET available_credits=100 WHERE user_id=%s", (uid,))
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES('first_frame',true,5,2),('analysis',true,1,NULL) "
            "ON CONFLICT (service) DO UPDATE SET "
            "enabled=excluded.enabled,unit_credits=excluded.unit_credits,"
            "unit_cost_fen=excluded.unit_cost_fen"
        )
        operation_id = accept_operation(
            conn, user_id=uid, service="first_frame", source_id="usage-backfill-call", units=1
        )
        first_unknown = record_attempt(
            conn,
            operation_id=operation_id,
            attempt_key="analysis-attempt-1",
            usage=None,
            service="analysis",
        )
        second_unknown = record_attempt(
            conn,
            operation_id=operation_id,
            attempt_key="analysis-attempt-2",
            usage=None,
            service="analysis",
        )
        finish_operation(conn, operation_id=operation_id, units=1, succeeded=True)
        # 请求已开始但失败时，UNKNOWN 只表示供应商成本不明，不能自动假定为已调用。
        failed_operation_id = accept_operation(
            conn,
            user_id=uid,
            service="first_frame",
            source_id="usage-backfill-failed-call",
            units=1,
        )
        record_attempt(
            conn,
            operation_id=failed_operation_id,
            attempt_key="analysis-attempt-failed",
            usage=None,
            service="analysis",
        )
        finish_operation(conn, operation_id=failed_operation_id, units=0, succeeded=False)
        raw.execute("UPDATE billing_tariffs SET unit_cost_fen=7 WHERE service='analysis'")
        # 不确定首轮 + 成功重试：交付只能证明后者的已知成本，不能倒推前者已到达供应商。
        known_retry_operation_id = accept_operation(
            conn,
            user_id=uid,
            service="first_frame",
            source_id="usage-backfill-known-retry",
            units=1,
        )
        record_attempt(
            conn,
            operation_id=known_retry_operation_id,
            attempt_key="analysis-attempt-uncertain",
            usage=None,
            service="analysis",
        )
        record_attempt(
            conn,
            operation_id=known_retry_operation_id,
            attempt_key="analysis-attempt-confirmed",
            usage=1,
            service="analysis",
        )
        finish_operation(conn, operation_id=known_retry_operation_id, units=1, succeeded=True)

    base_args = [
        "--services",
        "analysis",
        "--actor-user-id",
        actor_id,
        "--reason",
        "按源任务交付事实补录历史视频分析成本",
        "--reference",
        "historical-analysis",
        "--database-url",
        route_state,
    ]

    # 默认 dry-run 需要正确走 BusinessConnection 的具名行映射，且只报一次操作。
    assert backfill_main(base_args) == 0
    captured = capsys.readouterr()
    assert "operations_to_confirm=1" in captured.out
    assert "usage_missing=0" in captured.out
    with psycopg.connect(route_state) as raw:
        assert raw.execute("SELECT count(*) FROM billing_evidence").fetchone()[0] == 0

    apply_args = [
        *base_args,
        "--apply",
        "--attempt-id",
        first_unknown,
        "--attempt-id",
        second_unknown,
        "--verified-unit-cost-fen",
        "6",
    ]
    assert backfill_main(apply_args) == 0
    with psycopg.connect(route_state) as raw:
        rows = raw.execute("SELECT attempt_id,cost_fen,reference FROM billing_evidence").fetchall()
        assert len(rows) == 1
        assert rows[0][0] in {first_unknown, second_unknown}
        assert rows[0][1] == Decimal(6)
        assert rows[0][2] == "historical-analysis"
        assert (
            raw.execute(
                "SELECT count(*) FROM audit_logs WHERE "
                "action='billing.evidence.append' AND "
                "metadata_json::text LIKE '%backfill_attempt_usage_costs%'"
            ).fetchone()[0]
            == 1
        )

    # 已有同科目 evidence 的操作不允许因为另一条重试 attempt 被再次补录。
    assert backfill_main(apply_args) == 0
    with psycopg.connect(route_state) as raw:
        assert raw.execute("SELECT count(*) FROM billing_evidence").fetchone()[0] == 1


def test_backfill_attempt_usage_costs_yields_to_manual_evidence_after_selection(
    pricing_client, route_state, monkeypatch
):
    """人工先核实 retry 成本时，批处理的陈旧候选不得再补另一条 attempt。"""
    from threading import Event, Thread

    from app.billing_evidence import record_evidence
    from scripts import backfill_attempt_usage_costs as backfill

    _, uid = account(pricing_client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        actor_id = backfill_admin_actor(raw)
        raw.execute("UPDATE wallets SET available_credits=100 WHERE user_id=%s", (uid,))
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES('first_frame',true,5,2),('analysis',true,1,7) "
            "ON CONFLICT (service) DO UPDATE SET "
            "enabled=excluded.enabled,unit_credits=excluded.unit_credits,"
            "unit_cost_fen=excluded.unit_cost_fen"
        )
        operation_id = accept_operation(
            conn,
            user_id=uid,
            service="first_frame",
            source_id="usage-backfill-manual-race",
            units=1,
        )
        manual_attempt = record_attempt(
            conn,
            operation_id=operation_id,
            attempt_key="analysis-attempt-manual",
            usage=None,
            service="analysis",
        )
        batch_attempt = record_attempt(
            conn,
            operation_id=operation_id,
            attempt_key="analysis-attempt-batch",
            usage=None,
            service="analysis",
        )
        finish_operation(conn, operation_id=operation_id, units=1, succeeded=True)

    fetched = Event()
    resume_batch = Event()
    original_fetch_batch = backfill._fetch_batch
    paused_once = False

    def pause_after_selection(*args, **kwargs):
        nonlocal paused_once
        rows = original_fetch_batch(*args, **kwargs)
        if not paused_once:
            paused_once = True
            fetched.set()
            if not resume_batch.wait(timeout=10):
                raise RuntimeError("backfill test did not resume")
        return rows

    monkeypatch.setattr(backfill, "_fetch_batch", pause_after_selection)
    exit_codes: list[int] = []
    thread_errors: list[BaseException] = []

    def run_backfill() -> None:
        try:
            exit_codes.append(
                backfill.main(
                    [
                        "--services",
                        "analysis",
                        "--actor-user-id",
                        actor_id,
                        "--reason",
                        "人工已核验重试成本",
                        "--reference",
                        "manual-race",
                        "--database-url",
                        route_state,
                        "--apply",
                        "--attempt-id",
                        batch_attempt,
                        "--verified-unit-cost-fen",
                        "7",
                    ]
                )
            )
        except BaseException as exc:  # 线程异常需回传 pytest 主线程。
            thread_errors.append(exc)

    worker = Thread(target=run_backfill, daemon=True)
    worker.start()
    try:
        assert fetched.wait(timeout=10)
        # 模拟后台人工证据端点：与批处理使用相同 advisory lock，而其 evidence
        # 目标是同一业务操作的另一条 retry attempt。
        with psycopg.connect(route_state) as raw:
            conn = BusinessConnection.postgres(raw)
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                ("billing:evidence:" + operation_id,),
            )
            record_evidence(
                conn,
                operation_id=operation_id,
                actor_id=uid,
                attempt_id=manual_attempt,
                cost_fen=Decimal(9),
                reference="manual-verified-attempt",
                reason="人工核实供应商账单",
            )
            raw.commit()
    finally:
        resume_batch.set()
        worker.join(timeout=10)

    assert not worker.is_alive()
    assert thread_errors == []
    assert exit_codes == [0]
    with psycopg.connect(route_state) as raw:
        rows = raw.execute("SELECT attempt_id,reference FROM billing_evidence").fetchall()
        assert rows == [(manual_attempt, "manual-verified-attempt")]


def test_backfill_attempt_usage_costs_uses_delivered_video_duration(
    pricing_client, route_state, capsys
):
    """秒计视频只从已成功交付任务的实际成片时长确认成本。"""
    from scripts.backfill_attempt_usage_costs import main as backfill_main

    _, uid = account(pricing_client)
    task_id = "usage-backfill-video"
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        actor_id = backfill_admin_actor(raw)
        raw.execute("UPDATE wallets SET available_credits=100 WHERE user_id=%s", (uid,))
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES('video_768p',true,1,NULL) ON CONFLICT (service) DO UPDATE SET "
            "enabled=excluded.enabled,unit_credits=excluded.unit_credits,"
            "unit_cost_fen=excluded.unit_cost_fen"
        )
        raw.execute(
            "INSERT INTO projects (id,owner_user_id,name) VALUES (%s,%s,%s)",
            ("usage-backfill-project", uid, "成本补录视频项目"),
        )
        raw.execute(
            "INSERT INTO generation_batches("
            "id,project_id,created_by_user_id,idempotency_key,request_hash,request_snapshot_json"
            ") VALUES (%s,%s,%s,%s,%s,'{}')",
            (
                "usage-backfill-batch",
                "usage-backfill-project",
                uid,
                "usage-backfill-key",
                "usage-backfill-request",
            ),
        )
        raw.execute(
            "INSERT INTO generation_tasks("
            "id,batch_id,generation_mode,provider,model,status,actual_output_seconds"
            ") VALUES (%s,%s,'I2V','fake_h3','MiniMax-H3','SUCCEEDED',%s)",
            (task_id, "usage-backfill-batch", Decimal("9.5")),
        )
        operation_id = accept_operation(
            conn, user_id=uid, service="video_768p", source_id=task_id, units=10
        )
        unknown_attempt = record_attempt(
            conn,
            operation_id=operation_id,
            attempt_key="video-attempt",
            usage=None,
            service="video_768p",
        )
        finish_operation(conn, operation_id=operation_id, units=10, succeeded=True)
        raw.execute("UPDATE billing_tariffs SET unit_cost_fen=7 WHERE service='video_768p'")

    base_args = [
        "--services",
        "video_768p",
        "--actor-user-id",
        actor_id,
        "--reason",
        "按已成功交付视频的实际秒数补录成本",
        "--database-url",
        route_state,
    ]

    assert backfill_main(base_args) == 0
    captured = capsys.readouterr()
    assert "operations_to_confirm=1" in captured.out
    assert "usage_missing=0" in captured.out

    assert (
        backfill_main(
            [
                *base_args,
                "--apply",
                "--attempt-id",
                unknown_attempt,
                "--reference",
                "历史成片账单",
                "--verified-unit-cost-fen",
                "7",
            ]
        )
        == 0
    )
    with psycopg.connect(route_state) as raw:
        row = raw.execute("SELECT attempt_id,cost_fen FROM billing_evidence").fetchone()
        assert tuple(row) == (unknown_attempt, Decimal("66.5"))


def test_backfill_attempt_usage_costs_requires_archived_oral_output(
    pricing_client, route_state, capsys
):
    """口播仅有成功状态和时长时，未归档成片不得自动确认供应商成本。"""
    from scripts.backfill_attempt_usage_costs import main as backfill_main

    _, uid = account(pricing_client)
    task_id = "usage-backfill-oral-without-asset"
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        actor_id = backfill_admin_actor(raw)
        raw.execute("UPDATE wallets SET available_credits=100 WHERE user_id=%s", (uid,))
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES('oral',true,1,15) ON CONFLICT (service) DO UPDATE SET "
            "enabled=excluded.enabled,unit_credits=excluded.unit_credits,"
            "unit_cost_fen=excluded.unit_cost_fen"
        )
        raw.execute(
            "INSERT INTO person_identities(id,owner_user_id,display_name,"
            "authorization_status,source_quality_status,status,created_by) "
            "VALUES(%s,%s,'补录口播人物','AUTHORIZED','PASSED','ACTIVE',%s)",
            ("usage-backfill-oral-identity", uid, uid),
        )
        raw.execute(
            "INSERT INTO assets(id,kind,storage_uri,sha256,size_bytes,content_type,"
            "metadata_json) VALUES(%s,'character','fake://avatars/source.png',%s,9,"
            "'image/png','{}')",
            ("usage-backfill-oral-avatar-asset", "b" * 64),
        )
        raw.execute(
            "INSERT INTO oral_avatars(id,identity_id,owner_user_id,title,status,"
            "source_kind,source_asset_id) VALUES(%s,%s,%s,'补录口播分身','READY',"
            "'IMAGE',%s)",
            (
                "usage-backfill-oral-avatar",
                "usage-backfill-oral-identity",
                uid,
                "usage-backfill-oral-avatar-asset",
            ),
        )
        raw.execute(
            "INSERT INTO oral_tasks(id,owner_user_id,identity_id,avatar_id,mode,title,"
            "script_text,status,duration_sec,estimated_cost_fen,idempotency_key,"
            "request_hash,billing_round) VALUES(%s,%s,%s,%s,'TTS','未归档口播',"
            "'口播词','SUCCEEDED',9,0,'usage-backfill-oral-key',"
            "'usage-backfill-oral-request',1)",
            (
                task_id,
                uid,
                "usage-backfill-oral-identity",
                "usage-backfill-oral-avatar",
            ),
        )
        operation_id = accept_operation(
            conn, user_id=uid, service="oral", source_id=task_id, units=9
        )
        unknown_attempt = record_attempt(
            conn,
            operation_id=operation_id,
            attempt_key="oral-attempt-without-asset",
            usage=None,
            service="oral",
        )
        finish_operation(conn, operation_id=operation_id, units=9, succeeded=True)

    base_args = [
        "--services",
        "oral",
        "--actor-user-id",
        actor_id,
        "--reason",
        "缺归档成片时不应自动补录口播成本",
        "--database-url",
        route_state,
    ]

    assert backfill_main(base_args) == 0
    captured = capsys.readouterr()
    assert "operations_to_confirm=0" in captured.out
    assert "usage_missing=1" in captured.out

    assert (
        backfill_main(
            [
                *base_args,
                "--apply",
                "--attempt-id",
                unknown_attempt,
                "--reference",
                "待核实口播账单",
                "--verified-unit-cost-fen",
                "15",
            ]
        )
        == 0
    )
    with psycopg.connect(route_state) as raw:
        assert (
            raw.execute(
                "SELECT count(*) FROM billing_evidence WHERE attempt_id=%s",
                (unknown_attempt,),
            ).fetchone()[0]
            == 0
        )


def test_backfill_attempt_usage_costs_rejects_non_admin_actor(pricing_client, route_state, capsys):
    """成本确认必须归因到管理角色，普通客户 id 不能充当操作者。"""
    from scripts.backfill_attempt_usage_costs import main as backfill_main

    _, uid = account(pricing_client)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute("UPDATE wallets SET available_credits=100 WHERE user_id=%s", (uid,))
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES('analysis',true,1,7) ON CONFLICT (service) DO UPDATE SET "
            "enabled=excluded.enabled,unit_credits=excluded.unit_credits,"
            "unit_cost_fen=excluded.unit_cost_fen"
        )
        operation_id = accept_operation(
            conn, user_id=uid, service="analysis", source_id="usage-backfill-customer", units=1
        )
        attempt = record_attempt(
            conn,
            operation_id=operation_id,
            attempt_key="analysis-attempt-customer",
            usage=None,
            service="analysis",
        )
        finish_operation(conn, operation_id=operation_id, units=1, succeeded=True)

    exit_code = backfill_main(
        [
            "--services",
            "analysis",
            "--actor-user-id",
            uid,
            "--reason",
            "普通客户不得充当资金修复操作者",
            "--database-url",
            route_state,
            "--apply",
            "--attempt-id",
            attempt,
            "--reference",
            "凭证测试",
            "--verified-unit-cost-fen",
            "7",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "administrator" in captured.err
    with psycopg.connect(route_state) as raw:
        assert raw.execute("SELECT count(*) FROM billing_evidence").fetchone()[0] == 0
