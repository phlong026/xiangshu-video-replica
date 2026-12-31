"""新流水直接生成授权，未结算操作只按原账本判断一次。"""

from alembic import op

revision = "20261226T1000_settlement_keys"
down_revision = "20261226T0900_admin_insert_cost"
branch_labels = None
depends_on = None

_GRANTS = """
    SELECT k.operation_id,k.wallet_owner_id,o.user_id AS actor_user_id,o.service,
           k.platform,k.video_id,o.charged_credits,
           o.effective_revenue_fen AS revenue_fen,o.completed_at
    FROM {keys} k JOIN billing_effective_operations o ON o.id=k.operation_id
    WHERE o.state='SUCCEEDED'
"""
_TRIGGER = """
    CREATE OR REPLACE TRIGGER capture_admin_video_settlement AFTER INSERT ON wallet_transactions
    REFERENCING NEW TABLE AS incoming FOR EACH STATEMENT EXECUTE FUNCTION {function}()
"""


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(f"""
        CREATE FUNCTION admin_video_key_parts(svc text, src text, owner_id text)
        RETURNS TABLE(platform text,video_id text) LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
            SELECT split_part(key,':',1),substr(key,strpos(key,':')+1)
            FROM (
                SELECT substr(src,length(prefix)+1) AS key FROM (
                    SELECT CASE svc WHEN 'viral_detail' THEN 'viral-detail:'
                                    WHEN 'viral_copy' THEN 'viral-copy:' END
                           || owner_id || ':' AS prefix
                ) p WHERE starts_with(src,prefix) OFFSET 0
            ) k WHERE strpos(key,':')>0
        $$;

        CREATE FUNCTION insert_admin_video_settlements() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            -- 新流水已经给出非空钱包主体，无需再回查流水与当前父账户。
            INSERT INTO admin_video_settlements
            SELECT w.id,o.id,w.user_id,k.platform,k.video_id
            FROM incoming w JOIN billing_operations o ON o.id=w.billing_operation_id
            CROSS JOIN LATERAL admin_video_key_parts(o.service,o.source_id,w.user_id) k
            WHERE w.type='SETTLE' AND w.billing_operation_id IS NOT NULL
              AND o.user_id IS NOT NULL AND o.service IN ('viral_detail','viral_copy');
            RETURN NULL;
        END $$;
        {_TRIGGER.format(function="insert_admin_video_settlements")};

        CREATE OR REPLACE VIEW admin_video_authorizations AS
        {_GRANTS.format(keys="admin_video_settlements")}
        UNION ALL
        -- 缺少授权键不等于没有结算。历史分支只查一次操作，避免按同一人的每笔交易重扫。
        SELECT o.id,coalesce(u.parent_user_id,o.user_id),o.user_id,o.service,
               k.platform,k.video_id,o.charged_credits,o.effective_revenue_fen,o.completed_at
        FROM billing_effective_operations o LEFT JOIN users u ON u.id=o.user_id
        CROSS JOIN LATERAL admin_video_key_parts(
            o.service,o.source_id,coalesce(u.parent_user_id,o.user_id)
        ) k
        WHERE o.state='SUCCEEDED' AND o.user_id IS NOT NULL
          AND o.service IN ('viral_detail','viral_copy')
          AND NOT EXISTS (SELECT 1 FROM wallet_transactions w
                          WHERE w.billing_operation_id=o.id AND w.type='SETTLE')
    """)


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    keys = """(SELECT * FROM admin_video_settlements UNION ALL
               SELECT * FROM admin_video_keys WHERE settlement_id IS NULL)"""
    op.execute(f"""
        CREATE OR REPLACE VIEW admin_video_authorizations AS {_GRANTS.format(keys=keys)};
        {_TRIGGER.format(function="capture_admin_video_batch")};
        DROP FUNCTION insert_admin_video_settlements();
        DROP FUNCTION admin_video_key_parts(text,text,text)
    """)
