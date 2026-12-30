"""统一消息中心（/api/studio/messages）真实 PostgreSQL 矩阵。

四类消息全部读时投影：任务批次/口播终态、钱包流水、公告、会话事件。
本模块验证同一个用户看到的信封口径：

- 同一批次的多条任务合成一条消息（部分失败、消耗积分、用时）；
- 账单消息与钱包账本同源（充值 +、结算 −、预扣退回 +），一笔计费周期只出一条；
- 公告已读回执落在 ``announcement_reads``（客户端横幅与消息中心共享事实）；
- 单条已读写回执、「全部已读」写分类水位、静音类别不再计未读；
- 旧接口 ``/api/studio/notifications`` 行为不变（老版本桌面端兼容）。
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone

os.environ.setdefault(
    "VIDEO_REPLICA_ADMIN_SESSION_HMAC_KEY",
    "test-key-for-studio-messages-tests-48-bytes-minimum",
)

import psycopg
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from pg_test_kit import (
    create_test_database,
    drop_test_database,
    require_pg_or_explicit_skip,
    upgrade_test_database_to_head,
)

from app.auth import CurrentUser, get_current_user, get_current_user_short_tx
from app.customer_fence import get_business_db
from app.db_pg import DATABASE_URL_ENV, close_pg_pool, pg_transaction
from app.db_portable import BusinessConnection

STUDIO_MESSAGES_TEST_DB = "studio_messages_test"


@pytest.fixture(scope="module")
def messages_dsn() -> Iterator[str]:
    require_pg_or_explicit_skip()
    dsn = create_test_database(STUDIO_MESSAGES_TEST_DB)
    upgrade_test_database_to_head(dsn)
    try:
        yield dsn
    finally:
        drop_test_database(STUDIO_MESSAGES_TEST_DB)


@pytest.fixture()
def messages_db(messages_dsn: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    close_pg_pool()
    monkeypatch.setenv(DATABASE_URL_ENV, messages_dsn)
    monkeypatch.setenv("VIDEO_REPLICA_SETTINGS_KEY", Fernet.generate_key().decode("ascii"))
    monkeypatch.delenv("VIDEO_REPLICA_CUSTOMER_PRODUCTION", raising=False)
    with psycopg.connect(messages_dsn, autocommit=True) as pg:
        # 会话事件表默认拒绝 TRUNCATE / 改写；测试清理时挂起触发器（§036）。
        pg.execute("SET session_replication_role = replica")
        pg.execute(
            "TRUNCATE studio_notification_preferences, replica_pipeline_tasks, "
            "wallet_transactions, billing_operations, recharge_orders, wallets, "
            "generation_record_status_events, generation_tasks, generation_batches, "
            "projects, announcements, announcement_reads, customer_session_events, "
            "users CASCADE"
        )
        pg.execute("SET session_replication_role = DEFAULT")
    yield messages_dsn
    close_pg_pool()


def _seed(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as pg:
        pg.execute(
            "INSERT INTO users (id, username, display_name, role) "
            "VALUES ('u1','u1','客户一','customer'), "
            "('u2','u2','客户二','customer')"
        )
        pg.execute(
            "INSERT INTO wallets (user_id, available_credits, reserved_credits) "
            "VALUES ('u1', 1000, 0)"
        )
        pg.execute(
            "INSERT INTO projects (id, owner_user_id, name) "
            "VALUES ('p1','u1','回村建房3'), ('p2','u2','别人的项目')"
        )
        pg.execute(
            "INSERT INTO generation_batches "
            "(id, project_id, created_by_user_id, idempotency_key, request_hash, "
            " request_snapshot_json, status, display_name) "
            "VALUES ('b1','p1','u1','ik-b1','hash-b1','{}','SUCCEEDED','示范批次'), "
            "('b2','p2','u2','ik-b2','hash-b2','{}','SUCCEEDED',NULL)"
        )
        pg.execute(
            "INSERT INTO generation_tasks "
            "(id, batch_id, provider, model, status, created_at, updated_at) VALUES "
            "('t-ok','b1','metaso','MiniMax-H3','SUCCEEDED', "
            " (now() - interval '40 minutes')::text, (now() - interval '30 minutes')::text), "
            "('t-bad','b1','metaso','MiniMax-H3','FAILED', "
            " (now() - interval '40 minutes')::text, (now() - interval '20 minutes')::text), "
            "('t-other','b2','metaso','MiniMax-H3','SUCCEEDED', "
            " (now() - interval '10 minutes')::text, (now() - interval '9 minutes')::text)"
        )
        pg.execute(
            "INSERT INTO generation_record_status_events "
            "(id, record_type, record_id, old_status, new_status, occurred_at) VALUES "
            "('ev-ok','VIDEO','t-ok','RUNNING','SUCCEEDED', now() - interval '30 minutes'), "
            "('ev-bad','VIDEO','t-bad','RUNNING','FAILED', now() - interval '20 minutes')"
        )
        pg.execute(
            "INSERT INTO billing_operations "
            "(id, user_id, service, module, source_id, pricing_snapshot_json, unit, "
            " budget_units, actual_units, reserved_credits, charged_credits, state, "
            " completed_at) "
            "VALUES ('op-1','u1','video_768p','video','t-ok','{}','second',"
            " 10, 8, 20, 18, 'SUCCEEDED', now() - interval '30 minutes')"
        )
        pg.execute(
            "INSERT INTO wallet_transactions "
            "(id, user_id, type, available_delta, reserved_delta, task_id, "
            " billing_round, billing_operation_id, idempotency_key, auth_source) "
            "VALUES ('settle-1','u1','SETTLE',0,-1,'t-ok',1,'op-1','idem-settle-1','session'), "
            "('release-1','u1','RELEASE',1,-1,'t-ok',1,'op-1','idem-release-1','session')"
        )
        pg.execute(
            "INSERT INTO recharge_orders "
            "(id, user_id, merchant_order_no, provider, status, pricing_scope, "
            " base_unit_price_fen_snapshot, charged_unit_price_fen_snapshot, "
            " min_recharge_fen_snapshot, recharge_step_fen_snapshot, amount_fen, "
            " credits, paid_at, prepay_id, code_url, transaction_id) "
            "VALUES ('ro-1','u1','ZH20261120001','wechat_native','PAID','INTERNAL',"
            " 10, 10, 1000, 1000, 10000, 1000, (now() - interval '2 hours')::text,"
            " 'prepay-1','weixin://wxpay/bizpayurl?pr=test','txn-1')"
        )
        pg.execute(
            "INSERT INTO wallet_transactions "
            "(id, user_id, type, available_delta, reserved_delta, recharge_order_id, "
            " idempotency_key, auth_source) "
            "VALUES ('charge-1','u1','CHARGE',1000,0,'ro-1','idem-charge-1','internal')"
        )
        pg.execute(
            "INSERT INTO announcements "
            "(id, title, body, tone, starts_at, ends_at, pinned, created_by_user_id) "
            "VALUES ('a1','系统维护通知','10 月 20 日 02:00-04:00 系统维护，请提前保存。',"
            " 'maintenance', now() - interval '1 hour', NULL, 1, 'u1')"
        )
        # 会话事件外键指向激活码与设备：落真实最小种子（用户 u1 名下一码一设备）。
        pg.execute(
            "INSERT INTO activation_code_batches "
            "(id, name, face_value_fen, unit_price_fen_snapshot, credits_snapshot, "
            " quantity, activation_expires_at, created_by_user_id) "
            "VALUES ('batch-1','测试批次',10000,10000,1000,1,"
            " (now() + interval '30 days')::text,'u1')"
        )
        pg.execute(
            "INSERT INTO activation_codes "
            "(id, batch_id, code_digest, digest_key_version, masked_code, status, "
            " bound_user_id, issued_at, activated_at) "
            "VALUES ('code-1','batch-1','digest-1',1,'****-1','ACTIVE','u1',"
            " (now() - interval '30 days')::text, (now() - interval '30 days')::text)"
        )
        pg.execute(
            "INSERT INTO customer_devices "
            "(id, activation_code_id, user_id, slot_no, display_name, platform, "
            " fingerprint_hmac, fingerprint_key_version, token_digest, token_key_version, "
            " status, bound_at) "
            "VALUES ('device-1','code-1','u1',1,'演示机','windows','fp-1',1,'tok-1',1,"
            " 'BOUND', (now() - interval '30 days')::text)"
        )
        pg.execute(
            "INSERT INTO customer_session_events "
            "(id, event, user_id, activation_code_id, device_id, session_id, "
            " session_epoch, reason) "
            "VALUES ('login-1','LOGIN','u1','code-1','device-1','session-1',1,NULL)"
        )


def actor(user_id: str, role: str) -> CurrentUser:
    return CurrentUser(  # type: ignore[arg-type]
        id=user_id, username=user_id, display_name=user_id, role=role
    )


class ScopedTestDb:
    def __init__(self, user_id: str, role: str = "customer") -> None:
        self.user_id = user_id
        self.role = role

    @contextmanager
    def write(self) -> Iterator[tuple[BusinessConnection, CurrentUser]]:
        with pg_transaction() as raw:
            yield BusinessConnection.postgres(raw), actor(self.user_id, self.role)


def _client(user_id: str, role: str = "customer") -> TestClient:
    from app.main import app

    app.dependency_overrides[get_current_user_short_tx] = app.dependency_overrides[
        get_current_user
    ] = lambda: actor(user_id, role)
    app.dependency_overrides[get_business_db] = lambda: ScopedTestDb(user_id, role)
    return TestClient(app)


def _by_id(items: list[dict[str, object]]) -> dict[str, dict[str, object]]:
    return {str(item["id"]): item for item in items}


def test_message_center_unifies_four_categories(messages_db: str) -> None:
    _seed(messages_db)
    client = _client("u1")
    try:
        response = client.get("/api/studio/messages")
        assert response.status_code == 200
        page = response.json()
        items = _by_id(page["items"])

        task = items["generation:b1"]
        assert task["category"] == "task"
        assert task["tone"] == "warning"
        assert task["status_label"] == "部分失败"
        assert "2 条视频" in task["summary"]
        assert "1 成功 / 1 失败" in task["summary"]
        assert "消耗 18 积分" in task["summary"]
        assert task["amount_credits"] == 18
        assert task["action"]["task_kind"] == "generation_batch"
        assert task["action"]["task_id"] == "b1"

        settle = items["billing:op-1"]
        assert settle["title"] == "扣费结算"
        assert settle["amount_credits"] == -18
        assert "预扣 20，退回 2" in settle["summary"]

        charge = items["billing:charge-1"]
        assert charge["title"] == "充值到账"
        assert charge["amount_credits"] == 1000
        assert "微信支付" in charge["summary"]
        assert "¥100.00" in charge["summary"]

        announcement = items["announcement:a1"]
        assert announcement["title"] == "系统维护通知"
        assert announcement["status_label"] == "置顶"
        assert announcement["detail"] == "10 月 20 日 02:00-04:00 系统维护，请提前保存。"

        login = items["security:login-1"]
        assert login["title"] == "新设备登录"
        assert login["category"] == "security"

        # 别的用户的任务/账单不出现在 u1 的消息里。
        assert "generation:b2" not in items
        assert page["by_category"] == {
            "task": 1,
            "billing": 2,
            "announcement": 1,
            "security": 1,
        }
        assert page["unread_count"] == 5

        # 旧接口继续按任务终态返回（老版本桌面端兼容）。
        legacy = client.get("/api/studio/notifications").json()
        assert legacy["enabled"] is True
        assert legacy["unread_count"] == 2
        assert {item["id"] for item in legacy["items"]} == {"generation:t-ok", "generation:t-bad"}
    finally:
        from app.main import app

        app.dependency_overrides.clear()


def test_single_read_receipt_and_category_watermark(messages_db: str) -> None:
    _seed(messages_db)
    client = _client("u1")
    try:
        read = client.post("/api/studio/messages/read", json={"keys": ["generation:b1"]})
        assert read.status_code == 200
        assert read.json()["marked"] == 1

        summary = client.get("/api/studio/messages/summary").json()
        assert summary["by_category"]["task"] == 0
        assert summary["total_unread"] == 4

        # 重复标记幂等：不再增加。
        assert (
            client.post("/api/studio/messages/read", json={"keys": ["generation:b1"]}).json()[
                "marked"
            ]
            == 0
        )

        marked = client.post("/api/studio/messages/read", json={"category": "billing"})
        assert marked.status_code == 200
        summary = client.get("/api/studio/messages/summary").json()
        assert summary["by_category"]["billing"] == 0
        assert summary["total_unread"] == 2

        # 公告「全部已读」同时写 announcement_reads：客户端横幅同步消失。
        client.post("/api/studio/messages/read", json={"category": "announcement"})
        with psycopg.connect(messages_db, autocommit=True) as pg:
            row = pg.execute(
                "SELECT user_id FROM announcement_reads WHERE announcement_id = 'a1'"
            ).fetchone()
        assert row is not None and row[0] == "u1"
    finally:
        from app.main import app

        app.dependency_overrides.clear()


@pytest.mark.parametrize("category", ["task", "billing"])
def test_updated_message_becomes_unread_again_and_can_be_read_again(
    messages_db: str, category: str
) -> None:
    _seed(messages_db)
    client = _client("u1")
    try:
        if category == "billing":
            response = client.put(
                "/api/studio/notification-preferences", json={"billing_style": "daily"}
            )
            assert response.status_code == 200
        endpoint = f"/api/studio/messages?category={category}"
        initial = client.get(endpoint).json()["items"]
        assert len(initial) == 1
        message_id = initial[0]["id"]
        assert initial[0]["unread"] is True

        read = client.post("/api/studio/messages/read", json={"keys": [message_id]})
        assert read.status_code == 200
        assert read.json()["marked"] == 1
        assert _by_id(client.get(endpoint).json()["items"])[message_id]["unread"] is False

        # 读回执落库后再发生业务更新；使用数据库时钟保证事件在回执之后，无需 sleep。
        with psycopg.connect(messages_db, autocommit=True) as pg:
            if category == "task":
                pg.execute(
                    "UPDATE generation_tasks SET status = 'SUCCEEDED', "
                    "updated_at = clock_timestamp()::text WHERE id = 't-bad'"
                )
            else:
                pg.execute(
                    "INSERT INTO wallet_transactions "
                    "(id, user_id, type, available_delta, reserved_delta, "
                    "idempotency_key, auth_source, created_at) "
                    "VALUES ('new-conversion','u1','CONVERSION',1,0,"
                    "'idem-new-conversion','internal',clock_timestamp()::text)"
                )

        updated = _by_id(client.get(endpoint).json()["items"])[message_id]
        assert updated["occurred_at"] > initial[0]["occurred_at"]
        assert updated["unread"] is True
        unread = client.get(f"{endpoint}&unread_only=true").json()["items"]
        assert message_id in _by_id(unread)
        assert client.get("/api/studio/messages/summary").json()["by_category"][category] == 1

        # 同一个消息 ID 再次已读必须推进回执，否则修复比较时间后仍会永久留红点。
        reread = client.post("/api/studio/messages/read", json={"keys": [message_id]})
        assert reread.status_code == 200
        # marked 保留「新建回执数」口径，更新时间不新增消息键。
        assert reread.json()["marked"] == 0
        assert _by_id(client.get(endpoint).json()["items"])[message_id]["unread"] is False
        assert client.get("/api/studio/messages/summary").json()["by_category"][category] == 0
    finally:
        from app.main import app

        app.dependency_overrides.clear()


@pytest.mark.parametrize(
    "receipt,category,global_cutoff,unread",
    [
        (None, -1, 1, False),
        (-1, 1, None, False),
        (1, -1, -2, False),
        (-1, -2, -3, True),
    ],
    ids=["global-newest", "category-newest", "receipt-newest", "event-newest"],
)
def test_message_read_state_uses_the_latest_applicable_cutoff(
    messages_db: str,
    receipt: int | None,
    category: int,
    global_cutoff: int | None,
    unread: bool,
) -> None:
    _seed(messages_db)
    client = _client("u1")
    try:
        item = client.get("/api/studio/messages?category=task").json()["items"][0]
        occurred_at = datetime.fromisoformat(item["occurred_at"])
        watermarks = {"task": (occurred_at + timedelta(minutes=category)).isoformat()}
        if global_cutoff is not None:
            watermarks["all"] = (occurred_at + timedelta(minutes=global_cutoff)).isoformat()
        receipts = (
            {item["id"]: (occurred_at + timedelta(minutes=receipt)).isoformat()}
            if receipt is not None
            else {}
        )
        with psycopg.connect(messages_db, autocommit=True) as pg:
            pg.execute(
                "INSERT INTO studio_notification_preferences(user_id, prefs_json) "
                "VALUES ('u1', %s) ON CONFLICT (user_id) DO UPDATE SET "
                "prefs_json=excluded.prefs_json",
                (json.dumps({"receipts": receipts, "read_before": watermarks}),),
            )

        updated = client.get("/api/studio/messages?category=task").json()
        assert updated["items"][0]["unread"] is unread
        assert updated["by_category"]["task"] == int(unread)
        filtered = client.get("/api/studio/messages?category=task&unread_only=true").json()
        assert [message["id"] for message in filtered["items"]] == ([item["id"]] if unread else [])
    finally:
        from app.main import app

        app.dependency_overrides.clear()


def test_muted_category_stops_counting_and_auditor_cannot_mark(
    messages_db: str,
) -> None:
    _seed(messages_db)
    client = _client("u1")
    try:
        updated = client.put(
            "/api/studio/notification-preferences",
            json={"muted": ["billing"], "billing_style": "per_item"},
        )
        assert updated.status_code == 200
        summary = client.get("/api/studio/messages/summary").json()
        assert summary["by_category"]["billing"] == 0
        assert summary["total_unread"] == 3

        # 只提交 enabled 不冲掉已有 muted（exclude_unset 的回归护栏）。
        client.put("/api/studio/notification-preferences", json={"enabled": True})
        assert client.get("/api/studio/notification-preferences").json()["muted"] == ["billing"]
    finally:
        from app.main import app

        app.dependency_overrides.clear()

    auditor = _client("u2", "auditor")
    try:
        response = auditor.post("/api/studio/messages/read", json={"keys": ["generation:b1"]})
        assert response.status_code in (401, 403)
    finally:
        from app.main import app

        app.dependency_overrides.clear()


def test_daily_billing_style_collapses_per_day(messages_db: str) -> None:
    _seed(messages_db)
    client = _client("u1")
    try:
        client.put(
            "/api/studio/notification-preferences",
            json={"billing_style": "daily"},
        )
        items = client.get("/api/studio/messages?category=billing").json()["items"]
        assert len(items) == 1
        assert items[0]["kind"] == "daily"
        assert items[0]["amount_credits"] == 982
        assert "收入 +1000" in items[0]["summary"]
        assert "支出 -18" in items[0]["summary"]
    finally:
        from app.main import app

        app.dependency_overrides.clear()


@pytest.mark.parametrize("billing_style", ["per_item", "daily", "off"])
def test_low_balance_warning_survives_billing_style(messages_db: str, billing_style: str) -> None:
    _seed(messages_db)
    with psycopg.connect(messages_db, autocommit=True) as pg:
        pg.execute("UPDATE wallets SET available_credits = 20 WHERE user_id = 'u1'")
    client = _client("u1")
    try:
        response = client.put(
            "/api/studio/notification-preferences",
            json={"billing_style": billing_style, "balance_threshold": 100},
        )
        assert response.status_code == 200
        page = client.get("/api/studio/messages?category=billing").json()
        if billing_style == "off":
            assert page["items"] == []
            assert page["by_category"]["billing"] == 0
            return

        warnings = [item for item in page["items"] if item["kind"] == "low_balance"]
        assert len(warnings) == 1
        assert warnings[0]["title"] == "余额不足提醒"
        assert "当前余额 20 积分" in warnings[0]["summary"]
        assert "提醒阈值 100 积分" in warnings[0]["summary"]
        assert warnings[0]["unread"] is True
        assert warnings[0]["action"]["kind"] == "wallet"

        # 改为按日显示只改变账单呈现；告警不能消失，也不能混入当天金额。
        if billing_style == "daily":
            daily = [item for item in page["items"] if item["kind"] == "daily"]
            assert len(daily) == 1
            assert daily[0]["amount_credits"] == 982
            assert daily[0]["summary"] == "共 2 笔 · 收入 +1000 积分 · 支出 -18 积分"
            assert page["by_category"]["billing"] == 2
        else:
            assert page["by_category"]["billing"] == 3
    finally:
        from app.main import app

        app.dependency_overrides.clear()


@pytest.mark.parametrize("split_days", [False, True], ids=["one-day", "beijing-midnight"])
def test_daily_billing_includes_whole_selected_days_above_source_limit(
    messages_db: str, split_days: bool
) -> None:
    _seed(messages_db)
    beijing = timezone(timedelta(hours=8))
    recent_day = datetime.now(UTC).astimezone(beijing).replace(
        hour=0, minute=0, second=0, microsecond=0
    ) - timedelta(days=1)
    older_day = recent_day - timedelta(days=1) if split_days else recent_day
    recent_count = 175 if split_days else 250
    older_count = 100 if split_days else 0
    with psycopg.connect(messages_db, autocommit=True) as pg:
        pg.execute(
            "UPDATE wallet_transactions SET created_at=%s WHERE user_id='u1'",
            ((older_day + timedelta(minutes=5)).isoformat(),),
        )
        rows = [
            (
                f"day-conversion-{index}",
                f"day-conversion-key-{index}",
                (recent_day + timedelta(minutes=10, seconds=index)).isoformat(),
            )
            for index in range(recent_count)
        ]
        rows.extend(
            (
                f"old-conversion-{index}",
                f"old-conversion-key-{index}",
                (older_day + timedelta(hours=23, minutes=40, seconds=index)).isoformat(),
            )
            for index in range(older_count)
        )
        # 只补齐入选日期；不能因此把保留期内更早的未选日期也一并拉进汇总。
        rows.append(
            (
                "unselected-conversion",
                "unselected-conversion-key",
                (older_day - timedelta(days=1)).isoformat(),
            )
        )
        with pg.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO wallet_transactions "
                "(id, user_id, type, available_delta, reserved_delta, "
                "idempotency_key, auth_source, created_at) "
                "VALUES (%s, 'u1', 'CONVERSION', 1, 0, %s, 'internal', %s)",
                rows,
            )
        ledger_before = pg.execute(
            "SELECT count(*), SUM(available_delta), SUM(reserved_delta) "
            "FROM wallet_transactions WHERE user_id='u1'"
        ).fetchone()
        wallet_before = pg.execute(
            "SELECT available_credits, reserved_credits FROM wallets WHERE user_id='u1'"
        ).fetchone()
    client = _client("u1")
    try:
        updated = client.put(
            "/api/studio/notification-preferences", json={"billing_style": "daily"}
        )
        assert updated.status_code == 200
        response = client.get("/api/studio/messages?category=billing")
        assert response.status_code == 200
        daily = {item["status_label"]: item for item in response.json()["items"]}
        recent_label = recent_day.strftime("%Y-%m-%d")
        if split_days:
            older_label = older_day.strftime("%Y-%m-%d")
            assert set(daily) == {recent_label, older_label}
            assert daily[recent_label]["amount_credits"] == 175
            assert daily[older_label]["amount_credits"] == 1082
            assert "共 102 笔" in daily[older_label]["summary"]
            assert "收入 +1100" in daily[older_label]["summary"]
            assert "支出 -18" in daily[older_label]["summary"]
        else:
            assert set(daily) == {recent_label}
            assert daily[recent_label]["amount_credits"] == 1232
            assert "共 252 笔" in daily[recent_label]["summary"]
            assert "收入 +1250" in daily[recent_label]["summary"]
            assert "支出 -18" in daily[recent_label]["summary"]
        assert all(item["kind"] == "daily" for item in daily.values())
        assert (
            client.put(
                "/api/studio/notification-preferences", json={"billing_style": "per_item"}
            ).status_code
            == 200
        )
        individual = client.get("/api/studio/messages?category=billing").json()
        assert individual["total"] == 200
        assert all(item["kind"] != "daily" for item in individual["items"])
        with psycopg.connect(messages_db, autocommit=True) as pg:
            assert (
                pg.execute(
                    "SELECT count(*), SUM(available_delta), SUM(reserved_delta) "
                    "FROM wallet_transactions WHERE user_id='u1'"
                ).fetchone()
                == ledger_before
            )
            assert (
                pg.execute(
                    "SELECT available_credits, reserved_credits FROM wallets WHERE user_id='u1'"
                ).fetchone()
                == wallet_before
            )
    finally:
        from app.main import app

        app.dependency_overrides.clear()


def test_mark_all_keeps_legacy_notification_endpoint_in_sync(messages_db: str) -> None:
    """新旧客户端混用：新「全部已读」必须让旧接口也归零。"""
    _seed(messages_db)
    client = _client("u1")
    try:
        assert client.post("/api/studio/messages/read", json={"category": "all"}).status_code == 200
        legacy = client.get("/api/studio/notifications").json()
        assert legacy["unread_count"] == 0
        assert client.get("/api/studio/messages/summary").json()["total_unread"] == 0
    finally:
        from app.main import app

        app.dependency_overrides.clear()


def _seed_replica_waits(dsn: str) -> datetime:
    """三条轮到客户操作的复刻（每人只能有一条在途，所以分给三个账号）+ 一条机器自己在跑的。"""
    since = datetime.now(UTC) - timedelta(minutes=43)
    with psycopg.connect(dsn, autocommit=True) as pg:
        pg.execute(
            "INSERT INTO users (id, username, display_name, role) VALUES "
            "('u1','u1','客户一','customer'), ('u2','u2','客户二','customer'), "
            "('u3','u3','客户三','customer'), ('u4','u4','客户四','customer')"
        )
        pg.execute(
            "INSERT INTO projects (id, owner_user_id, name) VALUES "
            "('rp-1','u1','等选首帧'), ('rp-2','u2','机器在跑'), ('rp-3','u3','等确认分镜'), "
            "('rp-4','u4','等确认费用')"
        )
        waits = [
            (
                "rplc-choice",
                "u1",
                "rp-1",
                "FIRST_FRAMING",
                json.dumps(
                    {
                        "firstFrame": {
                            "substage": "candidates",
                            "reviewSince": since.isoformat(),
                            "review": {"candidatesVersionId": "c-1", "assetIds": ["a-1", "a-2"]},
                        }
                    }
                ),
                None,
            ),
            (
                "rplc-running",
                "u2",
                "rp-2",
                "FIRST_FRAMING",
                json.dumps({"firstFrame": {"substage": "candidates"}}),
                None,
            ),
            (
                "rplc-story",
                "u3",
                "rp-3",
                "ANALYZING",
                json.dumps(
                    {"storyboardReview": {"issues": [], "storyboardReviewSince": since.isoformat()}}
                ),
                None,
            ),
            (
                "rplc-quote",
                "u4",
                "rp-4",
                "AWAIT_CONFIRM",
                "{}",
                datetime.now(UTC) - timedelta(minutes=10),
            ),
        ]
        for pipeline_id, owner, project_id, status, detail, awaiting_since in waits:
            pg.execute(
                "INSERT INTO replica_pipeline_tasks "
                "(id, owner_user_id, project_id, platform, video_id, request_hash, status, "
                " stage, idempotency_key, next_poll_at, stage_detail, awaiting_since) "
                "VALUES (%s, %s, %s, 'wechat_channels', %s, 'hash', %s, 'running', %s, now(), "
                "%s::jsonb, %s)",
                (
                    pipeline_id,
                    owner,
                    project_id,
                    f"video-{pipeline_id}",
                    status,
                    f"{owner}:key-{pipeline_id}",
                    detail,
                    awaiting_since,
                ),
            )
    return since


def test_replica_waits_that_need_the_customer_become_todo_messages(messages_db: str) -> None:
    """2026-12-30 生产：一条复刻等客户选首帧卡了三个多小时、零提醒。

    轮到客户操作的三种等待进「任务动态」，跳转指向复刻任务；发生时刻取等待起点，
    流水线轮询刷新 updated_at 不会让已读的提醒变回未读；机器自己在跑的不出现。
    """
    since = _seed_replica_waits(messages_db)
    client = _client("u1")
    try:
        page = client.get("/api/studio/messages", params={"category": "task"}).json()
        items = _by_id(page["items"])
        todo = items["replica:rplc-choice:first_frame_choice"]
        assert todo["title"] == "一键复刻等待你选择首帧"
        assert "2 张候选首帧" in todo["summary"]
        assert todo["category"] == "task" and todo["tone"] == "warning"
        assert todo["unread"] is True
        assert _as_utc(todo["occurred_at"]) == since
        assert todo["action"] == {
            "kind": "task",
            "label": "去处理",
            "task_kind": "replica_pipeline",
            "task_id": "rplc-choice",
        }
        assert page["by_category"]["task"] == 1

        assert (
            client.post(
                "/api/studio/messages/read",
                json={"keys": ["replica:rplc-choice:first_frame_choice"]},
            ).json()["marked"]
            == 1
        )
        # 轮询一轮：updated_at 被刷新，但等待起点没变，提醒保持已读。
        with psycopg.connect(messages_db, autocommit=True) as pg:
            pg.execute(
                "UPDATE replica_pipeline_tasks SET updated_at = clock_timestamp() "
                "WHERE id = 'rplc-choice'"
            )
        assert client.get("/api/studio/messages/summary").json()["by_category"]["task"] == 0
        assert (
            _by_id(client.get("/api/studio/messages").json()["items"])[
                "replica:rplc-choice:first_frame_choice"
            ]["unread"]
            is False
        )

        # 首帧任务结果待核对：卡片没有选图入口，不提醒客户去选（评审 F08）。
        with psycopg.connect(messages_db, autocommit=True) as pg:
            pg.execute(
                "INSERT INTO first_frame_tasks (id, created_by_user_id, idempotency_key, "
                "request_hash, request_json, status, project_id) "
                "VALUES ('ff-uncertain', 'u1', 'ff-uncertain-key', 'ff-uncertain-hash', "
                "'{}', 'SUBMISSION_UNCERTAIN', 'rp-1')"
            )
            pg.execute(
                "UPDATE replica_pipeline_tasks SET first_frame_task_id = 'ff-uncertain' "
                "WHERE id = 'rplc-choice'"
            )
        assert client.get("/api/studio/messages").json()["items"] == []
        with psycopg.connect(messages_db, autocommit=True) as pg:
            pg.execute(
                "UPDATE first_frame_tasks SET status = 'SUCCEEDED' WHERE id = 'ff-uncertain'"
            )
        assert (
            _by_id(client.get("/api/studio/messages").json()["items"])[
                "replica:rplc-choice:first_frame_choice"
            ]["title"]
            == "一键复刻等待你选择首帧"
        )

        # 观察超时留下的临时等待：子任务已被管理员恢复（不再是待核对），流水线还没
        # 重新裁决——同样不提醒，否则客户刚按提醒选了图就被随后的自动裁决盖掉
        # （评审 R3-02）；真正的裁决转人工（不带来源）后才提醒。
        with psycopg.connect(messages_db, autocommit=True) as pg:
            # jsonb 的 || 是浅合并，合并 firstFrame 会把 review 整个替换掉：按键写入。
            pg.execute(
                "UPDATE replica_pipeline_tasks SET stage_detail = jsonb_set(stage_detail, "
                "'{firstFrame,reviewReason}', to_jsonb(%s::text)) WHERE id = 'rplc-choice'",
                ("UNCERTAIN_TIMEOUT",),
            )
        assert client.get("/api/studio/messages").json()["items"] == []
        with psycopg.connect(messages_db, autocommit=True) as pg:
            pg.execute(
                "UPDATE replica_pipeline_tasks SET stage_detail = "
                "stage_detail #- '{firstFrame,reviewReason}' WHERE id = 'rplc-choice'"
            )
        assert (
            _by_id(client.get("/api/studio/messages").json()["items"])[
                "replica:rplc-choice:first_frame_choice"
            ]["title"]
            == "一键复刻等待你选择首帧"
        )

        # 机器自己在跑（还没轮到客户）的复刻不产生待办。
        assert _client("u2").get("/api/studio/messages").json()["items"] == []

        story = _client("u3").get("/api/studio/messages").json()["items"][0]
        assert story["id"] == "replica:rplc-story:storyboard_review"
        assert story["title"] == "一键复刻等待你确认分镜"
        assert story["action"]["task_kind"] == "replica_pipeline"

        quote = _client("u4").get("/api/studio/messages").json()["items"][0]
        assert quote["id"] == "replica:rplc-quote:confirm_quote"
        assert quote["title"] == "一键复刻等待你确认费用"
        assert quote["action"]["task_id"] == "rplc-quote"
    finally:
        from app.main import app

        app.dependency_overrides.clear()


def _as_utc(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)
