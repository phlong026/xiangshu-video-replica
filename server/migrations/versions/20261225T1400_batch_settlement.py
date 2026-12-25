"""批量导入只关联一次授权键，单笔更正仍即时覆盖旧键。"""

from alembic import op

revision = "20261225T1400_batch_settlement"
down_revision = "20261225T1100_admin_activity_grants"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("""
        DROP TRIGGER capture_admin_video_settlement ON wallet_transactions;
        CREATE TRIGGER correct_admin_video_settlement
        AFTER UPDATE OF type,user_id,billing_operation_id ON wallet_transactions
        FOR EACH ROW EXECUTE FUNCTION capture_admin_video_settlement();

        CREATE FUNCTION capture_admin_video_batch() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO admin_video_settlements
            -- 转换表没有行数统计。保留逐键索引查找，避免单笔也散列整个授权视图。
            SELECT k.* FROM incoming w CROSS JOIN LATERAL (
                SELECT * FROM admin_video_keys WHERE settlement_id=w.id OFFSET 0
            ) k
            WHERE w.type='SETTLE' AND w.billing_operation_id IS NOT NULL;
            RETURN NULL;
        END $$;
        CREATE TRIGGER capture_admin_video_settlement AFTER INSERT ON wallet_transactions
        REFERENCING NEW TABLE AS incoming FOR EACH STATEMENT
        EXECUTE FUNCTION capture_admin_video_batch()
    """)


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("""
        DROP TRIGGER capture_admin_video_settlement ON wallet_transactions;
        DROP FUNCTION capture_admin_video_batch();
        DROP TRIGGER correct_admin_video_settlement ON wallet_transactions;
        CREATE TRIGGER capture_admin_video_settlement
        AFTER INSERT OR UPDATE OF type,user_id,billing_operation_id ON wallet_transactions
        FOR EACH ROW EXECUTE FUNCTION capture_admin_video_settlement()
    """)
