-- 迁移前和迁移后停写时各跑一次。仅计数，不核实操作时授权、外部审批、实退与期初余额。
-- 退款条件与 admin_refund_routes 中的事实和来源条件由回归测试比对。
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '90s';
WITH negative AS (
    SELECT aa.id, aa.admin_user_id, aa.source_document_ref, aa.source_document_type, tx.id AS tx_id,
           (EXISTS (
               SELECT 1 FROM admin_refund_allocations proof
               JOIN billing_credit_lots source_lot ON source_lot.id=proof.credit_lot_id
               JOIN wallet_transactions source_charge ON source_charge.id=source_lot.id
               JOIN recharge_orders source_order ON source_order.id=proof.original_recharge_order_id
               WHERE proof.adjustment_id=aa.id AND proof.refund_transaction_id=tx.id
                 AND proof.credits=-tx.available_delta
                 AND source_charge.recharge_order_id=source_order.id
                 AND source_charge.type='CHARGE' AND source_charge.reserved_delta=0
                 AND source_charge.user_id=aa.target_user_id AND source_lot.user_id=aa.target_user_id
                 AND source_order.user_id=aa.target_user_id AND source_order.status='PAID'
                 AND source_order.package_id IS NULL AND source_order.package_snapshot_json IS NULL
                 AND source_order.amount_fen>0 AND source_order.paid_at IS NOT NULL
                 AND ((source_order.provider='zpay' AND length(trim(source_order.provider_trade_no))>0)
                   OR (source_order.provider='wechat_native' AND length(trim(source_order.transaction_id))>0)
                   OR (
                      source_order.provider='admin_adjustment' AND source_order.payment_method='offline'
                      AND source_order.pricing_scope='CUSTOMER_STANDARD' AND EXISTS (
                          SELECT 1 FROM admin_adjustments receipt
                          JOIN users owner ON owner.id=receipt.target_user_id
                          JOIN admin_adjustment_operations op ON op.adjustment_id=receipt.id
                          JOIN admin_adjustment_operation_keys k ON k.business_identity=op.business_identity
                          WHERE receipt.recharge_order_id=source_order.id
                            AND receipt.target_user_id=source_order.user_id
                            AND owner.role='customer' AND owner.account_type='MASTER'
                            AND owner.password_hash IS NULL
                            AND op.response_body::jsonb->>'id'=source_order.user_id
                            AND receipt.source_document_type='OFFLINE_PAYMENT'
                            AND length(trim(receipt.source_document_ref))>0
                            AND receipt.balance_after-receipt.balance_before=source_order.credits
                            AND starts_with(k.operation_id,'tenant-receipt:')
                            AND op.response_body::jsonb->>'order_no'=source_order.merchant_order_no
                            AND op.response_body::jsonb->>'credits'=source_order.credits::text
                            AND op.response_body::jsonb->>'amount_fen'=source_order.amount_fen::text
                      )
                  ))
                 AND proof.source_credits=source_order.credits
                 AND proof.source_credits=source_charge.available_delta
                 AND proof.source_credits=source_lot.credits
                 AND proof.source_amount_fen=source_order.amount_fen
                 AND proof.source_amount_fen=source_lot.amount_fen
                 AND proof.lot_remaining_before-proof.lot_remaining_after=proof.credits
                 AND aa.balance_before-aa.balance_after=proof.credits
           )) AS verified
    FROM admin_adjustments aa
    JOIN wallet_transactions tx
       ON tx.id = 'admin_adjustment:refund:' || aa.id
      AND tx.user_id = aa.target_user_id
      AND tx.type = 'REFUND' AND tx.available_delta < 0 AND tx.reserved_delta = 0
      AND aa.recharge_order_id IS NULL
), reserves AS (
    -- 旧库尚无 payer_user_id。迁移后按已冻结的钱包核账，持钥人流水不重复计入。
    SELECT coalesce(to_jsonb(op)->>'payer_user_id',tx.user_id) AS user_id,
           sum(tx.available_delta) AS available, sum(tx.reserved_delta) AS held
    FROM wallet_transactions tx LEFT JOIN billing_operations op ON op.id=tx.billing_operation_id
    WHERE tx.user_id IS NOT NULL GROUP BY 1
), balances AS (
    SELECT w.user_id AS owner, r.user_id AS actor, w.available_credits, w.reserved_credits,
           coalesce(r.available,0) AS available, coalesce(r.held,0) AS held
    FROM wallets w FULL JOIN reserves r USING (user_id)
), active AS (
    SELECT * FROM billing_reconciliation_items WHERE state IN ('OPEN','ESCALATED')
), pending AS (
    SELECT * FROM billing_operations WHERE state='PENDING' AND user_id IS NOT NULL
), candidates AS (
    SELECT 'analysis' AS service, id, created_by_user_id AS actor FROM analysis_tasks
    UNION ALL SELECT 'analysis',id,created_by_user_id FROM replica_prompt_tasks
    UNION ALL SELECT 'character',id,created_by_user_id FROM character_sheet_tasks
    UNION ALL SELECT 'character',id,created_by FROM character_generation_tasks
), ownership AS (
    SELECT o.id, count(t.id) AS matches, count(t.id) FILTER (WHERE t.actor IS NULL) AS unsigned
    FROM pending o LEFT JOIN candidates t ON t.service=o.service AND t.id=o.source_id
        AND (t.actor=o.user_id OR (t.service='character' AND t.actor IS NULL))
    WHERE o.service IN ('analysis','character') GROUP BY o.id
), multi AS (
    SELECT count(*) AS n FROM pending
    WHERE service='rewrite' GROUP BY source_id HAVING count(*)>1
)
SELECT 'active_duplicate_operation_groups' AS metric, count(*) AS total
FROM (SELECT billing_operation_id FROM active WHERE billing_operation_id IS NOT NULL
      GROUP BY billing_operation_id HAVING count(*)>1) conflicts
UNION ALL SELECT 'active_legacy_without_operation',count(*) FROM active WHERE billing_operation_id IS NULL
UNION ALL SELECT 'active_operation_mismatch',count(*) FROM active q
    LEFT JOIN billing_operations o ON o.id=q.billing_operation_id
    WHERE q.billing_operation_id IS NOT NULL AND (o.id IS NULL OR
        (q.owner_user_id,q.service,q.source_id,q.billing_round)
        IS DISTINCT FROM (o.user_id,o.service,o.source_id,o.billing_round))
UNION ALL SELECT 'pending_no_owned_candidate',count(*) FROM ownership WHERE matches=0
UNION ALL SELECT 'pending_multiple_candidates',count(*) FROM ownership WHERE matches>1
UNION ALL SELECT 'pending_unsigned_candidate',count(*) FROM ownership WHERE unsigned>0
UNION ALL SELECT 'rewrite_multi_pending_groups',count(*) FROM multi
UNION ALL SELECT 'rewrite_multi_pending_operations',COALESCE(sum(n),0) FROM multi
UNION ALL SELECT 'rewrite_pending_retries_review',count(*) FROM pending
    WHERE service='rewrite' AND billing_round>1
UNION ALL SELECT 'unsigned_cost_unlinked',count(*) FROM operation_cost_records
    WHERE user_id IS NULL AND billing_attempt_id IS NULL
UNION ALL SELECT 'negative_refund_without_allocation',count(*) FROM wallet_transactions w
    WHERE w.type='REFUND' AND w.available_delta<0 AND NOT EXISTS (
        SELECT FROM admin_refund_allocations a WHERE a.refund_transaction_id=w.id)
UNION ALL SELECT 'legacy_consumption_rows',count(*) FROM wallet_transactions
    WHERE billing_operation_id IS NULL AND type IN ('RESERVE','RELEASE','SETTLE')
UNION ALL SELECT 'rewrite_multiple_settlements_review',count(*) FROM (
    SELECT source_id FROM billing_operations
    WHERE service='rewrite' AND state='SUCCEEDED' AND charged_credits>0
    GROUP BY source_id HAVING count(*)>1
) paid
UNION ALL SELECT 'negative_adjustments_review_historical_grants' AS metric, count(*) AS total FROM negative
UNION ALL SELECT 'refund_approval_no_usable_source',count(*) FROM negative
    WHERE source_document_type='REFUND_APPROVAL' AND NOT verified
UNION ALL SELECT 'refund_approval_no_execution',count(*) FROM negative n
    WHERE source_document_type='REFUND_APPROVAL' AND NOT EXISTS
      (SELECT 1 FROM refund_executions r WHERE r.adjustment_id=n.id)
UNION ALL SELECT 'refund_execution_no_verified_approval',count(*) FROM refund_executions r
    WHERE NOT EXISTS (SELECT 1 FROM negative n WHERE n.id=r.adjustment_id
      AND n.source_document_type='REFUND_APPROVAL' AND n.verified)
UNION ALL SELECT 'negative_missing_actor_or_document',count(*) FROM negative n
    WHERE nullif(trim(n.source_document_ref),'') IS NULL OR NOT EXISTS
      (SELECT 1 FROM users u WHERE u.id=n.admin_user_id)
UNION ALL SELECT 'negative_refund_outside_admin_facts',count(*) FROM wallet_transactions w
    WHERE w.type='REFUND' AND w.available_delta<0 AND NOT EXISTS
      (SELECT 1 FROM negative n WHERE n.tx_id=w.id)
UNION ALL SELECT 'wallet_available_difference_review_opening',count(*) FROM balances
    WHERE owner IS NOT NULL AND available_credits IS DISTINCT FROM available
UNION ALL SELECT 'wallet_reserved_difference_review_opening',count(*) FROM balances
    WHERE owner IS NOT NULL AND reserved_credits IS DISTINCT FROM held
UNION ALL SELECT 'ledger_user_missing_wallet',count(*) FROM balances WHERE owner IS NULL
UNION ALL SELECT 'ledger_without_user',count(*) FROM wallet_transactions WHERE user_id IS NULL
UNION ALL SELECT 'billing_without_user',count(*) FROM billing_operations WHERE user_id IS NULL
UNION ALL SELECT 'pending_billing_without_user',count(*) FROM billing_operations
    WHERE state='PENDING' AND user_id IS NULL
ORDER BY 1;
ROLLBACK;
