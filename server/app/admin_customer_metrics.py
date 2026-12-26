"""Read-only customer operations and activity facts; no pricing or balance mutations."""

from __future__ import annotations

import json
from typing import Literal

from app.admin_cash_evidence import CASH_ORDER_ELIGIBLE

CustomerAttention = Literal["", "low_balance", "recent_failure", "inactive"]


def utc_text_timestamp(column: str) -> str:
    """Legacy naive strings mean UTC; preserve explicit offsets from the PG clock."""
    return f"admin_event_text({column})::timestamptz"


def _task_window(state: Literal["succeeded", "failed"], days: int, columns: str) -> str:
    # failure_at 是九类任务共用的时间键。旧文本没有安全的 UTC 键，按原时区回读。
    start = f"now()-interval '{days} days'"
    return f"""
        SELECT {columns} FROM admin_customer_tasks
        WHERE {state} AND failure_at BETWEEN {start} AND now()
        UNION ALL
        SELECT {columns} FROM admin_customer_tasks
        WHERE {state} AND failure_at IS NULL AND created_at <@ tstzrange({start}, now(), '[]')
    """


CUSTOMER_FACTS_CTE = """
WITH customer_activity_facts AS NOT MATERIALIZED (
 SELECT user_id,created_at FROM admin_task_wallet_activity
 UNION ALL SELECT user_id,created_at FROM admin_session_activity
)
"""
_TASK_FACTS = """
 SELECT id,user_id,label,created_at,succeeded,status,kind,attention,failed FROM admin_customer_tasks
"""
CUSTOMER_LIST_FACTS_CTE = f"""{CUSTOMER_FACTS_CTE},
customer_task_facts AS NOT MATERIALIZED ({_TASK_FACTS}),
recent_failures AS ({_task_window("failed", 7, "user_id")})
"""
# 单客户沿用归属索引，清单和明细都只读取本人的任务。
SINGLE_CUSTOMER_FACTS_CTE = f"""
WITH customer_task_facts AS ({_TASK_FACTS} WHERE user_id = %s),
customer_activity_facts AS NOT MATERIALIZED (
 SELECT user_id,{utc_text_timestamp("created_at")} AS created_at FROM wallet_transactions
 UNION ALL SELECT user_id,created_at FROM customer_task_facts
 UNION ALL SELECT user_id,created_at FROM admin_session_activity
), recent_failures AS (
 SELECT user_id FROM customer_task_facts
 WHERE failed AND created_at BETWEEN now()-interval '7 days' AND now()
)
"""


# 累计仅统计视频与口播，近期指标包含所有任务，并把待处理计入失败。
def _task_join(scope: str = "") -> str:
    return f"""
 LEFT JOIN (
   SELECT user_id,
     COUNT(kind) AS total,
     COUNT(kind) FILTER (WHERE succeeded) AS succeeded,
     COUNT(kind) FILTER (WHERE status IN ('FAILED','CANCELLED')) AS failed,
     COUNT(kind) FILTER (WHERE attention) AS attention,
     COUNT(*) FILTER (WHERE (kind='video' AND NOT succeeded AND NOT failed)
       OR (kind='oral' AND status IN ('QUEUED','SUBMITTING','RUNNING','ARCHIVING'))) AS in_progress,
     COUNT(*) FILTER (WHERE in_30d) AS total_30d,
     COUNT(*) FILTER (WHERE in_30d AND succeeded) AS succeeded_30d,
     COUNT(*) FILTER (WHERE in_30d AND failed) AS failed_30d,
     COUNT(*) FILTER (WHERE failed AND in_30d AND created_at>=now()-interval '7 days') AS failed_7d
   FROM (SELECT *, created_at BETWEEN now()-interval '30 days' AND now() AS in_30d
         FROM customer_task_facts {scope}) facts
   GROUP BY user_id
 ) recent ON recent.user_id=u.id
"""


_FAILURE_JOIN = """
 LEFT JOIN (SELECT DISTINCT user_id FROM recent_failures) recent ON recent.user_id=u.id
"""
_ACTIVITY_JOIN = """
 LEFT JOIN (
   SELECT user_id, MAX(created_at) AS last_at FROM customer_activity_facts
   WHERE created_at <= now() GROUP BY user_id
 ) activity ON activity.user_id=u.id
"""


def _recharge_join(scope: str = "") -> str:
    return f"""
 LEFT JOIN (
   SELECT ro.user_id, SUM(ro.amount_fen) AS total_fen,
          MAX({utc_text_timestamp("ro.paid_at")}) AS last_at
   FROM recharge_orders ro WHERE ro.status='PAID' AND {CASH_ORDER_ELIGIBLE} {scope}
   GROUP BY ro.user_id
 ) recharge ON recharge.user_id=u.id
"""


# 消耗只认结算，月首按上海时间；与活动按原始时区取时的口径不同。
def _spend_join(scope: str = "") -> str:
    return f"""
    LEFT JOIN (
        SELECT user_id, SUM(-reserved_delta) AS credits_spent,
               SUM(-reserved_delta) FILTER (
                   WHERE created_at::timestamp AT TIME ZONE 'UTC' >=
                       date_trunc('month', now() AT TIME ZONE 'Asia/Shanghai')
                       AT TIME ZONE 'Asia/Shanghai'
               ) AS month_credits
        FROM wallet_transactions WHERE type='SETTLE' {scope} GROUP BY user_id
    ) spend ON spend.user_id=u.id
"""


# 已归档且质检失败的任务分别贡献一次成功和失败。成功分支无需读取原始时间。
_LIFECYCLE_JOIN = f"""
 LEFT JOIN (
   SELECT user_id, count(*) FILTER (WHERE ok) AS succeeded_30d,
          count(*) FILTER (WHERE NOT ok) AS failed_30d,
          count(*) FILTER (WHERE failed_at >= now()-interval '7 days') AS failed_7d
   FROM ({_task_window("succeeded", 30, "user_id, true AS ok, NULL::timestamptz AS failed_at")}
         UNION ALL {_task_window("failed", 30, "user_id, false, created_at")}) events
   GROUP BY user_id
 ) recent ON recent.user_id=u.id
"""
CUSTOMER_METRICS_JOINS = _LIFECYCLE_JOIN + _ACTIVITY_JOIN + _recharge_join()


def customer_page_joins(*, single: bool) -> str:
    # 单客户的任务事实已限定归属。多客户用数组将页内条件下推至各任务表。
    ids = "(SELECT id FROM page)" if single else "ANY(ARRAY(SELECT id FROM page))"
    tasks = _task_join() if single else _task_join(f"WHERE user_id = {ids}")
    return tasks + _recharge_join(f"AND ro.user_id = {ids}") + _spend_join(f"AND user_id = {ids}")


def _sort_joins(sort: str) -> str:
    if sort == "recharge":
        return _recharge_join()
    if sort == "month_consumed":
        return _spend_join()
    return ""


def customer_list_joins(sort: str) -> str:
    return _FAILURE_JOIN + _ACTIVITY_JOIN + _sort_joins(sort)


def export_metric_joins(sort: str, attention: CustomerAttention) -> str:
    return (
        (_FAILURE_JOIN if attention == "recent_failure" else "")
        + (_ACTIVITY_JOIN if sort == "last_active" or attention == "inactive" else "")
        + _sort_joins(sort)
    )


# 清单、全量卡片与导出共用同一组关注条件。只有余额条件需要传阈值。
ATTENTION_SQL = {
    "low_balance": "COALESCE(w.available_credits,0)<%s",
    "recent_failure": "recent.user_id IS NOT NULL",
    "inactive": (
        f"COALESCE(activity.last_at, {utc_text_timestamp('u.created_at')}) "
        "< now()-interval '30 days'"
    ),
}


# 「未分配」负责人的哨兵值：筛选「谁都没在跟」的客户是批量分配负责人的入口。
OWNER_FILTER_NONE = "none"


def append_annotation_filters(
    clauses: list[str], params: list[object], tag: str, owner_user_id: str
) -> None:
    """按标签 / 负责人筛选客户（整改 T30）。

    导出不连接标注表，EXISTS 条件可与列表共用。
    """
    tag = tag.strip()
    if tag:
        clauses.append(
            "EXISTS (SELECT 1 FROM customer_annotations ca "
            "WHERE ca.user_id = u.id AND ca.tags_json @> %s::jsonb)"
        )
        params.append(json.dumps([tag], ensure_ascii=False))
    owner = owner_user_id.strip()
    if owner == OWNER_FILTER_NONE:
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM customer_annotations ca "
            "WHERE ca.user_id = u.id AND ca.owner_user_id IS NOT NULL)"
        )
    elif owner:
        clauses.append(
            "EXISTS (SELECT 1 FROM customer_annotations ca "
            "WHERE ca.user_id = u.id AND ca.owner_user_id = %s)"
        )
        params.append(owner)
