"""同批活动只解析一次公共时间，视频任务登记不再序列化整行。"""

from alembic import op

revision = "20261226T0900_admin_insert_cost"
down_revision = "20261225T1600_task_trace_insert"
branch_labels = None
depends_on = None

_OWNERS = {"wallet_transactions": "user_id", "generation_tasks": "batch_id"}


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    for table, owner in _OWNERS.items():
        # 同一语句通常共用 CURRENT_TIMESTAMP。只记首个值，混合时间仍逐条解析。
        # 更正/删除仍走原函数。即使端点不变也写版本，避免并发更正漏掉中间值。
        op.execute(f"""
            CREATE FUNCTION insert_activity_{table}() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                WITH sample AS MATERIALIZED (
                    SELECT created_at,admin_event_time(created_at) AS ts FROM incoming LIMIT 1
                )
                INSERT INTO admin_activity_windows AS a
                SELECT '{table}',subject,date_bin('21 days',ts,timestamptz '2000-01-01 00:00Z'),
                       min(ts),max(ts)
                FROM (
                    SELECT i.{owner} AS subject,CASE WHEN i.created_at=s.created_at
                        THEN s.ts ELSE admin_event_time(i.created_at) END AS ts
                    FROM incoming i CROSS JOIN sample s WHERE i.{owner} IS NOT NULL OFFSET 0
                ) events
                GROUP BY 2,3 ORDER BY 2,3
                ON CONFLICT (source,subject_id,period) DO UPDATE SET
                    first_at=least(a.first_at,excluded.first_at),
                    last_at=greatest(a.last_at,excluded.last_at);
                RETURN NULL;
            END $$;
            CREATE OR REPLACE TRIGGER capture_activity AFTER INSERT ON {table}
                REFERENCING NEW TABLE AS incoming FOR EACH STATEMENT
                EXECUTE FUNCTION insert_activity_{table}()
        """)
    op.execute("""
        CREATE OR REPLACE TRIGGER trg_billing_capture_charge AFTER INSERT ON wallet_transactions
            FOR EACH ROW WHEN (NEW.type='CHARGE') EXECUTE FUNCTION billing_capture_charge();
        CREATE FUNCTION capture_video_diagnostic_ref() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM register_task_diagnostic_ref('VIDEO',NEW.id,jsonb_build_object(
                'batch_id',NEW.batch_id,'retry_of_task_id',NEW.retry_of_task_id));
            RETURN NEW;
        END $$;
        CREATE OR REPLACE TRIGGER capture_task_diagnostic_ref AFTER INSERT ON generation_tasks
            FOR EACH ROW EXECUTE FUNCTION capture_video_diagnostic_ref()
    """)


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    for table in _OWNERS:
        op.execute(f"""
            CREATE OR REPLACE TRIGGER capture_activity AFTER INSERT ON {table}
                REFERENCING NEW TABLE AS incoming FOR EACH STATEMENT
                EXECUTE FUNCTION activity_{table}();
            DROP FUNCTION insert_activity_{table}()
        """)
    op.execute("""
        CREATE OR REPLACE TRIGGER trg_billing_capture_charge AFTER INSERT ON wallet_transactions
            FOR EACH ROW EXECUTE FUNCTION billing_capture_charge();
        CREATE OR REPLACE TRIGGER capture_task_diagnostic_ref AFTER INSERT ON generation_tasks
            FOR EACH ROW EXECUTE FUNCTION capture_task_diagnostic_ref('VIDEO');
        DROP FUNCTION capture_video_diagnostic_ref()
    """)
