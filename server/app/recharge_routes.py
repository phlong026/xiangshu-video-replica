from __future__ import annotations

import base64
import csv
import io
import json
import logging
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, cast
from uuid import uuid4

import cv2
import numpy as np
import psycopg
import qrcode  # type: ignore[import-untyped]
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, StrictInt

import app.wechat_native_provider  # noqa: F401

# Import to trigger provider registration
import app.zpay_provider  # noqa: F401
from app.admin_dates import SHANGHAI
from app.auth import ReadDatabase, ShortAuthUser
from app.csv_export import spreadsheet_safe_cell
from app.customer_fence import (
    BusinessDbDep,
    CustomerSessionSnapshot,
    customer_read_transaction,
    customer_session_snapshot,
    fenced_pg_transaction,
)
from app.customer_idempotency import (
    EnvelopeRecord,
    IdempotencyKeyError,
    complete_envelope,
    customer_aead_key,
    envelope_aad,
    highest_customer_aead_key,
    idempotency_key_digests,
    insert_envelope,
    load_envelope,
    open_response,
    recovery_window_seconds,
    request_hash,
    seal_response,
)
from app.customer_ledger import (
    ENTRY_KEY_SQL,
    LEDGER_ROW_FROM,
    LEDGER_ROW_SELECT,
    LEDGER_TASK_ID_SQL,
    LEDGER_TRANSACTION_FROM,
    LedgerBusiness,
    LedgerOutcomeFilter,
    disable_jit,
    entry_ctes,
    ledger_filter_clauses,
    ledger_row_response,
    outcome_placeholders,
    read_ledger_page,
)
from app.db_pg import pg_transaction
from app.db_portable import (
    BusinessConnection,
    BusinessRow,
    IntegrityConstraintError,
    is_unique_conflict_on,
)
from app.ops_metrics import set_current_trace_fields
from app.payment_provider import (
    DeploymentConfig,
    MerchantConfig,
    PaymentCodeError,
    PaymentFormResult,
    PaymentProvider,
    get_payment_provider,
)
from app.permissions import require_not_auditor
from app.recharge_packages import RechargePackage, build_package_snapshot, read_package
from app.security_rate_limit import _server_now, client_ip_from_request
from app.settings import (
    SettingsRepository,
    custom_recharge_billing_settings,
    effective_customer_billing_settings,
)
from app.sql_pagination import PAGE_CLAUSE
from app.sub_account_permissions import SERVICE_FEATURE
from app.sub_account_quota import read_quota_used
from app.tenant_guard import ledger_actor, spendable
from app.usage_billing import resolve_wallet_owner
from app.wallet_routes import (
    ConsumptionByBusinessItem,
    ConsumptionByBusinessResponse,
    WalletLedgerPage,
    WalletResponse,
    WalletTransactionPage,
)
from app.wechat_native_client import (
    NATIVE_ORDER_MIN_REMAINING_SECONDS,
    NATIVE_ORDER_VALIDITY_SECONDS,
)
from app.zpay import generate_merchant_order_no
from app.zpay_payments import (
    read_recharge_order,
    serialize_recharge_order,
    settle_wechat_order_from_verified_query,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["recharge"])
# 导出 CSV 的列：与文档字符串一致，且**不含**内部 actor_user_id（操作人给显示名）。
_CSV_HEADER = (
    "时间",
    "类型",
    "可用积分变化",
    "待结算变化",
    "业务",
    "Token 组",
    "任务 ID",
    "凭证版本",
    "认证来源",
    "操作人",
)
MAX_ORDER_NUMBER_ATTEMPTS = 3
IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"
REPLAY_HEADER = "X-Idempotent-Replay"
RECHARGE_OPERATION = "recharge:create"

# ``recharge_orders.amount_fen`` is an int4 column (migration 022); a value
# beyond this bound would surface as a PostgreSQL IntegerFieldOverflow 500
# instead of a 422 - the same class of gap PR #54 closed for admin
# adjustments (wallet int4 overflow). ``credits`` is bounded by the same
# constant because ``credits = amount_fen // charged_unit_price_fen``.
INT4_MAX_FEN = 2_147_483_647


class CreateRechargeOrderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount_fen: StrictInt
    # 套餐下单（客户通道）：指名管理员配置的档位；amount_fen 必须等于套餐金额，
    # credits/权益以套餐为准并冻结进 package_snapshot_json。不选套餐时保持自定义金额。
    package_id: str | None = None


class RechargeOrderResponse(BaseModel):
    order_no: str
    status: Literal["PENDING"]
    amount_fen: int
    credits: int
    gateway_url: str
    method: Literal["POST"]
    form_fields: dict[str, str]


class RechargeOrderStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_no: str
    status: Literal["PENDING", "PAID", "FAILED", "CLOSED"]
    amount_fen: int
    credits: int
    channel: str
    created_at: str
    paid_at: str | None
    # 只有管理端「查单补单」端点会填（2026-11-16 评审 P3）：本地状态与本次
    # 网关查询结果是两个维度——网关确认未付 ≠ 订单已不可付（zpay 码无过期、
    # 微信存在竞态窗口），运营必须能从响应里分开读这两件事。其余端点缺省
    # None（未发起网关查询）。
    gateway_paid: bool | None = None


class RechargeOrderPage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[RechargeOrderStatusResponse]
    total: int
    limit: int
    offset: int


class CustomerPaymentCodeResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_no: str
    amount_fen: int
    credits: int
    qr_image_url: str
    payment_url: str


class CustomerProfileResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str
    username: str
    display_name: str
    joined_at: str
    activation_code_masked: str | None
    activation_status: str | None
    activated_at: str | None
    device_slots_used: int
    device_slots_total: int | None
    # CW-062 sub-account identity: mirrors the password-login response so a
    # restored session (heartbeat + profile) can badge the workspace without
    # a second round-trip. A master answers 'MASTER' with no parent.
    account_type: str = "MASTER"
    parent_user_id: str | None = None
    parent_display_name: str | None = None
    # Phase 3a monthly quota view: only a sub-account session carries these
    # (a master owns the wallet and is never capped, so it answers null/null).
    # A sub-account without a quota row answers null for the cap while
    # ``quota_used_credits`` still reports the month's consumption.
    monthly_quota_credits: int | None = None
    quota_used_credits: int | None = None


class UpdateCustomerProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str


def get_zpay_provider() -> PaymentProvider:
    """Dependency: get the ZPay payment provider."""
    return get_payment_provider("zpay")


ZPayProviderDep = Annotated[PaymentProvider, Depends(get_zpay_provider)]


# ---------------------------------------------------------------------------
# Shared recharge-order creation core (T22 review: the customer route and the
# internal route previously duplicated ~99 lines and the copy drifted - the
# drift broke the collision retry on PostgreSQL twice over). Both routes now
# share the staged helpers below and keep the transaction/retry shape
# identical: the retry loop sits OUTSIDE ``db.write()`` so every attempt runs
# in a fresh fenced transaction (a failed INSERT aborts the PG transaction,
# an in-transaction retry would hit InFailedSqlTransaction).
# ---------------------------------------------------------------------------


def _stage_recharge_preconditions(
    conn: BusinessConnection,
    *,
    amount_fen: int,
    provider: PaymentProvider,
    customer_user_id: str | None = None,
    validate_amount: bool = True,
) -> tuple[dict[str, int], MerchantConfig, DeploymentConfig]:
    """Billing settings + amount validation + provider configuration, shared."""
    settings_repo = SettingsRepository(conn)
    billing = (
        settings_repo.read_customer_billing_settings(
            user_id=customer_user_id, for_custom_recharge=validate_amount
        )
        if customer_user_id is not None
        else custom_recharge_billing_settings(settings_repo.read_billing_settings())
    )
    if customer_user_id is not None:
        try:
            billing = effective_customer_billing_settings(
                billing,
                user_id=customer_user_id,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "ACCEPTANCE_PAYMENT_CONFIGURATION_INVALID",
                    "message": "The controlled payment rehearsal is not configured safely.",
                },
            ) from exc
    if validate_amount:
        validate_recharge_amount(amount_fen, billing)
    elif amount_fen < billing["min_recharge_fen"]:
        # 套餐单豁免步长/整除校验，但生效起充额下限仍生效：低于起充额的套餐
        # 不得在客户价格调整后被下单（数据库 CHECK 会直接拒绝，必须在路由层
        # 先给出 422 语义而不是 500）。
        raise HTTPException(
            status_code=422,
            detail={
                "code": "RECHARGE_PACKAGE_BELOW_MINIMUM",
                "message": "该套餐金额低于当前起充金额，请选择其他档位。",
            },
        )
    try:
        merchant = provider.load_merchant_config(conn)
        deployment = provider.load_deployment_config()
    except ValueError as exc:
        # 红线：供应商名称既不得出现在对外响应文案里，也不得出现在日志里
        # （AGENTS.md 三者并列：API 响应 / 界面文案 / 日志）。上游 ValueError
        # 的消息文本本身可能带供应商名，因此这里只记异常类型，不记 str(exc)。
        logger.warning(
            "Recharge precondition failed on payment provider config: %s", type(exc).__name__
        )
        raise HTTPException(
            status_code=503,
            detail={
                "code": "PAYMENT_CHANNEL_UNAVAILABLE",
                "message": "在线充值通道暂时不可用，请稍后再试或联系客服。",
            },
        ) from exc
    return billing, merchant, deployment


def _insert_recharge_order(
    conn: BusinessConnection,
    *,
    user_id: str,
    amount_fen: int,
    pricing_scope: Literal["INTERNAL", "CUSTOMER_STANDARD"],
    merchant_order_no: str,
    billing: dict[str, int],
    merchant: MerchantConfig,
    deployment: DeploymentConfig,
    provider: PaymentProvider,
    package: RechargePackage | None = None,
) -> RechargeOrderResponse:
    """Insert one PENDING recharge order and build its payment form.

    ``package`` 非空时为套餐订单：credits 逐字取套餐（赠送口径），并冻结
    ``package_snapshot_json``；套餐金额已由调用方校验等于订单金额。
    """
    charged_unit_price_fen = billing["charged_unit_price_fen"]
    if package is not None:
        credits = package.credits
        package_snapshot_json: str | None = json.dumps(
            build_package_snapshot(package), ensure_ascii=False
        )
    else:
        credits = (
            amount_fen * billing["points_per_yuan"] // 100
            if "points_per_yuan" in billing
            else amount_fen // charged_unit_price_fen
        )
        package_snapshot_json = None
    if not 1 <= credits <= INT4_MAX_FEN:
        raise HTTPException(
            422, detail={"code": "INVALID_RECHARGE_AMOUNT", "message": "充值积分超出允许范围。"}
        )
    price_snapshot = (
        json.dumps(
            {
                "version": billing["credit_price_version"],
                "points_per_yuan": billing["points_per_yuan"],
            }
        )
        if "points_per_yuan" in billing
        else None
    )
    extra_column = ", credit_pricing_snapshot_json" if conn.is_postgres else ""
    extra_value = ", %s" if conn.is_postgres else ""
    # 套餐列随套餐迁移仅在 PG 泳道存在（客户通道本就是 PG-only）。
    package_column = ", package_id, package_snapshot_json" if conn.is_postgres else ""
    package_value = ", %s, %s" if conn.is_postgres else ""
    # Native QR is obtained after the local order commits; never call a paid
    # gateway while holding the wallet transaction or its idempotency envelope.
    payment_form = (
        PaymentFormResult(gateway_url="", method="POST", form_fields={})
        if provider.name == "wechat_native"
        else provider.create_payment_form(
            merchant_order_no=merchant_order_no,
            amount_fen=amount_fen,
            credits=credits,
            merchant=merchant,
            deployment=deployment,
        )
    )
    with conn:
        conn.execute(
            "INSERT INTO recharge_orders (\n"
            "    id, user_id, merchant_order_no, provider, provider_trade_no,\n"
            "    channel, status, pricing_scope,\n"
            "    base_unit_price_fen_snapshot, charged_unit_price_fen_snapshot,\n"
            "    min_recharge_fen_snapshot, recharge_step_fen_snapshot,\n"
            f"    amount_fen, credits{extra_column}"
            f"{package_column}\n"
            ") VALUES (%s, %s, %s, %s, NULL, %s, 'PENDING', %s, "
            f"%s, %s, %s, %s, %s, %s{extra_value}{package_value})\n",
            (
                str(uuid4()),
                user_id,
                merchant_order_no,
                provider.name,
                merchant.primary_channel,
                pricing_scope,
                billing["internal_base_unit_price_fen"],
                charged_unit_price_fen,
                billing["min_recharge_fen"],
                billing["recharge_step_fen"],
                amount_fen,
                credits,
            )
            + ((price_snapshot,) if conn.is_postgres else ())
            + (
                ((package.id if package is not None else None), package_snapshot_json)
                if conn.is_postgres
                else ()
            ),
        )
    set_current_trace_fields(user_id=user_id, order_id=merchant_order_no)
    return RechargeOrderResponse(
        order_no=merchant_order_no,
        status="PENDING",
        amount_fen=amount_fen,
        credits=credits,
        gateway_url=payment_form.gateway_url,
        method="POST",
        form_fields=payment_form.form_fields,
    )


def _retryable_merchant_order_collision(exc: Exception) -> bool:
    """True when the integrity failure is the retryable order-number draw.

    严格约束鉴别（r3 P1）：只认 PG 的订单号唯一约束（sqlstate=23505 +
    ``recharge_orders_merchant_order_no_key``——SQLAlchemy 列级 unique 的
    自动命名，schema 钉住测试用真实迁移库核实过），其余完整性错误一律
    不可重试、原样冒出。旧的 ``str(exc)`` 文本匹配会随方言/消息格式漂移
    （其注释里的 SQLite 分支已随 lane 退役），且对消息里碰巧含
    ``merchant_order_no`` 的其他约束错误有误重试风险。
    """
    return isinstance(exc, IntegrityConstraintError) and is_unique_conflict_on(
        exc, "recharge_orders_merchant_order_no_key"
    )


@router.post(
    "/recharge-orders",
    response_model=RechargeOrderResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_recharge_order(
    payload: CreateRechargeOrderRequest,
    db: BusinessDbDep,
    provider: ZPayProviderDep,
) -> RechargeOrderResponse:
    for _ in range(MAX_ORDER_NUMBER_ATTEMPTS):
        merchant_order_no = generate_merchant_order_no()
        try:
            with db.write() as (conn, user):
                require_not_auditor(
                    conn,
                    actor=user,
                    action="recharge.internal.create",
                    entity_type="recharge_order",
                    entity_id="new",
                )
                if user.role == "customer":
                    raise HTTPException(
                        status_code=403,
                        detail={
                            "code": "CUSTOMER_RECHARGE_ROUTE_REQUIRED",
                            "message": (
                                "Customer accounts must use /api/customer/recharge-orders."
                            ),
                        },
                    )
                if payload.package_id is not None:
                    raise HTTPException(
                        status_code=422,
                        detail={
                            "code": "RECHARGE_PACKAGE_UNAVAILABLE",
                            "message": "充值套餐仅支持客户通道下单。",
                        },
                    )
                billing, merchant, deployment = _stage_recharge_preconditions(
                    conn,
                    amount_fen=payload.amount_fen,
                    provider=provider,
                )
                return _insert_recharge_order(
                    conn,
                    user_id=user.id,
                    amount_fen=payload.amount_fen,
                    pricing_scope="INTERNAL",
                    merchant_order_no=merchant_order_no,
                    billing=billing,
                    merchant=merchant,
                    deployment=deployment,
                    provider=provider,
                )
        except IntegrityConstraintError as exc:
            # The merchant-order-number collision is a retryable random draw; any
            # other integrity failure is a real bug and must surface.
            if _retryable_merchant_order_collision(exc):
                continue
            raise

    raise HTTPException(
        status_code=503,
        detail={"code": "ORDER_NUMBER_UNAVAILABLE", "message": "Unable to allocate order number."},
    )


# ============================================================================
# T22 / BILL-01: Customer top-up route (session-authenticated recharge)
# ============================================================================


def _require_master_for_recharge(conn: BusinessConnection, *, user_id: str) -> None:
    """Refuse top-ups requested from a sub-account seat (T2.10).

    The wallet belongs to the master; letting a sub create a recharge order
    would collect payment against an account with no wallet to credit.
    """
    row = conn.execute("SELECT parent_user_id FROM users WHERE id = %s", (user_id,)).fetchone()
    if row is not None and row[0] is not None:
        raise HTTPException(
            status_code=403,
            detail={"code": "MASTER_ACCOUNT_REQUIRED", "message": "该操作仅限母账号执行。"},
        )


@router.post(
    "/customer/recharge-orders",
    response_model=RechargeOrderResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_customer_recharge_order(
    payload: CreateRechargeOrderRequest,
    request: Request,
    response: Response,
    db: BusinessDbDep,
    provider: ZPayProviderDep,
) -> RechargeOrderResponse:
    """T22: Customer can reuse ZPay to top-up the same wallet under their session.

    Key invariant guarantees (BILL-01):
    - Recharge does NOT change main code, device slots, session or user concurrency
    - Idempotency-Key envelope (T14 engine): a retry with the same key replays
      the sealed response without creating a second order; a different request
      under a spent key is a 409
    - Credits enter the same customer wallet (not P0 internal wallet)
    """
    idempotency_key = request.headers.get(IDEMPOTENCY_KEY_HEADER, "").strip()
    if not idempotency_key:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "IDEMPOTENCY_KEY_REQUIRED",
                "message": "An Idempotency-Key header is required.",
            },
        )
    key_digests = idempotency_key_digests(idempotency_key)
    key_digest = key_digests[0]
    # 套餐选择必须进指纹：同金额不同套餐的 credits/权益不同（重放不得串档）。
    fingerprint_fields = {"amount_fen": str(payload.amount_fen)}
    if payload.package_id is not None:
        fingerprint_fields["package_id"] = payload.package_id
    req_hash = request_hash(fingerprint_fields)
    try:
        aead_key_version, aead_key = highest_customer_aead_key()
    except IdempotencyKeyError:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "IDEMPOTENCY_KEYS_UNAVAILABLE",
                "message": "Idempotency keys are not configured; recharge is refused.",
            },
        ) from None

    for _ in range(MAX_ORDER_NUMBER_ATTEMPTS):
        merchant_order_no = generate_merchant_order_no()
        try:
            with db.write() as (conn, user):
                # Sub-accounts never recharge: the organisation's credits are
                # topped up by the master (T2.10).
                _require_master_for_recharge(conn, user_id=user.id)
                # Serialize new orders against legacy wallet conversion; no network call here.
                conn.execute(
                    "SELECT user_id FROM wallets WHERE user_id = %s FOR UPDATE", (user.id,)
                ).fetchone()
                scope = f"recharge:{user.id}"
                matched = next(
                    (
                        (candidate, loaded)
                        for candidate in key_digests
                        if (
                            loaded := load_envelope(
                                _pg_conn(conn),
                                operation=RECHARGE_OPERATION,
                                scope=scope,
                                key_digest=candidate,
                            )
                        )
                        is not None
                    ),
                    None,
                )
                record = matched[1] if matched is not None else None
                matched_key_digest = matched[0] if matched is not None else key_digest
                envelope_id: str | None = None
                if record is None:
                    envelope_id = insert_envelope(
                        _pg_conn(conn),
                        operation=RECHARGE_OPERATION,
                        scope=scope,
                        key_digest=key_digest,
                        request_hash=req_hash,
                    )
                    if envelope_id is None:
                        # Concurrent same-key writer won the placeholder insert;
                        # load the committed envelope and treat it as a replay.
                        record = load_envelope(
                            _pg_conn(conn),
                            operation=RECHARGE_OPERATION,
                            scope=scope,
                            key_digest=key_digest,
                        )
                if record is not None:
                    _enforce_envelope_conflicts(record, req_hash=req_hash, conn=conn)
                    replayed = _open_recharge_envelope(
                        record,
                        scope=scope,
                        key_digest=matched_key_digest,
                    )
                    replayed_order = RechargeOrderResponse.model_validate(replayed)
                    set_current_trace_fields(user_id=user.id, order_id=replayed_order.order_no)
                    response.headers[REPLAY_HEADER] = "true"
                    return replayed_order

                # Serialize merchant changes with order creation so a new pending order
                # cannot race a merchant-identity update.
                conn.execute("SELECT pg_advisory_xact_lock(hashtext('payment:settings'))")
                active_provider = SettingsRepository(conn).read_active_payment_provider()
                selected_provider = (
                    provider if active_provider == "zpay" else get_payment_provider(active_provider)
                )
                # 套餐档位：金额由套餐定义（自定义金额保留：不选套餐时走原校验）。
                package: RechargePackage | None = None
                if payload.package_id is not None:
                    package = read_package(conn, payload.package_id)
                    if package is None or not package.is_active:
                        raise HTTPException(
                            status_code=422,
                            detail={
                                "code": "RECHARGE_PACKAGE_NOT_FOUND",
                                "message": "充值套餐不存在或已下架，请刷新后重试。",
                            },
                        )
                    if package.amount_fen != payload.amount_fen:
                        raise HTTPException(
                            status_code=422,
                            detail={
                                "code": "RECHARGE_PACKAGE_AMOUNT_MISMATCH",
                                "message": "充值金额与套餐不符，请刷新后重试。",
                            },
                        )
                billing, merchant, deployment = _stage_recharge_preconditions(
                    conn,
                    amount_fen=payload.amount_fen,
                    provider=selected_provider,
                    customer_user_id=user.id,
                    validate_amount=package is None,
                )
                order = _insert_recharge_order(
                    conn,
                    user_id=user.id,
                    amount_fen=payload.amount_fen,
                    pricing_scope="CUSTOMER_STANDARD",
                    merchant_order_no=merchant_order_no,
                    billing=billing,
                    merchant=merchant,
                    deployment=deployment,
                    provider=selected_provider,
                    package=package,
                )
                assert envelope_id is not None
                recovery_expires_at = (
                    (_server_now(_pg_conn(conn)) + timedelta(seconds=recovery_window_seconds()))
                    .replace(microsecond=0)
                    .isoformat()
                )
                sealed_ciphertext = seal_response(
                    order.model_dump(),
                    key=aead_key,
                    aad=envelope_aad(RECHARGE_OPERATION, scope, key_digest),
                )
                complete_envelope(
                    _pg_conn(conn),
                    envelope_id,
                    ciphertext=sealed_ciphertext,
                    key_version=aead_key_version,
                    recovery_expires_at=recovery_expires_at,
                )
                return order
        except IntegrityConstraintError as exc:
            if _retryable_merchant_order_collision(exc):
                continue
            raise

    raise HTTPException(
        status_code=503,
        detail={"code": "ORDER_NUMBER_UNAVAILABLE", "message": "Unable to allocate order number."},
    )


def _pg_conn(conn: BusinessConnection) -> psycopg.Connection:
    """Narrow the BusinessConnection backend to the PostgreSQL connection the
    idempotency engine and the server clock operate on (customer lane only)."""
    return conn.raw


def _enforce_envelope_conflicts(
    record: EnvelopeRecord,
    *,
    req_hash: str,
    conn: BusinessConnection,
) -> None:
    """The T14 replay contract: hash conflict / unrecoverable / expired -> 409."""
    if record.request_hash != req_hash:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "IDEMPOTENCY_CONFLICT",
                "message": "This idempotency key was already used for a different request.",
            },
        )
    if record.ciphertext is None or record.key_version is None:
        # Purged or never completed: the key is spent and the response is no
        # longer recoverable (T14 / ACT-07 contract).
        raise HTTPException(
            status_code=409,
            detail={
                "code": "IDEMPOTENCY_CONFLICT",
                "message": "This idempotency key is no longer recoverable.",
            },
        )
    recovery_expires_at = record.recovery_expires_at
    if recovery_expires_at is not None and (
        datetime.fromisoformat(str(recovery_expires_at)) <= _server_now(_pg_conn(conn))
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "IDEMPOTENCY_CONFLICT",
                "message": "The recovery window for this key has expired.",
            },
        )


def _open_recharge_envelope(
    record: EnvelopeRecord,
    *,
    scope: str,
    key_digest: str,
) -> dict[str, object]:
    """Unseal a replayable response; an unopenable seal is unrecoverable."""
    assert record.ciphertext is not None and record.key_version is not None
    try:
        return open_response(
            record.ciphertext,
            key=customer_aead_key(record.key_version),
            aad=envelope_aad(RECHARGE_OPERATION, scope, key_digest),
        )
    except IdempotencyKeyError:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "IDEMPOTENCY_CONFLICT",
                "message": "This idempotency key is no longer recoverable.",
            },
        ) from None


@router.get(
    "/customer/recharge-orders/{order_no}",
    response_model=RechargeOrderStatusResponse,
)
def read_customer_recharge_order_status(
    order_no: str,
    request: Request,
) -> RechargeOrderStatusResponse:
    """Customer-lane order status on the API-Key whitelist (§2.2): a session
    token is re-verified inside the fenced read transaction, an ``xsk_live_``
    key rides the independent lane, and another user's order number is a 404
    (no existence leak), mirroring the internal-lane route's ownership check."""
    with customer_read_transaction(request) as (conn, user_id):
        business_conn = BusinessConnection.postgres(conn)
        order = read_recharge_order(business_conn, merchant_order_no=order_no)
        if order is None or str(order["user_id"]) != user_id:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "RECHARGE_ORDER_NOT_FOUND",
                    "message": "Recharge order does not exist.",
                },
            )
        return RechargeOrderStatusResponse(**serialize_recharge_order(order))


@router.delete(
    "/customer/recharge-orders/{order_no}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def close_customer_recharge_order(order_no: str, request: Request) -> Response:
    """Close an unpaid order without erasing its accounting lineage.

    The UI calls this action "delete", while the database keeps the order as
    CLOSED so callbacks, support and reconciliation retain one authoritative
    record. Repeating the request is intentionally idempotent — and for WeChat
    orders the repeat now doubles as a controlled gateway-close retry (F2:
    the previous attempt may have ended unknown).

    F2（2026-11-16 漏账缺口修复）：本地关单落库后，微信订单顺手关掉网关侧
    订单（zpay 无网关关单 API，靠查单兜底）。外呼在删除事务提交之后、不持
    任何锁地执行；失败只告警不回滚删除——sweep 的 CLOSED 扫描段与人工查单
    兜底（含「提交后进程中断」，评审 P1 的可恢复性要求）。
    """
    snapshot = _require_customer_snapshot(request)
    already_closed = False
    order_provider = ""
    with fenced_pg_transaction(snapshot) as (conn, ctx):
        row = conn.execute(
            "SELECT id, status, provider FROM recharge_orders "
            "WHERE merchant_order_no = %s AND user_id = %s FOR UPDATE",
            (order_no, ctx.user_id),
        ).fetchone()
        if row is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "RECHARGE_ORDER_NOT_FOUND",
                    "message": "Recharge order does not exist.",
                },
            )
        current_status = str(row[1])
        order_provider = str(row[2])
        if current_status == "CLOSED":
            already_closed = True
        elif current_status != "PENDING":
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "RECHARGE_ORDER_NOT_PENDING",
                    "message": "Only an unpaid recharge order can be closed.",
                },
            )
        else:
            conn.execute(
                "UPDATE recharge_orders SET status = 'CLOSED', closed_at = CURRENT_TIMESTAMP "
                "WHERE id = %s",
                (str(row[0]),),
            )
            _insert_customer_audit(
                conn,
                user_id=ctx.user_id,
                action="customer.recharge_order.closed",
                entity_type="recharge_order",
                entity_id=order_no,
            )
    if order_provider == "wechat_native":
        _close_wechat_gateway_order_after_commit(order_no, repeat=already_closed)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _close_wechat_gateway_order_after_commit(order_no: str, *, repeat: bool) -> None:
    """删除落库后关闭微信网关侧订单（F2，2026-11-16 漏账缺口修复）.

    事务纪律：在删除事务**提交之后**运行，全程不持事务/行锁——商户配置读取
    自开短事务，关单与查单外呼不带任何连接（2026-11-02 池饿死事故口径：
    外呼期间绝不停在 idle-in-transaction）。失败只告警不回滚删除：网关码最多
    再活到 ``time_expire``（≤2h），sweep 的 CLOSED 扫描段与人工查单兜底，
    「提交后进程中断」同样由 sweep 兜底（评审 P1 的可恢复性要求）。

    结果处理不依赖单一错误码（评审 P1）：关单确定成功即完事；**确定没关**
    （ORDERPAID）与**结果未知**（超时/TRADE_ERROR/INVALID_REQUEST 等，关单
    请求可能已到达网关）都走同一条验签查单路径——只有验签通过的 SUCCESS
    应答经 :func:`settle_wechat_order_from_verified_query` 幂等入账，错误文本
    永不作为结算证据。同步外呼最坏拖住该请求约两个超时周期（微信客户端
    10s×2）：删除是低频操作，换取确定性；已默认在 threadpool 上运行，不占
    事件循环。
    """
    try:
        provider = get_payment_provider("wechat_native")
        with pg_transaction() as pg_conn:
            merchant = provider.load_merchant_config(BusinessConnection.postgres(pg_conn))
    except Exception as exc:  # noqa: BLE001 — 配置缺失不阻塞删除，告警后交给兜底
        logger.warning(
            "gateway close skipped for order %s: merchant config unavailable (%s)",
            order_no,
            type(exc).__name__,
        )
        return
    close_known_not_closed = False
    try:
        outcome = provider.close_order(merchant=merchant, merchant_order_no=order_no)
    except Exception as exc:  # noqa: BLE001 — 结果未知：请求可能已到达网关并生效
        logger.warning(
            "gateway close outcome unknown for order %s (%s); querying to verify",
            order_no,
            type(exc).__name__,
        )
    else:
        if outcome.closed:
            if repeat:
                logger.info("gateway close retry confirmed for order %s", order_no)
            return
        # 网关明确说已支付（ORDERPAID）：确定没关，钱可能已到——立即查单结算。
        close_known_not_closed = True
    # 「确定没关」与「结果未知」汇合到同一条查单路径：入账只认验签通过的
    # SUCCESS 应答，查单本身失败则交由 sweep/人工兜底。
    try:
        deployment = provider.load_deployment_config()
        answer = provider.query_order(
            merchant=merchant, deployment=deployment, merchant_order_no=order_no
        )
    except Exception as exc:  # noqa: BLE001 — 查单失败交给 sweep/人工兜底
        logger.warning(
            "post-close query failed for order %s (%s; close_known_not_closed=%s); "
            "reconciliation will verify",
            order_no,
            type(exc).__name__,
            close_known_not_closed,
        )
        return
    try:
        with pg_transaction() as pg_conn:
            settle_outcome = settle_wechat_order_from_verified_query(
                BusinessConnection.postgres(pg_conn),
                order_no=order_no,
                paid=answer.paid,
                transaction_id=answer.provider_trade_no,
                amount_fen=answer.amount_fen,
                source_digest=answer.response_digest,
            )
    except Exception as exc:  # noqa: BLE001 — 连接/池/提交失败不冒泡成删除失败
        logger.warning(
            "post-close settlement failed for order %s (%s); reconciliation will verify",
            order_no,
            type(exc).__name__,
        )
        return
    logger.info("post-close settlement for order %s: %s", order_no, settle_outcome)


@router.post(
    "/customer/recharge-orders/{order_no}/payment-code",
    response_model=CustomerPaymentCodeResponse,
)
def create_customer_payment_code(
    order_no: str,
    request: Request,
    provider: ZPayProviderDep,
) -> CustomerPaymentCodeResponse:
    """Return a display-ready QR image for one owned pending order.

    Merchant credentials and signed protocol fields stay server-side. The
    PostgreSQL connection is released before the external request so a slow
    payment provider cannot consume the shared database pool.
    """
    snapshot = customer_session_snapshot(request)
    if snapshot is None:
        raise HTTPException(
            status_code=401,
            detail={
                "code": "SESSION_REQUIRED",
                "message": "A customer session token is required.",
            },
        )
    with fenced_pg_transaction(snapshot) as (conn, ctx):
        business_conn = BusinessConnection.postgres(conn)
        order = read_recharge_order(business_conn, merchant_order_no=order_no)
        if order is None or str(order["user_id"]) != ctx.user_id:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "RECHARGE_ORDER_NOT_FOUND",
                    "message": "Recharge order does not exist.",
                },
            )
        if str(order["status"]) != "PENDING":
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "RECHARGE_ORDER_NOT_PENDING",
                    "message": "This recharge order is no longer pending.",
                },
            )
        provider_name = str(order["provider"])
        if provider_name not in {"zpay", "wechat_native"}:
            raise HTTPException(409, detail="此订单不支持在线支付。")
        expires_at: datetime | None = None
        if provider_name == "wechat_native":
            provider = get_payment_provider(provider_name)
            # Check the deadline before serving the cached QR: a lapsed order's
            # code_url still renders but WeChat will refuse the payment, which is
            # indistinguishable from a broken scanner to the customer.
            expires_at, remaining = _native_order_deadline(conn, order_no=order_no)
            if remaining <= timedelta(seconds=NATIVE_ORDER_MIN_REMAINING_SECONDS):
                raise HTTPException(409, detail="该充值订单已超过支付时限，请重新创建订单。")
            cached = business_conn.execute(
                "SELECT code_url FROM recharge_orders WHERE merchant_order_no=%s", (order_no,)
            ).fetchone()
            if cached and cached[0]:
                return _native_payment_code_response(
                    order_no, int(order["amount_fen"]), int(order["credits"]), str(cached[0])
                )
        try:
            merchant = provider.load_merchant_config(business_conn)
            deployment = provider.load_deployment_config()
        except ValueError as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "PAYMENT_CONFIGURATION_UNAVAILABLE",
                    "message": "支付服务暂不可用，请稍后重试。",
                },
            ) from exc
        amount_fen = int(order["amount_fen"])
        credits = int(order["credits"])

    try:
        payment_code = provider.create_payment_code(
            merchant=merchant,
            deployment=deployment,
            merchant_order_no=order_no,
            amount_fen=amount_fen,
            credits=credits,
            client_ip=client_ip_from_request(request),
            expires_at=expires_at,
        )
    except PaymentCodeError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "code": "PAYMENT_CODE_UNAVAILABLE",
                "message": "支付二维码暂时无法生成，请稍后重试。",
            },
        ) from exc
    if provider_name == "wechat_native":
        code_url = payment_code.payment_url
        if not code_url.startswith("weixin://") or len(code_url) > 2048:
            raise HTTPException(502, detail="支付二维码内容无效，请稍后重试。")
        with fenced_pg_transaction(snapshot) as (conn, ctx):
            stored = conn.execute(
                "UPDATE recharge_orders SET code_url=COALESCE(code_url,%s) "
                "WHERE merchant_order_no=%s AND user_id=%s AND provider='wechat_native' "
                "AND status='PENDING' RETURNING code_url",
                (code_url, order_no, ctx.user_id),
            ).fetchone()
            if stored is None:
                raise HTTPException(409, detail="订单状态已更新，请刷新充值记录。")
            code_url = str(stored[0])
        return _native_payment_code_response(order_no, amount_fen, credits, code_url)
    return CustomerPaymentCodeResponse(
        order_no=order_no,
        amount_fen=amount_fen,
        credits=credits,
        qr_image_url=payment_code.qr_image_url,
        payment_url=payment_code.payment_url,
    )


def _native_order_deadline(
    conn: psycopg.Connection, *, order_no: str
) -> tuple[datetime, timedelta]:
    """The instant a Native order stops being payable, plus the life it has left.

    ``recharge_orders.created_at`` is a text column, so the arithmetic is done in
    SQL against the database clock: the QR, WeChat's ``time_expire`` and the expiry
    sweep then all read one timeline instead of three process-local ones.
    """
    row = conn.execute(
        "SELECT created_at::timestamptz + make_interval(secs => %s), now() "
        "FROM recharge_orders WHERE merchant_order_no = %s",
        (float(NATIVE_ORDER_VALIDITY_SECONDS), order_no),
    ).fetchone()
    # The caller has already read this order inside the same transaction.
    assert row is not None
    deadline, server_now = row[0], row[1]
    return deadline, deadline - server_now


def _native_payment_code_response(
    order_no: str, amount_fen: int, credits: int, code_url: str
) -> CustomerPaymentCodeResponse:
    qr = qrcode.QRCode()
    qr.add_data(code_url)
    # 矩阵已含四格静区，按原来的每格十像素放大，避免插值产生灰边。
    modules = np.where(qr.get_matrix(), 0, 255).astype(np.uint8)
    pixels = cv2.resize(
        modules, None, fx=qr.box_size, fy=qr.box_size, interpolation=cv2.INTER_NEAREST
    )
    ok, png = cv2.imencode(".png", pixels, [cv2.IMWRITE_PNG_BILEVEL, 1])
    if not ok:
        raise RuntimeError("支付二维码编码失败")
    return CustomerPaymentCodeResponse(
        order_no=order_no,
        amount_fen=amount_fen,
        credits=credits,
        qr_image_url="data:image/png;base64," + base64.b64encode(png).decode("ascii"),
        payment_url=code_url,
    )


def _customer_profile(conn: psycopg.Connection, *, user_id: str) -> CustomerProfileResponse:
    row = conn.execute(
        """
        SELECT u.username, u.display_name, u.created_at,
               code.masked_code, code.status, code.activated_at,
               (
                   SELECT COUNT(*)
                   FROM customer_devices device
                   WHERE device.user_id = u.id AND device.status = 'BOUND'
               ) AS device_slots_used,
               u.max_devices,
               u.account_type, u.parent_user_id,
               (
                   SELECT parent.display_name
                   FROM users parent
                   WHERE parent.id = u.parent_user_id
               ) AS parent_display_name,
               (
                   SELECT quota.monthly_credits
                   FROM sub_account_quotas quota
                   WHERE quota.user_id = u.id
               ) AS monthly_quota_credits
        FROM users u
        LEFT JOIN LATERAL (
            SELECT masked_code, status, activated_at
            FROM activation_codes
            WHERE bound_user_id = u.id
            ORDER BY activated_at DESC NULLS LAST, id DESC
            LIMIT 1
        ) code ON TRUE
        WHERE u.id = %s
        """,
        (user_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "CUSTOMER_PROFILE_NOT_FOUND",
                "message": "Customer profile does not exist.",
            },
        )
    return CustomerProfileResponse(
        user_id=user_id,
        username=str(row[0]),
        display_name=str(row[1]),
        joined_at=str(row[2]),
        activation_code_masked=str(row[3]) if row[3] is not None else None,
        activation_status=str(row[4]) if row[4] is not None else None,
        activated_at=str(row[5]) if row[5] is not None else None,
        device_slots_used=int(row[6]),
        device_slots_total=None,
        account_type=str(row[8]) if row[8] is not None else "MASTER",
        parent_user_id=str(row[9]) if row[9] is not None else None,
        parent_display_name=str(row[10]) if row[10] is not None else None,
        monthly_quota_credits=None if row[11] is None else int(str(row[11])),
        quota_used_credits=read_quota_used(conn, user_id) if row[9] is not None else None,
    )


def _insert_customer_audit(
    conn: psycopg.Connection,
    *,
    user_id: str,
    action: str,
    entity_type: str,
    entity_id: str,
    metadata: dict[str, object] | None = None,
) -> None:
    conn.execute(
        "INSERT INTO audit_logs "
        "(id, actor_user_id, action, entity_type, entity_id, metadata_json) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (
            str(uuid4()),
            user_id,
            action,
            entity_type,
            entity_id,
            json.dumps(metadata or {}, ensure_ascii=True, sort_keys=True),
        ),
    )


def _require_customer_snapshot(request: Request) -> CustomerSessionSnapshot:
    snapshot = customer_session_snapshot(request)
    if snapshot is None:
        raise HTTPException(
            status_code=401,
            detail={
                "code": "SESSION_REQUIRED",
                "message": "A customer session token is required.",
            },
        )
    return snapshot


@router.get("/customer/profile", response_model=CustomerProfileResponse)
def read_customer_profile(request: Request) -> CustomerProfileResponse:
    snapshot = _require_customer_snapshot(request)
    with fenced_pg_transaction(snapshot) as (conn, ctx):
        return _customer_profile(conn, user_id=ctx.user_id)


@router.patch("/customer/profile", response_model=CustomerProfileResponse)
def update_customer_profile(
    payload: UpdateCustomerProfileRequest,
    request: Request,
) -> CustomerProfileResponse:
    display_name = payload.display_name.strip()
    if not display_name or len(display_name) > 50:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_DISPLAY_NAME",
                "message": "Display name must contain 1 to 50 characters.",
            },
        )
    snapshot = _require_customer_snapshot(request)
    with fenced_pg_transaction(snapshot) as (conn, ctx):
        updated = conn.execute(
            "UPDATE users SET display_name = %s WHERE id = %s AND role = 'customer'",
            (display_name, ctx.user_id),
        )
        if updated.rowcount != 1:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "CUSTOMER_PROFILE_NOT_FOUND",
                    "message": "Customer profile does not exist.",
                },
            )
        _insert_customer_audit(
            conn,
            user_id=ctx.user_id,
            action="customer.profile.updated",
            entity_type="user",
            entity_id=ctx.user_id,
            metadata={"display_name_length": len(display_name)},
        )
        return _customer_profile(conn, user_id=ctx.user_id)


@router.get("/customer/wallet", response_model=WalletResponse)
def read_customer_wallet(request: Request) -> WalletResponse:
    """Customer-lane wallet read on the API-Key whitelist (§2.2): balance +
    billing under the fenced session, or the independent lane for an
    ``xsk_live_`` key. Mirrors the internal /api/wallet read (BILL-01: credits
    live in the same customer wallet the activation grant funded)."""
    with customer_read_transaction(request) as (conn, user_id):
        # A sub-account session reads the organisation's wallet: the credits
        # belong to the master (T2.10), so the balance and billing settings
        # resolve to the wallet owner.
        wallet_owner_id = resolve_wallet_owner(BusinessConnection.postgres(conn), user_id)
        row = conn.execute(
            "SELECT available_credits, reserved_credits FROM wallets WHERE user_id = %s",
            (wallet_owner_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "WALLET_NOT_FOUND", "message": "Wallet does not exist."},
            )
        billing = SettingsRepository(
            BusinessConnection.postgres(conn)
        ).read_customer_billing_settings(user_id=wallet_owner_id)
        try:
            billing = effective_customer_billing_settings(billing, user_id=wallet_owner_id)
        except ValueError as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "ACCEPTANCE_PAYMENT_CONFIGURATION_INVALID",
                    "message": "The controlled payment rehearsal is not configured safely.",
                },
            ) from exc
        available, reserved = spendable(conn, wallet_owner_id, user_id, int(row[0]), int(row[1]))
        return WalletResponse(
            available_credits=available,
            reserved_credits=reserved,
            # Keep the legacy response field for desktop compatibility; on
            # the customer lane it represents the effective sale price.
            internal_unit_price_fen=billing["charged_unit_price_fen"],
            min_recharge_fen=billing["min_recharge_fen"],
            recharge_step_fen=billing["recharge_step_fen"],
            package_min_recharge_fen=billing["package_min_recharge_fen"],
            points_per_yuan=billing.get("points_per_yuan"),
            credit_price_version=billing["credit_price_version"],
        )


@router.get("/customer/wallet/transactions", response_model=WalletTransactionPage)
def list_customer_wallet_transactions(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    token_group_id: str | None = Query(default=None, max_length=128),
    auth_source: Literal["session", "api_key", "internal", "historical"] | None = None,
    transaction_type: (
        Literal["CHARGE", "RESERVE", "SETTLE", "RELEASE", "CONVERSION", "REFUND"] | None
    ) = None,
    business: Literal[
        "video",
        "oral",
        "recharge",
        "character",
        "first_frame",
        "analysis",
        "rewrite",
        "asr",
        "link_resolution",
        "prompt_optimize",
        "avatar_clone",
        "voice_clone",
        "viral_data",
    ]
    | None = None,
    started_at: datetime | None = None,
    ended_at: datetime | None = None,
    sub_account_id: str | None = Query(
        default=None, max_length=128
    ),  # B3: single sub-account filter
    group_by_sub_account: bool = Query(default=False),  # B3: aggregation mode
) -> WalletTransactionPage:
    if any(value is not None and value.tzinfo is None for value in (started_at, ended_at)):
        raise HTTPException(422, detail="筛选时间必须包含时区。")
    if started_at and ended_at and ended_at <= started_at:
        raise HTTPException(422, detail="结束时间必须晚于开始时间。")
    with customer_read_transaction(request) as (conn, user_id):
        # Same wallet-owner resolution as the balance read: every ledger row of
        # the organisation sits on the master's wallet (T2.10), including a
        # sub-account's consumption (attributed through actor_user_id).
        wallet_owner_id = resolve_wallet_owner(BusinessConnection.postgres(conn), user_id)
        sub_account_id = ledger_actor(conn, wallet_owner_id, user_id, sub_account_id)
        clauses, params = ledger_filter_clauses(
            wallet_owner_id=wallet_owner_id,
            sub_account_id=sub_account_id,
            token_group_id=token_group_id,
            auth_source=auth_source,
            transaction_type=transaction_type,
            business=business,
            started_at=started_at,
            ended_at=ended_at,
        )
        from_sql = LEDGER_ROW_FROM + " AND ".join(clauses)
        total_row = conn.execute(
            "SELECT COUNT(*)" + from_sql,
            params,
        ).fetchone()
        assert total_row is not None
        total = int(total_row[0])
        rows = conn.execute(
            LEDGER_ROW_SELECT
            + from_sql
            + f"""
            ORDER BY (wt.ledger_sequence IS NULL), wt.ledger_sequence DESC,
                     wt.created_at DESC, wt.id DESC
            {PAGE_CLAUSE}
            """,
            [*params, limit, offset],
        ).fetchall()

        # B3: compute summary for aggregation mode
        sub_account_summary = None
        if group_by_sub_account:
            # 口径（B3 收口时定义，界面按此展示）：
            #   debit_total  = 该子账号 SETTLE 掉的额度（-reserved_delta 求和）
            #   credit_total = 退回到该子账号名下的额度（RELEASE 的 available_delta）
            # 并且**复用下面那张表的同一套筛选**（clauses/params 就是列表用的那套），
            # 否则「摘要说 3 笔、表里只有 1 行」这种对不上的账会让客户没法对账。
            summary_rows = conn.execute(
                "SELECT wt.actor_user_id, "
                "(SELECT u.display_name FROM users u WHERE u.id = wt.actor_user_id), "
                "COALESCE(SUM(CASE WHEN wt.type = 'SETTLE' THEN -wt.reserved_delta "
                "ELSE 0 END), 0), "
                "COALESCE(SUM(CASE WHEN wt.type = 'RELEASE' THEN wt.available_delta "
                "ELSE 0 END), 0), "
                "COUNT(*)"
                + from_sql
                # 不设 LIMIT：摘要的用途就是和下方那张表对账，静默只回前 N 个
                # 会让「表里有、摘要里没有」再次发生（这正是本功能的立身之本）。
                + " AND wt.actor_user_id IS NOT NULL"
                + " GROUP BY wt.actor_user_id ORDER BY 3 DESC",
                params,
            ).fetchall()

            sub_account_summary = [
                {
                    "sub_account_id": str(row[0]),
                    "sub_account_name": row[1] or "未知子账号",
                    "debit_total": int(row[2]),
                    "credit_total": int(row[3]),
                    "transaction_count": int(row[4]),
                }
                for row in summary_rows
            ]
        return WalletTransactionPage(
            items=[ledger_row_response(row) for row in rows],
            total=total,
            limit=limit,
            offset=offset,
            sub_account_summary=sub_account_summary,
        )


@router.get("/customer/wallet/ledger", response_model=WalletLedgerPage)
def list_customer_wallet_ledger(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    token_group_id: str | None = Query(default=None, max_length=128),
    auth_source: Literal["session", "api_key", "internal", "historical"] | None = None,
    business: LedgerBusiness | None = None,
    started_at: datetime | None = None,
    ended_at: datetime | None = None,
    sub_account_id: str | None = Query(default=None, max_length=128),
    outcome: LedgerOutcomeFilter | None = None,
    group_by_sub_account: bool = Query(default=False),
) -> WalletLedgerPage:
    """消费记录（按任务合并）：一条任务的暂扣、实扣、退回是同一条，分页也以条为单位。

    与 ``/customer/wallet/transactions`` 的区别只有一件事——那边一行一笔流水，分页会把
    同一条任务切成两截；这里合并发生在分页之前，一页里的每条都是完整的一笔。逐笔
    流水（含 CSV 导出）保持不变，仍是对账的事实来源。

    只放行浏览器会话：不在 API Key 白名单里，程序化读取继续用逐笔接口。
    """
    if any(value is not None and value.tzinfo is None for value in (started_at, ended_at)):
        raise HTTPException(422, detail="筛选时间必须包含时区。")
    if started_at and ended_at and ended_at <= started_at:
        raise HTTPException(422, detail="结束时间必须晚于开始时间。")
    with customer_read_transaction(request) as (conn, user_id):
        # 与余额、逐笔流水同一套钱包归属：子账号的消费记在母账号钱包上。
        wallet_owner_id = resolve_wallet_owner(BusinessConnection.postgres(conn), user_id)
        sub_account_id = ledger_actor(conn, wallet_owner_id, user_id, sub_account_id)
        return read_ledger_page(
            conn,
            wallet_owner_id=wallet_owner_id,
            sub_account_id=sub_account_id,
            token_group_id=token_group_id,
            auth_source=auth_source,
            business=business,
            started_at=started_at,
            ended_at=ended_at,
            outcome=outcome,
            limit=limit,
            offset=offset,
            group_by_sub_account=group_by_sub_account,
        )


# ============================================================================
# B3: CSV Export Endpoint
# ============================================================================


def _csv_record(values: Sequence[object], *, spreadsheet_safe: bool = False) -> bytes:
    """一行 CSV 的 UTF-8 字节：交给 ``csv.writer`` 做引号转义，NULL 写成空串。

    手拼字符串在值里带逗号（Token 名称、业务名）时会直接破坏列对齐，也会把 NULL
    渲染成字面量 ``None``。``spreadsheet_safe`` 再对用户可控单元格（Token 名称、
    显示名）套一层公式前缀防护——见 ``csv_export.spreadsheet_safe_cell``：以
    ``= + - @`` 开头的单元格会让 Excel/WPS 当公式执行。
    """
    buffer = io.StringIO()
    cells = ["" if value is None else value for value in values]
    if spreadsheet_safe:
        cells = [spreadsheet_safe_cell(cell) for cell in cells]
    csv.writer(buffer, lineterminator="\r\n").writerow(cells)
    return buffer.getvalue().encode("utf-8")


@router.get(
    "/customer/wallet/transactions/export",
    response_class=StreamingResponse,
    tags=["customer", "experimental", "consumption logs"],
    summary="Export wallet transactions to CSV",
    description="Streams wallet transaction rows as a UTF-8 encoded CSV file. "
    "Intended for bulk export workflows (B3).\n\n"
    "Headers:\n"
    "- Content-Disposition: attachment; filename=wallet-transactions-YYYYMM.csv\n"
    "- Content-Type: text/csv; charset=utf-8\n"
    "- X-Export-Truncated: true 表示行数撞到 limit，文件不是全量\n\n"
    "Columns (与消费记录页表格的列一一对应，顺序即表头顺序；这里用半角逗号，"
    "与 CSV 分隔符一致):\n"
    "时间,类型,可用积分变化,待结算变化,业务,Token 组,任务 ID,凭证版本,认证来源,操作人\n\n"
    "选择 business / auth_source 等筛选时，导出与列表端点走**同一份** WHERE 子句，"
    "所以「界面上有几行」与「CSV 里有几行」始终一致。",
)
def export_customer_wallet_transactions_csv(
    request: Request,
    limit: int = Query(default=50_000, ge=1, le=100_000),  # B3: high cap for export
    offset: int = Query(default=0, ge=0),
    token_group_id: str | None = Query(default=None, max_length=128),
    auth_source: Literal["session", "api_key", "internal", "historical"] | None = None,
    transaction_type: Literal["CHARGE", "RESERVE", "SETTLE", "RELEASE", "CONVERSION"] | None = None,
    business: Literal[
        "video",
        "oral",
        "recharge",
        "character",
        "first_frame",
        "analysis",
        "rewrite",
        "asr",
        "link_resolution",
        "prompt_optimize",
        "avatar_clone",
        "voice_clone",
        "viral_data",
    ]
    | None = None,
    started_at: datetime | None = None,
    ended_at: datetime | None = None,
    sub_account_id: str | None = Query(default=None, max_length=128),
    outcome: LedgerOutcomeFilter | None = None,
) -> StreamingResponse:
    """把当前筛选下的流水导成 CSV。

    带 ``outcome`` 时与合并列表（``/customer/wallet/ledger``）同口径：导出命中该结果的
    条目的**全部**逐笔流水——界面上「有退回」筛出 5 条，CSV 里就是这 5 条任务各自的
    暂扣 / 实扣 / 退回，而不是被时间筛选截掉一半的行。不带则维持原来的逐笔口径。

    与列表端点**共用** `_ledger_filter_clauses`——此前两边各拼一套，同一组筛选在
    导出侧语义不同（business 走等值比较、historical 不做 IS NULL 映射、时间上界开闭
    不一致），客户看到的是「界面有行、导出的 CSV 只有表头」。时间边界按列表口径校验。
    """
    if any(value is not None and value.tzinfo is None for value in (started_at, ended_at)):
        raise HTTPException(422, detail="筛选时间必须包含时区。")
    if started_at and ended_at and ended_at <= started_at:
        raise HTTPException(422, detail="结束时间必须晚于开始时间。")
    with customer_read_transaction(request) as (conn, user_id):
        wallet_owner_id = resolve_wallet_owner(BusinessConnection.postgres(conn), user_id)
        sub_account_id = ledger_actor(conn, wallet_owner_id, user_id, sub_account_id)
        clauses, params = ledger_filter_clauses(
            wallet_owner_id=wallet_owner_id,
            sub_account_id=sub_account_id,
            token_group_id=token_group_id,
            auth_source=auth_source,
            transaction_type=transaction_type,
            business=business,
            started_at=started_at,
            ended_at=ended_at,
        )
        where_sql = " AND ".join(clauses)
        entry_prefix = ""
        entry_params: list[object] = []
        if outcome is not None:
            # 先按合并列表的规则选出命中的条目，再取这些条目的全部逐笔流水。
            disable_jit(conn)
            outcome_sql, outcome_args = outcome_placeholders(outcome)
            entry_prefix = entry_ctes(clauses)
            # T29：整组取行同样按组织范围——classified 已按「本人∪子账号」
            # 选条目，这里仍单认 wallet owner 会把子 key 命中条目的明细清空。
            where_sql = (
                "(wt.user_id = %s OR wt.user_id IN "
                "(SELECT id FROM users WHERE parent_user_id = %s)) "
                f"AND ({ENTRY_KEY_SQL}) IN "
                "(SELECT entry_key FROM classified WHERE " + outcome_sql + ")"
            )
            entry_params = [*params, wallet_owner_id, wallet_owner_id, *outcome_args]
            params = []
            if sub_account_id:
                where_sql += " AND wt.actor_user_id=%s"
                params.append(sub_account_id)
        sql = entry_prefix + (
            # 「金额」不再是单列：SETTLE 行的金额记在 reserved_delta 上（available_delta
            # 恒为 0），只导一列会让每一笔真实消费都显示成 0。导两列与界面一致。
            "SELECT wt.created_at, wt.type, wt.available_delta, wt.reserved_delta, "
            f"op.service, k.label, {LEDGER_TASK_ID_SQL}, k.credential_version, wt.auth_source, "
            "(SELECT u.display_name FROM users u WHERE u.id=wt.actor_user_id) as actor_name "
            + LEDGER_TRANSACTION_FROM
            + "WHERE "
            + where_sql
            # 同一事务的流水时间可能相同，分页必须对并列行给出唯一顺序。
            + " ORDER BY wt.created_at DESC, wt.ledger_sequence DESC NULLS LAST, wt.id DESC"
            + " LIMIT %s OFFSET %s"
        )
        rows = conn.execute(sql, [*entry_params, *params, limit, offset]).fetchall()
        # 静默截断会让客户以为拿到的是全量账；与 billing_routes 同款信号头。
        truncated = len(rows) >= limit

        def csv_stream() -> Iterator[bytes]:
            # csv.writer 负责引号转义；每个单元格再走 spreadsheet_safe_cell——Token 名称
            # 与显示名是用户可控的，以 = + - @ 开头会让 Excel 当公式执行（CSV 注入）。
            # 开头的 BOM 是给 Excel 认 UTF-8 用的，否则中文表头显示成乱码。
            yield "﻿".encode()
            yield _csv_record(_CSV_HEADER, spreadsheet_safe=True)
            for row in rows:
                yield _csv_record(
                    (
                        row[0],
                        row[1],
                        row[2],
                        row[3],
                        row[4],
                        row[5],
                        row[6],
                        row[7],
                        row[8],
                        row[9],
                    ),
                    spreadsheet_safe=True,
                )

        filename = (
            "wallet-transactions-"
            + datetime.now(UTC).astimezone(SHANGHAI).strftime("%Y%m")
            + ".csv"
        )
        return StreamingResponse(
            csv_stream(),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f"attachment; filename={filename}",
                "X-Export-Truncated": str(truncated).lower(),
            },
        )


@router.get(
    "/customer/wallet/consumption-by-business",
    response_model=ConsumptionByBusinessResponse,
)
def customer_consumption_by_business(
    request: Request,
    days: int = Query(default=30, ge=1, le=180),
) -> ConsumptionByBusinessResponse:
    """近 N 天按业务汇总的消费构成（审计方案 F / P1 清单 #10）。

    只统计 ``SETTLE``：预扣会随后被结算或退回，把它算进来会让同一笔消费出现两次；
    退回也不是消费。没有关联 operation 的历史行归到 ``other``（界面显示为「其他」）。

    **业务键用客户口径的 12 类**（``sub_account_permissions.SERVICE_FEATURE``），不是
    计费科目本身：``billing_operations.service`` 存的是 ``video_768p`` / ``video_2k``
    这类科目名，前端没有任何一份映射覆盖它们（消费构成于是把原始科目名原样显示出来），
    而筛选下拉、子账号权限矩阵用的都是 ``video`` 这类业务键。同一功能在界面里出现
    「视频生成」与「video_768p」两个名字，客户会当成两种服务；两档视频规格也本该合成
    一项。归一到业务键后，前端只需要 ``BUSINESS_FEATURES`` 一份中文名。
    """
    with customer_read_transaction(request) as (conn, user_id):
        wallet_owner_id = resolve_wallet_owner(BusinessConnection.postgres(conn), user_id)
        personal = ledger_actor(conn, wallet_owner_id, user_id, None)
        rows = conn.execute(
            "SELECT COALESCE(op.service, 'other') AS business, "
            "COALESCE(SUM(-wt.reserved_delta), 0) AS credits "
            "FROM wallet_transactions wt "
            "LEFT JOIN billing_operations op ON op.id = wt.billing_operation_id "
            # T29 组织范围：子 key 归属行落在子账号名下，不并入会漏计。
            "WHERE (wt.user_id = %s OR wt.user_id IN "
            "(SELECT id FROM users WHERE parent_user_id = %s)) "
            "AND (%s::text IS NULL OR wt.actor_user_id=%s) AND wt.type = 'SETTLE' "
            "AND wt.created_at::timestamptz >= now() - make_interval(days => %s) "
            "GROUP BY 1 HAVING COALESCE(SUM(-wt.reserved_delta), 0) > 0 "
            "ORDER BY 2 DESC",
            (wallet_owner_id, wallet_owner_id, personal, personal, days),
        ).fetchall()
    # 合并在 Python 侧做：SERVICE_FEATURE 是既有唯一权威的科目→业务映射，在 SQL 里
    # 再写一份 CASE 就等于又开了一处会漂移的口径。科目数是个位数量级，代价可忽略。
    totals: dict[str, int] = {}
    for row in rows:
        service = str(row[0])
        key = SERVICE_FEATURE.get(service, service)
        totals[key] = totals.get(key, 0) + int(row[1])
    # 按金额倒序；同额时按键名定序，避免依赖 dict 插入顺序（测试要可比）。
    items = [
        ConsumptionByBusinessItem(business=key, credits=credits)
        for key, credits in sorted(totals.items(), key=lambda item: (-item[1], item[0]))
    ]
    return ConsumptionByBusinessResponse(
        days=days,
        total_credits=sum(item.credits for item in items),
        items=items,
    )


@router.get("/customer/recharge-orders", response_model=RechargeOrderPage)
def list_customer_recharge_orders(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> RechargeOrderPage:
    """Customer-lane order list on the API-Key whitelist (§2.2): only this
    principal's orders — a session is re-verified inside the fenced read
    transaction, an ``xsk_live_`` key rides the independent lane."""
    with customer_read_transaction(request) as (conn, user_id):
        # Codex P1 (PR #65): serialize_recharge_order reads named columns, so
        # the rows must come from a connection with the named-row factory
        # installed. BusinessConnection.postgres() sets it; a raw pooled
        # psycopg connection returns plain tuples and would 500 on a fresh
        # connection that no earlier request had already mutated.
        business_conn = BusinessConnection.postgres(conn)
        total_row = business_conn.execute(
            "SELECT COUNT(*) FROM recharge_orders WHERE user_id = %s",
            (user_id,),
        ).fetchone()
        assert total_row is not None
        total = int(total_row[0])
        rows = business_conn.execute(
            f"""
            SELECT id, user_id, merchant_order_no, provider, provider_trade_no,
                   channel, status, amount_fen, credits, notify_digest, created_at, paid_at
            FROM recharge_orders
            WHERE user_id = %s
            ORDER BY created_at DESC, id DESC
            {PAGE_CLAUSE}
            """,
            (user_id, limit, offset),
        ).fetchall()
        return RechargeOrderPage(
            items=[
                RechargeOrderStatusResponse(**serialize_recharge_order(cast(BusinessRow, row)))
                for row in rows
            ],
            total=total,
            limit=limit,
            offset=offset,
        )


@router.get("/recharge-orders", response_model=RechargeOrderPage)
def list_recharge_orders(
    conn: ReadDatabase,
    actor: ShortAuthUser,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> RechargeOrderPage:
    total = int(
        conn.execute(
            "SELECT COUNT(*) FROM recharge_orders WHERE user_id = %s",
            (actor.id,),
        ).fetchone()[0]
    )
    rows = conn.execute(
        f"""
        SELECT
            id, user_id, merchant_order_no, provider, provider_trade_no, channel, status,
            amount_fen, credits, notify_digest, created_at, paid_at
        FROM recharge_orders
        WHERE user_id = %s
        ORDER BY created_at DESC, id DESC
        {PAGE_CLAUSE}
        """,
        (actor.id, limit, offset),
    ).fetchall()
    return RechargeOrderPage(
        items=[RechargeOrderStatusResponse(**serialize_recharge_order(row)) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/recharge-orders/{order_no}", response_model=RechargeOrderStatusResponse)
def read_recharge_order_status(
    order_no: str,
    conn: ReadDatabase,
    actor: ShortAuthUser,
) -> RechargeOrderStatusResponse:
    order = read_recharge_order(conn, merchant_order_no=order_no)
    if order is None or str(order["user_id"]) != actor.id:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "RECHARGE_ORDER_NOT_FOUND",
                "message": "Recharge order does not exist.",
            },
        )
    return RechargeOrderStatusResponse(**serialize_recharge_order(order))


def validate_recharge_amount(amount_fen: int, billing: dict[str, int]) -> None:
    if (
        amount_fen < billing["min_recharge_fen"]
        or amount_fen % billing["recharge_step_fen"] != 0
        or (
            "points_per_yuan" not in billing and amount_fen % billing["charged_unit_price_fen"] != 0
        )
        or amount_fen > INT4_MAX_FEN
    ):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_RECHARGE_AMOUNT",
                "message": "Recharge amount must meet the configured minimum and step.",
            },
        )


class CustomerCenterSummaryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str
    available_credits: int
    reserved_credits: int
    total_consumed_credits: int
    # 累计退回：失败任务的暂扣与部分成功多暂扣的部分，已经回到可用积分的总数。
    # 与累计消费并排展示，用户才看得到「扣了多少、又退了多少」。
    total_returned_credits: int = 0
    active_tokens: int


@router.get("/customer/center-summary", response_model=CustomerCenterSummaryResponse)
def read_customer_center_summary(
    request: Request, response: Response
) -> CustomerCenterSummaryResponse:
    snapshot = customer_session_snapshot(request)
    if snapshot is None:
        raise HTTPException(401, detail={"code": "SESSION_REQUIRED", "message": "请先登录账号。"})
    response.headers["Cache-Control"] = "no-store"
    with fenced_pg_transaction(snapshot) as (conn, ctx):
        # A sub-account session reads the organisation's summary: balance,
        # reservation, consumed total and tokens all belong to the master's
        # wallet (T2.10). The response keeps naming the caller.
        wallet_owner_id = resolve_wallet_owner(BusinessConnection.postgres(conn), ctx.user_id)
        # T29 组织范围：子 key 归属行落在子账号名下，累计按「本人 ∪ 直接子账号」。
        personal = ledger_actor(conn, wallet_owner_id, ctx.user_id, None)
        org_scope = (
            "(user_id = %s OR user_id IN (SELECT id FROM users WHERE parent_user_id = %s))"
            " AND (%s::text IS NULL OR wt.actor_user_id=%s)"
        )
        row = conn.execute(
            "SELECT available_credits, reserved_credits, "
            "(SELECT COALESCE(SUM(-wt.reserved_delta), 0) FROM wallet_transactions wt "
            f"WHERE {org_scope} AND wt.type = 'SETTLE'), "
            "(SELECT COUNT(*) FROM customer_api_keys WHERE user_id = %s AND revoked_at IS NULL), "
            "(SELECT COALESCE(SUM(wt.available_delta), 0) FROM wallet_transactions wt "
            f"WHERE {org_scope} AND wt.type = 'RELEASE') "
            "FROM wallets WHERE user_id = %s",
            (
                wallet_owner_id,
                wallet_owner_id,
                personal,
                personal,
                personal or wallet_owner_id,
                wallet_owner_id,
                wallet_owner_id,
                personal,
                personal,
                wallet_owner_id,
            ),
        ).fetchone()
        if row is None:
            raise HTTPException(
                404, detail={"code": "WALLET_NOT_FOUND", "message": "账号钱包不存在。"}
            )
        available, reserved = spendable(
            conn, wallet_owner_id, ctx.user_id, int(row[0]), int(row[1])
        )
        return CustomerCenterSummaryResponse(
            user_id=ctx.user_id,
            available_credits=available,
            reserved_credits=reserved,
            total_consumed_credits=int(row[2]),
            total_returned_credits=int(row[4]),
            active_tokens=int(row[3]),
        )
