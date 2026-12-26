"""Read-only customer operations and activity facts; no pricing or balance mutations."""

from __future__ import annotations

import json
from typing import Literal

CustomerAttention = Literal["", "low_balance", "recent_failure", "inactive"]


def utc_text_timestamp(column: str) -> str:
    """Legacy naive strings mean UTC; preserve explicit offsets from the PG clock."""
    return (
        f"({column} || CASE WHEN {column} ~ '(Z|[+-][0-9]{{2}}(:?[0-9]{{2}})?)$' "
        "THEN '' ELSE '+00:00' END)::timestamptz"
    )


# 历史用量只统计视频与口播，近期表现还包含分析、图片、克隆任务。
# 失败与待处理可重叠，不能按单一状态桶互斥计数。
_VIDEO_SUCCESS = "gt.status='SUCCEEDED' AND gt.archive_status IN ('ARCHIVED','DIRECT')"
_VIDEO_ATTENTION = """
gt.status='SUBMISSION_UNCERTAIN' OR gt.archive_status='ARCHIVE_FAILED'
OR gt.quality_status IN ('AUDIO_QUALITY_FAILED','VISUAL_QUALITY_FAILED')
"""
_TASK_SOURCES = (
    ("first_frame_tasks", "created_by_user_id", "首帧生成"),
    ("character_sheet_tasks", "created_by_user_id", "角色设定"),
    ("character_generation_tasks", "created_by", "角色生成"),
    ("source_frame_tasks", "created_by_user_id", "素材首帧"),
    ("analysis_tasks", "created_by_user_id", "视频分析"),
)


def _task_facts(customer_filter: str, *, materialized: bool = False) -> str:
    def scope(owner: str) -> str:
        return f"WHERE {owner} {customer_filter}" if customer_filter else ""

    branches = [
        f"""
        SELECT gt.id, gb.created_by_user_id AS user_id, '视频生成'::text AS label,
               {utc_text_timestamp("gt.created_at")} AS created_at,
               ({_VIDEO_SUCCESS}) AS succeeded,
               (gt.status IN ('FAILED','CANCELLED') OR {_VIDEO_ATTENTION}) AS failed,
               TRUE AS generation, gt.status IN ('FAILED','CANCELLED') AS generation_failed,
               ({_VIDEO_ATTENTION}) AS attention,
               NOT ({_VIDEO_SUCCESS}) AND gt.status NOT IN ('FAILED','CANCELLED')
                   AND NOT ({_VIDEO_ATTENTION}) AS in_progress
        FROM generation_tasks gt JOIN generation_batches gb ON gb.id=gt.batch_id
        {scope("gb.created_by_user_id")}
        """,
        f"""
        SELECT id, owner_user_id, '口播视频', {utc_text_timestamp("created_at")},
               status='SUCCEEDED',
               status IN ('FAILED','CANCELLED','SUBMISSION_UNCERTAIN','ARCHIVE_FAILED'),
               TRUE, status IN ('FAILED','CANCELLED'),
               status IN ('SUBMISSION_UNCERTAIN','ARCHIVE_FAILED'),
               status IN ('QUEUED','SUBMITTING','RUNNING','ARCHIVING')
        FROM oral_tasks {scope("owner_user_id")}
        """,
    ]
    for _table, _owner, _label in _TASK_SOURCES:
        branches.append(
            f"SELECT id, {_owner}, '{_label}', {utc_text_timestamp('created_at')}, "
            "status='SUCCEEDED', "
            "status IN ('FAILED','CANCELLED','SUBMISSION_UNCERTAIN','ARCHIVE_FAILED'), "
            "FALSE, FALSE, FALSE, FALSE "
            f"FROM {_table} {scope(_owner)}"
        )
    for _table, _label in [("oral_avatars", "数字人克隆"), ("oral_voices", "音色克隆")]:
        branches.append(
            f"SELECT id, owner_user_id, '{_label}', {utc_text_timestamp('created_at')}, "
            "(status='READY' AND submission_state IS DISTINCT FROM 'SUBMISSION_UNKNOWN'), "
            "(status IN ('FAILED','CANCELLED') OR submission_state='SUBMISSION_UNKNOWN'), "
            "FALSE, FALSE, FALSE, FALSE "
            f"FROM {_table} {scope('owner_user_id')}"
        )

    mode = "MATERIALIZED " if materialized else ""
    return f"customer_task_facts AS {mode}(" + " UNION ALL ".join(branches) + ")"


# 按主键查询最多一户，标量子查询避免每个任务来源再做半连接。
_ONE_CUSTOMER = "= (SELECT id FROM customers)"
# 详情先按客户取任务，再做时间过滤，防止时间转换下推到全表扫描。
CUSTOMER_TASK_FACTS = _task_facts(_ONE_CUSTOMER, materialized=True)


def _customer_facts(customer_filter: str) -> str:
    # 全量报表可直接按客户聚合，避免每个任务来源重复半连接。
    scope = f"AND user_id {customer_filter}" if customer_filter else ""
    return (
        _task_facts(customer_filter)
        + f""",
customer_activity_facts AS (
 SELECT user_id, created_at, TRUE AS task, succeeded, failed,
        generation, generation_failed, attention, in_progress
 FROM customer_task_facts
 UNION ALL
 SELECT user_id, {utc_text_timestamp("created_at")}, FALSE, FALSE, FALSE, FALSE, FALSE, FALSE, FALSE
 FROM wallet_transactions WHERE TRUE {scope}
 UNION ALL
 SELECT user_id, created_at::timestamptz, FALSE, FALSE, FALSE, FALSE, FALSE, FALSE, FALSE
 FROM customer_session_events
 WHERE event IN ('LOGIN','HEARTBEAT') {scope}
)
"""
    )


CUSTOMER_FACTS = _customer_facts("")
SCOPED_CUSTOMER_FACTS = _customer_facts("IN (SELECT id FROM customers)")
SINGLE_CUSTOMER_FACTS = _customer_facts(_ONE_CUSTOMER)
CUSTOMER_METRICS_JOIN = """
 LEFT JOIN (
   SELECT user_id, MAX(created_at) FILTER (WHERE created_at <= now()) AS last_at,
     COUNT(*) FILTER (WHERE recent) AS total_30d,
     COUNT(*) FILTER (WHERE recent AND succeeded) AS succeeded_30d,
     COUNT(*) FILTER (WHERE recent AND failed) AS failed_30d,
     COUNT(*) FILTER (WHERE recent AND failed AND created_at >= now()-interval '7 days')
         AS failed_7d,
     COUNT(*) FILTER (WHERE generation) AS generation_total,
     COUNT(*) FILTER (WHERE generation AND succeeded) AS generation_succeeded,
     COUNT(*) FILTER (WHERE generation_failed) AS generation_failed,
     COUNT(*) FILTER (WHERE in_progress) AS generation_in_progress,
     COUNT(*) FILTER (WHERE attention) AS generation_attention
   FROM (
     SELECT *, task AND created_at BETWEEN now()-interval '30 days' AND now() AS recent
     FROM customer_activity_facts
   ) facts
   GROUP BY user_id
 ) metrics ON metrics.user_id=u.id
"""
INACTIVE_SQL = (
    f"COALESCE(metrics.last_at, {utc_text_timestamp('u.created_at')}) < now()-interval '30 days'"
)


# 「未分配」负责人的哨兵值：筛选「谁都没在跟」的客户是批量分配负责人的入口。
OWNER_FILTER_NONE = "none"


def append_annotation_filters(
    clauses: list[str], params: list[object], tag: str, owner_user_id: str
) -> None:
    """按标签 / 负责人筛选客户（整改 T30）。

    用 EXISTS 限定客户范围，避免标注关联影响分页和汇总计数。
    """
    tag = tag.strip()
    if tag:
        clauses.append(
            "EXISTS (SELECT 1 FROM customer_annotations ca "
            "WHERE ca.user_id = aca.user_id AND ca.tags_json @> %s::jsonb)"
        )
        params.append(json.dumps([tag], ensure_ascii=False))
    owner = owner_user_id.strip()
    if owner == OWNER_FILTER_NONE:
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM customer_annotations ca "
            "WHERE ca.user_id = aca.user_id AND ca.owner_user_id IS NOT NULL)"
        )
    elif owner:
        clauses.append(
            "EXISTS (SELECT 1 FROM customer_annotations ca "
            "WHERE ca.user_id = aca.user_id AND ca.owner_user_id = %s)"
        )
        params.append(owner)
