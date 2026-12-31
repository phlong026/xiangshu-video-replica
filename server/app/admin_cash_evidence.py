"""实付凭据核验。补偿积分不属于实收，白标充值不可与历史套餐复用凭据。"""

import psycopg

from app.admin_write_contract import http_error

# All consumers alias recharge_orders as ro. Do not infer cash from a computed amount.
OFFLINE_CASH_EVIDENCE = """(
 COALESCE(ro.payment_method='offline',false) OR EXISTS (
   SELECT 1 FROM admin_adjustments cash_aa
   WHERE cash_aa.recharge_order_id=ro.id
     AND cash_aa.source_document_type='OFFLINE_PAYMENT'
     AND length(trim(cash_aa.source_document_ref))>0
 ))"""
NONCASH_ADJUSTMENT = """EXISTS (
 SELECT 1 FROM admin_adjustments noncash_aa
 WHERE noncash_aa.recharge_order_id=ro.id
   AND noncash_aa.source_document_type IN (
     'CS_TICKET','COMPENSATION_APPROVAL','FREE_GRANT','CREDIT_COMPENSATION')
)"""
CASH_ORDER_ELIGIBLE = (
    f"(ro.provider<>'admin_adjustment' OR {OFFLINE_CASH_EVIDENCE}) AND NOT ({NONCASH_ADJUSTMENT})"
)


def require_offline_receipt(conn: psycopg.Connection, reference: str, *, package: bool) -> None:
    # 两条写入口串行验证同一外部凭据，避免同时受理套餐与普通充值。
    # 历史套餐允许一张对公凭据覆盖多个个人授权，本次仅约束涉及公司充值的冲突。
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("offline-receipt:" + reference,))
    if conn.execute(
        "SELECT 1 FROM admin_adjustments a WHERE a.source_document_type='OFFLINE_PAYMENT' "
        "AND a.source_document_ref=%s AND (NOT %s OR EXISTS "
        "(SELECT 1 FROM tenants t WHERE t.id=a.target_user_id))",
        (reference, package),
    ).fetchone():
        raise http_error(409, "RECEIPT_CONFLICT", "收款凭据已使用，请核对原单。")
