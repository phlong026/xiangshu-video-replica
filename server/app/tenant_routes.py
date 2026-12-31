"""白标管理入口。平台沿用超管依赖，公司仅接受独立的管理会话。"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Coroutine, Iterator
from tempfile import SpooledTemporaryFile
from typing import Annotated, Any, Literal
from uuid import uuid4

import psycopg
from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute
from psycopg.errors import UniqueViolation
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StrictBool,
    StrictInt,
    field_serializer,
)
from starlette.background import BackgroundTask

from app.admin_auth_routes import SuperAdminReader, SuperAdminWriter
from app.admin_write_contract import (
    AdminWriteActor,
    AdminWriteContract,
    http_error,
    write_admin_audit,
)
from app.customer_device_service import highest_device_domain_key, keyed_digest
from app.customer_sub_account_routes import _hash_password_boundary
from app.security_rate_limit import (
    DIMENSION_CONTROL_EXPORT_ACCOUNT,
    consume_rate_limit,
    control_export_account_limit,
    rate_limit_window_seconds,
)
from app.sub_account_permissions import BUSINESS_LABELS
from app.sub_account_quota import MAX_MONTHLY_QUOTA_CREDITS
from app.tenant_auth import (
    COMPANY_PATH,
    CompanyAdmin,
    CompanyLogin,
    CompanyWriter,
    _check_csrf,
    company_cookie,
    csrf_token,
    end_session,
    require_company_web,
    resolve_company,
    service,
    start_session,
)
from app.tenant_guard import company_scope
from app.tenant_metrics import charge_page, member_reports, tenant_reports, write_charge_csv
from app.tenant_recharge import credit_receipt
from app.tenant_service import (
    Grants,
    brand_png,
    change_member,
    create_member,
    lock_tenant,
    record_term,
    revoke_members,
)


class TenantRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()

        async def safe(request: Request) -> Response:
            try:
                response = await handle(request)
                response.headers["Cache-Control"] = "no-store"
                return response
            except RequestValidationError as exc:
                # 内置异常详情中的 input 可能包含整份表单和未散列的初始密码。
                raise http_error(422, "INVALID_TENANT_INPUT", "请核对表单字段和格式。") from exc

        return safe


router = APIRouter(route_class=TenantRoute)
platform = APIRouter(
    prefix="/api/control/platform/tenants", tags=["tenants"], route_class=TenantRoute
)
company = APIRouter(
    prefix=COMPANY_PATH,
    tags=["company"],
    route_class=TenantRoute,
    dependencies=[Depends(require_company_web)],
)


class Write(AdminWriteContract):
    model_config = ConfigDict(extra="forbid")
    confirm: StrictBool = False
    reason: str = Field(default="", max_length=256)


class Account(Write):
    username: str = Field(min_length=3, max_length=32)
    password: SecretStr = Field(min_length=6, max_length=128)

    @field_serializer("password", when_used="json")
    def password_proof(self, value: SecretStr) -> str:
        # 幂等只需比较请求。对口令先做域分离的密钥摘要，避免存下易枚举的裸请求指纹。
        _, key = highest_device_domain_key()
        return keyed_digest(key, "company-account:" + value.get_secret_value())


class Evidence(Write):
    reference: str = Field(min_length=1, max_length=80, pattern=r"\S")


class Term(Evidence):
    valid_until: AwareDatetime


class Opening(Term, Account):
    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,39}$")
    name: str = Field(min_length=1, max_length=48, pattern=r"\S")


class Status(Write):
    status: Literal["ACTIVE", "SUSPENDED"]


class Recharge(Evidence):
    amount_fen: StrictInt = Field(ge=1, le=2147483647)


class Member(Account, Grants):
    display_name: str = Field(min_length=1, max_length=64, pattern=r"\S")


class EditMember(Write, Grants):
    is_active: StrictBool
    businesses: list[str] = Field(max_length=50)
    allow_api_keys: StrictBool
    allow_publish_accounts: StrictBool
    monthly_quota_credits: StrictInt | None = Field(ge=0, le=MAX_MONTHLY_QUOTA_CREDITS)


class Brand(Write):
    name: str = Field(min_length=1, max_length=48, pattern=r"\S")
    primary_color: str | None = Field(pattern=r"^#[0-9a-fA-F]{6}$")
    login_title: str | None = Field(max_length=64)
    login_description: str | None = Field(max_length=140)
    # 空串只作省略字段的内部哨兵，使幂等指纹区分「保留」和显式 null「清除」。
    logo_png: str | None = Field(default="", min_length=1, max_length=699052)


def _write(
    request: Request,
    response: Response,
    actor: AdminWriteActor,
    body: Write,
    action: str,
    run: Callable[[psycopg.Connection, str], dict[str, object]],
    *,
    created: bool = False,
) -> dict[str, object]:
    def business(conn: psycopg.Connection, request_id: str) -> dict[str, object]:
        if isinstance(actor, CompanyAdmin):
            current = resolve_company(
                conn,
                company_cookie(request),
                writing=True,
                allow_expired=action == "company.renewal_request",
            )
            if current.user_id != actor.user_id or current.tenant_id != actor.tenant_id:
                raise http_error(401, "COMPANY_SESSION_CHANGED", "请重新登录。")
            company_scope(conn, actor.tenant_id)
        data = run(conn, request_id)
        metadata = {**data, "reason": body.reason.strip(), "request_id": request_id}
        if isinstance(body, Grants):
            metadata.update(body.model_dump(include=set(Grants.model_fields)))
        write_admin_audit(
            conn,
            actor_user_id=actor.user_id,
            entity_type="tenant",
            action=action,
            entity_id=str(data["id"]),
            metadata=metadata,
        )
        return data

    try:
        return service.write(
            request, response, actor, body, business, success_status=201 if created else 200
        )
    except UniqueViolation as exc:
        if exc.diag.constraint_name not in (
            "users_username_key",
            "tenants_slug_key",
            "tenant_renewals_pkey",
        ):
            raise
        raise http_error(409, "TENANT_CONFLICT", "账号、公司短码或授权凭据已使用。") from exc


@platform.get("")
def list_tenants(actor: SuperAdminReader) -> dict[str, object]:
    with service.transaction() as conn:
        pending = conn.execute(
            "SELECT count(*),coalesce(sum(reserved_credits),0) FROM billing_operations "
            "WHERE payer_user_id IS NULL AND reserved_credits>0 AND state='PENDING'"
        ).fetchone()
        return {
            "tenants": tenant_reports(conn, tenant_id=None),
            "unassigned_count": pending[0] if pending else 0,
            "unassigned_credits": pending[1] if pending else 0,
        }


@platform.post("", status_code=201)
def open_tenant(
    body: Opening, request: Request, response: Response, actor: SuperAdminWriter
) -> dict[str, object]:
    credential = _hash_password_boundary(body.password.get_secret_value())

    def run(conn: psycopg.Connection, request_id: str) -> dict[str, object]:
        tenant_id = "company-" + uuid4().hex
        conn.execute(
            "INSERT INTO users (id,username,display_name,role) VALUES (%s,%s,%s,'customer')",
            (tenant_id, tenant_id, body.name.strip()),
        )
        conn.execute("INSERT INTO wallets (user_id) VALUES (%s)", (tenant_id,))
        conn.execute(
            "INSERT INTO tenants (id,slug,name,valid_until) VALUES (%s,%s,%s,%s)",
            (tenant_id, body.slug, body.name.strip(), body.valid_until),
        )
        uid = create_member(
            conn,
            tenant_id=tenant_id,
            username=body.username,
            display_name=body.username,
            password_hash=credential,
        )
        record_term(
            conn,
            tenant_id=tenant_id,
            actor_id=actor.user_id,
            reference=body.reference,
            valid_until=body.valid_until,
            previous=None,
        )
        return {"id": tenant_id, "user_id": uid, "valid_until": body.valid_until.isoformat()}

    return _write(request, response, actor, body, "tenant.open", run, created=True)


@platform.post("/{tenant_id}/status")
def change_status(
    tenant_id: str, body: Status, request: Request, response: Response, actor: SuperAdminWriter
) -> dict[str, object]:
    def run(conn: psycopg.Connection, request_id: str) -> dict[str, object]:
        lock_tenant(conn, tenant_id)
        conn.execute("UPDATE tenants SET status=%s WHERE id=%s", (body.status, tenant_id))
        conn.execute(
            "UPDATE users SET is_active=%s,updated_at=now() WHERE id=%s",
            (int(body.status == "ACTIVE"), tenant_id),
        )
        if body.status == "SUSPENDED":
            revoke_members(conn, tenant_id, actor_id=actor.user_id, request_id=request_id)
        return {"id": tenant_id, "status": body.status}

    return _write(request, response, actor, body, "tenant.status", run)


@platform.post("/{tenant_id}/renew")
def renew(
    tenant_id: str, body: Term, request: Request, response: Response, actor: SuperAdminWriter
) -> dict[str, object]:
    def run(conn: psycopg.Connection, request_id: str) -> dict[str, object]:
        previous = lock_tenant(conn, tenant_id)
        record_term(
            conn,
            tenant_id=tenant_id,
            actor_id=actor.user_id,
            reference=body.reference,
            valid_until=body.valid_until,
            previous=previous,
        )
        row = conn.execute(
            "UPDATE tenants SET valid_until=%s,renewal_requested_at=NULL WHERE id=%s "
            "RETURNING %s<=clock_timestamp()",
            (body.valid_until, tenant_id, previous),
        ).fetchone()
        if row and row[0]:
            revoke_members(conn, tenant_id, actor_id=actor.user_id, request_id=request_id)
        return {"id": tenant_id, "valid_until": body.valid_until.isoformat()}

    return _write(request, response, actor, body, "tenant.renew", run)


@platform.post("/{tenant_id}/recharge", status_code=201)
def recharge(
    tenant_id: str, body: Recharge, request: Request, response: Response, actor: SuperAdminWriter
) -> dict[str, object]:
    def run(conn: psycopg.Connection, request_id: str) -> dict[str, object]:
        return credit_receipt(
            conn,
            tenant_id=tenant_id,
            actor_id=actor.user_id,
            request_id=request_id,
            reason=body.reason.strip(),
            amount_fen=body.amount_fen,
            reference=body.reference.strip(),
        )

    return _write(request, response, actor, body, "tenant.recharge", run, created=True)


@platform.post("/{tenant_id}/admin")
def handover(
    tenant_id: str, body: Account, request: Request, response: Response, actor: SuperAdminWriter
) -> dict[str, object]:
    credential = _hash_password_boundary(body.password.get_secret_value())

    def run(conn: psycopg.Connection, request_id: str) -> dict[str, object]:
        lock_tenant(conn, tenant_id)
        previous = conn.execute(
            "SELECT user_id FROM tenant_memberships WHERE tenant_id=%s AND "
            "member_type='ADMIN' AND revoked_at IS NULL FOR UPDATE",
            (tenant_id,),
        ).fetchone()
        if previous is None:
            raise http_error(409, "NO_COMPANY_ADMIN", "请核查主管理员任期。")
        old_id = str(previous[0])
        revoke_members(
            conn, tenant_id, actor_id=actor.user_id, request_id=request_id, user_id=old_id
        )
        conn.execute("UPDATE tenant_memberships SET revoked_at=now() WHERE user_id=%s", (old_id,))
        conn.execute("UPDATE users SET is_active=0,updated_at=now() WHERE id=%s", (old_id,))
        uid = create_member(
            conn,
            tenant_id=tenant_id,
            username=body.username,
            display_name=body.username,
            password_hash=credential,
        )
        return {"id": tenant_id, "user_id": uid, "previous_user_id": old_id}

    return _write(request, response, actor, body, "tenant.handover", run)


def _dashboard(token: str) -> dict[str, object]:
    with service.transaction() as conn:
        actor = resolve_company(conn, token)
        company_scope(conn, actor.tenant_id)
        info = tenant_reports(conn, tenant_id=actor.tenant_id)[0]
        charges = info.pop("recent_charges")
        expired = actor.expired or info["status"] == "EXPIRED"
        if expired:
            # 到期管理页只保留身份、期限、续期和钱包摘要，不展示成员及经营数据。
            for key in (
                "charged_credits",
                "member_count",
                "pending_count",
                "paid_fen",
                "pending_payment_count",
                "pending_refund_count",
                "refunded_credits",
                "reconciliation_count",
            ):
                info[key] = 0
        return {
            "csrf_token": csrf_token(token),
            "tenant": info,
            "recent_charges": [] if expired else charges,
            "user_id": actor.user_id,
            "businesses": BUSINESS_LABELS,
            "members": [] if expired else member_reports(conn, actor.tenant_id),
        }


@company.post("/session")
def login(body: CompanyLogin, request: Request, response: Response) -> dict[str, object]:
    return _dashboard(start_session(body, request, response))


@company.get("/session")
def dashboard(request: Request) -> dict[str, object]:
    return _dashboard(company_cookie(request))


class ChargeFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str | None = Field(default=None, min_length=1, max_length=128)


class ChargePage(ChargeFilter):
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=2147483647)


def _charge_reader(conn: psycopg.Connection, request: Request, user_id: str | None) -> CompanyAdmin:
    # 强制校验页面拿到的会话证明，防止另一个标签换公司后下载到新公司的明细。
    actor = resolve_company(conn, _check_csrf(request))
    if actor.expired:
        raise http_error(403, "COMPANY_EXPIRED", "公司授权已到期，请联系平台续期。")
    company_scope(conn, actor.tenant_id)
    if (
        user_id is not None
        and not conn.execute(
            "SELECT 1 FROM tenant_memberships WHERE tenant_id=%s AND user_id=%s",
            (actor.tenant_id, user_id),
        ).fetchone()
    ):
        raise http_error(404, "MEMBER_NOT_FOUND", "成员不存在。")
    return actor


@company.get("/charges")
def charges(request: Request, filters: Annotated[ChargePage, Query()]) -> dict[str, object]:
    with service.transaction() as conn:
        actor = _charge_reader(conn, request, filters.user_id)
        return charge_page(conn, actor.tenant_id, filters.user_id, filters.limit, filters.offset)


@company.get(
    "/charges.csv",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/csv": {"schema": {"type": "string"}}}}},
)
def export_charges(
    request: Request, filters: Annotated[ChargeFilter, Query()]
) -> StreamingResponse:
    # 审计、限流、取数在同一事务完成。再分块发送，慢连接不会占着公司锁及连接池。
    output = SpooledTemporaryFile(max_size=1024 * 1024, mode="w+", encoding="utf-8", newline="")
    try:
        with service.transaction() as conn:
            actor = _charge_reader(conn, request, filters.user_id)
            decision = consume_rate_limit(
                conn,
                dimension=DIMENSION_CONTROL_EXPORT_ACCOUNT,
                identifier=hashlib.sha256(actor.user_id.encode()).hexdigest(),
                limit=control_export_account_limit(),
                window_seconds=rate_limit_window_seconds(),
            )
            if not decision.allowed:
                raise http_error(429, "COMPANY_EXPORT_RATE_LIMITED", "导出过于频繁，请稍后再试。")
            count = write_charge_csv(conn, actor.tenant_id, filters.user_id, output)
            write_admin_audit(
                conn,
                actor_user_id=actor.user_id,
                entity_type="tenant",
                entity_id=actor.tenant_id,
                action="company.charges.export",
                metadata={"user_id": filters.user_id, "total_count": count},
            )
        output.seek(0)
    except BaseException:
        output.close()
        raise

    def chunks() -> Iterator[str]:
        with output:
            while chunk := output.read(65536):
                yield chunk

    return StreamingResponse(
        chunks(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="company-charges.csv"',
            "X-Content-Type-Options": "nosniff",
            "X-Export-Total": str(count),
        },
        background=BackgroundTask(output.close),
    )


@company.delete("/session")
def logout(request: Request, response: Response) -> dict[str, bool]:
    end_session(request, response)
    return {"ok": True}


@company.post("/renewal-request")
def request_renewal(
    body: Write, request: Request, response: Response, actor: CompanyWriter
) -> dict[str, object]:
    def run(conn: psycopg.Connection, request_id: str) -> dict[str, object]:
        conn.execute(
            "UPDATE tenants SET renewal_requested_at=coalesce(renewal_requested_at,now()) "
            "WHERE id=%s",
            (actor.tenant_id,),
        )
        return {"id": actor.tenant_id}

    return _write(request, response, actor, body, "company.renewal_request", run)


@company.post("/members", status_code=201)
def add_member(
    body: Member, request: Request, response: Response, actor: CompanyWriter
) -> dict[str, object]:
    credential = _hash_password_boundary(body.password.get_secret_value())

    def run(conn: psycopg.Connection, request_id: str) -> dict[str, object]:
        uid = create_member(
            conn,
            tenant_id=actor.tenant_id,
            username=body.username,
            display_name=body.display_name,
            password_hash=credential,
            grants=body,
        )
        return {"id": actor.tenant_id, "user_id": uid}

    return _write(request, response, actor, body, "company.create_member", run, created=True)


@company.post("/members/{user_id}")
def edit_member(
    user_id: str, body: EditMember, request: Request, response: Response, actor: CompanyWriter
) -> dict[str, object]:
    def run(conn: psycopg.Connection, request_id: str) -> dict[str, object]:
        change_member(
            conn,
            actor.tenant_id,
            actor_id=actor.user_id,
            user_id=user_id,
            grants=body,
            active=body.is_active,
            request_id=request_id,
        )
        return {"id": actor.tenant_id, "user_id": user_id, "is_active": body.is_active}

    return _write(request, response, actor, body, "company.edit_member", run)


@company.post("/brand")
def edit_brand(
    body: Brand, request: Request, response: Response, actor: CompanyWriter
) -> dict[str, object]:
    png = brand_png(body.logo_png or None)

    def run(conn: psycopg.Connection, request_id: str) -> dict[str, object]:
        row = conn.execute(
            "UPDATE tenants SET name=%s,primary_color=%s,login_title=%s,login_description=%s,"
            "logo_png=CASE WHEN %s THEN %s ELSE logo_png END,version=version+1 WHERE id=%s "
            "RETURNING version",
            (
                body.name.strip(),
                body.primary_color,
                body.login_title,
                body.login_description,
                "logo_png" in body.model_fields_set,
                png,
                actor.tenant_id,
            ),
        ).fetchone()
        assert row is not None
        conn.execute(
            "UPDATE users SET display_name=%s,updated_at=now() WHERE id=%s",
            (body.name.strip(), actor.tenant_id),
        )
        return {"id": actor.tenant_id, "version": row[0]}

    return _write(request, response, actor, body, "company.brand", run)


router.include_router(platform)
router.include_router(company)
