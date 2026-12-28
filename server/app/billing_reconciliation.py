"""卡单积分的核对与结算闭环（T40）。

internal_billing 的证据门禁会按设计把部分预留无限期留在 PENDING：视频成功缺
成片秒数、口播缺交付证据、first_frame 的交付数只认发布事务、提交结果未知等。
这些"卡单"此前只有 30 秒一轮的 reconcile_operations 按任务终态条件收口，条件
不满足的分支永远悬着，也看不到等待了多久、下一步该做什么。

本模块把卡单收进一张可追踪队列：定时扫描入队（含 T38 人物删除之前的孤儿
预留）、自动重查证据齐了的条目、超时只升级人工——未知结果绝不自动重投、
未知费用绝不自动退回。SETTLE/RELEASE 仍由 usage_billing / internal_billing
的既有路径写出，后台真实记账语义不变。
"""

from __future__ import annotations

import json
import os

from app.api_errors import http_error as _http
from app.billing_catalog import VIDEO_SERVICES
from app.db_portable import BusinessConnection
from app.usage_billing import REWRITE_BILLING_MATCH, finalize_pending_operation

# 只扫真金白银的服务线（768P 16-30 秒长档与 768P 同走 generation_tasks）；
# viral_* 等小额服务有自己的 30 分钟释放窗口，且它们的源行不在这几张任务表里，
# 混进来会把正常条目误报成孤儿。
_MONEY_SERVICES = (
    *VIDEO_SERVICES,
    "oral",
    "first_frame",
    "asr",
    "character",
)

# 这些原因禁止自动收口：未知结果必须先核对（不自动重投也不自动退分），
# first_frame 的交付数只认发布事务，孤儿没有源任务可核对。
_NEVER_AUTO_FINALIZE = frozenset(
    {
        "UNKNOWN_TIMEOUT",
        "DELIVERY_UNFINALIZED",
        "ORPHAN_SOURCE_MISSING",
        "SOURCE_OWNERSHIP_UNRESOLVED",
    }
)

_REASON_LABELS = {
    "SUCCESS_MISSING_DURATION": "任务已完成，缺少计费时长",
    "SUCCESS_EVIDENCE_MISSING": "缺少可确认交付的凭证",
    "UNKNOWN_TIMEOUT": "任务结果迟迟未确认",
    "DELIVERY_UNFINALIZED": "任务已完成，实际交付数量还未确认",
    "ORPHAN_SOURCE_MISSING": "积分已冻结，找不到对应任务",
    "SOURCE_OWNERSHIP_UNRESOLVED": "积分已冻结，任务归属或计费轮次待核对",
}

_STUCK_MINUTES_ENV = "VIDEO_REPLICA_BILLING_STUCK_AFTER_MINUTES"
_RECHECK_MINUTES_ENV = "VIDEO_REPLICA_BILLING_RECHECK_AFTER_MINUTES"
_ESCALATE_HOURS_ENV = "VIDEO_REPLICA_BILLING_ESCALATE_AFTER_HOURS"
# 重查熔断：ESCALATED 条目被重查这么多次后就不再自动重查（默认 96 次 ≈ 30 分钟
# 间隔下两昼夜）。升级后条目的唯一自动出路是"底层计费已终态时被动对齐"，长期
# 无证据的卡单继续每半小时烧一轮查询没有意义；人工收口与专项对账不受影响。
# 只对 ESCALATED 生效——OPEN 条目若被熔断会连超时升级路径一起堵死。
_RECHECK_MAX_COUNT_ENV = "VIDEO_REPLICA_BILLING_RECHECK_MAX_COUNT"
_RECHECK_MAX_COUNT_DEFAULT = 96


def _env_number(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    # 0 是合法值（重查间隔 0 = 每次都重查），只拒绝负数。
    return value if value >= 0 else default


def _stuck_after_minutes() -> float:
    return _env_number(_STUCK_MINUTES_ENV, 60.0)


def _recheck_after_minutes() -> float:
    return _env_number(_RECHECK_MINUTES_ENV, 30.0)


def _escalate_after_hours() -> float:
    return _env_number(_ESCALATE_HOURS_ENV, 24.0)


def _recheck_max_count() -> int:
    return int(max(1, _env_number(_RECHECK_MAX_COUNT_ENV, _RECHECK_MAX_COUNT_DEFAULT)))


def next_step_for(state: str, reason: str) -> str:
    """队列页给运营的下一步指引；与自动/人工边界一一对应。"""
    if state == "RESOLVED":
        return "已完成核对，可在账务明细查看结果。"
    if state == "ESCALATED":
        if reason == "ORPHAN_SOURCE_MISSING":
            return "请先查找原始任务和积分记录。需要调整积分时，请走审批。"
        if reason == "UNKNOWN_TIMEOUT":
            return "请人工核实任务结果。可在本页查询的视频会显示「查询视频结果」。"
        return "请核实任务结果和积分记录。需要调整积分时，请走审批。"
    if reason in _NEVER_AUTO_FINALIZE:
        return "请人工确认任务结果和积分去向。"
    return "系统会继续检查。凭证补齐后，会按任务结果扣除积分或解除冻结。"


def enqueue_stuck_billing_operations(conn: BusinessConnection, *, limit: int = 100) -> int:
    """仅锁定超时预留，按其实际业务、操作人和任务类型批量取证。

    账单主键区分同号异主。优先补入缺失条目，已升级的只刷新证据，不重开。
    """
    rows = conn.execute(
        f"""  -- 对改写和分析，只收录无法归属的旧预留。
        WITH pending AS MATERIALIZED (
            SELECT o.id, o.service, o.source_id, o.user_id, o.billing_round, o.created_at,
                   o.task_kind, CASE WHEN o.service=ANY(%s) THEN 'generation'
                                     ELSE o.service END AS kind
            FROM billing_task_facts o
            WHERE o.state='PENDING' AND o.user_id IS NOT NULL
                AND (o.service=ANY(%s)
                  OR (o.service='analysis' AND o.task_kind IS NULL)
                  OR (o.service='rewrite' AND NOT EXISTS (
                      SELECT FROM script_rewrite_tasks t
                      WHERE t.id=o.source_id AND {REWRITE_BILLING_MATCH}
                  )))
                AND o.created_at < now() - (%s * interval '1 minute')
            ORDER BY EXISTS (SELECT FROM billing_reconciliation_items q
                WHERE q.billing_operation_id=o.id AND q.state IN ('OPEN','ESCALATED')),
                o.created_at, o.id LIMIT %s FOR UPDATE OF o SKIP LOCKED
        ), evidence AS (
            SELECT o.*,
                   COALESCE(g.status, v.status, a.status, f.status, s.status, c.status) AS status,
                   g.actual_output_seconds AS seconds,
                   a.result_json::jsonb->>'duration_sec' AS duration,
                   CASE WHEN g.id IS NOT NULL THEN 'VIDEO'
                        WHEN v.id IS NOT NULL THEN 'ORAL_VIDEO'
                        WHEN f.id IS NOT NULL THEN 'FIRST_FRAME_IMAGE' END AS diagnostic_type
            FROM pending o
            LEFT JOIN (generation_tasks g JOIN generation_batches b ON b.id=g.batch_id)
                ON o.kind='generation' AND g.id=o.source_id AND b.created_by_user_id=o.user_id
            LEFT JOIN oral_tasks v ON o.kind='oral'
                AND v.id=o.source_id AND v.owner_user_id=o.user_id
            LEFT JOIN script_from_audio_tasks a ON o.kind='asr'
                AND a.id=o.source_id AND a.created_by_user_id=o.user_id
            LEFT JOIN first_frame_tasks f ON o.kind='first_frame'
                AND f.id=o.source_id AND f.created_by_user_id=o.user_id
            LEFT JOIN character_sheet_tasks s ON o.task_kind='character_sheet_task'
                AND s.id=o.source_id AND s.created_by_user_id=o.user_id
            LEFT JOIN character_generation_tasks c ON o.task_kind='character_generation_task'
                AND c.id=o.source_id AND c.created_by=o.user_id
        ), classified AS (
            SELECT e.*, CASE
                WHEN kind IN ('analysis','rewrite') THEN 'SOURCE_OWNERSHIP_UNRESOLVED'
                WHEN status IS NULL THEN 'ORPHAN_SOURCE_MISSING'
                WHEN kind IN ('generation','oral') AND status='SUBMISSION_UNCERTAIN'
                    THEN 'UNKNOWN_TIMEOUT'
                WHEN kind='first_frame' AND status='SUCCEEDED' THEN 'DELIVERY_UNFINALIZED'
                WHEN status='SUCCEEDED' AND ((kind='generation' AND seconds IS NULL)
                    OR (kind='asr' AND duration IS NULL)) THEN 'SUCCESS_MISSING_DURATION'
                WHEN (kind IN ('generation','oral') AND status IN ('SUCCEEDED','ARCHIVE_FAILED'))
                    OR (kind='oral' AND status='ARCHIVING') THEN 'SUCCESS_EVIDENCE_MISSING'
            END AS reason FROM evidence e
        )
        INSERT INTO billing_reconciliation_items (
            id, service, source_kind, source_id, billing_operation_id,
            billing_round, owner_user_id, reason, detail_json,
            provider_receipt_id, state, created_at, updated_at
        )
        SELECT gen_random_uuid()::text, x.service, x.kind, x.source_id, x.id,
               x.billing_round, x.user_id, x.reason,
               jsonb_strip_nulls(jsonb_build_object('task_status', x.status,
                   'actual_output_seconds', x.seconds::float8, 'duration_sec', x.duration::float8)),
               ref.request_id, 'OPEN', x.created_at, now()
        FROM classified x LEFT JOIN task_diagnostic_refs ref
            ON ref.task_type=x.diagnostic_type AND ref.task_id=x.source_id
        WHERE x.reason IS NOT NULL
        ON CONFLICT (billing_operation_id) WHERE state IN ('OPEN', 'ESCALATED')
        DO UPDATE SET reason=EXCLUDED.reason, detail_json=EXCLUDED.detail_json, updated_at=now()
        WHERE billing_reconciliation_items.owner_user_id=EXCLUDED.owner_user_id
        RETURNING (xmax=0) AS inserted
        """,  # noqa: S608 - 仅插入固定的改写归属条件
        (list(VIDEO_SERVICES), list(_MONEY_SERVICES), _stuck_after_minutes(), limit),
    ).fetchall()
    return sum(bool(row[0]) for row in rows)


def process_reconciliation_items(conn: BusinessConnection, *, limit: int = 50) -> dict[str, int]:
    """重查到期条目：证据齐了自动收口，超时升级人工，终态只写一次。

    升级只改变队列状态（提醒人工接手），绝不代替人做退分或调账；ESCALATED
    条目停止自动收口，只在底层计费已终态时被动对齐（迟到回调场景）。重查
    次数达到熔断上限（VIDEO_REPLICA_BILLING_RECHECK_MAX_COUNT，默认 96）的
    条目停止重查未结账目。底层计费后来进入终态时仍同步关闭队列。
    熔断只限 ESCALATED：OPEN 条目不受影响，否则低上限配置会把
    超时升级与自动结算路径一起堵死。
    """
    rows = conn.execute(
        """
        SELECT item.id, item.service, item.source_id, item.billing_operation_id,
               item.reason, item.state, item.created_at
        FROM billing_reconciliation_items item
        LEFT JOIN billing_operations bill ON bill.id = item.billing_operation_id
        WHERE item.state IN ('OPEN', 'ESCALATED')
          AND (bill.state <> 'PENDING'
               OR ((item.state = 'OPEN' OR item.check_count < %s)
                   AND (item.last_checked_at IS NULL
                        OR item.last_checked_at < now() - (%s * interval '1 minute'))))
        ORDER BY item.created_at, item.id
        LIMIT %s
        FOR UPDATE OF item SKIP LOCKED
        """,
        (_recheck_max_count(), _recheck_after_minutes(), limit),
    ).fetchall()
    stats = {"resolved": 0, "escalated": 0, "rechecked": 0}
    for item in rows:
        operation_id = item["billing_operation_id"]
        operation_state: str | None = None
        if operation_id is not None:
            found = conn.execute(
                "SELECT state FROM billing_operations WHERE id = %s", (str(operation_id),)
            ).fetchone()
            operation_state = None if found is None else str(found["state"])
        if operation_state is not None and operation_state != "PENDING":
            conn.execute(
                """
                UPDATE billing_reconciliation_items
                SET state = 'RESOLVED', resolution = %s, resolved_by = 'auto',
                    resolved_at = now(), updated_at = now()
                WHERE id = %s
                """,
                (f"AUTO_TERMINAL_{operation_state}", str(item["id"])),
            )
            stats["resolved"] += 1
            continue
        reason = str(item["reason"])
        settled = False
        # 正常入队路径 billing_operation_id 恒非空；外部插行的空值只重查不代答。
        if (
            operation_id is not None
            and str(item["state"]) == "OPEN"
            and reason not in _NEVER_AUTO_FINALIZE
        ):
            # 证据门禁在 finalize 内部：缺证据时保持 PENDING，这里只会失败，
            # 不会在证据不全时把成功任务结算掉。
            settled = finalize_pending_operation(
                conn,
                operation_id=str(operation_id),
                service=str(item["service"]),
                source_id=str(item["source_id"]),
            )
        if settled:
            conn.execute(
                """
                UPDATE billing_reconciliation_items
                SET state = 'RESOLVED', resolution = 'AUTO_FINALIZED',
                    resolved_by = 'auto', resolved_at = now(),
                    check_count = check_count + 1, last_checked_at = now(),
                    updated_at = now()
                WHERE id = %s
                """,
                (str(item["id"]),),
            )
            stats["resolved"] += 1
            continue
        was_open = str(item["state"]) == "OPEN"
        escalated = conn.execute(
            """
            UPDATE billing_reconciliation_items
            SET check_count = check_count + 1, last_checked_at = now(),
                state = CASE WHEN state = 'OPEN'
                              AND created_at < now() - (%s * interval '1 hour')
                         THEN 'ESCALATED' ELSE state END,
                escalated_at = CASE WHEN state = 'OPEN'
                                     AND created_at < now() - (%s * interval '1 hour')
                                THEN now() ELSE escalated_at END,
                updated_at = now()
            WHERE id = %s
            RETURNING state
            """,
            (_escalate_after_hours(), _escalate_after_hours(), str(item["id"])),
        ).fetchone()
        if escalated is not None and str(escalated["state"]) == "ESCALATED":
            # 只在 OPEN → ESCALATED 的转变当次计数，重查不重复计入。
            if was_open:
                stats["escalated"] += 1
            else:
                stats["rechecked"] += 1
        else:
            stats["rechecked"] += 1
    return stats


# 只允许以同一计费操作核对视频。列表与写入口共用，旧队列里的异主同号记录不能触发查询。
GENERATION_ITEM_JOIN = """
    (billing_operations bill
     JOIN generation_tasks task ON task.id=bill.source_id
     JOIN generation_batches batch ON batch.id=task.batch_id
       AND batch.created_by_user_id=bill.user_id)
    ON item.source_kind='generation' AND bill.service=ANY(%s)
       AND bill.id=item.billing_operation_id AND bill.user_id=item.owner_user_id
       AND bill.source_id=item.source_id AND bill.service=item.service
       AND bill.billing_round=item.billing_round
"""


def list_reconciliation_items(
    conn: BusinessConnection,
    *,
    state: str | None,
    service: str | None,
    limit: int,
    offset: int,
) -> dict[str, object]:
    """队列页数据：原因中文释义与下一步指引在服务端给全，运营不读 JSON。"""
    filters = ["1 = 1"]
    params: list[object] = []
    if state:
        filters.append("item.state = %s")
        params.append(state)
    if service:
        filters.append("item.service = %s")
        params.append(service)
    where = " AND ".join(filters)
    rows = conn.execute(
        f"""
        SELECT item.*, job.result_status AS generation_check_status,
               (bill.state='PENDING' AND task.status='SUBMISSION_UNCERTAIN'
                AND task.superseded_by_task_id IS NULL
                AND task.provider_task_id IS NOT NULL
                AND trim(task.provider_task_id)<>'') AS can_verify_generation
        FROM billing_reconciliation_items AS item
        LEFT JOIN {GENERATION_ITEM_JOIN}
        LEFT JOIN LATERAL (
            SELECT result_status FROM generation_task_operations
            WHERE task_id=task.id AND action='RECONCILE'
            ORDER BY (result_status='PENDING') DESC, created_at DESC, id DESC LIMIT 1
        ) AS job ON true
        WHERE {where}
        ORDER BY CASE item.state WHEN 'ESCALATED' THEN 0 WHEN 'OPEN' THEN 1 ELSE 2 END,
                 item.created_at, item.id
        LIMIT %s OFFSET %s
        """,  # noqa: S608 - fixed column list
        (list(VIDEO_SERVICES), *params, limit, offset),
    ).fetchall()
    total = conn.execute(
        f"SELECT COUNT(*) FROM billing_reconciliation_items AS item WHERE {where}",  # noqa: S608
        tuple(params),
    ).fetchone()[0]
    items = []
    for row in rows:
        reason = str(row["reason"])
        state_value = str(row["state"])
        # jsonb 在 psycopg 侧已是 dict；文本方言兜底再解析一次。
        detail_raw = row["detail_json"]
        if isinstance(detail_raw, dict):
            detail = detail_raw
        else:
            detail = json.loads(str(detail_raw or "{}"))
        items.append(
            {
                "id": str(row["id"]),
                "service": str(row["service"]),
                "source_kind": str(row["source_kind"]),
                "source_id": str(row["source_id"]),
                "billing_operation_id": (
                    None
                    if row["billing_operation_id"] is None
                    else str(row["billing_operation_id"])
                ),
                "billing_round": int(row["billing_round"]),
                "owner_user_id": (
                    None if row["owner_user_id"] is None else str(row["owner_user_id"])
                ),
                "reason": reason,
                "reason_label": _REASON_LABELS.get(reason, reason),
                "detail": detail,
                "provider_receipt_id": (
                    None if row["provider_receipt_id"] is None else str(row["provider_receipt_id"])
                ),
                "state": state_value,
                "check_count": int(row["check_count"]),
                "last_checked_at": (
                    None if row["last_checked_at"] is None else str(row["last_checked_at"])
                ),
                "escalated_at": (None if row["escalated_at"] is None else str(row["escalated_at"])),
                "resolution": None if row["resolution"] is None else str(row["resolution"]),
                "resolution_note": (
                    None if row["resolution_note"] is None else str(row["resolution_note"])
                ),
                "resolved_by": None if row["resolved_by"] is None else str(row["resolved_by"]),
                "resolved_at": None if row["resolved_at"] is None else str(row["resolved_at"]),
                "created_at": str(row["created_at"]),
                "updated_at": str(row["updated_at"]),
                "next_step": next_step_for(state_value, reason),
                "generation_check_status": row["generation_check_status"],
                "can_verify_generation": bool(
                    row["can_verify_generation"]
                    and reason == "UNKNOWN_TIMEOUT"
                    and state_value != "RESOLVED"
                ),
            }
        )
    return {"items": items, "total": int(total)}


def resolve_reconciliation_item(
    conn: BusinessConnection,
    *,
    item_id: str,
    actor_id: str,
    note: str,
) -> dict[str, object]:
    """人工收口一条队列记录。

    只在底层计费确实已终态（或证据门禁放行本次 finalize）时才允许关闭；
    仍然 PENDING 的卡单返回 409 并指回专项对账/调账审批，不能凭一句备注
    把没对清的钱"标记解决"。
    """
    item = conn.execute(
        """
        SELECT id, service, source_id, billing_operation_id, reason, state
        FROM billing_reconciliation_items WHERE id = %s FOR UPDATE
        """,
        (item_id,),
    ).fetchone()
    if item is None:
        raise _http(404, "BILLING_RECONCILE_ITEM_NOT_FOUND", "核对记录不存在或已被清理。")
    if str(item["state"]) == "RESOLVED":
        raise _http(409, "BILLING_RECONCILE_ALREADY_RESOLVED", "这条记录已完成核对。")
    operation_id = item["billing_operation_id"]
    operation_state: str | None = None
    if operation_id is not None:
        found = conn.execute(
            "SELECT state FROM billing_operations WHERE id = %s FOR UPDATE",
            (str(operation_id),),
        ).fetchone()
        operation_state = None if found is None else str(found["state"])
    reason = str(item["reason"])
    finalized_now = False
    if (
        operation_state == "PENDING"
        and reason not in _NEVER_AUTO_FINALIZE
        and operation_id is not None
    ):
        finalized_now = finalize_pending_operation(
            conn,
            operation_id=str(operation_id),
            service=str(item["service"]),
            source_id=str(item["source_id"]),
        )
        if finalized_now:
            refreshed = conn.execute(
                "SELECT state FROM billing_operations WHERE id = %s", (str(operation_id),)
            ).fetchone()
            operation_state = None if refreshed is None else str(refreshed["state"])
    if operation_state is None or operation_state == "PENDING":
        raise _http(
            409,
            "BILLING_RECONCILE_NOT_CLOSEABLE",
            "这笔积分还未结算。请先确认任务结果并补齐凭证。需要人工调整积分时，请走审批。",
        )
    resolution = "MANUAL_VERIFIED" if not finalized_now else "MANUAL_FINALIZED"
    conn.execute(
        """
        UPDATE billing_reconciliation_items
        SET state = 'RESOLVED', resolution = %s, resolution_note = %s,
            resolved_by = %s, resolved_at = now(), updated_at = now()
        WHERE id = %s
        """,
        (resolution, note, actor_id, item_id),
    )
    return {
        "id": item_id,
        "state": "RESOLVED",
        "resolution": resolution,
        "billing_state": operation_state,
    }
