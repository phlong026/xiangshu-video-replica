"""任务事实与七日失败共用同一口径，增量维护可按时间查找的失败键。"""

from alembic import op

revision = "20261226T1400_failure_events"
down_revision = "20261226T1300_settle_wal"
branch_labels = None
depends_on = None

_SOURCES = (
    ("generation_tasks", "batch_id", "视频生成"),
    ("first_frame_tasks", "created_by_user_id", "首帧生成"),
    ("character_sheet_tasks", "created_by_user_id", "角色设定"),
    ("character_generation_tasks", "created_by", "角色生成"),
    ("source_frame_tasks", "created_by_user_id", "素材首帧"),
    ("analysis_tasks", "created_by_user_id", "视频分析"),
    ("oral_tasks", "owner_user_id", "口播视频"),
    ("oral_avatars", "owner_user_id", "数字人克隆"),
    ("oral_voices", "owner_user_id", "音色克隆"),
)
_VIDEO = "generation_tasks"
_VIDEO_INDEX = "idx_generation_tasks_failed_batch"
_VIDEO_ATTENTION = """status='SUBMISSION_UNCERTAIN' OR archive_status='ARCHIVE_FAILED'
    OR quality_status IN ('AUDIO_QUALITY_FAILED','VISUAL_QUALITY_FAILED')"""
_FAILED = "status IN ('FAILED','CANCELLED')"


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    # 只索引完整数字 ISO 时间，补齐 UTC 后不依赖 DateStyle 或会话时区。
    # 不规范的历史文本留空键，按原会话规则读取，不能阻断任务写入。
    op.execute("""
        CREATE FUNCTION admin_failure_instant(t text) RETURNS timestamptz
        LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
            SELECT CASE WHEN t ~ (
                '^[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}:[0-9]{2}'
                || '([.][0-9]+)?(Z|[+-][0-9]{2}(:?[0-9]{2})?)?$')
                AND pg_input_is_valid(admin_event_text(t),'timestamptz')
                THEN admin_event_text(t)::timestamptz END
        $$
    """)
    branches = []
    for table, owner, label in _SOURCES:
        kind = "'oral'" if table == "oral_tasks" else "NULL"
        succeeded = "status='SUCCEEDED'"
        attention = "status IN ('SUBMISSION_UNCERTAIN','ARCHIVE_FAILED')"
        if table == _VIDEO:
            kind = "'video'"
            succeeded += " AND archive_status IN ('ARCHIVED','DIRECT')"
            attention = _VIDEO_ATTENTION
        elif table in ("oral_avatars", "oral_voices"):
            succeeded = "status='READY' AND submission_state IS DISTINCT FROM 'SUBMISSION_UNKNOWN'"
            attention = "submission_state='SUBMISSION_UNKNOWN'"
        failed = f"{_FAILED} OR {attention}"
        op.execute(f"""
            CREATE INDEX idx_{table}_failure_time ON {table}
                (admin_failure_instant(created_at),{owner}) INCLUDE (created_at)
                WHERE {failed}
        """)
        # 批次可改归属。索引只保留批次编号，在同一快照取当前创建人。
        subject = "b.created_by_user_id" if table == _VIDEO else f"t.{owner}"
        join = "JOIN generation_batches b ON b.id=t.batch_id" if table == _VIDEO else ""
        branches.append(f"""
            SELECT t.id,{subject} AS user_id,'{label}'::text AS label,
                   admin_event_text(t.created_at)::timestamptz AS created_at,
                   t.succeeded,t.status,{kind}::text AS kind,t.attention,t.failed,
                   admin_failure_instant(t.created_at) AS failure_at
            FROM (SELECT id,{owner},created_at,status,({succeeded}) AS succeeded,
                         ({attention}) AS attention,({failed}) AS failed FROM {table}) t {join}
        """)
    op.execute("CREATE VIEW admin_customer_tasks AS " + " UNION ALL ".join(branches))
    op.drop_index(_VIDEO_INDEX, table_name=_VIDEO)
    op.execute(f"ALTER INDEX idx_generation_tasks_failure_time RENAME TO {_VIDEO_INDEX}")


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(f"""
        CREATE INDEX idx_generation_tasks_previous ON generation_tasks(batch_id,created_at)
            WHERE {_FAILED} OR {_VIDEO_ATTENTION};
        DROP VIEW admin_customer_tasks
    """)
    for table, _, _ in _SOURCES:
        op.drop_index(
            _VIDEO_INDEX if table == _VIDEO else f"idx_{table}_failure_time", table_name=table
        )
    op.execute(f"ALTER INDEX idx_generation_tasks_previous RENAME TO {_VIDEO_INDEX}")
    op.execute("DROP FUNCTION admin_failure_instant(text)")
