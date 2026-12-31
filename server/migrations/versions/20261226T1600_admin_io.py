"""可选的任务关联只索引实际存在的键，保留外键检查和按关联查找。"""

from alembic import op

revision = "20261226T1600_admin_io"
down_revision = "20261226T1500_task_time"
branch_labels = None
depends_on = None

_LINKS = {
    "prompt_version": "prompt_version_id",
    "retry_of": "retry_of_task_id",
    "superseded_by": "superseded_by_task_id",
    "retry_requested_by": "retry_requested_by_user_id",
    "billing_confirmed_by": "billing_confirmed_by_user_id",
}


def _replace(*, partial: bool) -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    for name, column in _LINKS.items():
        index = f"idx_generation_tasks_{name}"
        predicate = f"WHERE {column} IS NOT NULL" if partial else ""
        op.execute(f"""
            CREATE INDEX {index}_next ON generation_tasks ({column}) {predicate};
            DROP INDEX {index};
            ALTER INDEX {index}_next RENAME TO {index}
        """)


def upgrade() -> None:
    _replace(partial=True)


def downgrade() -> None:
    _replace(partial=False)
