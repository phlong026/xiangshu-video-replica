-- 同一数据库修订的增量发布。仅输出计数和摘要，不输出用户、任务或付款明细。
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '90s';
SET LOCAL TIME ZONE 'UTC';

SELECT 'invalid_indexes', count(*) FROM pg_index WHERE NOT indisvalid OR NOT indisready;

-- 逐单核对，防止重复入账、漏充或充到错误钱包时总账仍然平衡。
WITH paid AS (
    SELECT id,user_id,credits FROM recharge_orders WHERE status='PAID'
), charges AS (
    SELECT recharge_order_id,user_id,available_delta,reserved_delta,
           count(*) OVER (PARTITION BY recharge_order_id) AS entries
    FROM wallet_transactions WHERE type='CHARGE'
)
SELECT 'payment_mismatch', count(*) FROM paid p FULL JOIN charges c ON c.recharge_order_id=p.id
WHERE p.id IS NULL OR c.entries IS DISTINCT FROM 1 OR p.user_id IS DISTINCT FROM c.user_id
   OR p.credits IS DISTINCT FROM c.available_delta OR c.reserved_delta IS DISTINCT FROM 0;

-- 子账号可能由主账号出资，按冻结流水的 user_id 与钱包逐户核对。
WITH pending AS (
    SELECT * FROM billing_operations WHERE state='PENDING'
), holds AS (
    SELECT w.* FROM wallet_transactions w JOIN pending p ON p.id=w.billing_operation_id
), payers AS (
    SELECT user_id, sum(reserved_delta) AS held FROM holds GROUP BY user_id
), problems AS (
    SELECT 1 FROM pending p
    LEFT JOIN oral_tasks t ON t.id=p.source_id
    LEFT JOIN billing_reconciliation_items q ON q.billing_operation_id=p.id AND q.state='ESCALATED'
    WHERE p.service<>'oral' OR p.charged_credits<>0 OR p.reserved_credits<=0
       OR t.owner_user_id IS DISTINCT FROM p.user_id OR t.billing_round IS DISTINCT FROM p.billing_round
       OR t.provider_charge_state IS DISTINCT FROM 'CHARGED'
       OR t.status NOT IN ('SUBMISSION_UNCERTAIN','ARCHIVE_FAILED') OR q.id IS NULL
       OR (SELECT count(*) FROM holds w WHERE w.billing_operation_id=p.id)<>1
       OR NOT EXISTS (SELECT FROM holds w WHERE w.billing_operation_id=p.id AND w.type='RESERVE'
                      AND w.reserved_delta=p.reserved_credits AND w.available_delta=-p.reserved_credits)
    UNION ALL SELECT 1 FROM wallets w FULL JOIN payers p USING (user_id)
        WHERE w.reserved_credits IS DISTINCT FROM coalesce(p.held,0)
    UNION ALL SELECT 1 FROM billing_operations WHERE user_id IS NULL
        AND (reserved_credits<>0 OR charged_credits<>0 OR state='PENDING')
)
SELECT 'unsafe_pending', count(*) FROM problems;

-- 已核查的历史归属、待核计费和冻结不能被同数量的新记录替换。排除自动重查时间与次数。
WITH exceptions AS (
    SELECT 'op' AS kind, to_jsonb(o) AS doc FROM billing_operations o WHERE user_id IS NULL OR state='PENDING'
    UNION ALL SELECT 'tx', to_jsonb(w) FROM wallet_transactions w
    WHERE (billing_operation_id IS NULL AND type IN ('RESERVE','RELEASE','SETTLE'))
       OR billing_operation_id IN (SELECT id FROM billing_operations WHERE state='PENDING')
    UNION ALL SELECT 'task', jsonb_build_array(t.id,t.owner_user_id,t.status,t.provider_charge_state,t.billing_round)
    FROM oral_tasks t JOIN billing_operations o ON o.source_id=t.id WHERE o.service='oral' AND o.state='PENDING'
    UNION ALL SELECT 'review', jsonb_build_array(q.id,q.billing_operation_id,q.state,q.reason)
    FROM billing_reconciliation_items q WHERE q.state IN ('OPEN','ESCALATED')
    UNION ALL SELECT 'terminal', to_jsonb(f) FROM billing_task_facts f
    WHERE service IN ('analysis','character') AND user_id IS NOT NULL AND state<>'PENDING' AND task_kind IS NULL
)
SELECT 'baseline', encode(sha256(convert_to(coalesce(string_agg(kind || doc::text, chr(10)
    ORDER BY kind COLLATE "C", doc::text COLLATE "C"),''),'UTF8')),'hex') FROM exceptions;

-- 仅比较停写前后两次完整快照。先逐行取摘要，避免拼接大段原文或供应商响应。
WITH rows AS (
    SELECT 'wallet' AS kind, to_jsonb(t) AS doc FROM wallets t
    UNION ALL SELECT 'transaction', to_jsonb(t) FROM wallet_transactions t
    UNION ALL SELECT 'order', to_jsonb(t) FROM recharge_orders t
    UNION ALL SELECT 'operation', to_jsonb(t) FROM billing_operations t
    UNION ALL SELECT 'attempt', to_jsonb(t) FROM billing_attempts t
    UNION ALL SELECT 'reconciliation', to_jsonb(t) FROM billing_reconciliation_items t
    UNION ALL SELECT 'oral', to_jsonb(t) FROM oral_tasks t
    UNION ALL SELECT 'generation', to_jsonb(t) FROM generation_tasks t
    UNION ALL SELECT 'rewrite', to_jsonb(t) FROM script_rewrite_tasks t
    UNION ALL SELECT 'prompt', to_jsonb(t) FROM prompt_optimization_receipts t
), hashes AS (
    SELECT sha256(convert_to(kind || doc::text,'UTF8')) AS digest FROM rows
)
SELECT 'facts', encode(sha256(coalesce(string_agg(digest, ''::bytea ORDER BY digest),''::bytea)),'hex') FROM hashes;
ROLLBACK;
