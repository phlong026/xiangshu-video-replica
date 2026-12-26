"""减少已分项结算的重复索引写入，为活动窗口的原页更新留空间。"""

from alembic import op

revision = "20261226T1300_settle_wal"
down_revision = "20261226T1200_failure_index"
branch_labels = None
depends_on = None


def _replace(predicate: str, storage: str) -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    # 分项结算按操作编号或用户查。旧账、退款与入账仍需按类型查询。
    # 只改变新页分配，保留并发更正所需的窗口版本，不重写历史数据。
    op.execute(f"""
        CREATE INDEX idx_wallet_type_time_next ON wallet_transactions(type,created_at)
            {predicate};
        DROP INDEX idx_wallet_transactions_type_created_at;
        ALTER INDEX idx_wallet_type_time_next RENAME TO idx_wallet_transactions_type_created_at;
        ALTER TABLE admin_activity_windows {storage}
    """)


def upgrade() -> None:
    _replace("WHERE type<>'SETTLE' OR billing_operation_id IS NULL", "SET (fillfactor=50)")


def downgrade() -> None:
    _replace("", "RESET (fillfactor)")
