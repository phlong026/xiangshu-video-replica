"""分散视频结算写入，避免并发插入争用哈希索引元页。"""

from alembic import op

revision = "20261227T0900_video_lookup"
down_revision = "20261226T1600_admin_io"
branch_labels = None
depends_on = None


def _replace(method: str) -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(f"""
        CREATE INDEX idx_admin_video_next ON admin_video_settlements USING {method};
        DROP INDEX idx_admin_video_settlements_video;
        ALTER INDEX idx_admin_video_next RENAME TO idx_admin_video_settlements_video;
        ANALYZE admin_video_settlements
    """)


def upgrade() -> None:
    _replace("btree (hashtext(video_id))")


def downgrade() -> None:
    _replace("hash (video_id)")
