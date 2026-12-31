"""增量保留登录和心跳的日界，按当前结算证据解读历史视频授权。"""

from alembic import op

revision = "20261225T1100_admin_activity_grants"
down_revision = "20261224T1000_replica_pipeline_diagnostic_refs"
branch_labels = None
depends_on = None

# 未带时区的旧记录按查询会话解释，不能在回填时替它们选定时区。
_ACTIVE = "event IN ('LOGIN','HEARTBEAT')"
_ZONED = "created_at ~ '[T ][0-9]{2}:[0-9]{2}.*(Z|[+-][0-9]{2}(:?[0-9]{2})?)$'"


def _rollup(source: str) -> str:
    return f"""
        INSERT INTO admin_session_days(user_id,day_utc,first_at,last_at)
        SELECT user_id,(ts AT TIME ZONE 'UTC')::date,min(ts),max(ts)
        FROM (SELECT user_id,created_at::timestamptz ts FROM {source}
              WHERE {_ACTIVE} AND {_ZONED}) events
        GROUP BY 1,2 ORDER BY 1,2
        ON CONFLICT (user_id,day_utc) DO UPDATE SET
            first_at=least(admin_session_days.first_at,excluded.first_at),
            last_at=greatest(admin_session_days.last_at,excluded.last_at)
    """


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(f"""
        CREATE TABLE admin_session_days(
            user_id text NOT NULL REFERENCES users(id),
            day_utc date NOT NULL,
            first_at timestamptz NOT NULL,
            last_at timestamptz NOT NULL,
            PRIMARY KEY(user_id,day_utc)
        );
        CREATE FUNCTION capture_admin_session_days() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            {_rollup("incoming")};
            RETURN NULL;
        END $$;
        CREATE TRIGGER capture_admin_session_days AFTER INSERT ON customer_session_events
        REFERENCING NEW TABLE AS incoming FOR EACH STATEMENT
        EXECUTE FUNCTION capture_admin_session_days();
        CREATE INDEX idx_session_activity_legacy ON customer_session_events(user_id)
            WHERE {_ACTIVE} AND NOT ({_ZONED});
        {_rollup("customer_session_events")};

        -- 一个 UTC 日可能横跨本地月界。只有横跨当前时刻的桶需要回看中间记录。
        CREATE VIEW admin_session_activity AS
        SELECT user_id,last_at AS created_at FROM admin_session_days
        UNION ALL
        SELECT user_id,first_at FROM admin_session_days
        WHERE date_trunc('month',first_at) <> date_trunc('month',last_at)
        UNION ALL
        SELECT user_id,created_at::timestamptz FROM customer_session_events
        WHERE {_ACTIVE} AND NOT ({_ZONED})
        UNION ALL
        SELECT d.user_id,(
            SELECT max(e.created_at::timestamptz) FROM customer_session_events e
            WHERE e.user_id=d.user_id AND {_ACTIVE} AND e.created_at::timestamptz <= now()
        ) FROM admin_session_days d WHERE d.first_at <= now() AND d.last_at > now()
    """)
    # 已受理的 service、source_id 不可改。结算可早于或晚于成功，故只保存键，
    # 终态、证据补录和未结算的母账号归属仍从当前快照取。
    op.execute("""
        CREATE VIEW admin_video_keys AS
        WITH resolved AS (
            SELECT w.id AS settlement_id,o.id AS operation_id,o.service,o.source_id,
                   coalesce(w.user_id,u.parent_user_id,o.user_id) AS wallet_owner_id
            FROM billing_operations o
            LEFT JOIN wallet_transactions w ON w.billing_operation_id=o.id AND w.type='SETTLE'
            LEFT JOIN users u ON u.id=o.user_id
            WHERE o.service IN ('viral_detail','viral_copy') AND o.user_id IS NOT NULL
        ), prefixed AS (
            SELECT *,CASE service WHEN 'viral_detail' THEN 'viral-detail:' ELSE 'viral-copy:' END
                     || wallet_owner_id || ':' AS prefix FROM resolved
        ), keys AS (
            SELECT *,substr(source_id,length(prefix)+1) AS video_key FROM prefixed
            WHERE starts_with(source_id,prefix)
        )
        -- 钱包与视频 ID 都可含冒号，去掉完整主体前缀后只分割一次。
        SELECT settlement_id,operation_id,wallet_owner_id,
               split_part(video_key,':',1) AS platform,
               substr(video_key,strpos(video_key,':')+1) AS video_id
        FROM keys WHERE strpos(video_key,':') > 0;

        CREATE TABLE admin_video_settlements(
            settlement_id text PRIMARY KEY REFERENCES wallet_transactions(id)
                ON DELETE CASCADE ON UPDATE CASCADE,
            operation_id text NOT NULL,
            wallet_owner_id text NOT NULL,
            platform text NOT NULL,
            video_id text NOT NULL
        );
        CREATE FUNCTION capture_admin_video_settlement() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP='UPDATE' THEN
                DELETE FROM admin_video_settlements WHERE settlement_id IN (OLD.id,NEW.id);
            END IF;
            IF NEW.type='SETTLE' AND NEW.billing_operation_id IS NOT NULL THEN
                INSERT INTO admin_video_settlements
                SELECT * FROM admin_video_keys WHERE settlement_id=NEW.id;
            END IF;
            RETURN NULL;
        END $$;
        CREATE TRIGGER capture_admin_video_settlement
        AFTER INSERT OR UPDATE OF type,user_id,billing_operation_id ON wallet_transactions
        FOR EACH ROW EXECUTE FUNCTION capture_admin_video_settlement();
        INSERT INTO admin_video_settlements
        SELECT * FROM admin_video_keys WHERE settlement_id IS NOT NULL;
        CREATE INDEX idx_admin_video_settlements_video
            ON admin_video_settlements USING hash(video_id);

        CREATE VIEW admin_video_authorizations AS
        SELECT k.operation_id,k.wallet_owner_id,o.user_id AS actor_user_id,o.service,
               k.platform,k.video_id,o.charged_credits,
               o.effective_revenue_fen AS revenue_fen,o.completed_at
        FROM (
            SELECT * FROM admin_video_settlements
            UNION ALL
            SELECT * FROM admin_video_keys WHERE settlement_id IS NULL
        ) k JOIN billing_effective_operations o ON o.id=k.operation_id
        WHERE o.state='SUCCEEDED'
    """)


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("""
        DROP VIEW admin_video_authorizations;
        DROP TRIGGER capture_admin_video_settlement ON wallet_transactions;
        DROP FUNCTION capture_admin_video_settlement();
        DROP TABLE admin_video_settlements;
        DROP VIEW admin_video_keys;
        DROP VIEW admin_session_activity;
        DROP TRIGGER capture_admin_session_days ON customer_session_events;
        DROP FUNCTION capture_admin_session_days();
        DROP INDEX idx_session_activity_legacy;
        DROP TABLE admin_session_days
    """)
