"""T34 — admin customer session API.

Read-only endpoint for operators and auditors to view the live customer
session state (revision 029 ``customer_session_state``: one row per device,
re-parented 2026-09-12) joined to the bound device.

Fail-closed runtime: SQLite/missing DSN returns 503 SESSION_SERVICE_UNAVAILABLE
instead of falling back to legacy control identity (the T12/T18 precedent).
"""

from __future__ import annotations

import logging
from typing import TypedDict

import psycopg
from fastapi import APIRouter, Request, Response
from pydantic import Field, StrictInt

from app.admin_auth_routes import AdminReader, CustomerWriter
from app.admin_write_contract import (
    AdminService,
    AdminWriteContract,
    transaction_now_iso,
)
from app.api_errors import http_error as _http
from app.customer_session_service import ONLINE_SESSION_PREDICATE, revoke_session
from app.db_pg import MissingDatabaseConfigError, pg_transaction
from app.sql_pagination import PAGE_CLAUSE, OffsetPage, page_bounds

router = APIRouter(prefix="/api/control", tags=["admin-sessions"])
logger = logging.getLogger(__name__)

DEFAULT_LIST_LIMIT = 20
MAX_LIST_LIMIT = 100
SESSION_SERVICE_UNAVAILABLE = "SESSION_SERVICE_UNAVAILABLE"
SESSION_SERVICE_UNAVAILABLE_MESSAGE = "Session management requires the PostgreSQL runtime."


class CustomerSessionListItem(TypedDict):
    session_id: str
    user_id: str
    username: str
    device_id: str
    session_epoch: int
    lease_until: str
    last_heartbeat_at: str
    created_at: str
    updated_at: str
    device_name: str
    platform: str
    slot_no: int
    device_status: str


class SessionRevokeRequest(AdminWriteContract):
    session_epoch: StrictInt = Field(ge=1)


_service = AdminService(SESSION_SERVICE_UNAVAILABLE, SESSION_SERVICE_UNAVAILABLE_MESSAGE)


@router.post("/customer-sessions/{session_id}/revoke")
def revoke_customer_session(
    session_id: str,
    body: SessionRevokeRequest,
    request: Request,
    response: Response,
    actor: CustomerWriter,
) -> dict[str, object]:
    def business(conn: psycopg.Connection, request_id: str) -> dict[str, object]:
        row = conn.execute(
            "SELECT user_id, device_id, session_epoch FROM customer_session_state "
            "WHERE session_id=%s FOR UPDATE",
            (session_id,),
        ).fetchone()
        if row is None:
            raise _http(404, "CUSTOMER_SESSION_NOT_FOUND", "Customer session no longer exists.")
        if int(row[2]) != body.session_epoch:
            raise _http(
                409, "CUSTOMER_SESSION_CHANGED", "Session changed; refresh before retrying."
            )
        revoke_session(
            conn,
            user_id=str(row[0]),
            device_id=str(row[1]),
            actor_user_id=actor.user_id,
            reason=body.reason.strip(),
            request_id=request_id,
            now_iso=transaction_now_iso(conn),
        )
        logger.warning(
            "customer session ended: user=%s actor=%s request=%s", row[0], actor.user_id, request_id
        )
        return {"user_id": str(row[0]), "session_epoch": int(row[2]) + 1, "request_id": request_id}

    return _service.write(request, response, actor, body, business)


@router.get("/customer-sessions/live", response_model=OffsetPage[CustomerSessionListItem])
def list_live_sessions(
    actor: AdminReader,
    keyword: str = "",
    limit: int = DEFAULT_LIST_LIMIT,
    offset: int = 0,
) -> dict[str, object]:
    """Overview of every currently online customer session (A11, 2026-09-02).

    Same liveness semantics as the per-customer view: the session must still
    be valid *and* show activity within the 10-minute window
    (``ONLINE_SESSION_PREDICATE``; the 7-day sliding contract made a bare
    lease check恒真). Across all users instead of one — the console
    "今日概览/会话" entry point so operators no longer need to know a
    customer id upfront.

    ``keyword`` 同时匹配用户名与公司名（方案 P1 登录与设备改造：用名称找人），
    客户编号只在详情链路里出现。
    """
    return _session_page(limit, offset, keyword=keyword)


@router.get("/customers/{user_id}/sessions", response_model=OffsetPage[CustomerSessionListItem])
def list_customer_sessions(
    user_id: str,
    actor: AdminReader,
    status: str | None = None,
    limit: int = DEFAULT_LIST_LIMIT,
    offset: int = 0,
) -> dict[str, object]:
    """List the online session state for a target customer.

    The 20260912 model keeps one session row per device
    (``customer_session_state``, primary key *is* ``device_id``); device
    columns come from the bound ``customer_devices`` row and ``status``
    filters on the device status (BOUND/UNBOUND/REVOKED). Both admin and
    auditor roles can read (read-only).

    "Online" is judged on the PostgreSQL clock: the session must still be
    valid (logout/revocation/expiry pull lease_until into the past, the
    T16/T19 pattern, instead of deleting the row) *and* have recent activity
    — the 7-day sliding contract makes a bare lease check 恒真, so the
    10-minute activity window (``ONLINE_SESSION_PREDICATE``) carries the
    "currently online" meaning.
    """
    return _session_page(limit, offset, user_id=user_id, status=status)


def _session_page(
    limit: int,
    offset: int,
    *,
    user_id: str | None = None,
    status: str | None = None,
    keyword: str = "",
) -> dict[str, object]:
    bounded_limit, bounded_offset = page_bounds(limit, offset, max_limit=MAX_LIST_LIMIT)
    clauses = ["cd.status = 'BOUND'", ONLINE_SESSION_PREDICATE]
    params: list[object] = []
    if user_id is not None:
        clauses.insert(0, "css.user_id = %s")
        params.append(user_id)
        if status:
            clauses.append("cd.status = %s")
            params.append(status)
    elif keyword.strip():
        pattern = f"%{keyword.strip()}%"
        clauses.append("(u.username ILIKE %s OR u.display_name ILIKE %s OR css.user_id ILIKE %s)")
        params.extend([pattern, pattern, pattern])

    where = f"WHERE {' AND '.join(clauses)}"
    # 全局搜索依赖用户名及公司名，单客户计数只需要会话和设备。
    user_join = "JOIN users u ON u.id = css.user_id"
    count_join = user_join if user_id is None else ""
    try:
        with pg_transaction() as conn:
            rows = conn.execute(
                f"""
                SELECT css.session_id, css.user_id, u.username,
                       css.device_id, css.session_epoch,
                       css.lease_until, css.last_heartbeat_at,
                       css.created_at, css.updated_at,
                       cd.display_name, cd.platform, cd.slot_no, cd.status
                FROM customer_session_state css
                JOIN customer_devices cd ON cd.id = css.device_id
                {user_join}
                {where}
                ORDER BY css.created_at DESC, css.session_id
                {PAGE_CLAUSE}
                """,
                (*params, bounded_limit, bounded_offset),
            ).fetchall()

            total_row = conn.execute(
                f"""
                SELECT COUNT(*) FROM customer_session_state css
                JOIN customer_devices cd ON cd.id = css.device_id
                {count_join}
                {where}
                """,
                tuple(params),
            ).fetchone()
    except (RuntimeError, MissingDatabaseConfigError) as exc:
        raise _http(
            503,
            SESSION_SERVICE_UNAVAILABLE,
            SESSION_SERVICE_UNAVAILABLE_MESSAGE,
        ) from exc

    items = [
        {
            "session_id": str(row[0]),
            "user_id": str(row[1]),
            "username": row[2],
            "device_id": str(row[3]),
            "session_epoch": int(row[4]),
            "lease_until": str(row[5]) if row[5] is not None else "",
            "last_heartbeat_at": str(row[6]) if row[6] is not None else "",
            "created_at": str(row[7]) if row[7] is not None else "",
            "updated_at": str(row[8]) if row[8] is not None else "",
            "device_name": row[9],
            "platform": str(row[10]),
            "slot_no": int(row[11]),
            "device_status": str(row[12]),
        }
        for row in rows
    ]

    total = int(total_row[0]) if total_row is not None else 0

    return {
        "items": items,
        "total": total,
        "limit": bounded_limit,
        "offset": bounded_offset,
    }
