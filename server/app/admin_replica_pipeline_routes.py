"""管理端一键复刻编排任务视图（只读）。

编排层此前只有客户侧接口（按本人归属过滤），管理端看不到全站的一键复刻
任务：哪个任务卡在哪个阶段、哪天批量失败、失败集中在哪些阶段，只能翻
worker 日志或直接查库。本模块把 ``replica_pipeline_tasks`` 以只读列表暴露
给管理端（admin/auditor），支持按状态筛选与关键词检索，不含任何写入口。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query

from app import replica_pipeline as rp
from app.admin_auth_routes import AdminReader
from app.db_pg import pg_transaction
from app.db_portable import BusinessConnection, BusinessRow
from app.replica_pipeline_routes import (
    _PIPELINE_SUMMARY_FROM,
    _pending_customer_action,
    _pipeline_summary_select,
    _pipeline_title,
)

router = APIRouter(prefix="/api/control", tags=["admin-replica-pipelines"])


def _iso(value: object) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return str(value.isoformat())
    return str(value)


def _status_counts(conn: BusinessConnection) -> dict[str, int]:
    rows = conn.execute(
        "SELECT status, count(*) AS total FROM replica_pipeline_tasks "
        "GROUP BY status ORDER BY status"
    ).fetchall()
    return {str(row["status"]): int(row["total"]) for row in rows}


def _owner_map(conn: BusinessConnection, rows: list[BusinessRow]) -> dict[str, BusinessRow]:
    owner_ids = sorted({str(row["owner_user_id"]) for row in rows})
    if not owner_ids:
        return {}
    owners = conn.execute(
        "SELECT id, username, display_name FROM users WHERE id = ANY(%s)",
        (owner_ids,),
    ).fetchall()
    return {str(owner["id"]): owner for owner in owners}


def _admin_first_frame(
    detail: dict[str, object], *, status: str, first_frame_status: object
) -> dict[str, object]:
    """首帧预算与等待时长：值守一眼看出钱花在哪、是不是在等客户。

    2026-12-30 一条复刻连做 5 张首帧后停在等客户选图三个多小时，管理端列表上
    只显示「准备首帧」，看不出预算已烧完、也看不出等了多久。
    """
    raw = detail.get("firstFrame")
    first_frame: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
    stopped = first_frame.get("autoRetryStopped")
    since = first_frame.get("reviewSince")
    # 连击与「已叫停」描述的是首帧阶段里这一轮重试的现状：客户选了图、任务失败或
    # 排空后这些字段会留在 stage_detail 里（人工接受被否候选时保留作历史），不再
    # 当作现状展示（评审 R2-05）。
    in_first_framing = status == rp.STATUS_FIRST_FRAMING
    return {
        "paidCandidateTasks": int(first_frame.get("paidCandidateTasks") or 0),
        "freeCandidateTasks": int(first_frame.get("freeCandidateTasks") or 0),
        # 连续结构性否决的当前连击长度（遇复核带或通过即归零），不是累计数。
        "structuralRejections": (
            int(first_frame.get("structuralRejections") or 0) if in_first_framing else 0
        ),
        "autoRetryStopped": (
            stopped if in_first_framing and isinstance(stopped, str) and stopped else None
        ),
        # 只在任务确实停在「等客户选图」时给：失败/排空/过期时失败收口用 JSONB 合并
        # 保留原 stage_detail，等待标记会残留，但客户已经无从操作（评审 F09）。
        "awaitingChoiceSince": (
            since
            if isinstance(since, str)
            and _pending_customer_action(status, detail, first_frame_status=first_frame_status)
            == "first_frame_choice"
            else None
        ),
    }


def _admin_item(row: BusinessRow, owner: BusinessRow | None) -> dict[str, object]:
    detail = row["stage_detail"] if isinstance(row["stage_detail"], dict) else {}
    title, _source_title = _pipeline_title(row, detail)
    failure_code = detail.get("failureCode")
    failure_message = detail.get("failureMessage")
    status = str(row["status"])
    needs_action = _pending_customer_action(
        status, detail, first_frame_status=row["first_frame_status"]
    )
    return {
        "id": str(row["id"]),
        "title": title,
        "status": status,
        "stage": str(row["stage"]),
        "ownerUserId": str(row["owner_user_id"]),
        "ownerUsername": str(owner["username"]) if owner is not None else None,
        "ownerDisplayName": (
            str(owner["display_name"]) if owner is not None and owner["display_name"] else None
        ),
        "projectId": str(row["project_id"]),
        "platform": str(row["platform"]),
        "videoId": str(row["video_id"]),
        "failureCode": failure_code if isinstance(failure_code, str) else None,
        "failureMessage": failure_message if isinstance(failure_message, str) else None,
        "retryable": bool(detail.get("retryable")),
        "stageRetryNo": int(row["stage_retry_no"] or 0),
        "attempt": int(row["attempt"] or 0),
        "suspended": row["suspended_at"] is not None,
        "needsAction": needs_action,
        "firstFrame": _admin_first_frame(
            detail, status=status, first_frame_status=row["first_frame_status"]
        ),
        "createdAt": _iso(row["created_at"]),
        "updatedAt": _iso(row["updated_at"]),
        "finishedAt": _iso(row["finished_at"]),
    }


@router.get("/replica-pipelines")
def list_admin_replica_pipelines(
    actor: AdminReader,
    status: str | None = Query(default=None),
    q: str | None = Query(default=None, max_length=120),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    """全站一键复刻任务（管理端只读列表）：状态筛选 + 关键词检索 + 偏移分页。"""
    del actor
    clauses = ["TRUE"]
    params: list[object] = []
    if status is not None and status != "":
        if status not in rp.ALL_STATUSES:
            raise HTTPException(
                422,
                detail={
                    "code": "REPLICA_PIPELINE_STATUS_INVALID",
                    "message": "任务状态不在可选范围内。",
                },
            )
        clauses.append("p.status = %s")
        params.append(status)
    keyword = q.strip() if isinstance(q, str) else ""
    if keyword:
        like = f"%{keyword}%"
        clauses.append(
            "(p.id ILIKE %s OR p.video_id ILIKE %s OR p.project_id ILIKE %s "
            "OR COALESCE(pr.name, '') ILIKE %s OR COALESCE(catalog.title, '') ILIKE %s "
            "OR EXISTS (SELECT 1 FROM users owner WHERE owner.id = p.owner_user_id "
            "AND (owner.username ILIKE %s OR COALESCE(owner.display_name, '') ILIKE %s)))"
        )
        params.extend([like] * 7)
    where = " AND ".join(clauses)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        total_row = conn.execute(
            f"SELECT COUNT(*) AS total {_PIPELINE_SUMMARY_FROM} WHERE {where}",
            tuple(params),
        ).fetchone()
        rows = conn.execute(
            _pipeline_summary_select(where)
            + " ORDER BY p.created_at DESC, p.id DESC LIMIT %s OFFSET %s",
            (*params, limit, offset),
        ).fetchall()
        owners = _owner_map(conn, rows)
        counts = _status_counts(conn)
    return {
        "items": [_admin_item(row, owners.get(str(row["owner_user_id"]))) for row in rows],
        "total": int(total_row["total"]) if total_row is not None else 0,
        "limit": limit,
        "offset": offset,
        "statusCounts": counts,
    }
