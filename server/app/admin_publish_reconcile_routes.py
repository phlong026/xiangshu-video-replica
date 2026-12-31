"""结果未知的发布记录：运营核对队列与人工收敛（T23）。

提交已发出但结果未知（读超时/连接中断/worker 回写前崩溃）的记录停在
submission_unknown 终态——自动重投会重复发表，唯一的出口是人工到平台核对：
确认已发表凭平台作品 ID 收敛为 published；确认未发表收敛为 failed（此后
用户走既有 failed→重试路径，构成一次全新的外部提交意图）。
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from app.admin_auth_routes import AdminReader, AdminWriter, admin_to_current_user
from app.db_pg import pg_transaction
from app.db_portable import BusinessConnection
from app.publish_records import (
    PublishRecordResponse,
    list_submission_unknown_records,
    reconcile_submission_unknown,
    record_response,
)

router = APIRouter(prefix="/api/control/publish-records", tags=["admin-publish-reconcile"])


class PublishReconcileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: Literal["published", "failed"]
    platform_item_id: str | None = Field(default=None, max_length=256)
    note: str | None = Field(default=None, max_length=500)


def _operator_records(
    conn: BusinessConnection, records: list[PublishRecordResponse]
) -> list[PublishRecordResponse]:
    """核对员保留平台、提交标识、时间与结果，不能因此取得员工的文案、媒资或账号。"""
    if not records:
        return records
    managed = {
        row[0]
        for row in conn.execute(
            "SELECT pr.id FROM publish_records pr JOIN tenant_memberships tm "
            "ON tm.user_id=pr.user_id WHERE pr.id=ANY(%s)",
            ([record.id for record in records],),
        ).fetchall()
    }
    return [
        record.model_copy(
            update={
                "title": "公司发布任务",
                "description": "",
                "tags": [],
                "account_id": None,
                "account_username": None,
                "video_asset_id": "",
                "cover_asset_id": None,
                "platform_short_url": None,
                "stats": None,
                "error_message": None,
            }
        )
        if record.id in managed
        else record
        for record in records
    ]


@router.get("/submission-unknown")
def list_unknown(actor: AdminReader, limit: int = 50, offset: int = 0) -> dict[str, object]:
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        rows = list_submission_unknown_records(conn, limit=limit, offset=offset)
        total = conn.execute(
            "SELECT count(*) FROM publish_records WHERE status = 'submission_unknown'"
        ).fetchone()[0]
        records = _operator_records(conn, [record_response(row) for row in rows])
    return {
        "records": records,
        "total": int(total),
    }


@router.post("/{record_id}/reconcile")
def reconcile_record(
    record_id: str,
    request: PublishReconcileRequest,
    actor: AdminWriter,
) -> dict[str, object]:
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        # 审计由域函数（reconcile_submission_unknown）写，路由不重复记。
        record = reconcile_submission_unknown(
            conn,
            record_id=record_id,
            actor=admin_to_current_user(actor),
            outcome=request.outcome,
            platform_item_id=request.platform_item_id,
            note=request.note,
        )
        return {"record": _operator_records(conn, [record])[0]}
