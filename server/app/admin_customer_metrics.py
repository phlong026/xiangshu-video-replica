"""Read-only customer operations and activity facts; no pricing or balance mutations."""

from __future__ import annotations

import json
from typing import Literal

from app.admin_cash_evidence import CASH_ORDER_ELIGIBLE

CustomerAttention = Literal["", "low_balance", "recent_failure", "inactive"]


def utc_text_timestamp(column: str) -> str:
    """Legacy naive strings mean UTC; preserve explicit offsets from the PG clock."""
    return f"admin_event_text({column})::timestamptz"


def _task_window(state: Literal["succeeded", "failed"], days: int) -> str:
    # 直接读取增量索引的时间键，只有旧格式才按原时区解析文本。
    start = f"now()-interval '{days} days'"
    return f"""
        SELECT user_id, failure_at FROM admin_customer_tasks
        WHERE {state} AND failure_at BETWEEN {start} AND now()
        UNION ALL
        SELECT user_id, created_at FROM admin_customer_tasks
        WHERE {state} AND failure_at IS NULL AND created_at <@ tstzrange({start}, now(), '[]')
    """


CUSTOMER_FACTS_CTE = """
WITH customer_activity_facts AS NOT MATERIALIZED (
 SELECT user_id,created_at FROM admin_task_wallet_activity
 UNION ALL SELECT user_id,created_at FROM admin_session_activity
)
"""
# 留存需要跨月的两个端点，清单和分层只需要最后一次活动。跨越当前时刻的
# 窗口和旧格式时间回读原始事件，批次转移仍即时跟随当前归属。
LAST_ACTIVITY_CTE = """
WITH customer_activity_facts AS NOT MATERIALIZED (
 SELECT CASE WHEN source='generation_tasks' THEN b.created_by_user_id ELSE subject_id END user_id,
        CASE WHEN period='-infinity' OR last_at>now()
             THEN (SELECT max(ts) FROM admin_original_times(source,subject_id) ts WHERE ts<=now())
             ELSE last_at END AS created_at
 FROM admin_activity_windows
 LEFT JOIN generation_batches b ON source='generation_tasks' AND b.id=subject_id
 WHERE first_at<=now()
 UNION ALL SELECT user_id,created_at FROM admin_session_activity
 -- 限定在全量聚合内，避免把时间过滤下推后按用户排序整个活动窗口。
 OFFSET 0
)
"""
_TASK_FACTS = """
 SELECT id,user_id,label,created_at,succeeded,status,kind,attention,failed FROM admin_customer_tasks
"""
CUSTOMER_LIST_FACTS_CTE = f"""{LAST_ACTIVITY_CTE},
customer_task_facts AS NOT MATERIALIZED ({_TASK_FACTS}),
recent_failures AS ({_task_window("failed", 7)})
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


def customer_page_joins(*, single: bool) -> str:
    # 精确查询已经限定任务归属，列表只汇总页内用户。累计只计视频与口播，近期计所有任务。
    ids = "(SELECT id FROM page)" if single else "ANY(ARRAY(SELECT id FROM page))"
    scope = "" if single else f"WHERE user_id = {ids}"
    tasks = f"""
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
    return tasks + _recharge_join(f"AND ro.user_id = {ids}") + _spend_join(f"AND user_id = {ids}")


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


# 归档成功且质检失败的任务应各计一次。失败时间在窗口内一定非空。
CUSTOMER_METRICS_JOINS = f"""
 LEFT JOIN (
   SELECT user_id, count(*) FILTER (WHERE failed_at IS NULL) AS succeeded_30d,
          count(failed_at) AS failed_30d,
          count(*) FILTER (WHERE failed_at>=now()-interval '7 days') AS failed_7d
   FROM (
     SELECT user_id,NULL::timestamptz AS failed_at FROM ({_task_window("succeeded", 30)}) ok
     UNION ALL
     {_task_window("failed", 30)}
   ) events GROUP BY user_id
 ) recent ON recent.user_id=u.id
{_ACTIVITY_JOIN}
"""
LIFECYCLE_CTE = f"""{LAST_ACTIVITY_CTE},
clients AS MATERIALIZED (
 SELECT id, username, COALESCE(display_name, '') AS display_name,
        {utc_text_timestamp("created_at")} AS created_at
 FROM users WHERE role='customer' AND is_active=1
), staged AS (
 SELECT u.id, u.username, u.display_name, u.created_at,
        COALESCE(activity.last_at, u.created_at), COALESCE(w.available_credits, 0),
        COALESCE(recharge.total_fen, 0), COALESCE(recent.succeeded_30d, 0),
        COALESCE(recent.failed_30d, 0),
        CASE WHEN u.created_at >= now()-interval '14 days' THEN 'new'
             WHEN COALESCE(activity.last_at,u.created_at) >= now()-interval '30 days'
               THEN 'active'
             WHEN COALESCE(activity.last_at,u.created_at) >= now()-interval '90 days'
               THEN 'dormant'
             ELSE 'churned' END AS stage,
        (CASE WHEN recent.succeeded_30d > 0 THEN 40 ELSE 0 END
         + CASE WHEN COALESCE(w.available_credits,0) > %s THEN 30 ELSE 0 END
         + CASE WHEN COALESCE(recent.failed_7d,0) = 0 THEN 20 ELSE 0 END
         + CASE WHEN recharge.total_fen > 0 AND recharge.last_at >= now()-interval '30 days'
             THEN 10 ELSE 0 END) AS health_score
 FROM clients u LEFT JOIN wallets w ON w.user_id=u.id
 {CUSTOMER_METRICS_JOINS}
 {_recharge_join("AND ro.user_id IN (SELECT id FROM clients)")}
)
"""


def customer_list_joins(sort: str, *, export: CustomerAttention | None = None) -> str:
    # 清单要输出全部卡片。导出只需要选中条件和排序所用的指标。
    return (
        (_ACTIVITY_JOIN if sort == "last_active" or export in (None, "inactive") else "")
        + (_recharge_join() if sort == "recharge" else "")
        + (_spend_join() if sort == "month_consumed" else "")
    )


# 清单、全量卡片与导出共用同一组关注条件。只有余额条件需要传阈值。
ATTENTION_SQL = {
    "low_balance": "COALESCE(w.available_credits,0)<%s",
    "recent_failure": "u.id IN (SELECT user_id FROM recent_failures WHERE user_id IS NOT NULL)",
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
