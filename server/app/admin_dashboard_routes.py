"""Read-only dashboard; financial totals share the itemized reporting facts."""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, cast

from fastapi import APIRouter, HTTPException

from app import failure_rate_alerts
from app.admin_auth_routes import AdminReader
from app.admin_cash_evidence import CASH_ORDER_ELIGIBLE, NONCASH_ADJUSTMENT, OFFLINE_CASH_EVIDENCE
from app.admin_customer_metrics import utc_text_timestamp
from app.admin_worker_observation_routes import queue_attention_count
from app.billing_catalog import SERVICES, unconfigured_cost_services
from app.billing_reports import date_bounds, statistics
from app.db_pg import pg_transaction
from app.db_portable import BusinessConnection
from app.viral_content_state import managed_source_sql, prepare_failed_sql

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/control", tags=["admin-dashboard"])

# 上海日界表达式：timestamptz → 上海挂钟日期文本
_SHANGHAI_DATE = "(%s AT TIME ZONE 'Asia/Shanghai')::date"


def _one(conn: Any, sql: str) -> Any:
    """单值聚合查询：fetchone 保证非空（聚合无 GROUP BY 恒返一行）。"""
    row = conn.execute(sql).fetchone()
    assert row is not None
    return row[0]


def _day_expr(column: str) -> str:
    return _SHANGHAI_DATE % utc_text_timestamp(column)


def _timestamptz_day_expr(column: str) -> str:
    return _SHANGHAI_DATE % column


def _number_or_none(value: Any) -> float | None:
    # Keep the dashboard's numeric JSON contract; all accounting happens in Decimal upstream.
    return float(value) if value is not None else None


@router.get("/dashboard/summary")
def dashboard_summary(_actor: AdminReader) -> dict[str, Any]:
    with pg_transaction(isolation="REPEATABLE READ") as conn:
        today = _one(conn, "SELECT (now() AT TIME ZONE 'Asia/Shanghai')::date")
        business = BusinessConnection.postgres(conn)
        economics = statistics(business, start=today - timedelta(days=6), end=today)
        financial_by_day = {item["period"]: item for item in economics["periods"]}
        today_financial = financial_by_day.get(today.isoformat(), {})
        # 今日和趋势共用同一批任务。待办保留原来的时间下界，趋势只显示七个自然日。
        trend_rows = conn.execute(
            f"""
            WITH tasks AS (
                SELECT {_timestamptz_day_expr("created_at_utc")} AS day,
                       status='SUCCEEDED' AND archive_status IN ('ARCHIVED','DIRECT') AS succeeded,
                       status='FAILED' AS failed
                FROM generation_tasks
                WHERE created_at_utc >= (%s::date - 6)::timestamp AT TIME ZONE 'Asia/Shanghai'
                UNION ALL
                SELECT {_day_expr("created_at")}, status='SUCCEEDED', status='FAILED'
                FROM oral_tasks WHERE {_day_expr("created_at")} >= %s::date - 6
            ), daily AS (
                SELECT day, count(*) AS total, count(*) FILTER (WHERE succeeded) AS succeeded,
                       count(*) FILTER (WHERE failed) AS failed
                FROM tasks GROUP BY day
            )
            SELECT days.day, COALESCE(d.succeeded,0), COALESCE(d.failed,0), COALESCE(d.total,0),
                   (SELECT COALESCE(sum(failed),0) FROM daily)
            FROM (SELECT %s::date - n AS day FROM generate_series(0,6) n) days
            LEFT JOIN daily d USING(day) ORDER BY days.day
            """,
            (today, today, today),
        ).fetchall()
        generation_count = int(trend_rows[-1][3])
        succeeded = int(trend_rows[-1][1])
        failed_tasks_7d = int(trend_rows[-1][4])
        active_customers = int(
            _one(
                conn,
                """
                SELECT count(*) FROM users
                WHERE role = 'customer' AND is_active = 1
                """,
            )
        )
        recharge = conn.execute(
            f"""
            SELECT COALESCE(sum(amount_fen),0), count(*) FROM recharge_orders
            WHERE status='PAID' AND paid_at IS NOT NULL AND {_day_expr("paid_at")}=%s
            """,
            (today,),
        ).fetchone()
        assert recharge is not None
        # 拆解独立于视频和口播。先统计全部失败，再截取最多三组原因。
        failures = conn.execute(
            f"""
            SELECT error_code, failure_phase, upstream_diagnostic_json ->> 'reason' AS reason,
                   count(*) AS total, sum(count(*)) OVER ()
            FROM analysis_tasks
            WHERE status='FAILED' AND {_day_expr("created_at")} >= %s::date - 6
            GROUP BY 1, 2, 3 ORDER BY total DESC, error_code ASC, failure_phase ASC LIMIT 3
            """,
            (today,),
        ).fetchall()
        analysis_failures_7d = int(failures[0][4]) if failures else 0
        analysis_failure_reasons = [
            {"error_code": row[0], "failure_phase": row[1], "reason": row[2], "count": int(row[3])}
            for row in failures
        ]
        buckets = failure_rate_alerts.reconciliation_bucket_counts(business)
        unconfigured_rates = len(unconfigured_cost_services(business))
        # 全局待办（整改 T11）：每项计数与跳转后清单同口径，点进去条数一致。
        open_tickets = int(
            _one(
                conn,
                "SELECT count(*) FROM support_tickets WHERE status IN ('open', 'processing')",
            )
        )
        pending_orders = int(
            _one(conn, "SELECT count(*) FROM recharge_orders WHERE status = 'PENDING'")
        )
        queue_attention = queue_attention_count(conn)
        frozen_billing_reviews = int(
            _one(
                conn,
                "SELECT count(*) FROM billing_reconciliation_items WHERE state='ESCALATED'",
            )
        )
        content_prepare_failed = int(
            _one(
                conn,
                f"""
                SELECT count(*) FROM viral_videos v
                WHERE v.deleted_at IS NULL
                  AND v.platform IN ('douyin', 'wechat_channels')
                  AND {managed_source_sql()}
                  AND {prepare_failed_sql()}
                """,
            )
        )
        # 告警和待办必须看到同一份账。保存点让告警查询失败时仍能返回其他统计。
        try:
            with conn.transaction():
                alerts = failure_rate_alerts.build_alerts_overview(
                    business, buckets=buckets, unconfigured=unconfigured_rates
                )
                active_alerts = len(alerts.items)
        except Exception:
            logger.warning("看板告警聚合失败，告警数暂不可用", exc_info=True)
            active_alerts = None

    trend = [
        {
            "day": str(row[0]),
            "succeeded": int(row[1]),
            "failed": int(row[2]),
            "cost_fen": _number_or_none(financial_by_day.get(str(row[0]), {}).get("cost_fen", 0)),
            "legacy_cost_records": financial_by_day.get(str(row[0]), {}).get(
                "legacy_cost_count", 0
            ),
        }
        for row in trend_rows
    ]
    margin = today_financial.get("profit_margin")
    return {
        "today": {
            "generation_count": generation_count,
            "succeeded": succeeded,
            "success_rate_pct": (
                None if generation_count == 0 else round(succeeded / generation_count * 100, 1)
            ),
            "output_seconds": float(today_financial.get("video_seconds", 0)),
            "cost_fen": _number_or_none(today_financial.get("cost_fen", 0)),
            "revenue_fen": _number_or_none(today_financial.get("revenue_fen", 0)),
            "gross_fen": _number_or_none(today_financial.get("profit_fen", 0)),
            "margin_pct": None if margin is None else float(round(margin * 100, 1)),
            "pending_operations": today_financial.get("pending_count", 0),
            "unknown_revenue_operations": today_financial.get("unknown_revenue_count", 0),
            "legacy_cost_records": today_financial.get("legacy_cost_count", 0),
            "legacy_settlements": today_financial.get("legacy_settlement_count", 0),
            "active_customers": active_customers,
            "recharge_fen": int(recharge[0]),
            "recharge_orders": int(recharge[1]),
        },
        "trend": trend,
        "todos": {
            "failed_tasks_7d": failed_tasks_7d,
            "analysis_failures_7d": analysis_failures_7d,
            "analysis_failure_reasons": analysis_failure_reasons,
            "reconciliation_problems": sum(buckets.values()),
            "unconfigured_rates": unconfigured_rates,
            "unknown_cost_records": today_financial.get("unknown_cost_count", 0),
            "open_tickets": open_tickets,
            "pending_orders": pending_orders,
            "queue_attention": queue_attention,
            "frozen_billing_reviews": frozen_billing_reviews,
            "content_prepare_failed": content_prepare_failed,
            "active_alerts": active_alerts,
        },
    }


# ---------------------------------------------------------------------------
# 经营看板（方案 P1）：给老板的一屏结论。充值与消耗两条收入口径严格分开；
# 成本只累计已有证据的金额，缺证据只计条数，绝不冒充零成本。
# ---------------------------------------------------------------------------

# 自定义区间上限：看板聚合按日/按客户展开，放开到无限区间会把全表扫进内存。
_MAX_OVERVIEW_RANGE_DAYS = 366


def _recharge_metrics(conn: Any, *, lower: Any, upper: Any) -> dict[str, int]:
    """充值实收与付费客户数（含线下开通：它同样落 PAID 的 recharge_orders）。

    新增付费 = 全历史首笔实付落在本区间的客户，所以子查询不能只看区间内行。
    """
    row = conn.execute(
        f"""
        WITH paid AS (
            SELECT user_id, amount_fen,
                   {utc_text_timestamp("paid_at")} AS paid_utc
            FROM recharge_orders ro
            WHERE status = 'PAID' AND paid_at IS NOT NULL AND amount_fen > 0
              AND {CASH_ORDER_ELIGIBLE}
        )
        SELECT COALESCE(SUM(amount_fen), 0) AS recharge_fen,
               COUNT(DISTINCT user_id) AS paying_customers,
               COUNT(DISTINCT user_id) FILTER (
                   WHERE user_id IN (
                       SELECT user_id FROM paid
                       GROUP BY user_id
                       HAVING MIN(paid_utc) >= %s AND MIN(paid_utc) < %s
                   )
               ) AS new_paying_customers
        FROM paid
        WHERE paid_utc >= %s AND paid_utc < %s
        """,
        (lower, upper, lower, upper),
    ).fetchone()
    assert row is not None
    return {
        "recharge_fen": int(row["recharge_fen"] or 0),
        "paying_customers": int(row["paying_customers"] or 0),
        "new_paying_customers": int(row["new_paying_customers"] or 0),
    }


def _known_amounts(item: dict[str, Any]) -> dict[str, Any]:
    # 卡片与科目展示已有证据的金额，对账缺口另列；趋势则保留报表的空值。
    return {
        "revenue_fen": float(item["known_revenue_fen"] or 0),
        "cost_fen": float(item["known_cost_fen"] or 0),
        "unknown_cost_count": item["unknown_cost_count"],
        "unknown_revenue_count": item["unknown_revenue_count"],
        "pending_count": item["pending_count"],
    }


def _overview_totals(item: dict[str, Any]) -> dict[str, Any]:
    margin = item["profit_margin"]
    return {
        **_known_amounts(item),
        "legacy_cost_count": item["legacy_cost_count"],
        "legacy_settlement_count": item["legacy_settlement_count"],
        "gross_fen": _number_or_none(item["profit_fen"]),
        "margin_pct": (
            float(margin * 100) if margin is not None and item["known_revenue_fen"] > 0 else None
        ),
    }


def _trend_amounts(item: dict[str, Any]) -> dict[str, Any]:
    margin = item["profit_margin"]
    return {
        "revenue_fen": _number_or_none(item["revenue_fen"]),
        "cost_fen": _number_or_none(item["cost_fen"]),
        "known_revenue_fen": _number_or_none(item["known_revenue_fen"]),
        "known_cost_fen": _number_or_none(item["known_cost_fen"]),
        "margin_pct": float(margin * 100) if margin is not None else None,
    }


def _top_customers(conn: Any, *, lower: Any, upper: Any, limit: int = 10) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT f.user_id, u.username,
               COALESCE(NULLIF(u.display_name, ''), u.username) AS display_name,
               COALESCE(SUM(f.effective_revenue_fen), 0) AS revenue_fen
        FROM billing_effective_operations f JOIN users u ON u.id = f.user_id
        WHERE COALESCE(f.completed_at,f.created_at) >= %s
          AND COALESCE(f.completed_at,f.created_at) < %s
        GROUP BY f.user_id, u.username, u.display_name
        ORDER BY COALESCE(SUM(f.effective_revenue_fen), 0) DESC, f.user_id
        LIMIT %s
        """,
        (lower, upper, limit),
    ).fetchall()
    return [
        {
            "user_id": row["user_id"],
            "username": row["username"],
            "display_name": row["display_name"],
            "revenue_fen": float(row["revenue_fen"] or 0),
        }
        for row in rows
    ]


def _points_per_yuan(conn: Any) -> int | None:
    """积分兑换比例（1 元 = N 积分）；未配置时返回 None，折算金额不猜。"""
    pricing_row = conn.execute(
        "SELECT config_json FROM customer_credit_pricing WHERE id = 1"
    ).fetchone()
    if pricing_row is None or not pricing_row["config_json"]:
        return None
    try:
        config = json.loads(str(pricing_row["config_json"]))
    except (TypeError, ValueError):
        return None
    if isinstance(config, dict):
        raw = config.get("points_per_yuan")
        if isinstance(raw, int) and raw > 0:
            return raw
    return None


def _customer_wallet_totals(conn: Any) -> tuple[int, int]:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(w.available_credits), 0) AS available_credits,
               COALESCE(SUM(w.reserved_credits), 0) AS reserved_credits
        FROM wallets w JOIN users u ON u.id = w.user_id
        WHERE u.role = 'customer'
        """
    ).fetchone()
    assert row is not None
    return int(row["available_credits"] or 0), int(row["reserved_credits"] or 0)


def _prepaid_snapshot(conn: Any, *, since: Any) -> tuple[int, int | None, int, int | None]:
    """预收积分余额：当前快照 + 用流水回放出的上一区间末快照。

    余额是时点数，环比必须回到上一区间末那一刻：钱包当前值减去
    ``since`` 之后的全部流水增量，等价于账本在 ``since`` 的重放。
    折合金额依赖积分兑换比例；比例未配置时只给积分数，不猜金额。
    """
    current = conn.execute(
        """
        SELECT COALESCE(SUM(w.available_credits), 0) AS available_credits,
               COALESCE(SUM(w.reserved_credits), 0) AS reserved_credits
        FROM wallets w JOIN users u ON u.id = w.user_id
        WHERE u.role = 'customer'
        """
    ).fetchone()
    assert current is not None
    deltas = conn.execute(
        f"""
        SELECT COALESCE(SUM(t.available_delta), 0) AS available_delta,
               COALESCE(SUM(t.reserved_delta), 0) AS reserved_delta
        FROM wallet_transactions t JOIN users u ON u.id = t.user_id
        WHERE u.role = 'customer'
          AND {utc_text_timestamp("t.created_at")} >= %s
        """,
        (since,),
    ).fetchone()
    assert deltas is not None
    cur_available = int(current["available_credits"] or 0)
    cur_reserved = int(current["reserved_credits"] or 0)
    prev_available = cur_available - int(deltas["available_delta"] or 0)
    prev_reserved = cur_reserved - int(deltas["reserved_delta"] or 0)

    points_per_yuan = _points_per_yuan(conn)

    def _fen(credits: int) -> int | None:
        if points_per_yuan is None:
            return None
        return int(
            (Decimal(credits) * 100 / Decimal(points_per_yuan)).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )

    return (
        cur_available + cur_reserved,
        _fen(cur_available + cur_reserved),
        prev_available + prev_reserved,
        _fen(prev_available + prev_reserved),
    )


@router.get("/business/overview")
def business_overview(start: date, end: date, _actor: AdminReader) -> dict[str, Any]:
    if (end - start).days >= _MAX_OVERVIEW_RANGE_DAYS:
        raise HTTPException(422, detail="经营看板单次最多查询 366 天")
    lower, upper = date_bounds(start, end)
    length = (end - start).days + 1
    prev_start = start - timedelta(days=length)
    prev_end = start - timedelta(days=1)
    prev_lower, prev_upper = date_bounds(prev_start, prev_end)
    with pg_transaction(isolation="REPEATABLE READ") as conn:
        # 裸连接的行是元组；命名行访问必须统一走 BusinessConnection 包装，
        # 不能依赖「池里某条连接恰好被之前的请求改过 row factory」。
        business_conn = BusinessConnection.postgres(conn)
        cur_recharge = _recharge_metrics(business_conn, lower=lower, upper=upper)
        prev_recharge = _recharge_metrics(business_conn, lower=prev_lower, upper=prev_upper)
        top_customers = _top_customers(business_conn, lower=lower, upper=upper)
        prepaid_credits, prepaid_fen, prev_prepaid_credits, prev_prepaid_fen = _prepaid_snapshot(
            business_conn, since=prev_upper
        )
        economics = statistics(business_conn, start=start, end=end, include_services=True)
        prev_economics = statistics(business_conn, start=prev_start, end=prev_end, grain="day")
        # ADM-16 月度趋势：无论当前查什么区间，始终附带近 6 个自然月（含当月）
        # 的按月汇总，看板不再只有"今日 + 近 7 日"两个时间维度。
        month_end = (datetime.now(UTC) + timedelta(hours=8)).date()
        year, month_index = divmod(month_end.year * 12 + month_end.month - 6, 12)
        month_span_start = date(year, month_index + 1, 1)
        monthly_economics = statistics(
            business_conn, start=month_span_start, end=month_end, grain="month"
        )

    modules = []
    for item in economics["services"]:
        service = item["service"]
        known = SERVICES.get(service)
        modules.append(
            {
                "service": service,
                "label": known.name if known else service,
                **_known_amounts(item),
            }
        )
    daily = [
        {
            "day": item["period"],
            **_trend_amounts(item),
            "unknown_cost_count": item["unknown_cost_count"],
            "unknown_revenue_count": item["unknown_revenue_count"],
            "pending_count": item["pending_count"],
            "legacy_cost_count": item["legacy_cost_count"],
            "legacy_settlement_count": item["legacy_settlement_count"],
        }
        for item in economics["periods"]
    ]
    monthly = [
        {"month": item["period"], **_trend_amounts(item)} for item in monthly_economics["periods"]
    ]
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "prev_start": prev_start.isoformat(),
        "prev_end": prev_end.isoformat(),
        "monthly": monthly,
        "metrics": {
            **cur_recharge,
            **_overview_totals(economics["totals"]),
            "prepaid_credits": prepaid_credits,
            "prepaid_fen": prepaid_fen,
        },
        "prev": {
            **prev_recharge,
            **_overview_totals(prev_economics["totals"]),
            "prepaid_credits": prev_prepaid_credits,
            "prepaid_fen": prev_prepaid_fen,
        },
        "daily": daily,
        "modules": modules,
        "top_customers": top_customers,
    }


# ---------------------------------------------------------------------------
# 资金概览（方案 P1 资金中心）：财务在一个入口看钱的进出。
# ---------------------------------------------------------------------------
_FUND_CHANNEL_LABELS = ("zpay", "wechat_native", "admin_adjustment")


@router.get("/funds/summary")
def funds_summary(start: date, end: date, _actor: AdminReader) -> dict[str, Any]:
    lower, upper = date_bounds(start, end)
    with pg_transaction(isolation="REPEATABLE READ") as conn:
        # 命名行访问统一走 BusinessConnection 包装（见 business_overview 注释）。
        business_conn = BusinessConnection.postgres(conn)
        rows = business_conn.execute(
            f"""
            SELECT provider, CASE WHEN {OFFLINE_CASH_EVIDENCE} THEN 'offline'
              ELSE payment_method END AS payment_method, COUNT(*) AS orders,
                   COALESCE(SUM(amount_fen), 0) AS amount_fen
            FROM recharge_orders ro
            WHERE status = 'PAID' AND paid_at IS NOT NULL AND amount_fen > 0
              AND {CASH_ORDER_ELIGIBLE}
              AND {utc_text_timestamp("paid_at")} >= %s
              AND {utc_text_timestamp("paid_at")} < %s
            GROUP BY provider, 2
            """,
            (lower, upper),
        ).fetchall()
        free_row = business_conn.execute(
            f"""
            SELECT COALESCE(SUM(credits), 0)
            FROM recharge_orders ro
            WHERE status = 'PAID' AND provider = 'admin_adjustment'
              AND (amount_fen = 0 OR {NONCASH_ADJUSTMENT})
              AND {utc_text_timestamp("paid_at")} >= %s
              AND {utc_text_timestamp("paid_at")} < %s
            """,
            (lower, upper),
        ).fetchone()
        assert free_row is not None
        unverified = business_conn.execute(
            f"""SELECT COUNT(*), COALESCE(SUM(amount_fen),0) FROM recharge_orders ro
            WHERE provider='admin_adjustment' AND status='PAID' AND amount_fen>0
              AND NOT ({CASH_ORDER_ELIGIBLE}) AND NOT ({NONCASH_ADJUSTMENT})
              AND {utc_text_timestamp("paid_at")} >=%s
              AND {utc_text_timestamp("paid_at")} <%s""",
            (lower, upper),
        ).fetchone()
        refund_row = business_conn.execute(
            f"""
            SELECT COALESCE(SUM(-t.available_delta), 0)
            FROM wallet_transactions t JOIN users u ON u.id = t.user_id
            WHERE u.role = 'customer' AND t.type = 'REFUND'
              AND {utc_text_timestamp("t.created_at")} >= %s
              AND {utc_text_timestamp("t.created_at")} < %s
            """,
            (lower, upper),
        ).fetchone()
        assert refund_row is not None
        available_credits, reserved_credits = _customer_wallet_totals(business_conn)
        points_per_yuan = _points_per_yuan(business_conn)
        problems = sum(failure_rate_alerts.reconciliation_bucket_counts(business_conn).values())

    def _fen(credits: int) -> int | None:
        if points_per_yuan is None:
            return None
        return int(
            (Decimal(credits) * 100 / Decimal(points_per_yuan)).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )

    physical_channels: list[dict[str, Any]] = [
        {
            "provider": str(item["provider"]),
            "method": (
                item["payment_method"]
                if item["payment_method"] in {"alipay", "wxpay", "offline"}
                else "unknown"
            ),
            "orders": int(item["orders"]),
            "amount_fen": int(item["amount_fen"]),
        }
        for item in (cast(dict[str, Any], dict(row)) for row in rows)
    ]
    # 通道承担多种支付方式；只使用支付核验后持久化的实际 payment_method，缺失即未知。
    method_totals: dict[str, dict[str, Any]] = {}
    provider_totals: dict[str, dict[str, Any]] = {}
    for item in physical_channels:
        for key, field, target in (
            (item["method"], "method", method_totals),
            (item["provider"], "provider", provider_totals),
        ):
            group = target.setdefault(key, {field: key, "orders": 0, "amount_fen": 0})
            group["orders"] += item["orders"]
            group["amount_fen"] += item["amount_fen"]
    by_channel = list(provider_totals.values())
    by_method = sorted(method_totals.values(), key=lambda item: item["method"])
    recharge_fen = sum(item["amount_fen"] for item in by_method)
    # 线下收款 = 管理员代开的已收款套餐（金额 > 0）；金额为 0 的同渠道行是赠送。
    offline_fen = sum(item["amount_fen"] for item in by_method if item["method"] == "offline")
    grant_credits = int(free_row[0] or 0)
    refund_credits = int(refund_row[0] or 0)
    refund_fen = _fen(refund_credits)
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "recharge_fen": recharge_fen,
        "orders": sum(item["orders"] for item in by_channel),
        "offline_fen": offline_fen,
        "grant_credits": grant_credits,
        "refund_credits": refund_credits,
        "refund_fen": refund_fen,
        # 净收入 = 充值实收 − 退款扣减；兑换比例未配置时退款只有积分数。
        "net_fen": None if refund_fen is None else recharge_fen - refund_fen,
        "by_channel": by_channel,
        "by_method": by_method,
        "unverified_manual_orders": int(unverified[0]) if unverified else 0,
        "unverified_manual_fen": int(unverified[1]) if unverified else 0,
        "prepaid_credits": available_credits + reserved_credits,
        "prepaid_fen": _fen(available_credits + reserved_credits),
        "reconciliation_problems": problems,
    }
