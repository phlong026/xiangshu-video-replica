"""编排任务纳入任务诊断短编号（客户错误编号）。

Revision ID: 20261224T1000_replica_pipeline_diagnostic_refs
Revises: 20261223T1000_training_material_links

一键复刻主任务（``replica_pipeline_tasks``）此前没有登记进 ``task_diagnostic_refs``，
客户报障时没有 8 位「错误编号」可引用（只有子任务有）。本迁移沿用
20261002T0630 的既有函数：回填历史行、挂 INSERT 触发器让新任务自动登记
（kind=``REPLICA_PIPELINE``）。降级只撤销本类型的触发器与登记行，不影响其它
任务类型。
"""

from alembic import op

revision = "20261224T1000_replica_pipeline_diagnostic_refs"
down_revision = "20261223T1000_training_material_links"
branch_labels = None
depends_on = None

TASK_TYPE = "REPLICA_PIPELINE"


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(
        f"""SELECT register_task_diagnostic_ref('{TASK_TYPE}', id, to_jsonb(task))
        FROM replica_pipeline_tasks task ORDER BY created_at, id"""
    )
    op.execute(
        f"""CREATE TRIGGER capture_task_diagnostic_ref AFTER INSERT ON replica_pipeline_tasks
        FOR EACH ROW EXECUTE FUNCTION capture_task_diagnostic_ref('{TASK_TYPE}')"""
    )


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("DROP TRIGGER capture_task_diagnostic_ref ON replica_pipeline_tasks")
    op.execute(f"DELETE FROM task_diagnostic_refs WHERE task_type = '{TASK_TYPE}'")
