"""经平台核单的普通线下充值。复用充值价格、入账流水、来源批次和单据去重。"""

from __future__ import annotations

import json
from uuid import uuid4

import psycopg

from app.admin_cash_evidence import require_offline_receipt
from app.admin_customer_routes import (
    _adjustment_identity,
    _record_adjustment_operation,
    _replay_adjustment_operation,
)
from app.admin_write_contract import business_request_hash, http_error, transaction_now_iso
from app.db_portable import BusinessConnection
from app.recharge_routes import validate_recharge_amount
from app.settings import SettingsRepository
from app.tenant_service import lock_tenant


def credit_receipt(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    actor_id: str,
    request_id: str,
    reason: str,
    amount_fen: int,
    reference: str,
) -> dict[str, object]:
    identity = _adjustment_identity(tenant_id, "OFFLINE_PAYMENT", reference, 1)
    # 付款凭据号不随操作员或公司变化。跨公司误用同一凭据也必须冲突。
    operation = "tenant-receipt:" + business_request_hash({"reference": reference})
    fingerprint = business_request_hash(
        {"id": tenant_id, "amount_fen": amount_fen, "reference": reference}
    )
    replay = _replay_adjustment_operation(
        conn,
        business_identity=identity,
        operation_id=operation,
        fingerprint=fingerprint,
        user_id=tenant_id,
        source_document_type="OFFLINE_PAYMENT",
        source_document_ref=reference,
        credits=1,
        reason=reason,
    )
    if replay is not None:
        if "order_no" not in replay:
            raise http_error(409, "RECEIPT_CONFLICT", "请核查已有收款凭据。")
        return replay
    require_offline_receipt(conn, reference, package=False)
    lock_tenant(conn, tenant_id, active=True)
    original = conn.row_factory
    try:
        billing = SettingsRepository(
            BusinessConnection.postgres(conn)
        ).read_customer_billing_settings(user_id=tenant_id)
    finally:
        conn.row_factory = original
    validate_recharge_amount(amount_fen, billing)
    snapshot = None
    if "points_per_yuan" in billing:
        credits = amount_fen * billing["points_per_yuan"] // 100
        snapshot = json.dumps(
            {
                "version": billing["credit_price_version"],
                "points_per_yuan": billing["points_per_yuan"],
            }
        )
    else:
        credits = amount_fen // billing["charged_unit_price_fen"]
    if not 1 <= credits <= 2147483647:
        raise http_error(422, "RECHARGE_OUT_OF_RANGE", "充值积分超出允许范围。")
    adjustment_id = str(uuid4())
    order_id = str(uuid4())
    order_no = f"ADJ-{adjustment_id}"
    charge_id = f"admin_adjustment:charge:{order_id}"
    now = transaction_now_iso(conn)
    conn.execute(
        """
        INSERT INTO recharge_orders (
            id,user_id,merchant_order_no,provider,status,pricing_scope,base_unit_price_fen_snapshot,
            charged_unit_price_fen_snapshot,min_recharge_fen_snapshot,recharge_step_fen_snapshot,
            amount_fen,credits,paid_at,payment_method,credit_pricing_snapshot_json
        ) VALUES (%s,%s,%s,'admin_adjustment','PAID','CUSTOMER_STANDARD',%s,%s,%s,%s,%s,%s,%s,
                  'offline',%s)
        """,
        (
            order_id,
            tenant_id,
            order_no,
            billing["internal_base_unit_price_fen"],
            billing["charged_unit_price_fen"],
            billing["min_recharge_fen"],
            billing["recharge_step_fen"],
            amount_fen,
            credits,
            now,
            snapshot,
        ),
    )
    wallet = conn.execute(
        "UPDATE wallets SET available_credits=available_credits+%s "
        "WHERE user_id=%s AND available_credits<=2147483647-%s-reserved_credits "
        "RETURNING available_credits",
        (credits, tenant_id, credits),
    ).fetchone()
    if not wallet:
        raise http_error(409, "WALLET_UNAVAILABLE", "请核对公司钱包及积分上限。")
    conn.execute(
        "INSERT INTO wallet_transactions "
        "(id,user_id,type,available_delta,reserved_delta,recharge_order_id,idempotency_key,"
        "auth_source) VALUES (%s,%s,'CHARGE',%s,0,%s,%s,'internal')",
        (charge_id, tenant_id, credits, order_id, charge_id),
    )
    # 旧触发器对所有人工来源默认保留未知成本。只补本笔经核销的纯实付资金，
    # 不追溯、重算旧充值，不将赠送或混合套餐视为实付。
    lot = conn.execute(
        "UPDATE billing_credit_lots SET amount_fen=%s WHERE id=%s AND user_id=%s "
        "AND credits=%s AND remaining_credits=credits AND amount_fen IS NULL",
        (amount_fen, charge_id, tenant_id, credits),
    )
    if lot.rowcount != 1:
        raise http_error(409, "RECHARGE_FUNDING_REQUIRED", "充值来源未能核对，已撤销本次入账。")
    conn.execute(
        """
        INSERT INTO admin_adjustments (id,recharge_order_id,target_user_id,admin_user_id,
            source_document_type,source_document_ref,reason,request_id,created_at,
            balance_before,balance_after)
        VALUES (%s,%s,%s,%s,'OFFLINE_PAYMENT',%s,%s,%s,%s,%s,%s)
        """,
        (
            adjustment_id,
            order_id,
            tenant_id,
            actor_id,
            reference,
            reason,
            request_id,
            now,
            int(wallet[0]) - credits,
            wallet[0],
        ),
    )
    payload: dict[str, object] = {
        "id": tenant_id,
        "order_no": order_no,
        "amount_fen": amount_fen,
        "credits": credits,
        "adjustment_id": adjustment_id,
    }
    _record_adjustment_operation(
        conn,
        business_identity=identity,
        operation_id=operation,
        fingerprint=fingerprint,
        payload=payload,
    )
    return payload
