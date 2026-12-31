"""公司管理会话。账号复用员工身份，凭证、权限与平台及创作端分别核验。"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from typing import Annotated

import psycopg
from fastapi import Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.admin_write_contract import AdminService, http_error, write_admin_audit
from app.customer_auth_routes import (
    _DUMMY_PASSWORD_HASH,
    _login_account_identifier,
    _refund_login_reservation,
    _require_browser_origin,
    _reserve_login_admission,
)
from app.db_pg import is_customer_production
from app.ops_metrics import get_or_create_request_id
from app.password_hashing import verify_password
from app.security_rate_limit import DIMENSION_LOGIN_ACCOUNT, record_auth_failure

COMPANY_PATH = "/api/company"
_COOKIE = "company_session"
_TTL = 8 * 3600
service = AdminService("TENANT_UNAVAILABLE", "公司管理服务暂不可用。")


class CompanyLogin(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=32)
    password: SecretStr = Field(min_length=1, max_length=128)


@dataclass(frozen=True)
class CompanyAdmin:
    tenant_id: str
    user_id: str
    expired: bool


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def csrf_token(token: str) -> str:
    return hmac.new(token.encode(), b"company-csrf:v1", hashlib.sha256).hexdigest()


def require_company_web(request: Request, response: Response) -> None:
    # 独立请求头留在跨域白名单之外，保护尚无会话的登录请求。
    if request.headers.get("X-Company-Web") != "1":
        raise http_error(403, "COMPANY_WEB_REQUIRED", "请从公司管理页重试。")
    _require_browser_origin(request)
    response.headers["Cache-Control"] = "no-store"


def _session_error() -> None:
    raise http_error(401, "COMPANY_SESSION_REQUIRED", "请重新登录公司管理。")


def company_cookie(request: Request) -> str:
    return request.cookies.get(_COOKIE, "")


# 每次请求都校验当前任期和账号状态。锁顺序与换管、停用一致，先锁公司再锁成员。
_ACCOUNT = """
 FROM tenant_memberships m JOIN tenants t ON t.id=m.tenant_id
 JOIN users u ON u.id=m.user_id AND u.parent_user_id=t.id
 JOIN users payer ON payer.id=t.id
 WHERE m.member_type='ADMIN' AND m.revoked_at IS NULL AND t.status='ACTIVE'
 AND u.is_active=1 AND u.account_type='SUB' AND u.role='customer'
 AND u.registration_source='admin_create' AND u.password_hash IS NOT NULL
 AND payer.is_active=1 AND payer.role='customer' AND payer.account_type='MASTER'
"""


def start_session(body: CompanyLogin, request: Request, response: Response) -> str:
    username = body.username.strip()
    window = _reserve_login_admission(username)
    with service.transaction() as conn:
        row = conn.execute(
            "SELECT t.id, u.id, u.password_hash" + _ACCOUNT + "AND u.username=%s", (username,)
        ).fetchone()
    encoded = str(row[2]) if row else _DUMMY_PASSWORD_HASH
    if not verify_password(body.password.get_secret_value(), encoded) or row is None:
        with service.transaction() as conn:
            record_auth_failure(
                conn,
                dimension=DIMENSION_LOGIN_ACCOUNT,
                identifier=_login_account_identifier(username),
                request_id=get_or_create_request_id(request),
            )
        raise http_error(401, "INVALID_CREDENTIALS", "公司管理账号或密码错误，或已停用。")

    token = secrets.token_urlsafe(32)
    with service.transaction() as conn:
        conn.execute("SELECT id FROM tenants WHERE id=%s FOR UPDATE", (row[0],))
        current = conn.execute(
            "SELECT t.id, u.id, u.password_hash"
            + _ACCOUNT
            + "AND u.id=%s FOR SHARE OF u, m, payer",
            (row[1],),
        ).fetchone()
        # 连接池可能交替返回原生 tuple 与可按列名读取的行，须按字段值比较。
        if current is None or tuple(current) != tuple(row):
            _session_error()
        # 换公司时也吊销浏览器里上一家公司的旧凭证。
        conn.execute(
            "DELETE FROM tenant_admin_sessions WHERE session_digest=%s",
            (_digest(company_cookie(request)),),
        )
        conn.execute(
            "INSERT INTO tenant_admin_sessions (user_id,session_digest,password_digest,expires_at)"
            " VALUES (%s,%s,%s,now()+%s * interval '1 second') ON CONFLICT (user_id) DO UPDATE"
            " SET session_digest=excluded.session_digest, password_digest=excluded.password_digest,"
            " expires_at=excluded.expires_at, created_at=now()",
            (row[1], _digest(token), _digest(encoded), _TTL),
        )
        _refund_login_reservation(conn, username, window_start=window)
        write_admin_audit(
            conn,
            actor_user_id=str(row[1]),
            entity_type="tenant",
            entity_id=str(row[0]),
            action="company.login",
            metadata={},
        )
    response.set_cookie(
        _COOKIE,
        token,
        max_age=_TTL,
        httponly=True,
        samesite="strict",
        secure=is_customer_production(),
        path=COMPANY_PATH,
    )
    return token


def resolve_company(
    conn: psycopg.Connection, token: str, *, writing: bool = False, allow_expired: bool = False
) -> CompanyAdmin:
    digest = _digest(token)
    lookup = conn.execute(
        "SELECT m.tenant_id FROM tenant_admin_sessions s "
        "JOIN tenant_memberships m ON m.user_id=s.user_id "
        "WHERE s.session_digest=%s AND s.expires_at>clock_timestamp()",
        (digest,),
    ).fetchone()
    if not lookup:
        raise http_error(401, "COMPANY_SESSION_REQUIRED", "请重新登录公司管理。")
    conn.execute(
        "SELECT id FROM tenants WHERE id=%s " + ("FOR UPDATE" if writing else "FOR SHARE"),
        (lookup[0],),
    )
    current = conn.execute(
        "SELECT t.id,u.id,t.valid_until<=clock_timestamp(),u.password_hash"
        + _ACCOUNT
        + "AND t.id=%s AND u.id=(SELECT s.user_id FROM tenant_admin_sessions s "
        "WHERE s.session_digest=%s AND s.password_digest=encode(sha256(convert_to("
        "u.password_hash,'UTF8')),'hex') AND s.expires_at>clock_timestamp() FOR SHARE) "
        "FOR SHARE OF u,m,payer",
        (lookup[0], digest),
    ).fetchone()
    if not current:
        raise http_error(401, "COMPANY_SESSION_REQUIRED", "请重新登录公司管理。")
    if writing and current[2] and not allow_expired:
        raise http_error(403, "COMPANY_EXPIRED", "公司授权已到期，请联系平台续期。")
    return CompanyAdmin(str(current[0]), str(current[1]), bool(current[2]))


def _check_csrf(request: Request) -> str:
    token = company_cookie(request)
    if not token:
        _session_error()
    supplied = request.headers.get("X-Company-CSRF", "")
    if not supplied.isascii() or not hmac.compare_digest(supplied, csrf_token(token)):
        raise http_error(403, "COMPANY_CSRF_INVALID", "公司会话已变化，请刷新后重试。")
    return token


def require_company_writer(request: Request) -> CompanyAdmin:
    # 先鉴权再进行密码散列、图片解码或读取幂等快照。变更事务内再次校验。
    with service.transaction() as conn:
        return resolve_company(
            conn,
            _check_csrf(request),
            writing=True,
            allow_expired=request.url.path == COMPANY_PATH + "/renewal-request",
        )


CompanyWriter = Annotated[CompanyAdmin, Depends(require_company_writer)]


def end_session(request: Request, response: Response) -> None:
    token = _check_csrf(request)
    with service.transaction() as conn:
        actor = resolve_company(conn, token)
        conn.execute("DELETE FROM tenant_admin_sessions WHERE session_digest=%s", (_digest(token),))
        write_admin_audit(
            conn,
            actor_user_id=actor.user_id,
            entity_type="tenant",
            entity_id=actor.tenant_id,
            action="company.logout",
            metadata={},
        )
    response.delete_cookie(
        _COOKIE,
        path=COMPANY_PATH,
        httponly=True,
        samesite="strict",
        secure=is_customer_production(),
    )
