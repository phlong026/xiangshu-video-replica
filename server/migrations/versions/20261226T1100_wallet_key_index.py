"""只为使用 API Key 的流水维护凭据查询索引。"""

from alembic import op

revision = "20261226T1100_wallet_key_index"
down_revision = "20261226T1000_settlement_keys"
branch_labels = None
depends_on = None


def _replace_index(predicate: str) -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    # 先构建再交换，避免在整个建索引期间阻塞普通读取。密钥归属外键不变。
    op.execute(f"""
        CREATE INDEX ix_wallet_key_replacement ON wallet_transactions(api_key_id,type)
            {predicate};
        DROP INDEX ix_wallet_transaction_api_key;
        ALTER INDEX ix_wallet_key_replacement RENAME TO ix_wallet_transaction_api_key
    """)


def upgrade() -> None:
    _replace_index("WHERE api_key_id IS NOT NULL")


def downgrade() -> None:
    _replace_index("")
