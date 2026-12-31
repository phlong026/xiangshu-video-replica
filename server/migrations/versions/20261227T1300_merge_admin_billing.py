"""汇合管理端读模型和账务事实分支，两侧各自负责建表与回填。"""

from __future__ import annotations

revision = "20261227T1300_merge_admin_billing"
down_revision = (
    "20261227T1200_admin_read",
    "20261226T1000_billing_task_facts",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
