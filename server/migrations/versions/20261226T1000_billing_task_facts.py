"""区分共用计费服务的来源任务，保留原幂等键和存量账本。"""

from alembic import op

revision = "20261226T1000_billing_task_facts"
down_revision = "20261224T1000_replica_pipeline_diagnostic_refs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    # 既有不可变触发器按可写列白名单检查，来源在首次受理后不可更换。
    op.execute("""
        ALTER TABLE billing_operations ADD COLUMN source_kind text,
        ADD CONSTRAINT billing_source_matches_service CHECK (
            source_kind IS NULL OR
            (service='analysis' AND source_kind IN ('analysis_task','replica_prompt_task')) OR
            (service='character' AND
             source_kind IN ('character_sheet_task','character_generation_task'))
        ) NOT VALID
    """)
    # 人工重试可复用原任务和租约创建人。保存本轮受理的主键，不以租约次数推断轮次。
    op.execute("""
        ALTER TABLE script_rewrite_tasks ADD COLUMN billing_operation_id text
        REFERENCES billing_operations(id)
    """)
    # 对账 worker 需与此迁移一起切换。只读旧证据，重复操作主键让迁移整笔失败。
    op.execute("LOCK TABLE billing_reconciliation_items IN EXCLUSIVE MODE")
    op.execute("""
        CREATE UNIQUE INDEX billing_reconciliation_active_operation
        ON billing_reconciliation_items(billing_operation_id)
        WHERE state IN ('OPEN','ESCALATED')
    """)
    op.execute("DROP INDEX billing_reconciliation_active_key, billing_reconciliation_open_key")
    op.execute("""
        CREATE UNIQUE INDEX billing_reconciliation_legacy_key
        ON billing_reconciliation_items(service,source_id,billing_round)
        WHERE billing_operation_id IS NULL AND state IN ('OPEN','ESCALATED')
    """)
    # 老账只在同一操作人名下有唯一候选时推断。无署名的历史视图也会造成歧义。
    op.execute("""
        CREATE VIEW billing_task_facts AS
        SELECT op.id, op.user_id, op.service, op.source_id, op.source_kind, op.billing_round,
               op.budget_units, op.request_fingerprint, op.state, op.reserved_credits,
               op.charged_credits, op.created_at, op.completed_at,
               COALESCE(op.source_kind, CASE op.service
                   WHEN 'analysis' THEN (
                       SELECT min(kind) FROM (
                           SELECT 'analysis_task' AS kind FROM analysis_tasks
                           WHERE id=op.source_id AND created_by_user_id=op.user_id
                           UNION ALL
                           SELECT 'replica_prompt_task' FROM replica_prompt_tasks
                           WHERE id=op.source_id AND created_by_user_id=op.user_id
                       ) candidates HAVING count(*)=1
                   )
                   WHEN 'character' THEN (
                       SELECT min(kind) FROM (
                           SELECT 'character_sheet_task' AS kind FROM character_sheet_tasks
                           WHERE id=op.source_id AND created_by_user_id=op.user_id
                           UNION ALL
                           SELECT CASE WHEN created_by IS NOT NULL
                                       THEN 'character_generation_task' END
                           FROM character_generation_tasks
                           WHERE id=op.source_id AND (created_by=op.user_id OR created_by IS NULL)
                       ) candidates HAVING count(*)=1
                   )
                   ELSE op.service
               END) AS task_kind
        FROM billing_operations op
    """)


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    # 同一事务内阻止新受理插入，已有来源证据时只允许回退应用，保留扩展列。
    op.execute("LOCK TABLE script_rewrite_tasks, billing_operations IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM billing_operations WHERE source_kind IS NOT NULL) THEN
                RAISE EXCEPTION 'cannot discard billing source_kind';
            END IF;
            IF EXISTS (SELECT FROM script_rewrite_tasks WHERE billing_operation_id IS NOT NULL) THEN
                RAISE EXCEPTION 'cannot discard billing_operation_id';
            END IF;
        END $$
    """)
    # 不折叠两个操作人的核对记录。若有同号同轮活跃条目，恢复旧索引将安全失败。
    op.execute("LOCK TABLE billing_reconciliation_items IN EXCLUSIVE MODE")
    op.execute("""
        CREATE UNIQUE INDEX billing_reconciliation_active_key
        ON billing_reconciliation_items(service,source_id,billing_round)
        WHERE state IN ('OPEN','ESCALATED')
    """)
    op.execute("""
        CREATE UNIQUE INDEX billing_reconciliation_open_key
        ON billing_reconciliation_items(service,source_id,billing_round) WHERE state='OPEN'
    """)
    op.execute("DROP INDEX billing_reconciliation_active_operation")
    op.execute("DROP INDEX billing_reconciliation_legacy_key")
    op.execute("ALTER TABLE script_rewrite_tasks DROP COLUMN billing_operation_id")
    op.execute("DROP VIEW billing_task_facts")
    op.execute("ALTER TABLE billing_operations DROP COLUMN source_kind")
