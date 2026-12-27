"""用定长候选键查找视频计费，保留完整来源与结算归属校验。"""

from alembic import op

revision = "20261227T1200_admin_read"
down_revision = "20261227T0900_video_lookup"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            CREATE INDEX idx_billing_video_source ON billing_operations
                (hashtext(split_part(source_id, ':', -1)))
                WHERE state='SUCCEEDED' AND service IN ('viral_detail','viral_copy');
            ANALYZE billing_operations
        """)


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.drop_index("idx_billing_video_source", table_name="billing_operations")
