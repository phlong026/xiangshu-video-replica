"""账号诊断：首单免费 / 设备限流 / 付费套餐门禁 / 端到端编排（TEST-PG）."""

# Imported pytest fixtures are injected by parameter name.
# ruff: noqa: F811, F401

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from threading import Barrier, Event
from unittest.mock import Mock
from urllib.parse import urlsplit
from uuid import uuid4

import psycopg
import pytest
from fastapi import HTTPException
from test_customer_center import account, client, route_state  # noqa: F401
from test_customer_registration import (  # noqa: F401
    client as registration_client,
)
from test_customer_registration import (
    registration_dsn,
)

from app import account_diagnosis_job as jobs
from app.account_diagnosis import (
    _load_prior_actions,
    _load_reference_pool,
    availability,
    create_diagnosis,
    get_report,
)
from app.account_diagnosis_entitlement import (
    claim_free_quota,
    current_device_id,
    free_quota_claimed,
    has_paid_package,
    release_free_quota,
)
from app.account_link import AccountTarget
from app.db_portable import BusinessConnection
from app.viral_tikhub import (
    DOUYIN_USER_POSTS_PATH,
    DOUYIN_USER_PROFILE_PATH,
    DOUYIN_XINGTU_KOL_ID_PATH,
    DouyinUserPost,
    DouyinUserPostPage,
    DouyinUserProfile,
    DouyinXingtuVideoMetrics,
    ViralSourceClient,
)

pytestmark = pytest.mark.pg


@pytest.fixture(autouse=True)
def _isolate_model_http(monkeypatch: pytest.MonkeyPatch) -> None:
    # 仍执行 LLM 分支；漏桩必须立即失败，不能发出请求后靠降级文案蒙混通过。
    monkeypatch.setenv("ACCOUNT_DIAGNOSIS_LLM_DISABLED", "0")

    def unexpected_request(*_args: object, **_kwargs: object) -> None:
        pytest.fail("诊断 PG 测试禁止模型 HTTP 外呼，请显式 mock LLM 入口。")

    monkeypatch.setattr("app.account_diagnosis_llm._post_chat_completion", unexpected_request)


def _target(sec_uid: str) -> AccountTarget:
    return AccountTarget(platform="douyin", sec_uid=sec_uid, unique_id=None)


def _profile(sec_uid: str) -> DouyinUserProfile:
    return DouyinUserProfile(
        sec_user_id=sec_uid,
        unique_id="zsj001",
        nickname="众墅之家",
        avatar_url="https://cdn.example/avatar.jpg",
        signature="分享装修干货与户型改造经验，帮你避坑",
        province="浙江",
        city="杭州",
        ip_location="浙江",
        follower_count=50_000,
        following_count=20,
        total_favorited=400_000,
        aweme_count=120,
    )


def _posts() -> DouyinUserPostPage:
    now = int(datetime(2026, 11, 20, tzinfo=UTC).timestamp())
    posts = [
        DouyinUserPost(
            aweme_id=f"aweme-{index}",
            title=f"作品 {index}",
            created_at=now - index * 86_400,
            digg_count=3000 + index,
            comment_count=150,
            share_count=120,
            collect_count=80,
            play_count=None,
            duration_ms=18_000,
        )
        for index in range(8)
    ]
    return DouyinUserPostPage(posts=posts, max_cursor=None, has_more=False)


class _FakeClient:
    def douyin_user_profile(self, *, sec_user_id: str) -> DouyinUserProfile:
        return _profile(sec_user_id)

    def douyin_user_profile_by_unique_id(self, *, unique_id: str) -> DouyinUserProfile:
        return _profile("resolved-by-unique-id")

    def douyin_user_posts(self, **_: object) -> DouyinUserPostPage:
        return _posts()


class _L2Client(_FakeClient):
    """在基础桩上补星图链路：8 条作品全部命中播放/完播/互动率。"""

    def douyin_xingtu_kol_id(self, *, sec_user_id: str) -> str | None:
        return "777123"

    def douyin_xingtu_author_videos(
        self, *, o_author_id: str, page: int = 1
    ) -> list[DouyinXingtuVideoMetrics]:
        return [
            DouyinXingtuVideoMetrics(
                item_id=f"aweme-{index}",
                watch_cnt=5_000 + index * 100,
                finish_rate=32.5,
                interact_rate=6.1,
            )
            for index in range(8)
        ]


def _seed_package_order(
    raw: psycopg.Connection,
    user_id: str,
    *,
    credits: int = 100,
    amount_fen: int = 10_000,
) -> str:
    package_id = f"diag-pkg-{uuid4().hex}"
    raw.execute(
        "INSERT INTO recharge_packages (id, name, amount_fen, credits, discount_rate, "
        "discount_interfaces, is_active, version) VALUES (%s, %s, %s, %s, NULL, %s, true, 0)",
        (package_id, "诊断测试套餐", amount_fen, credits, json.dumps([])),
    )
    snapshot = json.dumps(
        {
            "id": package_id,
            "name": "诊断测试套餐",
            "amount_fen": amount_fen,
            "credits": credits,
        }
    )
    raw.execute(
        "INSERT INTO recharge_orders (id, user_id, merchant_order_no, provider, provider_trade_no, "
        "status, pricing_scope, base_unit_price_fen_snapshot, charged_unit_price_fen_snapshot, "
        "min_recharge_fen_snapshot, recharge_step_fen_snapshot, amount_fen, credits, "
        "package_id, package_snapshot_json, paid_at) "
        "VALUES (%s, %s, %s, 'zpay', %s, 'PAID', 'CUSTOMER_STANDARD', "
        "10000, 10000, 10000, 1000, %s, %s, %s, %s, %s)",
        (
            f"diag-order-{uuid4().hex}",
            user_id,
            f"DIAG-{uuid4().hex}",
            f"DIAG-TRADE-{uuid4().hex}",
            amount_fen,
            credits,
            package_id,
            snapshot,
            datetime.now(UTC),
        ),
    )
    return package_id


def _seed_wallet(raw: psycopg.Connection, user_id: str, credits: int) -> None:
    raw.execute(
        "INSERT INTO wallets (user_id, available_credits, reserved_credits, updated_at) "
        "VALUES (%s, %s, 0, %s) ON CONFLICT (user_id) DO UPDATE SET "
        "available_credits=excluded.available_credits, reserved_credits=0",
        (user_id, credits, datetime.now(UTC).isoformat()),
    )


def _seed_tariff(raw: psycopg.Connection) -> None:
    """route_state 的 TRUNCATE users CASCADE 会连坐 billing_tariffs（updated_by_user_id
    引用 users），迁移种子被清掉——按迁移同款默认值重建。"""

    raw.execute(
        "INSERT INTO billing_tariffs (service, enabled, unit_credits, unit_cost_fen, "
        "unit_rounding) VALUES ('account_diagnosis', true, 8, 5, 'exact') "
        "ON CONFLICT (service) DO NOTHING"
    )


def _seed_reference(
    raw: psycopg.Connection,
    video_id: str,
    *,
    likes: int = 100,
    platform: str = "douyin",
) -> None:
    raw.execute(
        "INSERT INTO viral_videos "
        "(platform, video_id, title, author, likes, collection_published, pushed_at) "
        "VALUES (%s, %s, '装修作品', '参考作者', %s, 1, now())",
        (platform, video_id, likes),
    )
    raw.execute(
        "INSERT INTO viral_content_sources(batch_id,source_kind,platform,video_id,keyword) "
        "VALUES('diagnosis-reference','admin_link_import',%s,%s,'') ON CONFLICT DO NOTHING",
        (platform, video_id),
    )
    raw.execute(
        "INSERT INTO viral_media_preparations "
        "(id, platform, video_id, media_kind, status, storage_uri) "
        "VALUES (%s, %s, %s, 'video', 'SUCCEEDED', 'local://diagnosis/reference.mp4')",
        (f"reference-media-{platform}-{video_id}", platform, video_id),
    )


@pytest.mark.parametrize(
    "state,visible",
    [
        ("published", True),
        ("hidden", False),
        ("unpublished", False),
        ("unpushed", False),
        ("unready", False),
        ("future", False),
        ("expired", False),
    ],
)
def test_reference_pool_obeys_public_visibility(
    route_state: str, state: str, visible: bool
) -> None:
    with psycopg.connect(route_state) as raw, raw.transaction(force_rollback=True):
        conn = BusinessConnection.postgres(raw)
        _seed_reference(raw, "reference")
        video_changes = {
            "unpublished": "collection_published=0",
            "unpushed": "pushed_at=NULL",
            "future": "homepage_starts_at=now()+interval '1 day'",
            "expired": "homepage_ends_at=now()-interval '1 day'",
        }
        if state in video_changes:
            raw.execute(
                f"UPDATE viral_videos SET {video_changes[state]} WHERE video_id='reference'"
            )
        if state == "hidden":
            raw.execute(
                "INSERT INTO viral_video_visibility(platform, video_id, status) "
                "VALUES ('douyin', 'reference', 'HIDDEN')"
            )
        if state == "unready":
            raw.execute(
                "UPDATE viral_media_preparations SET status='PENDING' WHERE video_id='reference'"
            )

        assert _load_reference_pool(conn) == (
            [{"video_id": "reference", "title": "装修作品", "author": "参考作者", "likes": 100}]
            if visible
            else []
        )


def test_reference_pool_filters_before_its_hotness_limit(route_state: str) -> None:
    with psycopg.connect(route_state) as raw, raw.transaction(force_rollback=True):
        conn = BusinessConnection.postgres(raw)
        for likes in range(1, 62):
            _seed_reference(raw, f"reference-{likes}", likes=likes)
        _seed_reference(raw, "hidden-hot", likes=1_000_000)
        raw.execute(
            "INSERT INTO viral_video_visibility(platform, video_id, status) "
            "VALUES ('douyin', 'hidden-hot', 'HIDDEN')"
        )
        _seed_reference(raw, "other-platform", likes=2_000_000, platform="wechat_channels")

        # 隐藏高热度项不能挤占 60 个公开候选，也不能扩大到其他平台。
        pool = _load_reference_pool(conn)
        assert [row["video_id"] for row in pool] == [
            f"reference-{likes}" for likes in range(61, 1, -1)
        ]
        assert [row["likes"] for row in pool] == list(range(61, 1, -1))


def test_report_references_exclude_hidden_videos(client, route_state, monkeypatch) -> None:
    _, user_id = account(client, "diag_references")
    monkeypatch.setattr(
        "app.account_diagnosis.account_diagnosis_client_from_settings", lambda conn: _FakeClient()
    )
    with psycopg.connect(route_state) as raw, raw.transaction(force_rollback=True):
        conn = BusinessConnection.postgres(raw)
        _seed_tariff(raw)
        _seed_reference(raw, "public-reference")
        _seed_reference(raw, "hidden-reference", likes=1_000_000)
        raw.execute(
            "INSERT INTO viral_video_visibility(platform, video_id, status) "
            "VALUES ('douyin', 'hidden-reference', 'HIDDEN')"
        )

        result = create_diagnosis(
            conn,
            user_id=user_id,
            target=_target("sec-references"),
            input_url="https://www.douyin.com/user/sec-references",
        )
        assert result["status"] == "SUCCEEDED"
        assert [row["videoId"] for row in result["report"]["referenceWorks"]] == [
            "public-reference"
        ]


def _seed_prior_report(
    raw: psycopg.Connection,
    owner_id: str,
    *,
    report_id: str = "prior-report",
    sec_user_id: str = "resolved-by-unique-id",
    unique_id: str = "old_handle",
    platform: str = "douyin",
    status: str = "SUCCEEDED",
    age_days: int = 2,
) -> None:
    raw.execute(
        "INSERT INTO account_diagnosis_reports "
        "(id, user_id, wallet_owner_id, platform, sec_user_id, unique_id, input_url, "
        "status, report_json, narrative_json, created_at, completed_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, 'prior-input', %s, %s, %s, "
        "now()-%s::interval, now()-%s::interval)",
        (
            report_id,
            owner_id,
            owner_id,
            platform,
            sec_user_id,
            unique_id,
            status,
            json.dumps(
                {
                    "actionCards": [
                        {"title": "上次粉丝目标", "metric": "followers", "targetValue": 60000}
                    ],
                    "metrics": {"followers": 70000},
                }
            ),
            # 真实报告的机器目标保存在 report_json，解读文案没有 actionCards。
            json.dumps({"summary": "上次解读", "actions": [{"title": "文案中的简短建议"}]}),
            f"{age_days} days",
            f"{age_days} days",
        ),
    )


@pytest.mark.parametrize("lookup", ["link", "unique_id"])
def test_prior_review_reads_report_snapshot_for_the_resolved_account(
    client, route_state, monkeypatch, lookup: str
) -> None:
    _, user_id = account(client, "diag_prior_review")
    monkeypatch.setattr(
        "app.account_diagnosis.account_diagnosis_client_from_settings", lambda conn: _FakeClient()
    )
    target = (
        _target("resolved-by-unique-id")
        if lookup == "link"
        else AccountTarget(platform="douyin", sec_uid=None, unique_id="zsj001")
    )
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        _seed_tariff(raw)
        _seed_prior_report(raw, user_id)
        result = create_diagnosis(conn, user_id=user_id, target=target, input_url=target.identity)
        assert result["status"] == "SUCCEEDED"
        assert result["cached"] is False

    expected = [
        {
            "title": "上次粉丝目标",
            "status": "worse",
            "note": "当前 50000 较上次 70000 进一步下滑（目标 60000）",
        }
    ]
    assert result["report"]["priorReview"] == expected
    # 从新连接读取落库报告，覆盖 _run → report_json → get_report 的完整链路。
    with psycopg.connect(route_state) as raw:
        stored = get_report(
            BusinessConnection.postgres(raw), user_id=user_id, report_id=result["id"]
        )
    assert stored["report"]["priorReview"] == expected


def test_prior_review_excludes_the_current_report(client, route_state) -> None:
    _, user_id = account(client, "diag_prior_exclude")
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        _seed_prior_report(raw, user_id)
        _seed_prior_report(raw, user_id, report_id="current-report", age_days=0)
        raw.execute(
            "UPDATE account_diagnosis_reports SET report_json=%s WHERE id='current-report'",
            (
                json.dumps(
                    {"actionCards": [{"title": "当前报告"}], "metrics": {"followers": 50000}}
                ),
            ),
        )
        prior = _load_prior_actions(
            conn,
            owner_id=user_id,
            sec_user_id="resolved-by-unique-id",
            exclude_report_id="current-report",
        )
        assert prior is not None
        assert prior["cards"][0]["title"] == "上次粉丝目标"
        assert prior["priorMetrics"] == {"followers": 70000}


@pytest.mark.parametrize(
    "history", ["other-account", "other-wallet", "other-platform", "failed", "expired"]
)
def test_prior_review_does_not_cross_history_boundaries(
    client, route_state, monkeypatch, history: str
) -> None:
    _, user_id = account(client, "diag_prior_boundary")
    monkeypatch.setattr(
        "app.account_diagnosis.account_diagnosis_client_from_settings", lambda conn: _FakeClient()
    )
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        _seed_tariff(raw)
        owner_id = user_id
        if history == "other-wallet":
            owner_id = "other-prior-owner"
            raw.execute(
                "INSERT INTO users(id, username, display_name) VALUES (%s, %s, '其他客户')",
                (owner_id, owner_id),
            )
        _seed_prior_report(
            raw,
            owner_id,
            sec_user_id="another-account"
            if history == "other-account"
            else "resolved-by-unique-id",
            unique_id="zsj001",
            platform="wechat_channels" if history == "other-platform" else "douyin",
            status="FAILED" if history == "failed" else "SUCCEEDED",
            age_days=61 if history == "expired" else 2,
        )
        result = create_diagnosis(
            conn,
            user_id=user_id,
            target=AccountTarget(platform="douyin", sec_uid=None, unique_id="zsj001"),
            input_url="zsj001",
        )
        assert result["status"] == "SUCCEEDED"
        assert result["report"]["priorReview"] is None


def test_free_quota_is_claimed_once_per_user_and_device(client, route_state) -> None:
    _, first_user = account(client, "diag_free_first")
    _, second_user = account(client, "diag_free_second")

    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        device = current_device_id(conn, first_user)
        assert device

        assert claim_free_quota(conn, owner_id=first_user, device_id=device, report_id="r1") is True
        assert (
            claim_free_quota(conn, owner_id=first_user, device_id=device, report_id="r2") is False
        )
        # 同一设备换账号也拿不到第二次免费。
        assert (
            claim_free_quota(conn, owner_id=second_user, device_id=device, report_id="r3") is False
        )

        assert free_quota_claimed(conn, first_user) is True
        release_free_quota(conn, owner_id=first_user, report_id="r1")
        assert free_quota_claimed(conn, first_user) is False


def test_paid_package_requires_a_package_order_with_credits(client, route_state) -> None:
    _, member = account(client, "diag_member")
    _, plain = account(client, "diag_plain")

    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        assert has_paid_package(conn, member) is False

        raw.execute(
            "INSERT INTO recharge_orders (id, user_id, merchant_order_no, provider, "
            "provider_trade_no, status, pricing_scope, base_unit_price_fen_snapshot, "
            "charged_unit_price_fen_snapshot, min_recharge_fen_snapshot, "
            "recharge_step_fen_snapshot, amount_fen, credits, paid_at) "
            "VALUES (%s, %s, %s, 'zpay', %s, 'PAID', 'CUSTOMER_STANDARD', "
            "10000, 10000, 10000, 1000, 10000, 1, %s)",
            (
                f"diag-plain-{uuid4().hex}",
                plain,
                f"PLAIN-{uuid4().hex}",
                f"PLAIN-TRADE-{uuid4().hex}",
                datetime.now(UTC),
            ),
        )
        # 自定义金额订单没有 package_id，不算会员。
        assert has_paid_package(conn, plain) is False

        _seed_package_order(raw, member)
        assert has_paid_package(conn, member) is True


def test_diagnosis_gate_and_billing(client, route_state, monkeypatch) -> None:
    _, user_id = account(client, "diag_flow")
    monkeypatch.setattr(
        "app.account_diagnosis.account_diagnosis_client_from_settings",
        lambda conn: _FakeClient(),
    )

    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        _seed_tariff(raw)

        first = create_diagnosis(
            conn,
            user_id=user_id,
            target=_target("sec-first"),
            input_url="https://www.douyin.com/user/sec-first",
        )
        assert first["status"] == "SUCCEEDED"
        assert first["isFree"] is True
        assert first["report"]["score"] >= 0
        assert first["narrative"]["generatedBy"] == "rules"

        state = availability(conn, user_id=user_id)
        assert state["freeQuota"] is False
        assert state["member"] is False

        # 第二次：免费额度已用且没有付费套餐 → 402 会员门禁。
        with pytest.raises(Exception) as excinfo:
            create_diagnosis(
                conn,
                user_id=user_id,
                target=_target("sec-second"),
                input_url="https://www.douyin.com/user/sec-second",
            )
        detail = getattr(excinfo.value, "detail", None)
        assert isinstance(detail, dict)
        assert detail["code"] == "ACCOUNT_DIAGNOSIS_MEMBER_REQUIRED"


def test_paid_member_is_charged_the_configured_price(client, route_state, monkeypatch) -> None:
    _, user_id = account(client, "diag_paid")
    monkeypatch.setattr(
        "app.account_diagnosis.account_diagnosis_client_from_settings",
        lambda conn: _FakeClient(),
    )

    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        _seed_tariff(raw)
        _seed_package_order(raw, user_id)
        _seed_wallet(raw, user_id, 100)

        # 先手动占掉首单免费，确保这次走计费路。
        device = current_device_id(conn, user_id)
        assert claim_free_quota(conn, owner_id=user_id, device_id=device, report_id="consumed")

        result = create_diagnosis(
            conn,
            user_id=user_id,
            target=_target("sec-paid"),
            input_url="https://www.douyin.com/user/sec-paid",
        )
        assert result["status"] == "SUCCEEDED"
        assert result["isFree"] is False

        balance = raw.execute(
            "SELECT available_credits FROM wallets WHERE user_id=%s", (user_id,)
        ).fetchone()
        assert balance is not None and int(balance[0]) == 92

        operations = raw.execute(
            "SELECT count(*) FROM billing_operations WHERE user_id=%s AND service=%s",
            (user_id, "account_diagnosis"),
        ).fetchone()
        assert operations is not None and int(operations[0]) == 1


@pytest.mark.parametrize("paid", [False, True], ids=["free", "paid"])
@pytest.mark.parametrize("businesses", [[], ["viral_data"]], ids=["disabled", "viral-only"])
def test_sub_account_diagnosis_requires_its_own_permission(
    client, route_state, monkeypatch, paid: bool, businesses: list[str]
) -> None:
    _, owner_id = account(client, "diag_permission_owner")
    user_id = "diag-permission-sub"
    provider = Mock(return_value=_FakeClient())
    monkeypatch.setattr("app.account_diagnosis.account_diagnosis_client_from_settings", provider)

    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute(
            "INSERT INTO users (id, username, display_name, parent_user_id, account_type) "
            "VALUES (%s, %s, '诊断子账号', %s, 'SUB')",
            (user_id, user_id, owner_id),
        )
        raw.execute(
            "INSERT INTO sub_account_permissions (user_id, allowed_businesses) VALUES (%s, %s)",
            (user_id, json.dumps(businesses)),
        )
        _seed_tariff(raw)
        _seed_wallet(raw, owner_id, 100)
        if paid:
            _seed_package_order(raw, owner_id)
            assert claim_free_quota(
                conn, owner_id=owner_id, device_id=None, report_id="already-consumed"
            )

        def snapshot():
            return {
                table: [
                    tuple(row)
                    for row in raw.execute(
                        f"SELECT * FROM {table} WHERE user_id IN (%s, %s) ORDER BY 1",
                        (owner_id, user_id),
                    ).fetchall()
                ]
                for table in (
                    "account_diagnosis_free_grants",
                    "account_diagnosis_reports",
                    "wallets",
                    "wallet_transactions",
                    "billing_operations",
                )
            }

        before = snapshot()
        # 在同一事务内捕获拒绝，避免自动回滚掩盖「先占额度/建报告，再拒绝」的错误。
        with pytest.raises(HTTPException) as blocked:
            create_diagnosis(
                conn,
                user_id=user_id,
                target=_target("sec-permission"),
                input_url="https://www.douyin.com/user/sec-permission",
            )
        assert blocked.value.status_code == 403
        assert blocked.value.detail["code"] == "SUB_ACCOUNT_FEATURE_DISABLED"
        assert "账号诊断" in blocked.value.detail["message"]
        assert snapshot() == before
        provider.assert_not_called()

        # 单独开放诊断即可使用，不依赖爆款数据权限；费用归母账号钱包。
        raw.execute(
            "UPDATE sub_account_permissions SET allowed_businesses=%s WHERE user_id=%s",
            (json.dumps(["account_diagnosis"]), user_id),
        )
        result = create_diagnosis(
            conn,
            user_id=user_id,
            target=_target("sec-permission"),
            input_url="https://www.douyin.com/user/sec-permission",
        )
        assert result["status"] == "SUCCEEDED"
        assert result["isFree"] is not paid
        assert free_quota_claimed(conn, owner_id) is True
        balance = raw.execute(
            "SELECT available_credits, reserved_credits FROM wallets WHERE user_id=%s",
            (owner_id,),
        ).fetchone()
        assert balance is not None and tuple(balance) == (92 if paid else 100, 0)
        provider.assert_called_once()


@pytest.mark.parametrize("paid", [False, True], ids=["free", "paid"])
@pytest.mark.parametrize("valid_profile", [False, True], ids=["empty-profile", "zero-works"])
def test_profile_response_controls_transactional_diagnosis_billing(
    client, route_state, monkeypatch, paid: bool, valid_profile: bool
) -> None:
    from app.account_diagnosis_routes import router

    client.app.include_router(router)
    headers, user_id = account(client, "diag_profile_validation")
    profile_data = (
        {
            "nickname": "合法新账号",
            "follower_count": 0,
            "following_count": 0,
            "total_favorited": 0,
            "aweme_count": 0,
        }
        if valid_profile
        else {}
    )
    requested_paths: list[str] = []

    def request(method: str, url: str, *, headers, body=None) -> bytes:
        path = urlsplit(url).path
        requested_paths.append(path)
        data_by_path = {
            DOUYIN_USER_PROFILE_PATH: {"user": profile_data},
            DOUYIN_USER_POSTS_PATH: {"aweme_list": [], "has_more": 0},
            DOUYIN_XINGTU_KOL_ID_PATH: {"id": 0},
        }
        assert path in data_by_path, "诊断测试不允许未声明的数据源请求"
        return json.dumps({"code": 200, "data": data_by_path[path]}).encode("utf-8")

    transport = Mock()
    transport.request.side_effect = request
    source = ViralSourceClient(
        api_key="test-key",
        base_url="https://source.example",
        transport=transport,
        detail_transport=transport,
    )
    monkeypatch.setattr(
        "app.account_diagnosis.account_diagnosis_client_from_settings", lambda conn: source
    )
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        _seed_tariff(raw)
        _seed_wallet(raw, user_id, 100)
        if paid:
            _seed_package_order(raw, user_id)
            assert claim_free_quota(
                conn,
                owner_id=user_id,
                device_id=current_device_id(conn, user_id),
                report_id="already-consumed",
            )
        grants_before = [
            tuple(row)
            for row in raw.execute(
                "SELECT * FROM account_diagnosis_free_grants WHERE user_id=%s", (user_id,)
            ).fetchall()
        ]

    # 真实路由负责让异常越过事务边界，响应返回后才从新连接核对持久化结果。
    response = client.post(
        "/api/account-diagnosis",
        headers=headers,
        json={"input": "https://www.douyin.com/user/MS4wLjABAAAA_diagnosis_test_profile"},
    )
    if valid_profile:
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["status"] == "SUCCEEDED"
        assert result["isFree"] is not paid
        assert result["report"]["account"]["nickname"] == "合法新账号"
        assert result["report"]["works"] == []
    else:
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["code"] == "ACCOUNT_DIAGNOSIS_SOURCE_FAILED"
        assert requested_paths == [DOUYIN_USER_PROFILE_PATH]

    with psycopg.connect(route_state) as raw:
        balance = raw.execute(
            "SELECT available_credits, reserved_credits FROM wallets WHERE user_id=%s", (user_id,)
        ).fetchone()
        assert balance == (92 if paid and valid_profile else 100, 0)
        reports = raw.execute(
            "SELECT status FROM account_diagnosis_reports WHERE user_id=%s", (user_id,)
        ).fetchall()
        assert reports == ([("SUCCEEDED",)] if valid_profile else [])
        grants_after = raw.execute(
            "SELECT * FROM account_diagnosis_free_grants WHERE user_id=%s", (user_id,)
        ).fetchall()
        if valid_profile:
            assert len(grants_after) == 1
        else:
            assert grants_after == grants_before
        # 数据源平台成本独立计量；这里只核对客户诊断扣费，不把平台请求当作扣分。
        operations = raw.execute(
            "SELECT count(*) FROM billing_operations WHERE user_id=%s AND service=%s",
            (user_id, "account_diagnosis"),
        ).fetchone()[0]
        assert operations == int(paid and valid_profile)
        ledger_delta = raw.execute(
            "SELECT COALESCE(SUM(available_delta), 0) FROM wallet_transactions WHERE user_id=%s",
            (user_id,),
        ).fetchone()[0]
        assert ledger_delta == (-8 if paid and valid_profile else 0)


def test_xingtu_hit_upgrades_report_to_l2(client, route_state, monkeypatch) -> None:
    """星图命中：播放量写回作品、data_level 升 L2、l2 汇总落报告。"""
    _, user_id = account(client, "diag_l2")
    monkeypatch.setattr(
        "app.account_diagnosis.account_diagnosis_client_from_settings",
        lambda conn: _L2Client(),
    )

    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        _seed_tariff(raw)
        _seed_package_order(raw, user_id)
        _seed_wallet(raw, user_id, 50)
        device = current_device_id(conn, user_id)
        assert claim_free_quota(conn, owner_id=user_id, device_id=device, report_id="consumed-l2")

        result = create_diagnosis(
            conn,
            user_id=user_id,
            target=_target("sec-l2"),
            input_url="https://www.douyin.com/user/sec-l2",
        )

    assert result["status"] == "SUCCEEDED"
    assert result["dataLevel"] == "L2"
    report = result["report"]
    assert report is not None and report["l2"] is not None
    assert report["l2"]["source"] == "xingtu"
    assert report["l2"]["avgFinishRate"] == 32.5
    assert report["metrics"]["avg_play_count"] is not None
    works = {work["awemeId"]: work for work in report["works"]}
    assert works["aweme-0"]["playCount"] == 5000


def test_daily_limit_blocks_fourth_diagnosis_same_day(client, route_state, monkeypatch) -> None:
    _, user_id = account(client, "diag_daily")
    monkeypatch.setattr(
        "app.account_diagnosis.account_diagnosis_client_from_settings",
        lambda conn: _FakeClient(),
    )

    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        _seed_tariff(raw)
        _seed_package_order(raw, user_id)
        _seed_wallet(raw, user_id, 100)
        for _ in range(3):
            raw.execute(
                "INSERT INTO account_diagnosis_reports "
                "(id, user_id, wallet_owner_id, platform, sec_user_id, unique_id, input_url, "
                "status, is_free, created_at, completed_at) "
                "VALUES (%s, %s, %s, 'douyin', 'sec-daily', NULL, 'x', 'SUCCEEDED', 0, "
                "now(), now() - interval '48 hours')",
                (f"diag-seed-{uuid4().hex}", user_id, user_id),
            )
        # completed_at 回拨 48h 让 24h 缓存不命中，但 created_at 在今天——
        # 精确隔离「缓存命中」与「每日限额」两条规则。

        with pytest.raises(Exception) as excinfo:
            create_diagnosis(
                conn,
                user_id=user_id,
                target=_target("sec-daily"),
                input_url="https://www.douyin.com/user/sec-daily",
            )
        detail = getattr(excinfo.value, "detail", None)
        assert isinstance(detail, dict)
        assert detail["code"] == "ACCOUNT_DIAGNOSIS_DAILY_LIMIT"


def test_llm_narrative_replaces_rules_when_available(client, route_state, monkeypatch) -> None:
    _, user_id = account(client, "diag_llm")
    monkeypatch.setattr(
        "app.account_diagnosis.account_diagnosis_client_from_settings",
        lambda conn: _FakeClient(),
    )
    monkeypatch.setattr(
        "app.account_diagnosis.load_narrative_llm_config",
        lambda conn: ("https://api.deepseek.com", "key", "deepseek-chat"),
    )
    narrative = Mock(
        return_value={
            "summary": "LLM 解读：账号基本盘稳定。",
            "strengths": [],
            "weaknesses": [],
            "actions": [
                {
                    "title": "粉丝互动率",
                    "evidence": "低于腰部基准",
                    "suggestion": "结尾抛问题引导评论。",
                }
            ],
            "generatedBy": "llm",
        },
    )
    enrichment = Mock(return_value=None)
    monkeypatch.setattr("app.account_diagnosis.build_llm_narrative", narrative)
    monkeypatch.setattr("app.account_diagnosis.enrich_action_cards", enrichment)

    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        _seed_tariff(raw)

        result = create_diagnosis(
            conn,
            user_id=user_id,
            target=_target("sec-llm"),
            input_url="https://www.douyin.com/user/sec-llm",
        )

    assert result["narrative"]["generatedBy"] == "llm"
    assert result["narrative"]["summary"].startswith("LLM 解读")
    narrative.assert_called_once()
    enrichment.assert_called_once()


def test_llm_failure_falls_back_to_rules(client, route_state, monkeypatch) -> None:
    _, user_id = account(client, "diag_llm_fallback")
    monkeypatch.setattr(
        "app.account_diagnosis.account_diagnosis_client_from_settings",
        lambda conn: _FakeClient(),
    )
    monkeypatch.setattr(
        "app.account_diagnosis.load_narrative_llm_config",
        lambda conn: ("https://api.deepseek.com", "key", "deepseek-chat"),
    )
    narrative = Mock(return_value=None)
    enrichment = Mock(return_value=None)
    monkeypatch.setattr("app.account_diagnosis.build_llm_narrative", narrative)
    monkeypatch.setattr("app.account_diagnosis.enrich_action_cards", enrichment)

    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        _seed_tariff(raw)

        result = create_diagnosis(
            conn,
            user_id=user_id,
            target=_target("sec-fallback"),
            input_url="https://www.douyin.com/user/sec-fallback",
        )

    assert result["narrative"]["generatedBy"] == "rules"
    narrative.assert_called_once()
    enrichment.assert_called_once()


_V2_ACCOUNT = "AD01_CANONICAL_DOUYIN_0123456789"
_V2_URL = "https://www.douyin.com/user/" + _V2_ACCOUNT
_V2_MISSING = "ACCOUNT_DIAGNOSIS_DEEP_ANALYSIS_UNAVAILABLE"


@contextmanager
def _v2_tx(dsn):
    with psycopg.connect(dsn) as raw:
        yield BusinessConnection.postgres(raw)


def _v2_submit(conn, actor, key, *, input_text=_V2_URL, max_credits=8, options=None):
    return jobs.submit_task(
        conn,
        actor_id=actor,
        input_text=input_text,
        platform="douyin",
        idempotency_key=key,
        config_version=jobs.DEFAULT_CONFIG_VERSION,
        max_credits=max_credits,
        request_options=options,
    )


def _v2_seed_paid(conn, owner, *, credits=100):
    _seed_tariff(conn.raw)
    _seed_package_order(conn.raw, owner)
    _seed_wallet(conn.raw, owner, credits)
    assert claim_free_quota(conn, owner_id=owner, device_id=None, report_id="v1-used")


def _v2_balance(conn, owner):
    return tuple(
        conn.execute(
            "SELECT available_credits,reserved_credits FROM wallets WHERE user_id=%s", (owner,)
        ).fetchone()
    )


def _v2_effects(conn, owner):
    return (
        _v2_balance(conn, owner),
        [
            tuple(row)
            for row in conn.execute(
                "SELECT report_id FROM account_diagnosis_free_grants WHERE user_id=%s ORDER BY id",
                (owner,),
            ).fetchall()
        ],
        [
            tuple(row)
            for row in conn.execute(
                "SELECT id,state,charged_credits FROM billing_operations "
                "WHERE service='account_diagnosis' ORDER BY id"
            ).fetchall()
        ],
        [
            tuple(row)
            for row in conn.execute(
                "SELECT billing_operation_id,type FROM wallet_transactions "
                "WHERE user_id=%s ORDER BY id",
                (owner,),
            ).fetchall()
        ],
        conn.execute("SELECT count(*) FROM account_diagnosis_jobs").fetchone()[0],
        conn.execute("SELECT count(*) FROM account_diagnosis_job_reports").fetchone()[0],
    )


def _v2_publication(lease, *, complete=False):
    from test_account_diagnosis_report_writes_pg import _report_and_grants

    from app.account_diagnosis_contract import prepare_report_snapshot

    document, grants = _report_and_grants(
        lease, lease.report_id, complete=complete, canonical_account_id=_V2_ACCOUNT
    )
    return prepare_report_snapshot(document, grants)


def _invalid_publications(publication):
    report = publication.report

    def arbitrary_callback(**_binding):
        pytest.fail("不应调用未封装证据的任意回调")

    yield arbitrary_callback, "缺少可信"
    missing_modules = report.model_copy(deep=True)
    del missing_modules.__dict__["modules"]
    yield replace(publication, report=missing_modules), "modules"
    wrong_account = report.account.model_copy(update={"canonicalAccountId": "other"})
    yield (
        replace(publication, report=report.model_copy(update={"account": wrong_account})),
        ("账号|证据"),
    )
    wrong_config = report.model_copy(update={"configVersion": "stale-version"})
    yield replace(publication, report=wrong_config), "配置版本"
    yield replace(publication, grants=()), "授权采集"
    wrong_samples = report.legacyScore.model_copy(
        update={"sample_size": report.legacyScore.sample_size + 1}
    )
    yield (
        replace(publication, report=report.model_copy(update={"legacyScore": wrong_samples})),
        "样本数与采集阶段不一致",
    )

    if report.completeness == "complete":
        zero_coverage = report.coverage.model_copy(
            update=dict.fromkeys(report.coverage.model_dump(), 0)
        )
        comparison = report.modules.ownComparison
        assert comparison.data is not None
        empty_modules = report.modules.model_copy(
            update={
                "ownComparison": comparison.model_copy(
                    update={"data": comparison.data.model_copy(update={"high": [], "low": []})}
                ),
                "benchmarkAccounts": report.modules.benchmarkAccounts.model_copy(
                    update={"data": []}
                ),
                "referenceWorks": report.modules.referenceWorks.model_copy(update={"data": []}),
                "actionCards": report.modules.actionCards.model_copy(update={"data": []}),
            }
        )
        empty_core = report.model_copy(update={"coverage": zero_coverage, "modules": empty_modules})
        yield replace(publication, report=empty_core), "完整报告"


def _v2_acquire(conn, name="test-owner"):
    lease = jobs.acquire_task(conn, worker_id=name)
    assert lease is not None
    return lease


def _v2_phase(conn, lease, phase, processed=None):
    from test_account_diagnosis_report_writes_pg import REPORT_PHASE_SAMPLE_COUNTS

    if processed is None:
        processed = REPORT_PHASE_SAMPLE_COUNTS[phase]
    jobs.record_phase(conn, lease=lease, phase=phase, status="running", processed=0)
    jobs.record_phase(
        conn, lease=lease, phase=phase, status="succeeded", processed=processed, target=processed
    )


def _v2_ready(conn, lease):
    task = jobs.bind_canonical_account(
        conn,
        lease=lease,
        canonical_account_id=_V2_ACCOUNT,
    )
    assert task.status == "RUNNING"
    for phase in jobs.PHASES:
        _v2_phase(conn, lease, phase)


def _v2_error(exc, status, code):
    assert exc.value.status_code == status
    assert exc.value.detail["code"] == code


def _corrupt_serializer_output(monkeypatch):
    from app import account_diagnosis_contract as contract

    serialize = contract.serialize_report_snapshot

    def without_modules(*args, **kwargs):
        result = serialize(*args, **kwargs)
        del result["modules"]
        return result

    monkeypatch.setattr(contract, "serialize_report_snapshot", without_modules)


def _assert_snapshot_rejected(conn, lease, *, actor, publish, report, expected_available, match):
    before = _v2_effects(conn, lease.wallet_owner_id)
    task = jobs.get_task(conn, actor_id=actor, task_id=lease.task_id)
    assert task.report_available is expected_available
    old = (
        jobs.get_task_report(conn, actor_id=actor, report_id=task.report_id)
        if expected_available
        else None
    )
    with pytest.raises(ValueError, match=match):
        publish(conn, lease=lease, report=report)
    assert jobs.get_task(conn, actor_id=actor, task_id=lease.task_id) == task
    assert _v2_effects(conn, lease.wallet_owner_id) == before
    if old is not None:
        assert jobs.get_task_report(conn, actor_id=actor, report_id=task.report_id) == old


@pytest.mark.parametrize("replace_partial", [False, True], ids=["retained", "new-partial"])
def test_v2_report_binding_basic_write_pg(client, route_state, monkeypatch, replace_partial):
    from app.account_diagnosis_v2_routes import router

    monkeypatch.setenv(jobs.V2_ENABLED_ENV, "1")
    client.app.include_router(router)
    headers, actor = account(client, "ad01_basic_write")
    with _v2_tx(route_state) as conn:
        _seed_tariff(conn.raw)
        first = _v2_submit(conn, actor, "first", max_credits=0).task
        assert first.is_free and not first.report_available
        with pytest.raises(HTTPException) as exc:
            jobs.get_task_report(conn, actor_id=actor, report_id=first.report_id)
        _v2_error(exc, 404, "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND")
        lease = _v2_acquire(conn)
        _v2_phase(conn, lease, "snapshot", processed=2)

    with _v2_tx(route_state) as conn:
        basic = _v2_publication(lease)
        for invalid, error in _invalid_publications(basic):
            _assert_snapshot_rejected(
                conn,
                lease,
                actor=actor,
                publish=jobs.publish_basic_report,
                report=invalid,
                expected_available=False,
                match=error,
            )

        with monkeypatch.context() as corrupted:
            _corrupt_serializer_output(corrupted)
            _assert_snapshot_rejected(
                conn,
                lease,
                actor=actor,
                publish=jobs.publish_basic_report,
                report=basic,
                expected_available=False,
                match="modules",
            )

        result = jobs.publish_basic_report(conn, lease=lease, report=basic)
        assert result.report_available and result.report_id == first.report_id
        saved = jobs.get_task_report(conn, actor_id=actor, report_id=first.report_id)
        assert saved.version == 1 and saved.kind == "basic"
        assert jobs.publish_basic_report(conn, lease=lease, report=basic) == result
        assert _v2_effects(conn, actor)[-1] == 1

    url = f"/api/account-diagnosis/v2/reports/{first.report_id}"
    response = client.get(url, headers=headers)
    assert response.status_code == 200 and response.json()["snapshotVersion"] == 1

    partial = (
        replace(basic, report=basic.report.model_copy(update={"completeness": "partial"}))
        if replace_partial
        else None
    )
    with _v2_tx(route_state) as conn:
        terminal = jobs.finish_task(
            conn, lease=lease, status="PARTIAL", report=partial, error_code=_V2_MISSING
        )
        assert terminal.report_available and terminal.billed_credits == 0
        assert not free_quota_claimed(conn, actor)
        if not replace_partial:
            assert jobs.get_task_report(conn, actor_id=actor, report_id=first.report_id) == saved
    response = client.get(url, headers=headers)
    assert response.status_code == 200
    assert response.json()["snapshotVersion"] == (2 if replace_partial else 1)
    assert response.json()["report"]["completeness"] == (
        "partial" if replace_partial else "basic_only"
    )


def test_v2_report_binding_terminal_write_rollback_and_cache_pg(client, route_state, monkeypatch):
    from app.account_diagnosis_v2_routes import router

    monkeypatch.setenv(jobs.V2_ENABLED_ENV, "1")
    client.app.include_router(router)
    headers, actor = account(client, "ad01_terminal_write")
    with _v2_tx(route_state) as conn:
        _v2_seed_paid(conn, actor)
        first = _v2_submit(conn, actor, "paid").task
        repeated = _v2_submit(conn, actor, "paid")
        assert repeated.disposition == "idempotent" and repeated.task == first
        assert _v2_balance(conn, actor) == (92, 8)
        lease = _v2_acquire(conn)
        _v2_ready(conn, lease)
        jobs.publish_basic_report(conn, lease=lease, report=_v2_publication(lease))
        basic = jobs.get_task_report(conn, actor_id=actor, report_id=first.report_id)
        payload = _v2_publication(lease, complete=True)

    def publish(conn, *, lease, report):
        return jobs.finish_task(conn, lease=lease, status="SUCCEEDED", report=report)

    with _v2_tx(route_state) as conn:
        for invalid, error in _invalid_publications(payload):
            _assert_snapshot_rejected(
                conn,
                lease,
                actor=actor,
                publish=publish,
                report=invalid,
                expected_available=True,
                match=error,
            )

        with monkeypatch.context() as corrupted:
            _corrupt_serializer_output(corrupted)
            _assert_snapshot_rejected(
                conn,
                lease,
                actor=actor,
                publish=publish,
                report=payload,
                expected_available=True,
                match="modules",
            )

    with pytest.raises(RuntimeError, match="模拟终态事务崩溃"), _v2_tx(route_state) as conn:
        assert publish(conn, lease=lease, report=payload).billed_credits == 8
        raise RuntimeError("模拟终态事务崩溃")

    with _v2_tx(route_state) as conn:
        assert jobs.get_task_report(conn, actor_id=actor, report_id=first.report_id) == basic
        assert jobs.get_task(conn, actor_id=actor, task_id=first.id).status == "RUNNING"
        assert _v2_balance(conn, actor) == (92, 8)
        conn.execute("UPDATE billing_tariffs SET unit_credits=19 WHERE service='account_diagnosis'")
        result = publish(conn, lease=lease, report=payload)
        assert result.report_id == basic.report_id and result.billed_credits == 8
        assert publish(conn, lease=lease, report=payload) == result
        after = jobs.get_task_report(conn, actor_id=actor, report_id=first.report_id)
        assert after.version == 2 and after.snapshot_id != basic.snapshot_id
        cached = _v2_submit(conn, actor, "cached", input_text=_V2_URL + "?share=synthetic")
        assert cached.disposition == "cached" and cached.task == result
        assert _v2_submit(conn, actor, "cached").disposition == "idempotent"
        assert _v2_balance(conn, actor) == (92, 0)
        assert free_quota_claimed(conn, actor)
        assert _v2_effects(conn, actor)[-2:] == (1, 2)

    read = client.get(f"/api/account-diagnosis/v2/reports/{first.report_id}", headers=headers)
    assert read.status_code == 200 and read.json()["snapshotVersion"] == 2
    assert read.json()["report"]["completeness"] == "complete"
    assert read.json()["report"]["modules"]["actionCards"]["data"]


@pytest.mark.parametrize("late_free", [False, True], ids=["paid-hold", "free-hold"])
def test_v2_late_alias_reuses_immutable_source_pg(client, route_state, monkeypatch, late_free):
    monkeypatch.setenv(jobs.V2_ENABLED_ENV, "1")
    _, actor = account(client, "ad01_alias")
    _, other = account(client, "ad01_alias_other")
    with _v2_tx(route_state) as conn:
        _v2_seed_paid(conn, actor)
        source = _v2_submit(conn, actor, "source").task
        first_lease = _v2_acquire(conn)
        _v2_ready(conn, first_lease)
        jobs.finish_task(
            conn,
            lease=first_lease,
            status="SUCCEEDED",
            report=_v2_publication(first_lease, complete=True),
        )
        original = jobs.get_task_report(conn, actor_id=actor, report_id=source.report_id)
        if late_free:
            release_free_quota(conn, owner_id=actor, report_id="v1-used")
        late = _v2_submit(conn, actor, "late", input_text="new_alias").task
        assert late.report_id != source.report_id and not late.report_available
        assert late.is_free == late_free
        lease = _v2_acquire(conn)
        assert _v2_balance(conn, actor) == ((92, 0) if late_free else (84, 8))

    def bind(conn):
        return jobs.bind_canonical_account(
            conn, lease=lease, canonical_account_id=_V2_ACCOUNT, account_handle="new_alias"
        )

    with pytest.raises(RuntimeError, match="回滚缓存关联"), _v2_tx(route_state) as conn:
        assert bind(conn).report_available
        raise RuntimeError("回滚缓存关联")
    with _v2_tx(route_state) as conn:
        assert not jobs.get_task(conn, actor_id=actor, task_id=late.id).report_available
        assert _v2_balance(conn, actor) == ((92, 0) if late_free else (84, 8))
        assert free_quota_claimed(conn, actor)

    def concurrent_bind():
        with _v2_tx(route_state) as conn:
            return bind(conn)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: concurrent_bind(), range(2)))
    assert results[0] == results[1]
    assert results[0].status == "SUCCEEDED" and results[0].billed_credits == 0
    assert results[0].report_id == late.report_id
    with _v2_tx(route_state) as conn:
        alias = jobs.get_task_report(conn, actor_id=actor, report_id=late.report_id)
        assert (alias.snapshot_id, alias.source_task_id, alias.version, alias.report) == (
            original.snapshot_id,
            source.id,
            original.version,
            original.report,
        )
        assert alias.report_id == late.report_id and alias.task_id == late.id
        assert _v2_submit(conn, actor, "next", input_text="new_alias").task.id == source.id
        assert _v2_submit(conn, actor, "late", input_text="new_alias").task.id == late.id
        with pytest.raises(HTTPException) as exc:
            jobs.get_task_report(conn, actor_id=other, report_id=late.report_id)
        _v2_error(exc, 404, "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND")
        assert _v2_balance(conn, actor) == (92, 0)
        assert free_quota_claimed(conn, actor) is not late_free
        assert _v2_effects(conn, actor)[-2:] == (2, 1)
        if not late_free:
            released = conn.execute(
                "SELECT w.type FROM wallet_transactions w "
                "JOIN billing_operations b ON b.id=w.billing_operation_id "
                "WHERE b.source_id=%s ORDER BY w.type",
                (late.id,),
            ).fetchall()
            assert [row[0] for row in released] == ["RELEASE", "RESERVE"]


def test_v2_shared_wallet_permissions_real_membership_pg(client, route_state, monkeypatch):
    from test_sub_account_permissions import _create_sub, _set_permissions, _sub_session

    from app.customer_sub_account_routes import router as sub_router
    from app.usage_billing import resolve_wallet_owner

    monkeypatch.setenv(jobs.V2_ENABLED_ENV, "1")
    client.app.include_router(sub_router)
    headers, actor = account(client, "ad01_scope_master")
    sub_name = "ad01_scope_sub"
    created = _create_sub(
        client,
        headers,
        username=sub_name,
        permissions={
            "businesses": ["viral_data"],
            "allow_api_keys": False,
            "allow_publish_accounts": False,
        },
    )
    assert created.status_code == 201, created.text
    subordinate = created.json()["id"]
    _, signed_in = _sub_session(client, sub_name)
    assert signed_in["user_id"] == subordinate

    with _v2_tx(route_state) as conn:
        _v2_seed_paid(conn, actor)
        assert resolve_wallet_owner(conn, subordinate) == actor
        task = _v2_submit(conn, actor, "owner-secret-key").task
        lease = _v2_acquire(conn)
        _v2_phase(conn, lease, "snapshot")
        jobs.publish_basic_report(conn, lease=lease, report=_v2_publication(lease))

    def attempt(conn, operation):
        if operation == "read":
            return jobs.get_task(conn, actor_id=subordinate, task_id=task.id)
        if operation == "cancel":
            return jobs.cancel_task(conn, actor_id=subordinate, task_id=task.id)
        if operation == "report":
            return jobs.get_task_report(conn, actor_id=subordinate, report_id=task.report_id)
        return _v2_submit(conn, subordinate, "owner-secret-key")

    with _v2_tx(route_state) as conn:
        before = _v2_effects(conn, actor)
        for operation in ("read", "cancel", "report", "submit"):
            with pytest.raises(HTTPException) as exc:
                attempt(conn, operation)
            _v2_error(exc, 403, "SUB_ACCOUNT_FEATURE_DISABLED")
        assert _v2_effects(conn, actor) == before

    updated = _set_permissions(client, headers, subordinate, businesses=["account_diagnosis"])
    assert updated.status_code == 200, updated.text
    with _v2_tx(route_state) as conn:
        for operation in ("read", "cancel", "report", "submit"):
            with pytest.raises(HTTPException) as exc:
                attempt(conn, operation)
            _v2_error(
                exc,
                404,
                "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND"
                if operation == "report"
                else "ACCOUNT_DIAGNOSIS_TASK_NOT_FOUND",
            )
        assert _v2_effects(conn, actor) == before
        assert _v2_submit(conn, actor, "owner-secret-key").task.id == task.id
        assert jobs.cancel_task(conn, actor_id=actor, task_id=task.id).status == "CANCELED"
        assert _v2_balance(conn, actor) == (100, 0)
        assert jobs.cancel_task(conn, actor_id=actor, task_id=task.id).report_available


def test_v2_concurrent_submission_and_worker_claims_pg(client, route_state, monkeypatch):
    monkeypatch.setenv(jobs.V2_ENABLED_ENV, "1")
    actors = [account(client, f"ad01_parallel_{i}")[1] for i in range(5)]
    with _v2_tx(route_state) as conn:
        for actor in actors:
            _v2_seed_paid(conn, actor)
    admission_start = Barrier(9)

    def submit(index):
        actor = actors[max(index - 4, 0)]
        key = "repeat" if index in (0, 1) else f"parallel-{index}"
        with _v2_tx(route_state) as conn:
            admission_start.wait(timeout=10)
            return actor, _v2_submit(conn, actor, key)

    with ThreadPoolExecutor(max_workers=9) as pool:
        results = list(pool.map(submit, range(9)))
    first_payer = [s for actor, s in results if actor == actors[0]]
    assert len({s.task.id for s in first_payer}) == 1
    assert set(s.disposition for s in first_payer) == {"created", "in_flight", "idempotent"}
    claims_start = Barrier(5)
    hold_claim = Barrier(5)

    def claim(index):
        with _v2_tx(route_state) as conn:
            claims_start.wait(timeout=10)
            lease = _v2_acquire(conn, f"worker-{index}")
            # 所有工作线程持有已获得行锁，防止测试退化成按顺序领取。
            hold_claim.wait(timeout=10)
            return lease

    with ThreadPoolExecutor(max_workers=5) as pool:
        leases = list(pool.map(claim, range(5)))
    assert {lease.task_id for lease in leases} == {s.task.id for _, s in results}
    with _v2_tx(route_state) as conn:
        assert jobs.acquire_task(conn, worker_id="extra") is None
        for lease in leases:
            assert _v2_balance(conn, lease.wallet_owner_id) == (92, 8)
            jobs.finish_task(
                conn, lease=lease, status="FAILED", error_code="SYNTHETIC_SOURCE_FAILED"
            )
            assert _v2_balance(conn, lease.wallet_owner_id) == (100, 0)
        assert _v2_effects(conn, actors[0])[-2:] == (5, 0)


def test_v2_worker_real_basic_and_v1_compatibility_when_closed_pg(client, route_state, monkeypatch):
    from app import account_diagnosis_basic_worker as worker
    from app.generation_worker import run_pg_worker_once
    from app.storage import FakeStorageAdapter

    monkeypatch.setenv(jobs.V2_ENABLED_ENV, "1")
    _, actor = account(client, "ad01_background_paid")
    _, v1_actor = account(client, "ad01_closed_v1")
    source = _L2Client()
    monkeypatch.setattr(worker, "account_diagnosis_client_from_settings", lambda conn: source)
    monkeypatch.setattr(
        "app.account_diagnosis.account_diagnosis_client_from_settings", lambda conn: source
    )
    with _v2_tx(route_state) as conn:
        _v2_seed_paid(conn, actor)
        task = _v2_submit(conn, actor, "preserved").task
        assert _v2_balance(conn, actor) == (92, 8)
        with pytest.raises(HTTPException) as exc:
            create_diagnosis(
                conn, user_id=actor, target=_target("sec-v1-other"), input_url="synthetic"
            )
        _v2_error(exc, 409, "ACCOUNT_DIAGNOSIS_IN_PROGRESS")

    monkeypatch.setenv(jobs.V2_ENABLED_ENV, "0")
    with _v2_tx(route_state) as conn:
        assert not jobs.quote_task(conn, actor_id=actor).enabled
        assert _v2_submit(conn, actor, "preserved").task.id == task.id
        with pytest.raises(HTTPException) as exc:
            _v2_submit(conn, actor, "blocked")
        _v2_error(exc, 503, "ACCOUNT_DIAGNOSIS_V2_DISABLED")
    assert (
        run_pg_worker_once(
            worker_id="basic",
            storage=FakeStorageAdapter(provider="fake", bucket="ad01"),
            max_tasks=1,
        )
        == 1
    )
    assert not worker.run_diagnosis_job_once(lambda: _v2_tx(route_state), worker_id="idle")

    with _v2_tx(route_state) as conn:
        current = jobs.get_task(conn, actor_id=actor, task_id=task.id)
        assert current.status == "PARTIAL" and current.report_id == task.report_id
        assert current.report_available and current.billed_credits == 0
        assert current.phases[0].processed == len(_posts().posts)
        assert current.phases[0].processed == current.phases[0].target
        assert all(phase.status == "skipped" for phase in current.phases[1:])
        report = jobs.get_task_report(conn, actor_id=actor, report_id=task.report_id)
        assert report.report["dataLevel"] == "L2"
        assert report.report["missingReasons"] == [_V2_MISSING]
        assert _v2_balance(conn, actor) == (100, 0)
        assert (
            conn.execute(
                "SELECT count(*) FROM account_diagnosis_job_calls "
                "WHERE task_id=%s AND status='succeeded'",
                (task.id,),
            ).fetchone()[0]
            == 4
        )
        v1 = create_diagnosis(
            conn, user_id=v1_actor, target=_target("sec-v1-active"), input_url="test"
        )
        assert (
            v1["status"] == "SUCCEEDED"
            and v1["report"]["score"] == report.report["legacyScore"]["score"]
        )


@pytest.mark.parametrize(
    ("status", "reclaim"),
    [("SUCCEEDED", False), ("FAILED", False), ("CANCELED", False), ("SUCCEEDED", True)],
    ids=["success", "failure", "cancellation", "safe-reclaim"],
)
def test_v2_pinned_wallet_survives_actor_reassignment_pg(
    client,
    route_state,
    monkeypatch,
    status,
    reclaim,
):
    from test_sub_account_permissions import _create_sub

    from app.customer_sub_account_routes import router as sub_router

    monkeypatch.setenv(jobs.V2_ENABLED_ENV, "1")
    client.app.include_router(sub_router)
    owner_headers, original = account(client, "ad01_wallet_original")
    _, new = account(client, "ad01_wallet_new")
    created = _create_sub(client, owner_headers, username="ad01_wallet_employee")
    assert created.status_code == 201, created.text
    actor = created.json()["id"]
    with _v2_tx(route_state) as conn:
        _v2_seed_paid(conn, original)
        _seed_wallet(conn.raw, new, 80)
        task = _v2_submit(conn, actor, "pin-owner").task
        row = conn.execute(
            "SELECT wallet_owner_id,billing_operation_id FROM account_diagnosis_jobs WHERE id=%s",
            (task.id,),
        ).fetchone()
        operation_id = row["billing_operation_id"]
        assert row["wallet_owner_id"] == original and operation_id
        operation = conn.execute(
            "SELECT user_id,source_id,pricing_snapshot_json FROM billing_operations WHERE id=%s",
            (operation_id,),
        ).fetchone()
        assert operation["user_id"] == actor and operation["source_id"] == task.id
        assert (
            json.loads(operation["pricing_snapshot_json"])["reserved_wallet_owner_id"] == original
        )
        assert _v2_balance(conn, original) == (92, 8)
        old_lease = _v2_acquire(conn)
        _v2_ready(conn, old_lease)
        conn.execute("UPDATE users SET parent_user_id=%s WHERE id=%s", (new, actor))
        with pytest.raises(HTTPException) as exc:
            jobs.cancel_task(conn, actor_id=actor, task_id=task.id)
        _v2_error(exc, 404, "ACCOUNT_DIAGNOSIS_TASK_NOT_FOUND")
        if reclaim:
            conn.execute(
                "UPDATE account_diagnosis_jobs "
                "SET lease_until=clock_timestamp()-interval '1 second' WHERE id=%s",
                (task.id,),
            )

    with _v2_tx(route_state) as conn:
        lease = _v2_acquire(conn, "replacement") if reclaim else old_lease
        if reclaim:
            assert lease.token != old_lease.token
            with pytest.raises(jobs.LeaseLost):
                jobs.heartbeat_task(conn, lease=old_lease)
            assert (
                jobs.checkpoint_for(conn, lease=lease, phase="action_plan")[0].status == "succeeded"
            )

    def settle():
        with _v2_tx(route_state) as conn:
            payload = _v2_publication(lease, complete=True) if status == "SUCCEEDED" else None
            return jobs.finish_task(
                conn,
                lease=lease,
                status=status,
                report=payload,
                error_code=None if status == "SUCCEEDED" else "SYNTHETIC_INTERRUPTED",
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: settle(), range(2)))
    charge = 8 if status == "SUCCEEDED" else 0
    assert outcomes[0] == outcomes[1] and outcomes[0].billed_credits == charge
    with _v2_tx(route_state) as conn:
        assert _v2_balance(conn, original) == (100 - charge, 0)
        assert _v2_balance(conn, new) == (80, 0)
        assert free_quota_claimed(conn, original)
        assert not free_quota_claimed(conn, new)
        actual = conn.execute(
            "SELECT user_id,actor_user_id,type FROM wallet_transactions "
            "WHERE billing_operation_id=%s ORDER BY created_at,id",
            (operation_id,),
        ).fetchall()
        assert sorted(tuple(row) for row in actual) == sorted(
            [
                (original, actor, "RESERVE"),
                (original, actor, "SETTLE" if charge else "RELEASE"),
            ]
        )
        operation = conn.execute(
            "SELECT state,charged_credits FROM billing_operations WHERE id=%s", (operation_id,)
        ).fetchone()
        assert tuple(operation) == ("CANCELLED" if status == "CANCELED" else status, charge)


def test_v2_subprocess_crash_unknown_call_releases_original_wallet_pg(
    client,
    route_state,
    monkeypatch,
):
    from test_sub_account_permissions import _create_sub

    from app.customer_sub_account_routes import router as sub_router

    monkeypatch.setenv(jobs.V2_ENABLED_ENV, "1")
    client.app.include_router(sub_router)
    headers, original = account(client, "ad01_crash_master")
    _, new = account(client, "ad01_crash_new")
    created = _create_sub(client, headers, username="ad01_crash_employee")
    assert created.status_code == 201, created.text
    actor = created.json()["id"]
    with _v2_tx(route_state) as conn:
        _v2_seed_paid(conn, original)
        _seed_wallet(conn.raw, new, 80)
        task = _v2_submit(conn, actor, "crash").task

    # 子进程提交收据后立即退出，模拟上游可能已经收到请求、应用未保存结果。
    program = """
import os
import sys
import psycopg
from app import account_diagnosis_job as jobs
from app.db_portable import BusinessConnection
with psycopg.connect(sys.argv[1]) as raw:
    conn = BusinessConnection.postgres(raw)
    lease = jobs.acquire_task(conn, worker_id="process-crash")
    assert lease is not None
    jobs.record_phase(conn, lease=lease, phase="snapshot", status="running", processed=0)
    key = jobs.begin_external_operation(conn, lease=lease, phase="snapshot", sample_key="profile")
    assert key.status == "new"
print(key.key, flush=True)
os._exit(71)
"""
    child = subprocess.run(
        [sys.executable, "-c", program, route_state],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert child.returncode == 71, child.stderr
    operation_key = child.stdout.strip()
    with _v2_tx(route_state) as conn:
        call = conn.execute(
            "SELECT status FROM account_diagnosis_job_calls WHERE operation_key=%s",
            (operation_key,),
        ).fetchone()
        assert call[0] == "started"
        assert _v2_balance(conn, original) == (92, 8)
        conn.execute("UPDATE users SET parent_user_id=%s WHERE id=%s", (new, actor))
        conn.execute(
            "UPDATE account_diagnosis_jobs SET lease_until=clock_timestamp()-interval '1 second' "
            "WHERE id=%s",
            (task.id,),
        )
    monkeypatch.setenv(jobs.V2_ENABLED_ENV, "0")

    def recover():
        with _v2_tx(route_state) as conn:
            assert jobs.acquire_task(conn, worker_id="must-not-replay") is None
            return jobs.recover_tasks(conn)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: recover(), range(2))) == [0, 1]
    with _v2_tx(route_state) as conn:
        final = conn.execute(
            "SELECT status,error_code,billed_credits,billing_operation_id "
            "FROM account_diagnosis_jobs WHERE id=%s",
            (task.id,),
        ).fetchone()
        assert tuple(final)[:3] == ("FAILED", "ACCOUNT_DIAGNOSIS_EXTERNAL_UNCERTAIN", 0)
        receipt = conn.execute(
            "SELECT status,audit_ref FROM account_diagnosis_job_calls WHERE operation_key=%s",
            (operation_key,),
        ).fetchone()
        assert tuple(receipt) == ("uncertain", operation_key)
        assert _v2_balance(conn, original) == (100, 0)
        assert _v2_balance(conn, new) == (80, 0)
        ledger = conn.execute(
            "SELECT user_id,type FROM wallet_transactions "
            "WHERE billing_operation_id=%s ORDER BY type",
            (final["billing_operation_id"],),
        ).fetchall()
        assert [tuple(row) for row in ledger] == [(original, "RELEASE"), (original, "RESERVE")]
        assert free_quota_claimed(conn, original) and not free_quota_claimed(conn, new)


def test_v2_admission_refuses_bad_input_and_stale_quotes_and_daily_limit_pg(
    client,
    route_state,
    monkeypatch,
):
    monkeypatch.setenv(jobs.V2_ENABLED_ENV, "1")
    _, actor = account(client, "ad01_admission")
    with _v2_tx(route_state) as conn:
        _v2_seed_paid(conn, actor)
        before = _v2_effects(conn, actor)
        with pytest.raises(HTTPException) as exc:
            _v2_submit(conn, actor, "bad", input_text="https://example.com/user/not-douyin")
        _v2_error(exc, 422, "ACCOUNT_LINK_UNSUPPORTED_PLATFORM")
        with pytest.raises(HTTPException) as exc:
            _v2_submit(conn, actor, "malformed", input_text="https://[invalid/user/name")
        _v2_error(exc, 422, "ACCOUNT_DIAGNOSIS_INVALID_INPUT")
        with pytest.raises(HTTPException) as exc:
            _v2_submit(conn, actor, "low", max_credits=0)
        _v2_error(exc, 409, "ACCOUNT_DIAGNOSIS_QUOTE_CHANGED")
        assert _v2_effects(conn, actor) == before

    for i in range(3):
        with _v2_tx(route_state) as conn:
            task = _v2_submit(conn, actor, f"attempt-{i}").task
            with pytest.raises(HTTPException) as exc:
                _v2_submit(conn, actor, f"attempt-{i}", options={"mode": "other"})
            _v2_error(exc, 409, "ACCOUNT_DIAGNOSIS_IDEMPOTENCY_CONFLICT")
            assert jobs.cancel_task(conn, actor_id=actor, task_id=task.id).status == "CANCELED"

    with _v2_tx(route_state) as conn:
        with pytest.raises(HTTPException) as exc:
            _v2_submit(conn, actor, "limited")
        _v2_error(exc, 429, "ACCOUNT_DIAGNOSIS_DAILY_LIMIT")
        assert _v2_balance(conn, actor) == (100, 0)
        assert _v2_effects(conn, actor)[-2:] == (3, 0)


def test_v2_safe_external_checkpoint_budget_and_vendor_cost_pg(client, route_state, monkeypatch):
    from app.billing_meter import diagnosis_billing_context, meter_call

    monkeypatch.setenv(jobs.V2_ENABLED_ENV, "1")
    _, actor = account(client, "ad01_safe_checkpoint")
    with _v2_tx(route_state) as conn:
        _seed_tariff(conn.raw)
        task = _v2_submit(conn, actor, "checkpoint", max_credits=0).task
        lease = _v2_acquire(conn)
        jobs.record_phase(conn, lease=lease, phase="snapshot", status="running", processed=0)
        first = jobs.begin_external_operation(
            conn, lease=lease, phase="snapshot", sample_key="profile"
        )
        assert first.status == "new"
        assert (
            jobs.begin_external_operation(
                conn, lease=lease, phase="snapshot", sample_key="profile"
            ).status
            == "started"
        )

    with diagnosis_billing_context(first.key), meter_call("viral_data") as cost:
        cost.record_usage()

    with _v2_tx(route_state) as conn:
        checkpoint = {"sample": "synthetic"}
        completed = jobs.complete_external_operation(
            conn,
            lease=lease,
            key=first.key,
            status="succeeded",
            result=checkpoint,
            audit_ref=first.key,
        )
        assert (
            jobs.complete_external_operation(
                conn,
                lease=lease,
                key=first.key,
                status="succeeded",
                result=checkpoint,
                audit_ref=first.key,
            )
            == completed
        )
        jobs.record_phase(
            conn,
            lease=lease,
            phase="snapshot",
            status="running",
            processed=1,
            checkpoint=checkpoint,
        )
        conn.execute(
            "UPDATE account_diagnosis_jobs "
            "SET lease_until=clock_timestamp()-interval '1 second' WHERE id=%s",
            (task.id,),
        )

    with _v2_tx(route_state) as conn:
        resumed = _v2_acquire(conn, "after-checkpoint")
        assert resumed.token != lease.token
        assert jobs.checkpoint_for(conn, lease=resumed, phase="snapshot")[1] == checkpoint
        assert (
            jobs.begin_external_operation(
                conn, lease=resumed, phase="snapshot", sample_key="profile"
            )
            == completed
        )
        with pytest.raises(jobs.LeaseLost):
            jobs.complete_external_operation(
                conn, lease=lease, key=first.key, status="succeeded", result=checkpoint
            )
        for index in range(63):
            call = jobs.begin_external_operation(
                conn, lease=resumed, phase="snapshot", sample_key=f"sample:{index}"
            )
            jobs.complete_external_operation(conn, lease=resumed, key=call.key, status="failed")
        with pytest.raises(HTTPException) as exc:
            jobs.begin_external_operation(
                conn, lease=resumed, phase="snapshot", sample_key="overflow"
            )
        _v2_error(exc, 429, "ACCOUNT_DIAGNOSIS_BUDGET_EXHAUSTED")
        outcome = jobs.finish_task(
            conn, lease=resumed, status="FAILED", error_code="ACCOUNT_DIAGNOSIS_BUDGET_EXHAUSTED"
        )
        assert not outcome.report_available and not free_quota_claimed(conn, actor)
        costs = conn.execute(
            "SELECT user_id,state FROM billing_operations "
            "WHERE api_metadata->>'diagnosis_operation_key'=%s",
            (first.key,),
        ).fetchall()
        assert [tuple(row) for row in costs] == [(None, "SUCCEEDED")]
        assert (
            conn.execute(
                "SELECT count(*) FROM billing_operations WHERE service='account_diagnosis'"
            ).fetchone()[0]
            == 0
        )


def test_v2_free_success_consumes_original_grant_once_pg(client, route_state, monkeypatch):
    monkeypatch.setenv(jobs.V2_ENABLED_ENV, "1")
    _, actor = account(client, "ad01_free_delivered")
    with _v2_tx(route_state) as conn:
        _seed_tariff(conn.raw)
        task = _v2_submit(conn, actor, "free", max_credits=0).task
        assert task.is_free
        lease = _v2_acquire(conn)
        _v2_ready(conn, lease)
        report = _v2_publication(lease, complete=True)
        first = jobs.finish_task(conn, lease=lease, status="SUCCEEDED", report=report)
        assert first.status == "SUCCEEDED" and first.billed_credits == 0
        assert jobs.finish_task(conn, lease=lease, status="SUCCEEDED", report=report) == first
        grant = conn.execute(
            "SELECT report_id FROM account_diagnosis_free_grants WHERE user_id=%s", (actor,)
        ).fetchall()
        assert [row[0] for row in grant] == [task.report_id]
        other = _v2_submit(conn, actor, "cached", max_credits=0)
        assert other.disposition == "cached" and other.task.id == task.id
        assert (
            conn.execute(
                "SELECT count(*) FROM billing_operations WHERE service='account_diagnosis'"
            ).fetchone()[0]
            == 0
        )


def test_v2_does_not_wait_on_v1_long_transaction_pg(client, route_state, monkeypatch):
    monkeypatch.setenv(jobs.V2_ENABLED_ENV, "1")
    _, actor = account(client, "ad01_shared_lock")
    with _v2_tx(route_state) as conn:
        _seed_tariff(conn.raw)
    with _v2_tx(route_state) as v1, _v2_tx(route_state) as v2:
        v1.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"account_diagnosis:owner:{actor}",)
        )
        v2.execute("SET LOCAL statement_timeout = '500ms'")
        with pytest.raises(HTTPException) as exc:
            _v2_submit(v2, actor, "v2-while-v1", max_credits=0)
        _v2_error(exc, 409, "ACCOUNT_DIAGNOSIS_IN_PROGRESS")
        assert not free_quota_claimed(v2, actor)


_JOB_HEAD = "20261208T1200_diagnosis_profile_corrections"
_JOB_PRIOR = "20261205T1000_character_left_45_face_view"
_JOB_OLDER = "20261203T1100_replica_pipeline_list_indexes"
_JOB_TABLES = {
    "account_diagnosis_jobs",
    "account_diagnosis_job_calls",
    "account_diagnosis_job_reports",
    "account_diagnosis_job_phases",
    "account_diagnosis_job_requests",
}
_JOB_HEAD_TABLES = _JOB_TABLES | {"account_diagnosis_profile_corrections"}


def _schema_state(dsn):
    with psycopg.connect(dsn) as raw:
        versions = raw.execute("SELECT version_num FROM alembic_version").fetchall()
        assert len(versions) == 1
        tables = raw.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname='public' AND tablename=ANY(%s)",
            (list(_JOB_HEAD_TABLES),),
        ).fetchall()
        return versions[0][0], {row[0] for row in tables}


def _money_state(dsn, owner):
    with _v2_tx(dsn) as conn:
        return (
            _v2_balance(conn, owner),
            [
                tuple(row)
                for row in conn.execute(
                    "SELECT report_id FROM account_diagnosis_free_grants "
                    "WHERE user_id=%s ORDER BY id",
                    (owner,),
                ).fetchall()
            ],
            [
                tuple(row)
                for row in conn.execute(
                    "SELECT id,state,charged_credits FROM billing_operations "
                    "WHERE service='account_diagnosis' ORDER BY id"
                ).fetchall()
            ],
            [
                tuple(row)
                for row in conn.execute(
                    "SELECT billing_operation_id,type FROM wallet_transactions "
                    "WHERE user_id=%s ORDER BY created_at,id",
                    (owner,),
                ).fetchall()
            ],
        )


def _migration_user(client, route_state, monkeypatch, paid, username):
    monkeypatch.setenv(jobs.V2_ENABLED_ENV, "1")
    _, owner = account(client, username)
    with _v2_tx(route_state) as conn:
        if paid:
            _v2_seed_paid(conn, owner)
        else:
            _seed_tariff(conn.raw)
            _seed_wallet(conn.raw, owner, 100)
    return owner


@pytest.mark.parametrize("paid", [False, True], ids=["free", "paid"])
def test_v2_downgrade_race_migration_locks_before_admission_pg(
    client,
    route_state,
    monkeypatch,
    paid,
):
    from alembic import command, op
    from test_customer_registration import _alembic_config

    owner = _migration_user(client, route_state, monkeypatch, paid, "ad01_ddl_first")
    target_revision = _JOB_OLDER if paid else _JOB_PRIOR
    before = _money_state(route_state, owner)
    dropping = Event()
    writer_attempted = Event()
    drop_table = op.drop_table
    held_locks = set()

    def observe_first_drop(table_name, *args, **kwargs):
        if table_name == "account_diagnosis_job_calls":
            # 保留 Alembic 的真实连接与 DDL。仅暂停在首个 drop，让受理短事务竞争。
            held_locks.update(
                op.get_bind()
                .exec_driver_sql(
                    "SELECT c.relname FROM pg_locks l JOIN pg_class c ON l.relation=c.oid "
                    "WHERE l.pid=pg_backend_pid() AND l.granted AND l.mode='AccessExclusiveLock'"
                )
                .scalars()
            )
            dropping.set()
            assert writer_attempted.wait(timeout=10)
        return drop_table(table_name, *args, **kwargs)

    monkeypatch.setattr(op, "drop_table", observe_first_drop)
    denied = None
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            downgrade = pool.submit(
                command.downgrade, _alembic_config(route_state), target_revision
            )
            try:
                assert dropping.wait(timeout=10)
                with _v2_tx(route_state) as conn:
                    conn.execute("SET LOCAL lock_timeout='500ms'")
                    _v2_submit(conn, owner, "raced-admission", max_credits=8 if paid else 0)
            except psycopg.errors.LockNotAvailable as exc:
                denied = exc.sqlstate
            finally:
                writer_attempted.set()
            downgrade.result(timeout=10)
        dropped = _schema_state(route_state)
        money = _money_state(route_state, owner)
        print(
            f"DDL_FIRST paid={paid} writer_sqlstate={denied} "
            f"locked={sorted(held_locks & _JOB_TABLES)} "
            f"revision={dropped[0]} tables={sorted(dropped[1])} before={before} after={money}"
        )
        assert dropped == (target_revision, set())
        assert money == before
        assert denied == "55P03" and held_locks >= _JOB_TABLES
    finally:
        command.upgrade(_alembic_config(route_state), "head")

    restored = _schema_state(route_state)
    assert restored == (_JOB_HEAD, _JOB_HEAD_TABLES)
    with _v2_tx(route_state) as conn:
        task = _v2_submit(conn, owner, "raced-admission", max_credits=8 if paid else 0)
        assert task.disposition == "created" and task.task.is_free is not paid
        assert jobs.cancel_task(conn, actor_id=owner, task_id=task.task.id).status == "CANCELED"
    after = _money_state(route_state, owner)
    assert after[:2] == before[:2]
    if paid:
        assert len(after[2]) == 1 and after[2][0][1:] == ("CANCELLED", 0)
        assert sorted(kind for _, kind in after[3]) == ["RELEASE", "RESERVE"]
        assert {operation_id for operation_id, _ in after[3]} == {after[2][0][0]}
    else:
        assert after == before
    with _v2_tx(route_state) as conn:
        saved = jobs.get_task(conn, actor_id=owner, task_id=task.task.id)
        assert saved.status == "CANCELED" and saved.billed_credits == 0
    print(
        f"DDL_FIRST_RETRY paid={paid} revision={restored[0]} "
        f"tables={sorted(restored[1])} task={saved.status} closed={after}"
    )


@pytest.mark.parametrize("paid", [False, True], ids=["free", "paid"])
def test_v2_downgrade_race_writer_wins_without_losing_history_pg(
    client,
    route_state,
    monkeypatch,
    paid,
):
    from alembic import command, op
    from sqlalchemy.exc import DBAPIError
    from test_customer_registration import _alembic_config

    owner = _migration_user(client, route_state, monkeypatch, paid, "ad01_writer_first")
    seen_drops = []
    real_drop = op.drop_table

    def observe_drop(table_name, *args, **kwargs):
        seen_drops.append(table_name)
        return real_drop(table_name, *args, **kwargs)

    monkeypatch.setattr(op, "drop_table", observe_drop)
    monkeypatch.setenv("PGOPTIONS", "-c lock_timeout=1200ms")
    with _v2_tx(route_state) as conn:
        sql = []
        conn.set_trace_callback(sql.append)
        task = _v2_submit(conn, owner, "writer-holds-lock", max_credits=8 if paid else 0).task
        conn.set_trace_callback(None)
        task_read = next(
            index for index, query in enumerate(sql) if "FROM account_diagnosis_jobs" in query
        )
        free_attempt = next(
            index
            for index, query in enumerate(sql)
            if "INSERT INTO account_diagnosis_free_grants" in query
        )
        assert task_read < free_attempt
        if paid:
            reserve = next(
                index
                for index, query in enumerate(sql)
                if "UPDATE wallets SET available_credits=available_credits-" in query
            )
            assert free_attempt < reserve
        locks = {
            row[0]
            for row in conn.execute(
                "SELECT c.relname FROM pg_locks l JOIN pg_class c ON l.relation=c.oid "
                "WHERE l.pid=pg_backend_pid() AND l.granted AND l.mode='RowExclusiveLock'"
            ).fetchall()
        }
        assert (
            _JOB_TABLES - {"account_diagnosis_job_reports", "account_diagnosis_job_calls"} <= locks
        )
        assert _v2_balance(conn, owner) == ((92, 8) if paid else (100, 0))
        with pytest.raises(DBAPIError) as blocked:
            command.downgrade(_alembic_config(route_state), _JOB_PRIOR)
        early_sqlstate = blocked.value.orig.sqlstate
        assert early_sqlstate == "55P03"
        assert seen_drops == []
    reserved = _money_state(route_state, owner)
    assert reserved[1] == ([("v1-used",)] if paid else [(task.report_id,)])
    assert _schema_state(route_state) == (_JOB_HEAD, _JOB_HEAD_TABLES)
    with pytest.raises(DBAPIError, match="account diagnosis V2 history must be kept") as history:
        command.downgrade(_alembic_config(route_state), _JOB_PRIOR)
    assert history.value.orig.sqlstate == "P0001"
    assert _schema_state(route_state) == (_JOB_HEAD, _JOB_HEAD_TABLES)
    assert _money_state(route_state, owner) == reserved
    with _v2_tx(route_state) as conn:
        with psycopg.connect(route_state) as observer:
            row = observer.execute(
                "SELECT status,billing_operation_id FROM account_diagnosis_jobs WHERE id=%s",
                (task.id,),
            ).fetchone()
            assert row[0] == "QUEUED"
            operation_id = row[1]
            assert (operation_id is not None) is paid
            assert reserved[2] == ([(operation_id, "PENDING", 0)] if paid else [])
        assert jobs.cancel_task(conn, actor_id=owner, task_id=task.id).status == "CANCELED"
    closed = _money_state(route_state, owner)
    assert closed[0] == (100, 0)
    assert closed[1] == ([("v1-used",)] if paid else [])
    assert closed[2] == ([(operation_id, "CANCELLED", 0)] if paid else [])
    assert closed[3] == ([(operation_id, "RESERVE"), (operation_id, "RELEASE")] if paid else [])
    with pytest.raises(DBAPIError, match="account diagnosis V2 history must be kept"):
        command.downgrade(_alembic_config(route_state), _JOB_OLDER)
    preserved = _schema_state(route_state)
    assert preserved == (_JOB_HEAD, _JOB_HEAD_TABLES)
    assert _money_state(route_state, owner) == closed
    with _v2_tx(route_state) as conn:
        saved = jobs.get_task(conn, actor_id=owner, task_id=task.id)
        assert saved.status == "CANCELED" and saved.billed_credits == 0
    print(
        f"WRITER_FIRST paid={paid} early_sqlstate={early_sqlstate} "
        f"history_sqlstate={history.value.orig.sqlstate} locks={sorted(locks & _JOB_TABLES)} "
        f"revision={preserved[0]} tables={sorted(preserved[1])} task={saved.status} "
        f"reserved={reserved} closed={closed}"
    )
