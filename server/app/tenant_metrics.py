"""公司工作台读模型。只使用不可转移的成员身份和公司钱包，已离职成员保留历史用量。"""

from __future__ import annotations

import json

import psycopg
from psycopg.rows import dict_row

from app.admin_cash_evidence import CASH_ORDER_ELIGIBLE
from app.admin_write_contract import http_error
from app.billing_catalog import SERVICES
from app.billing_reports import _UNKNOWN_COST

# 主体、用量、支付、退款均先按公司汇总。关联支付明细前不能摊开成员与计费行，
# 否则同一笔到账会被每个员工、每次生成重复放大。
_TENANT_REPORT = f"""
SELECT t.id,t.name,t.slug,t.renewal_requested_at,t.valid_until,t.version,t.primary_color,
       t.login_title,t.login_description,
       CASE WHEN t.logo_png IS NOT NULL
         THEN '/api/branding/' || t.slug || '/logo?v=' || t.version END AS logo_url,
       CASE WHEN t.status='SUSPENDED' OR payer.is_active=0 THEN 'SUSPENDED'
            WHEN t.valid_until<=clock_timestamp() THEN 'EXPIRED' ELSE 'ACTIVE' END AS status,
       owner.username AS admin_username, memberships.member_count,
       w.available_credits AS balance_credits,w.reserved_credits,
       usage.charged_credits,usage.pending_count,
       sales.paid_fen,sales.pending_payment_count,refunds.pending_refund_count,
       refunds.refunded_credits,
       ((book.available<>w.available_credits OR book.reserved<>w.reserved_credits)::int
         + sales.mismatched_orders) AS reconciliation_count
FROM tenants t
JOIN users payer ON payer.id=t.id
JOIN wallets w ON w.user_id=t.id
JOIN tenant_memberships admin ON admin.tenant_id=t.id
 AND admin.member_type='ADMIN' AND admin.revoked_at IS NULL
JOIN users owner ON owner.id=admin.user_id
CROSS JOIN LATERAL (
 SELECT count(*) AS member_count FROM tenant_memberships m
 JOIN users u ON u.id=m.user_id WHERE m.tenant_id=t.id AND m.revoked_at IS NULL AND u.is_active=1
) memberships
CROSS JOIN LATERAL (
 SELECT coalesce(sum(o.charged_credits),0) AS charged_credits,
        count(*) FILTER (WHERE o.state='PENDING') AS pending_count
 FROM tenant_memberships m JOIN billing_operations o ON o.user_id=m.user_id
 WHERE m.tenant_id=t.id AND o.payer_user_id=t.id
) usage
CROSS JOIN LATERAL (
 SELECT coalesce(sum(ro.amount_fen) FILTER (
          WHERE ro.status='PAID' AND ro.provider<>'activation_code' AND {CASH_ORDER_ELIGIBLE}
        ),0) AS paid_fen,
        count(*) FILTER (WHERE ro.status='PENDING') AS pending_payment_count,
        count(*) FILTER (WHERE ro.status='PAID' AND NOT EXISTS (
          SELECT 1 FROM wallet_transactions tx WHERE tx.recharge_order_id=ro.id
          AND tx.user_id=t.id AND tx.type='CHARGE' AND tx.available_delta=ro.credits
        )) AS mismatched_orders
 FROM recharge_orders ro WHERE ro.user_id=t.id
) sales
CROSS JOIN LATERAL (
 SELECT count(*) FILTER (WHERE re.adjustment_id IS NULL) AS pending_refund_count,
        coalesce(sum(a.credits),0) AS refunded_credits
 FROM admin_adjustments aa JOIN admin_refund_allocations a ON a.adjustment_id=aa.id
 LEFT JOIN refund_executions re ON re.adjustment_id=aa.id
 WHERE aa.target_user_id=t.id AND aa.source_document_type='REFUND_APPROVAL'
) refunds
CROSS JOIN LATERAL (
 SELECT coalesce(sum(available_delta),0) AS available, coalesce(sum(reserved_delta),0) AS reserved
 FROM (
   SELECT tx.available_delta,tx.reserved_delta FROM wallet_transactions tx
   WHERE tx.user_id=t.id AND tx.billing_operation_id IS NULL
   UNION ALL
   SELECT tx.available_delta,tx.reserved_delta FROM billing_operations op
   JOIN wallet_transactions tx ON tx.billing_operation_id=op.id WHERE op.payer_user_id=t.id
 ) entries
) book
"""


# 和累计消耗在同一条语句取数，避免结算并发时明细比合计先更新。
# 先按受理时冻结的付款人筛选并限量，持钥人名下的流水也计入原公司。
_COMPANY_REPORT = f"""
SELECT report.*,coalesce((
    SELECT json_agg(item ORDER BY item.completed_at DESC,item.operation_id DESC) FROM (
        SELECT o.id AS operation_id,o.completed_at,o.service,u.display_name,o.charged_credits
        FROM billing_operations o
        JOIN tenant_memberships m ON m.tenant_id=o.payer_user_id AND m.user_id=o.user_id
        JOIN users u ON u.id=m.user_id AND u.parent_user_id=m.tenant_id
        WHERE report.status='ACTIVE' AND o.payer_user_id=report.id
          AND o.state='SUCCEEDED' AND o.charged_credits>0
        ORDER BY o.completed_at DESC,o.id DESC LIMIT 10
    ) item
),'[]'::json) AS recent_charges
FROM ({_TENANT_REPORT} WHERE t.id=%s) report
"""


def tenant_reports(conn: psycopg.Connection, *, tenant_id: str | None) -> list[dict[str, object]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        if tenant_id is None:
            # 采购成本只在平台管理通道汇总。未知成本单列，不能当作零成本。
            rows = cursor.execute(
                "SELECT report.*,costs.* FROM ("
                + _TENANT_REPORT
                + f""") report CROSS JOIN LATERAL (
                    SELECT coalesce(sum(c.known_cost),0) AS known_cost_fen,
                           coalesce(sum({_UNKNOWN_COST})
                               FILTER (WHERE o.state<>'PENDING'),0) AS unresolved_cost_count,
                           count(*) FILTER (WHERE o.collection_batch_id IS NOT NULL)
                               AS shared_cost_count
                    FROM billing_operations o
                    CROSS JOIN LATERAL (
                        SELECT count(*) AS attempt_count,
                               count(*) FILTER (WHERE effective_cost_fen IS NULL)
                                   AS unknown_attempt_count,
                               sum(effective_cost_fen) AS known_cost
                        FROM billing_effective_attempts WHERE operation_id=o.id
                    ) c
                    WHERE o.payer_user_id=report.id
                ) costs ORDER BY report.valid_until,report.id"""
            ).fetchall()
        else:
            rows = cursor.execute(_COMPANY_REPORT, (tenant_id,)).fetchall()
            if not rows:
                raise http_error(409, "TENANT_INCOMPLETE", "请联系平台核对公司信息。")
            for item in rows[0]["recent_charges"]:
                subject = SERVICES.get(item["service"])
                item["service"] = (
                    subject.name if subject and subject.customer_charge_allowed else "创作消费"
                )
    return rows


def member_reports(conn: psycopg.Connection, tenant_id: str) -> list[dict[str, object]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            """
            SELECT u.id,u.username,u.display_name,m.member_type,(u.is_active=1) AS is_active,
                   coalesce(p.allowed_businesses,'[]') AS businesses,
                   coalesce(p.allow_api_keys,false) AS allow_api_keys,
                   coalesce(p.allow_publish_accounts,false) AS allow_publish_accounts,
                   q.monthly_credits AS monthly_quota_credits,
                   coalesce(sum(o.charged_credits),0) AS charged_credits,
                   count(*) FILTER (WHERE o.state='PENDING') AS pending_count
            FROM tenant_memberships m JOIN users u ON u.id=m.user_id
            AND u.parent_user_id=m.tenant_id
            LEFT JOIN sub_account_permissions p ON p.user_id=u.id
            LEFT JOIN sub_account_quotas q ON q.user_id=u.id
            LEFT JOIN billing_operations o ON o.user_id=u.id AND o.payer_user_id=m.tenant_id
            WHERE m.tenant_id=%s AND m.revoked_at IS NULL
            GROUP BY u.id,m.member_type,p.user_id,q.user_id ORDER BY m.member_type,u.username
        """,
            (tenant_id,),
        ).fetchall()
    for row in rows:
        row["businesses"] = json.loads(row["businesses"])
    return rows
