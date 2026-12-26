"""Read-only customer operations and activity facts; no pricing or balance mutations."""

from __future__ import annotations

import json
from typing import Literal

from app.admin_cash_evidence import CASH_ORDER_ELIGIBLE

CustomerAttention = Literal["", "low_balance", "recent_failure", "inactive"]


def utc_text_timestamp(column: str) -> str:
    """Legacy naive strings mean UTC; preserve explicit offsets from the PG clock."""
    return (
        f"({column} || CASE WHEN right({column},3) IN ('+08','+00') "
        f"OR {column} ~ '(Z|[+-][0-9]{{2}}(:?[0-9]{{2}})?)$' "
        "THEN '' ELSE '+00:00' END)::timestamptz"
    )


# Match management generation ownership. Payment orders are never generation jobs.
_TASK_SOURCES = (
    ("first_frame_tasks", "created_by_user_id", "首帧生成"),
    ("character_sheet_tasks", "created_by_user_id", "角色设定"),
    ("character_generation_tasks", "created_by", "角色生成"),
    ("source_frame_tasks", "created_by_user_id", "素材首帧"),
    ("analysis_tasks", "created_by_user_id", "视频分析"),
    ("oral_tasks", "owner_user_id", "口播视频"),
)
_FACT_BRANCHES = [
    "SELECT gt.id, gb.created_by_user_id AS user_id, '视频生成'::text AS label, "
    f"{utc_text_timestamp('gt.created_at')} AS created_at, "
    "(gt.status='SUCCEEDED' AND gt.archive_status IN ('ARCHIVED','DIRECT')) AS succeeded, "
    "gt.status, 'video' AS kind, (gt.status='SUBMISSION_UNCERTAIN' "
    "OR gt.archive_status='ARCHIVE_FAILED' "
    "OR gt.quality_status IN ('AUDIO_QUALITY_FAILED','VISUAL_QUALITY_FAILED')) AS attention "
    "FROM generation_tasks gt JOIN generation_batches gb ON gb.id=gt.batch_id"
]
for _table, _owner, _label in _TASK_SOURCES:
    _kind = "'oral'" if _table == "oral_tasks" else "NULL"
    _FACT_BRANCHES.append(
        f"SELECT id, {_owner}, '{_label}', {utc_text_timestamp('created_at')}, "
        f"(status='SUCCEEDED'), status, {_kind}, "
        "(status IN ('SUBMISSION_UNCERTAIN','ARCHIVE_FAILED')) "
        f"FROM {_table}"
    )
for _table, _label in [("oral_avatars", "数字人克隆"), ("oral_voices", "音色克隆")]:
    _FACT_BRANCHES.append(
        f"SELECT id, owner_user_id, '{_label}', {utc_text_timestamp('created_at')}, "
        "(status='READY' AND submission_state IS DISTINCT FROM 'SUBMISSION_UNKNOWN'), "
        "status, NULL, (submission_state='SUBMISSION_UNKNOWN') "
        f"FROM {_table}"
    )


def _customer_facts_cte(*, single: bool, paged: bool = False) -> str:
    # 单客户按原表的归属索引过滤，全量查询只读时间窗口。
    activity = "SELECT user_id,created_at FROM admin_task_wallet_activity"
    if single:
        activity = f"""
          SELECT user_id,{utc_text_timestamp("created_at")} AS created_at FROM wallet_transactions
          UNION ALL SELECT user_id, created_at FROM customer_task_facts
        """
    # 全量列表的失败筛选和页内归属过滤都要下推到各任务表，避免物化全部任务。
    task_scope = "WHERE user_id = %s" if single else ("" if paged else "OFFSET 0")
    materialization = "NOT MATERIALIZED" if paged else ""
    return f"""
WITH customer_task_facts AS {materialization} (
 SELECT *, status IN ('FAILED','CANCELLED') OR attention AS failed
 FROM ({" UNION ALL ".join(_FACT_BRANCHES)}) tasks {task_scope}
),
customer_activity_facts AS NOT MATERIALIZED (
 {activity} UNION ALL SELECT user_id, created_at FROM admin_session_activity
)
"""


CUSTOMER_FACTS_CTE = _customer_facts_cte(single=False)
CUSTOMER_LIST_FACTS_CTE = _customer_facts_cte(single=False, paged=True)
SINGLE_CUSTOMER_FACTS_CTE = _customer_facts_cte(single=True)

# 用数组作为查询参数让 PG 可以把归属条件下推到 UNION ALL 各分支。
PAGE_CUSTOMER_IDS = "ANY(ARRAY(SELECT id FROM page))"


# 累计仅统计视频与口播，近期指标包含所有任务，并把待处理计入失败。
def _task_join(*, paged: bool = False) -> str:
    scope = f"WHERE user_id = {PAGE_CUSTOMER_IDS}" if paged else ""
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
 LEFT JOIN (
   SELECT user_id, count(*) AS failed_7d FROM customer_task_facts
   WHERE failed AND created_at BETWEEN now()-interval '7 days' AND now()
   GROUP BY user_id
 ) recent ON recent.user_id=u.id
"""
_ACTIVITY_JOIN = """
 LEFT JOIN (
   SELECT user_id, MAX(created_at) AS last_at FROM customer_activity_facts
   WHERE created_at <= now() GROUP BY user_id
 ) activity ON activity.user_id=u.id
"""


def _recharge_join(*, paged: bool = False) -> str:
    scope = f"AND ro.user_id = {PAGE_CUSTOMER_IDS}" if paged else ""
    return f"""
 LEFT JOIN (
   SELECT ro.user_id, SUM(ro.amount_fen) AS total_fen,
          MAX({utc_text_timestamp("ro.paid_at")}) AS last_at
   FROM recharge_orders ro WHERE ro.status='PAID' AND {CASH_ORDER_ELIGIBLE} {scope}
   GROUP BY ro.user_id
 ) recharge ON recharge.user_id=u.id
"""


# 消耗只认结算，月首按上海时间；与活动按原始时区取时的口径不同。
def _spend_join(*, paged: bool = False) -> str:
    scope = f"AND user_id = {PAGE_CUSTOMER_IDS}" if paged else ""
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


CUSTOMER_METRICS_JOINS = _task_join() + _ACTIVITY_JOIN + _recharge_join()
CUSTOMER_PAGE_JOINS = _task_join(paged=True) + _recharge_join(paged=True) + _spend_join(paged=True)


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
    "recent_failure": "COALESCE(recent.failed_7d,0)>0",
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
