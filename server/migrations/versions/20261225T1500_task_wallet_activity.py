"""按来源和归属增量保存活动边界，账本及任务仍为唯一业务记录。"""

from alembic import op

revision = "20261225T1500_task_wallet_activity"
down_revision = "20261225T1400_batch_settlement"
branch_labels = None
depends_on = None

# 生成批次可以整体换归属，不能把当时的创建人固化为任务所有者。
_SOURCES = {
    "wallet_transactions": "user_id",
    "generation_tasks": "batch_id",
    "first_frame_tasks": "created_by_user_id",
    "character_sheet_tasks": "created_by_user_id",
    "character_generation_tasks": "created_by",
    "source_frame_tasks": "created_by_user_id",
    "analysis_tasks": "created_by_user_id",
    "oral_tasks": "owner_user_id",
    "oral_avatars": "owner_user_id",
    "oral_voices": "owner_user_id",
}


# 三周短于任一自然月，首末两次活动足以反映任一会话时区的月留存。
def _window(stamp: str) -> str:
    return f"date_bin('21 days', {stamp}, timestamptz '2000-01-01 00:00:00+00')"


def _merge(table: str, owner: str, rows: str) -> str:
    return f"""
        INSERT INTO admin_activity_windows AS a
        SELECT '{table}',subject,{_window("ts")},min(ts),max(ts)
        FROM (SELECT {owner} subject, admin_event_time(created_at) ts
              FROM {rows} WHERE {owner} IS NOT NULL OFFSET 0) events
        GROUP BY 2,3 ORDER BY 2,3
        ON CONFLICT (source,subject_id,period) DO UPDATE SET
            first_at=least(a.first_at,excluded.first_at),
            last_at=greatest(a.last_at,excluded.last_at)
    """


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("""
        CREATE TABLE admin_activity_windows (
            source text, subject_id text, period timestamptz,
            first_at timestamptz NOT NULL, last_at timestamptz NOT NULL,
            PRIMARY KEY (source,subject_id,period)
        );
        CREATE FUNCTION admin_event_text(t text) RETURNS text LANGUAGE sql IMMUTABLE AS $$
            SELECT t || CASE WHEN right(t,3) IN ('+08','+00')
                OR t ~ '(Z|[+-][0-9]{2}(:?[0-9]{2})?)$' THEN '' ELSE '+00:00' END
        $$;
        -- 纯日期按读取会话解释。无法安全归并的旧值只标记归属，避免阻断业务写入。
        CREATE FUNCTION admin_event_time(t text) RETURNS timestamptz LANGUAGE sql STABLE AS $$
            SELECT CASE WHEN length(t)>10 AND pg_input_is_valid(admin_event_text(t),'timestamptz')
                THEN admin_event_text(t)::timestamptz ELSE '-infinity'::timestamptz END
        $$
    """)
    lookups = []
    for table, owner in _SOURCES.items():
        # 更正先按固定顺序合入新旧键，再从新的语句快照重算旧窗口。
        # 中间值也要写入版本，否则可重复读事务删除端点时可能漏掉并发新增的中间值。
        fields = f"{owner},created_at"
        moved = f"(SELECT {fields} FROM outgoing UNION ALL SELECT {fields} FROM incoming) moved"
        op.execute(f"""
            CREATE FUNCTION activity_{table}() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP='INSERT' THEN
                    {_merge(table, owner, "incoming")};
                ELSIF TG_OP='TRUNCATE' THEN
                    DELETE FROM admin_activity_windows WHERE source='{table}';
                ELSE
                    IF TG_OP='UPDATE' THEN
                        IF NOT EXISTS (SELECT {fields} FROM outgoing EXCEPT ALL
                                       SELECT {fields} FROM incoming) THEN
                            RETURN NULL;
                        END IF;
                        {_merge(table, owner, moved)};
                    ELSE
                        {_merge(table, owner, "outgoing")};
                    END IF;
                    WITH removed AS (
                        DELETE FROM admin_activity_windows a USING outgoing o
                        WHERE a.source='{table}' AND a.subject_id=o.{owner}
                          AND a.period={_window("admin_event_time(o.created_at)")}
                        RETURNING a.subject_id,a.period
                    )
                    INSERT INTO admin_activity_windows
                    SELECT '{table}',r.subject_id,r.period,min(t.ts),max(t.ts)
                    FROM removed r JOIN (
                        SELECT {owner} subject,admin_event_time(created_at) ts FROM {table}
                    ) t ON t.subject=r.subject_id AND {_window("t.ts")}=r.period
                    GROUP BY 2,3;
                END IF;
                RETURN NULL;
            END $$;
            CREATE TRIGGER capture_activity AFTER INSERT ON {table}
                REFERENCING NEW TABLE AS incoming FOR EACH STATEMENT
                EXECUTE FUNCTION activity_{table}();
            CREATE TRIGGER correct_activity AFTER UPDATE ON {table}
                REFERENCING OLD TABLE AS outgoing NEW TABLE AS incoming FOR EACH STATEMENT
                EXECUTE FUNCTION activity_{table}();
            CREATE TRIGGER remove_activity AFTER DELETE ON {table}
                REFERENCING OLD TABLE AS outgoing FOR EACH STATEMENT
                EXECUTE FUNCTION activity_{table}();
            CREATE TRIGGER clear_activity AFTER TRUNCATE ON {table}
                FOR EACH STATEMENT EXECUTE FUNCTION activity_{table}();
            {_merge(table, owner, table)}
        """)
        lookups.append(f"""
            WHEN '{table}' THEN RETURN QUERY
                SELECT admin_event_text(created_at)::timestamptz FROM {table} WHERE {owner}=subject;
        """)
    op.execute(f"""
        CREATE FUNCTION admin_original_times(origin text, subject text) RETURNS SETOF timestamptz
        LANGUAGE plpgsql STABLE ROWS 5 AS $$
        BEGIN
            CASE origin {" ".join(lookups)} END CASE;
        END $$;
        CREATE VIEW admin_task_wallet_activity AS
        SELECT CASE WHEN source='generation_tasks' THEN b.created_by_user_id
                    ELSE subject_id END AS user_id, at_time AS created_at
        FROM (
            SELECT source,subject_id,last_at at_time FROM admin_activity_windows
            WHERE period<>'-infinity'
            UNION ALL SELECT source,subject_id,first_at FROM admin_activity_windows
            WHERE first_at<last_at AND date_trunc('month',first_at)<>date_trunc('month',last_at)
            UNION ALL SELECT source,subject_id,admin_original_times(source,subject_id)
            FROM admin_activity_windows
            WHERE period='-infinity' OR (first_at<=now() AND last_at>now())
        ) events LEFT JOIN generation_batches b ON source='generation_tasks' AND b.id=subject_id
    """)


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(
        "DROP VIEW admin_task_wallet_activity; DROP FUNCTION admin_original_times(text,text)"
    )
    for table in _SOURCES:
        op.execute(f"""
            DROP TRIGGER capture_activity ON {table};
            DROP TRIGGER correct_activity ON {table};
            DROP TRIGGER remove_activity ON {table};
            DROP TRIGGER clear_activity ON {table};
            DROP FUNCTION activity_{table}()
        """)
    op.execute("""
        DROP TABLE admin_activity_windows;
        DROP FUNCTION admin_event_time(text);
        DROP FUNCTION admin_event_text(text)
    """)
