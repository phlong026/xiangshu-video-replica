"""复刻任务历史列表与产物回查索引。

Revision ID: 20261203T1100_replica_pipeline_list_indexes
Revises: 20261203T1000_training_material_cos

账号任务列表需要按 owner 过滤、按 (created_at, id) 倒序游标分页；
现有 active-only 部分索引无法覆盖历史行与 COUNT。batch/first-frame 回查
仅关心已绑定行，用非空部分索引避免空值占用。
"""

from alembic import op

revision = "20261203T1100_replica_pipeline_list_indexes"
down_revision = "20261203T1000_training_material_cos"
branch_labels = None
depends_on = None

_INDEXES = (
    (
        "ix_replica_pipeline_owner_history",
        "CREATE INDEX ix_replica_pipeline_owner_history "
        "ON replica_pipeline_tasks (owner_user_id, created_at DESC, id DESC)",
    ),
    (
        "ix_replica_pipeline_batch_id",
        "CREATE INDEX ix_replica_pipeline_batch_id "
        "ON replica_pipeline_tasks (batch_id) WHERE batch_id IS NOT NULL",
    ),
    (
        "ix_replica_pipeline_first_frame_task_id",
        "CREATE INDEX ix_replica_pipeline_first_frame_task_id "
        "ON replica_pipeline_tasks (first_frame_task_id) WHERE first_frame_task_id IS NOT NULL",
    ),
)


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    for _, statement in _INDEXES:
        op.execute(statement)


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    for name, _ in reversed(_INDEXES):
        op.execute(f"DROP INDEX {name}")
