"""管理端一键复刻编排任务视图与应急处置接口。

除只读列表外，提供受权限保护且写审计日志的 ``force-cancel`` 接口，
用于终止卡死在非终态的任务并立即释放用户的在途复刻名额。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app import replica_pipeline as rp
from app.admin_auth_routes import AdminReader, AdminWriter
from app.admin_write_contract import write_admin_audit
from app.db_pg import pg_transaction
from app.db_portable import BusinessConnection, BusinessRow
from app.replica_pipeline_routes import (
    _PIPELINE_SUMMARY_FROM,
    _pipeline_summary_select,
    _pipeline_title,
    pipeline_awaiting_action,
)

router = APIRouter(prefix="/api/control", tags=["admin-replica-pipelines"])


class AdminForceCancelRequest(BaseModel):
    reason: str = Field(default="admin_force_cancel", min_length=1, max_length=200)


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


def _admin_item(row: BusinessRow, owner: BusinessRow | None) -> dict[str, object]:
    detail = row["stage_detail"] if isinstance(row["stage_detail"], dict) else {}
    title, _source_title = _pipeline_title(row, detail)
    failure_code = detail.get("failureCode")
    failure_message = detail.get("failureMessage")
    status = str(row["status"])
    return {
        "id": str(row["id"]),
        "title": title,
        "status": status,
        "stage": str(row["stage"]),
        "awaitingAction": pipeline_awaiting_action(status, detail),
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
    """全站一键复刻任务（管理端列表）：状态筛选 + 关键词检索 + 偏移分页。"""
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


@router.post("/replica-pipelines/{pipeline_id}/force-cancel")
def force_cancel_admin_replica_pipeline(
    pipeline_id: str,
    actor: AdminWriter,
    body: AdminForceCancelRequest | None = None,
) -> dict[str, object]:
    """强制终止非终态一键复刻任务，释放租约与客户在途名额，并写入管理员审计日志。"""
    reason = (body.reason if body is not None else "admin_force_cancel").strip()
    if not reason:
        reason = "admin_force_cancel"
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        current = conn.execute(
            "SELECT id, status, stage, owner_user_id FROM replica_pipeline_tasks "
            "WHERE id = %s FOR UPDATE",
            (pipeline_id,),
        ).fetchone()
        if current is None:
            raise HTTPException(
                404,
                detail={"code": "REPLICA_PIPELINE_NOT_FOUND", "message": "编排任务不存在。"},
            )
        previous_status = str(current["status"])
        if previous_status in rp.TERMINAL_STATUSES:
            raise HTTPException(
                409,
                detail={
                    "code": "REPLICA_PIPELINE_ALREADY_TERMINAL",
                    "message": "任务已处于终态，无需终止。",
                },
            )
        conn.execute(
            """
            UPDATE replica_pipeline_tasks SET
                status = %s,
                locked_by = NULL,
                locked_until = NULL,
                finished_at = now(),
                updated_at = now(),
                next_poll_at = now(),
                stage_detail = (COALESCE(stage_detail, '{}'::jsonb) - 'reviewWakePending')
                    || jsonb_build_object(
                        'revokedReason', 'admin_force_cancelled',
                        'cancelledByAdminId', %s,
                        'cancelReason', %s
                    )
            WHERE id = %s
            """,
            (rp.STATUS_CANCELLED, actor.user_id, reason, pipeline_id),
        )
        write_admin_audit(
            raw,
            actor_user_id=actor.user_id,
            action="replica_pipeline.force_cancel",
            entity_type="replica_pipeline",
            entity_id=pipeline_id,
            metadata={
                "previous_status": previous_status,
                "stage": str(current["stage"]),
                "owner_user_id": str(current["owner_user_id"]),
                "reason": reason,
            },
        )
    return {"id": pipeline_id, "status": rp.STATUS_CANCELLED, "previousStatus": previous_status}
