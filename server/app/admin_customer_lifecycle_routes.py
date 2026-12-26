"""M3 客户运营 v2（ADM-10）：生命周期分层与健康分（只读聚合）。

规则（口径随响应下发，前端展示同文案）：

- **生命周期**：new = 注册 14 天内；active = 30 天内有任务或消费；dormant =
  30–90 天无活动；churned = 超过 90 天无活动。停用账号不参与分层。
- **健康分**（0–100，越高越健康）：近 30 天有成功任务 +40；余额高于低余额阈值
  （默认 100 积分，够一次最低消耗）+30；近 7 天无失败 +20；近 30 天有充值 +10。
  低于预警线（默认 40）= 需要运营介入的信号组合。

数据全部来自既有 CUSTOMER_FACTS_CTE / CUSTOMER_METRICS_JOINS 聚合；两条阈值来自
runtime_settings 的运营参数（T29），与客户列表「余额不足」共用，本模块不新增表。
批量赠送走既有逐户调账端点（前端按幂等键串行），不在服务端复制钱包写入逻辑。
"""

from __future__ import annotations

import psycopg
from fastapi import APIRouter

from app.admin_auth_routes import AdminReader
from app.admin_cash_evidence import CASH_ORDER_ELIGIBLE
from app.admin_customer_metrics import (
    CUSTOMER_FACTS_CTE,
    CUSTOMER_METRICS_JOINS,
    utc_text_timestamp,
)
from app.admin_customer_routes import DEFAULT_LIST_LIMIT, MAX_LIST_LIMIT
from app.admin_write_contract import http_error as _http
from app.customer_ops_params import CustomerOpsParams, read_customer_ops_params
from app.db_pg import MissingDatabaseConfigError, pg_transaction
from app.sql_pagination import page_bounds

router = APIRouter(prefix="/api/control", tags=["admin-customer-lifecycle"])

LIFECYCLE_RULE = (
    "new = 注册 14 天内；active = 30 天内有任务或消费；"
    "dormant = 30–90 天无活动；churned = 超过 90 天无活动。停用账号不参与分层。"
)


def health_rule(params: CustomerOpsParams) -> str:
    """口径文案随运营参数下发：阈值改了，页面说明同步变。"""
    return (
        "健康分（0–100）：近 30 天成功任务 +40；"
        f"余额高于 {params['low_balance_threshold']} 积分 +30；"
        "近 7 天无失败 +20；近 30 天有充值 +10。"
        f"低于 {params['health_alert_score']} 视为需运营介入。"
        "阈值在系统设置「运营参数」里调整，与客户列表「余额不足」共用。"
    )


_STAGE_SQL = f"""
CASE
  WHEN {utc_text_timestamp("u.created_at")} >= now()-interval '14 days' THEN 'new'
  WHEN COALESCE(activity.last_at, {utc_text_timestamp("u.created_at")})
       >= now()-interval '30 days' THEN 'active'
  WHEN COALESCE(activity.last_at, {utc_text_timestamp("u.created_at")})
       >= now()-interval '90 days' THEN 'dormant'
  ELSE 'churned'
END
"""

_HEALTH_SQL = """
(CASE WHEN COALESCE(recent.succeeded_30d, 0) > 0 THEN 40 ELSE 0 END
 + CASE WHEN COALESCE(w.available_credits, 0) > %s THEN 30 ELSE 0 END
 + CASE WHEN COALESCE(recent.failed_7d, 0) = 0 THEN 20 ELSE 0 END
 + CASE WHEN COALESCE(recharge.total_fen, 0) > 0
          AND recharge.last_at >= now()-interval '30 days' THEN 10 ELSE 0 END)
"""


@router.get("/customers/lifecycle")
def list_customer_lifecycle(
    actor: AdminReader,
    stage: str = "",
    limit: int = DEFAULT_LIST_LIMIT,
    offset: int = 0,
) -> dict[str, object]:
    """生命周期分层清单 + 分布汇总；stage 为空时返回全部分层。"""
    del actor
    bounded_limit, bounded_offset = page_bounds(limit, offset, max_limit=MAX_LIST_LIMIT)
    stage = stage.strip()
    row_filter = "WHERE stage = %s" if stage else ""
    row_params = (stage,) if stage else ()
    try:
        with pg_transaction(isolation="REPEATABLE READ") as conn:
            ops_params = read_customer_ops_params(conn)
            balance_floor = ops_params["low_balance_threshold"]
            rows = conn.execute(
                CUSTOMER_FACTS_CTE
                + f""",
                -- 只有在役客户的订单参与时间解析，其他账号的历史脏值不能影响这张表。
                customers AS (
                  SELECT id, username, display_name, created_at
                  FROM users WHERE role = 'customer' AND is_active = 1
                ), staged AS (
                  SELECT u.id, u.username, COALESCE(u.display_name, ''),
                         {utc_text_timestamp("u.created_at")} AS created_at,
                         COALESCE(activity.last_at, {utc_text_timestamp("u.created_at")}),
                         COALESCE(w.available_credits, 0),
                         COALESCE(recharge.total_fen, 0),
                         COALESCE(recent.succeeded_30d, 0),
                         COALESCE(recent.failed_30d, 0),
                         {_STAGE_SQL} AS stage,
                         {_HEALTH_SQL} AS health_score
                  FROM customers u
                  LEFT JOIN wallets w ON w.user_id = u.id
                  LEFT JOIN (
                    SELECT ro.user_id, SUM(ro.amount_fen) AS total_fen,
                           MAX({utc_text_timestamp("ro.paid_at")}) AS last_at
                    FROM recharge_orders ro JOIN customers c ON c.id = ro.user_id
                    WHERE ro.status = 'PAID' AND {CASH_ORDER_ELIGIBLE}
                    GROUP BY ro.user_id
                  ) recharge ON recharge.user_id = u.id
                  {CUSTOMER_METRICS_JOINS}
                ), distribution AS (
                  SELECT stage, count(*) AS count,
                         min(health_score) AS min_score, max(health_score) AS max_score
                  FROM staged GROUP BY stage
                ), page AS (
                  SELECT * FROM staged
                  {row_filter}
                  ORDER BY health_score ASC, created_at DESC
                  LIMIT %s OFFSET %s
                )
                SELECT page.*, summary.distribution
                FROM (SELECT json_agg(distribution ORDER BY stage) AS distribution
                      FROM distribution) summary
                LEFT JOIN page ON TRUE
                ORDER BY health_score ASC, created_at DESC
                """,
                (balance_floor, *row_params, bounded_limit, bounded_offset),
            ).fetchall()
    except (RuntimeError, MissingDatabaseConfigError) as exc:
        raise _http(
            503, "CUSTOMER_LIFECYCLE_UNAVAILABLE", "客户运营分析需要 PostgreSQL 运行时。"
        ) from exc
    # 分层卡片始终覆盖全部客户，空页也要返回所选分层的真实总数。
    distribution = rows[0][-1] or []
    return {
        "items": _lifecycle_rows([row for row in rows if row[0] is not None]),
        "total": sum(row["count"] for row in distribution if not stage or row["stage"] == stage),
        "distribution": distribution,
        "lifecycleRule": LIFECYCLE_RULE,
        "healthRule": health_rule(ops_params),
        "healthAlertScore": ops_params["health_alert_score"],
        "lowBalanceThreshold": ops_params["low_balance_threshold"],
        "limit": bounded_limit,
        "offset": bounded_offset,
    }


def _lifecycle_rows(rows: list[tuple[object, ...]]) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for row in rows:
        items.append(
            {
                "user_id": str(row[0]),
                "username": str(row[1]),
                "display_name": str(row[2]),
                "created_at": row[3].isoformat() if hasattr(row[3], "isoformat") else str(row[3]),
                "last_active_at": row[4].isoformat()
                if hasattr(row[4], "isoformat")
                else str(row[4]),
                "available_credits": int(row[5]),  # type: ignore[call-overload]
                "recharge_total_fen": int(row[6]),  # type: ignore[call-overload]
                "succeeded_30d": int(row[7]),  # type: ignore[call-overload]
                "failed_30d": int(row[8]),  # type: ignore[call-overload]
                "stage": str(row[9]),
                "health_score": int(row[10]),  # type: ignore[call-overload]
            }
        )
    return items


@router.get("/customers/retention")
def read_customer_retention(actor: AdminReader, months: int = 6) -> dict[str, object]:
    """ADM-23 客户队列留存：按激活（或注册）月分桶 × 近 N 月活跃矩阵。

    活跃沿用生命周期同源事实（钱包流水/任务/会话事件）。留存口径：
    每个队列在第 m 月的活跃客户数 / 队列总客户数；只统计在役客户。
    """
    del actor
    bounded_months = max(1, min(int(months), 12))
    try:
        with pg_transaction() as conn:
            rows = conn.execute(
                CUSTOMER_FACTS_CTE
                + f""",
                cohorts AS (
                  SELECT u.id,
                         date_trunc('month',
                           COALESCE(
                             {utc_text_timestamp("aca.activated_at")},
                             {utc_text_timestamp("u.created_at")}
                           )) AS cohort_month
                  FROM users u
                  LEFT JOIN activation_code_activations aca ON aca.user_id = u.id
                  WHERE u.role = 'customer' AND u.is_active = 1
                ), activity_months AS (
                  SELECT user_id, date_trunc('month', created_at) AS m
                  FROM customer_activity_facts
                  WHERE created_at >= date_trunc('month', now()) - make_interval(months => %s)
                ), sizes AS (
                  SELECT cohort_month, count(*) AS size FROM cohorts
                  GROUP BY cohort_month ORDER BY cohort_month DESC LIMIT 12
                ), active AS (
                  SELECT c.cohort_month, am.m AS active_month, count(DISTINCT c.id) AS active_count
                  FROM cohorts c
                  JOIN activity_months am ON am.user_id = c.id AND am.m >= c.cohort_month
                  GROUP BY c.cohort_month, am.m
                )
                SELECT sizes.cohort_month, sizes.size,
                       json_object_agg(to_char(active_month, 'YYYY-MM'), active_count
                                       ORDER BY active_month)
                         FILTER (WHERE active_month IS NOT NULL)
                FROM sizes LEFT JOIN active USING (cohort_month)
                GROUP BY sizes.cohort_month, sizes.size
                ORDER BY sizes.cohort_month DESC
                """,
                (bounded_months,),
            ).fetchall()
    except (RuntimeError, MissingDatabaseConfigError) as exc:
        raise _http(
            503, "CUSTOMER_RETENTION_UNAVAILABLE", "客户留存分析需要 PostgreSQL 运行时。"
        ) from exc
    except psycopg.ProgrammingError as exc:
        # T32：SQL 结构错误必须显式 503（带错误码），不能裸 500 被前端静默吞掉。
        raise _http(
            503, "CUSTOMER_RETENTION_UNAVAILABLE", "留存查询暂不可用，请稍后重试。"
        ) from exc
    return {
        "months": bounded_months,
        "cohorts": [
            {"cohort": str(month)[:7], "size": int(size), "activeByMonth": active or {}}
            for month, size, active in rows
        ],
        "rule": (
            "队列=激活（或注册）所在自然月；活跃=当月有钱包流水、任务或会话事件"
            "（与生命周期分层同源）。仅统计在役客户。"
        ),
    }
