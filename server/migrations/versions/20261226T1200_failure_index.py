"""客户七日失败统计只读取失败或需要关注的视频任务。"""

from alembic import op

revision = "20261226T1200_failure_index"
down_revision = "20261226T1100_wallet_key_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        # 与客户任务事实的失败条件一致。补录时 created_at_utc 可能是入库时间。
        op.execute("""
            CREATE INDEX idx_generation_tasks_failed_batch ON generation_tasks(batch_id, created_at)
            WHERE status IN ('FAILED','CANCELLED') OR status='SUBMISSION_UNCERTAIN'
               OR archive_status='ARCHIVE_FAILED'
               OR quality_status IN ('AUDIO_QUALITY_FAILED','VISUAL_QUALITY_FAILED')
        """)


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.drop_index("idx_generation_tasks_failed_batch", table_name="generation_tasks")
