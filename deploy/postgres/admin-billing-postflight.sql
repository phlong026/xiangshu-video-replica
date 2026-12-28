-- 扩展结构已生效、对账进程仍停用时执行。统计待核对行，不能直接用作回填依据。
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '90s';
WITH pending_rewrites AS (
    SELECT o.id, o.user_id, t.created_by_user_id, t.id AS task_id, t.billing_operation_id
    FROM billing_operations o LEFT JOIN script_rewrite_tasks t ON t.id=o.source_id
    WHERE o.service='rewrite' AND o.state='PENDING'
), facts AS (
    SELECT * FROM billing_task_facts WHERE service IN ('analysis','character') AND user_id IS NOT NULL
), tasks AS (
    SELECT 'analysis_task' AS kind,id,created_by_user_id AS actor FROM analysis_tasks
    UNION ALL SELECT 'replica_prompt_task',id,created_by_user_id FROM replica_prompt_tasks
    UNION ALL SELECT 'character_sheet_task',id,created_by_user_id FROM character_sheet_tasks
    UNION ALL SELECT 'character_generation_task',id,created_by FROM character_generation_tasks
), unbound AS (
    SELECT o.source_id,count(*) AS n
    FROM billing_operations o JOIN script_rewrite_tasks t ON t.id=o.source_id
    WHERE o.service='rewrite' AND o.state='PENDING' AND t.billing_operation_id IS NULL
    GROUP BY o.source_id HAVING count(*)>1
)
SELECT 'pending_unresolved_' || service AS metric,count(*) AS total FROM facts
    WHERE state='PENDING' AND task_kind IS NULL GROUP BY service
UNION ALL SELECT 'pending_unresolved_total',count(*) FROM facts WHERE state='PENDING' AND task_kind IS NULL
UNION ALL SELECT 'terminal_unresolved_total',count(*) FROM facts WHERE state<>'PENDING' AND task_kind IS NULL
UNION ALL SELECT 'pending_inferred',count(*) FROM facts
    WHERE state='PENDING' AND source_kind IS NULL AND task_kind IS NOT NULL
UNION ALL SELECT 'typed_pending_not_owned',count(*) FROM facts o
    WHERE o.state='PENDING' AND o.source_kind IS NOT NULL AND NOT EXISTS (
        SELECT FROM tasks t WHERE t.id=o.source_id AND t.actor=o.user_id AND t.kind=o.task_kind)
UNION ALL SELECT 'rewrite_unbound_multi_pending_groups',count(*) FROM unbound
UNION ALL SELECT 'rewrite_unbound_multi_pending_operations',COALESCE(sum(n),0) FROM unbound
UNION ALL SELECT 'rewrite_binding_inconsistent',count(*) FROM script_rewrite_tasks t
    JOIN billing_operations o ON o.id=t.billing_operation_id
    WHERE o.service<>'rewrite' OR o.source_id<>t.id OR o.user_id IS NULL
UNION ALL SELECT 'rewrite_binding_other_actor_review',count(*) FROM script_rewrite_tasks t
    JOIN billing_operations o ON o.id=t.billing_operation_id
    WHERE o.user_id IS DISTINCT FROM t.created_by_user_id
UNION ALL SELECT 'active_old_key_collision_groups',count(*) FROM (
    SELECT service,source_id,billing_round FROM billing_reconciliation_items
    WHERE state IN ('OPEN','ESCALATED') GROUP BY service,source_id,billing_round HAVING count(*)>1
) conflicts
UNION ALL SELECT 'source_kind_present',count(*) FROM billing_operations WHERE source_kind IS NOT NULL
UNION ALL SELECT 'rewrite_binding_present',count(*) FROM script_rewrite_tasks WHERE billing_operation_id IS NOT NULL
UNION ALL SELECT 'pending_rewrite_no_task',count(*) FROM pending_rewrites WHERE task_id IS NULL
UNION ALL SELECT 'pending_rewrite_unbound_wrong_or_missing_actor',count(*) FROM pending_rewrites
    WHERE task_id IS NOT NULL AND billing_operation_id IS NULL AND
      (created_by_user_id IS NULL OR created_by_user_id IS DISTINCT FROM user_id)
UNION ALL SELECT 'pending_rewrite_task_points_elsewhere',count(*) FROM pending_rewrites
    WHERE billing_operation_id IS NOT NULL AND billing_operation_id<>id
UNION ALL SELECT 'pending_rewrite_unresolved',count(*) FROM billing_operations o
    WHERE o.service='rewrite' AND o.state='PENDING' AND NOT EXISTS (
        SELECT FROM script_rewrite_tasks t WHERE t.id=o.source_id AND
        (
            o.id=t.billing_operation_id OR (
                t.billing_operation_id IS NULL AND o.service='rewrite' AND o.state='PENDING'
                AND (
                    (o.billing_round=1 AND o.user_id=t.created_by_user_id AND NOT EXISTS (
                        SELECT FROM billing_operations prev
                        WHERE prev.service='rewrite' AND prev.source_id=t.id AND prev.id<>o.id
                          AND (prev.user_id=o.user_id OR prev.billing_round>1 OR prev.state='SUCCEEDED')
                    )) OR (
                        o.billing_round>1 AND t.attempt>=o.billing_round-1
                        AND (o.user_id=t.created_by_user_id OR
                             EXISTS (SELECT FROM users u WHERE u.id=o.user_id AND u.role='admin'))
                        AND EXISTS (
                            SELECT FROM billing_operations prev
                            LEFT JOIN users actor ON actor.id=prev.user_id
                            WHERE prev.service='rewrite' AND prev.source_id=t.id
                              AND prev.id<>o.id
                            HAVING count(*)=o.billing_round-1
                               AND count(DISTINCT prev.billing_round) FILTER (
                                   WHERE prev.billing_round BETWEEN 1 AND o.billing_round-1
                                     AND prev.state='FAILED'
                                     AND (prev.user_id=t.created_by_user_id
                                          OR (prev.billing_round>1 AND actor.role='admin'))
                               )=o.billing_round-1
                        )
                    )
                )
            )
        )
    )
ORDER BY 1;
ROLLBACK;
