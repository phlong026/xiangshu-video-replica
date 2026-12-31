"""生命周期按成功和失败分别索引，同一任务可以同时命中两个窗口。"""

from alembic import op

revision = "20261226T1500_task_time"
down_revision = "20261226T1400_failure_events"
branch_labels = None
depends_on = None

# 原始时间仍是唯一来源。沿用已有失败键的类型和语义，兼容旧版清单及历史时间。
_INSTANT = """CASE WHEN t ~ (
                '^[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}:[0-9]{2}'
                || '([.][0-9]+)?(Z|[+-][0-9]{2}(:?[0-9]{2})?)?$')
                AND pg_input_is_valid(admin_event_text(t),'timestamptz')
                THEN admin_event_text(t)::timestamptz END"""
_FUNCTION = """
    CREATE OR REPLACE FUNCTION admin_failure_instant(t text) RETURNS timestamptz
    LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
"""
_READY = "status='READY' AND submission_state IS DISTINCT FROM 'SUBMISSION_UNKNOWN'"
_SUCCEEDED = "status='SUCCEEDED'"
_SOURCES = {
    "generation_tasks": ("batch_id", _SUCCEEDED + " AND archive_status IN ('ARCHIVED','DIRECT')"),
    "first_frame_tasks": ("created_by_user_id", _SUCCEEDED),
    "character_sheet_tasks": ("created_by_user_id", _SUCCEEDED),
    "character_generation_tasks": ("created_by", _SUCCEEDED),
    "source_frame_tasks": ("created_by_user_id", _SUCCEEDED),
    "analysis_tasks": ("created_by_user_id", _SUCCEEDED),
    "oral_tasks": ("owner_user_id", _SUCCEEDED),
    "oral_avatars": ("owner_user_id", _READY),
    "oral_voices": ("owner_user_id", _READY),
}


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    # 在定义时绑定函数依赖，pg_restore 清空 search_path 后仍能重建时间索引。
    op.execute(f"{_FUNCTION} RETURN {_INSTANT}")
    for table, (owner, predicate) in _SOURCES.items():
        op.execute(f"""
            CREATE INDEX idx_{table}_success_time ON {table}
                (admin_failure_instant(created_at),{owner}) INCLUDE (created_at)
                WHERE {predicate}
        """)


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    for table in _SOURCES:
        op.drop_index(f"idx_{table}_success_time", table_name=table)
    op.execute(f"{_FUNCTION} AS $$\n            SELECT {_INSTANT}\n        $$")
