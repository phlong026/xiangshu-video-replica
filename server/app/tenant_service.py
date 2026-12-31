"""公司主体、任期和授权。所有变更沿用调用方事务，不移动旧任务或钱包。"""

from __future__ import annotations

import base64
import binascii
import struct
from datetime import datetime
from uuid import uuid4

import psycopg
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from app.admin_write_contract import http_error, transaction_now_iso
from app.api_key_service import revoke_all_api_keys
from app.customer_auth_routes import _normalize_username
from app.customer_session_service import REASON_SUB_ACCOUNT_DEACTIVATED, revoke_session
from app.customer_sub_account_routes import (
    _normalize_display_name,
    _validated_businesses,
    _write_permissions,
)
from app.sub_account_quota import MAX_MONTHLY_QUOTA_CREDITS
from app.tenant_guard import company_scope, freeze_schedules


class Grants(BaseModel):
    model_config = ConfigDict(extra="forbid")
    businesses: list[str] = Field(default_factory=list, max_length=50)
    allow_api_keys: StrictBool = False
    allow_publish_accounts: StrictBool = False
    monthly_quota_credits: StrictInt | None = Field(
        default=None, ge=0, le=MAX_MONTHLY_QUOTA_CREDITS
    )


def lock_tenant(conn: psycopg.Connection, tenant_id: str, *, active: bool = False) -> datetime:
    row = conn.execute(
        "SELECT t.valid_until,t.status='ACTIVE' AND t.valid_until>clock_timestamp() "
        "AND u.is_active=1 FROM tenants t JOIN users u ON u.id=t.id WHERE t.id=%s "
        "FOR UPDATE OF t,u",
        (tenant_id,),
    ).fetchone()
    if not row:
        raise http_error(404, "TENANT_NOT_FOUND", "公司不存在。")
    if active and not row[1]:
        raise http_error(409, "TENANT_INACTIVE", "公司已停用或到期，请先核对授权状态。")
    assert isinstance(row[0], datetime)
    return row[0]


def record_term(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    actor_id: str,
    reference: str,
    valid_until: datetime,
    previous: datetime | None,
) -> None:
    company_scope(conn, tenant_id)
    # 期限只允许向前延长，以外部凭据而非页面请求号去重。续期不改充值单。
    inserted = conn.execute(
        "INSERT INTO tenant_renewals (reference,tenant_id,actor_user_id,previous_until,valid_until)"
        " SELECT %s,%s,%s,%s,%s WHERE %s>clock_timestamp() AND %s>coalesce(%s::timestamptz,now())",
        (
            reference.strip(),
            tenant_id,
            actor_id,
            previous,
            valid_until,
            valid_until,
            valid_until,
            previous,
        ),
    )
    if not inserted.rowcount:
        raise http_error(422, "INVALID_TERM", "授权截止时间必须晚于当前时间和原截止时间。")


def set_grants(conn: psycopg.Connection, uid: str, grants: Grants) -> None:
    _write_permissions(
        conn,
        sub_account_id=uid,
        businesses=_validated_businesses(grants.businesses),
        allow_api_keys=grants.allow_api_keys,
        allow_publish_accounts=grants.allow_publish_accounts,
    )
    if grants.monthly_quota_credits is None:
        conn.execute("DELETE FROM sub_account_quotas WHERE user_id=%s", (uid,))
    else:
        conn.execute(
            "INSERT INTO sub_account_quotas (user_id,monthly_credits) VALUES (%s,%s) "
            "ON CONFLICT (user_id) DO UPDATE SET monthly_credits=excluded.monthly_credits, "
            "updated_at=now()",
            (uid, grants.monthly_quota_credits),
        )


def create_member(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    username: str,
    password_hash: str,
    display_name: str,
    grants: Grants | None = None,
) -> str:
    uid = "sub-" + uuid4().hex
    conn.execute(
        "INSERT INTO users (id,username,display_name,parent_user_id,account_type,role,"
        "is_active,password_hash,registration_source) VALUES (%s,%s,%s,%s,"
        "'SUB','customer',1,%s,'admin_create')",
        (
            uid,
            _normalize_username(username),
            _normalize_display_name(display_name),
            tenant_id,
            password_hash,
        ),
    )
    conn.execute(
        "INSERT INTO tenant_memberships(user_id,tenant_id,member_type) VALUES (%s,%s,%s)",
        (uid, tenant_id, "ADMIN" if grants is None else "EMPLOYEE"),
    )
    set_grants(conn, uid, grants or Grants())
    return uid


def revoke_members(
    conn: psycopg.Connection,
    tenant_id: str,
    *,
    actor_id: str,
    request_id: str,
    user_id: str | None = None,
) -> None:
    members = conn.execute(
        "SELECT u.id FROM users u JOIN tenant_memberships m ON m.user_id=u.id "
        "WHERE m.tenant_id=%s AND m.revoked_at IS NULL "
        "AND (%s::text IS NULL OR u.id=%s) ORDER BY u.id FOR UPDATE OF u",
        (tenant_id, user_id, user_id),
    ).fetchall()
    ids = [str(row[0]) for row in members]
    now = transaction_now_iso(conn)
    conn.execute("DELETE FROM tenant_admin_sessions WHERE user_id=ANY(%s)", (ids,))
    conn.execute(
        "UPDATE customer_devices SET status='REVOKED',revoked_at=%s "
        "WHERE user_id=ANY(%s) AND status='BOUND'",
        (now, ids),
    )
    for uid in ids:
        revoke_session(
            conn,
            user_id=uid,
            actor_user_id=actor_id,
            request_id=request_id,
            reason=REASON_SUB_ACCOUNT_DEACTIVATED,
            now_iso=now,
        )
        revoke_all_api_keys(conn, user_id=uid)
    freeze_schedules(conn, ids)


def change_member(
    conn: psycopg.Connection,
    tenant_id: str,
    *,
    actor_id: str,
    user_id: str,
    grants: Grants,
    active: bool,
    request_id: str,
) -> None:
    member = conn.execute(
        "SELECT m.member_type FROM tenant_memberships m JOIN users u ON u.id=m.user_id "
        "WHERE m.tenant_id=%s AND m.user_id=%s AND m.revoked_at IS NULL FOR UPDATE OF u",
        (tenant_id, user_id),
    ).fetchone()
    if not member:
        raise http_error(404, "MEMBER_NOT_FOUND", "成员不存在。")
    if member[0] == "ADMIN" and not active:
        raise http_error(403, "ADMIN_REQUIRED", "主管理员必须由平台办理交接。")
    set_grants(conn, user_id, grants)
    conn.execute(
        "UPDATE users SET is_active=%s,updated_at=now() WHERE id=%s", (int(active), user_id)
    )
    if not active:
        revoke_members(conn, tenant_id, actor_id=actor_id, request_id=request_id, user_id=user_id)
    else:
        if not grants.allow_api_keys:
            revoke_all_api_keys(conn, user_id=user_id)
        if not grants.allow_publish_accounts:
            freeze_schedules(conn, [user_id])


def brand_png(raw: str | None) -> bytes | None:
    """只接受有界的静态 PNG，丢弃文本、配置、动画等扩展块后重新编码。"""
    if raw is None:
        return None
    import cv2
    import numpy as np

    try:
        data = base64.b64decode(raw, validate=True)
        if not data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR") or len(data) > 524288:
            raise ValueError
        width, height = struct.unpack(">II", data[16:24])
        if not (1 <= width <= 512 and 1 <= height <= 512):
            raise ValueError
        image = bytearray(data[:8])
        pos = 8
        while pos < len(data):
            size = struct.unpack(">I", data[pos : pos + 4])[0]
            end = pos + size + 12
            chunk = data[pos + 4 : pos + 8]
            if end > len(data) or (pos > 8 and chunk == b"IHDR") or chunk == b"acTL":
                raise ValueError
            if chunk in (b"IHDR", b"PLTE", b"tRNS", b"IDAT", b"IEND"):
                image.extend(data[pos:end])
            pos = end
        decoded = cv2.imdecode(np.frombuffer(image, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
        if decoded is None or decoded.shape[:2] != (height, width):
            raise ValueError
        success, png = cv2.imencode(".png", decoded)
        if not success or png.nbytes > 524288:
            raise ValueError
        return png.tobytes()
    except (ValueError, binascii.Error, cv2.error, struct.error) as exc:
        raise http_error(422, "INVALID_LOGO", "请使用不超过 512 KB、512 像素的静态 PNG。") from exc
