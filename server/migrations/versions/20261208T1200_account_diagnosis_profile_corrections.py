"""为账号诊断用户纠正保存按规范账号隔离的修订。"""

from alembic import op

revision = "20261208T1200_diagnosis_profile_corrections"
down_revision = "20261208T1100_account_diagnosis_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 内部桌面兼容链只推进版本，账号诊断修订与任务表同属 PostgreSQL。
    if op.get_bind().dialect.name != "postgresql":
        return

    # 已插入且未提交的请求先完成或使升级可重试。已有查询、尚未 INSERT 的 M1
    # 事务可晚于迁移提交，原子安装的触发器仍为该 INSERT 保留 M1 来源。
    op.execute("LOCK TABLE account_diagnosis_job_requests IN SHARE ROW EXCLUSIVE MODE NOWAIT")
    op.execute("""
        CREATE FUNCTION account_diagnosis_m2_request_origin() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.fingerprint ~ '^[0-9a-f]{64}$' THEN
                IF current_setting('video_replica.diagnosis_request_origin', true)
                    IS DISTINCT FROM 'm1' THEN
                    RAISE EXCEPTION '账号诊断裸指纹缺少 M1 请求来源' USING ERRCODE = '23514';
                END IF;
                NEW.fingerprint := 'm1:' || NEW.fingerprint;
            END IF;
            RETURN NEW;
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER account_diagnosis_m2_request_origin
        BEFORE INSERT ON account_diagnosis_job_requests FOR EACH ROW
        EXECUTE FUNCTION account_diagnosis_m2_request_origin()
    """)
    op.execute("""
        CREATE TABLE account_diagnosis_profile_corrections (
            revision bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            actor_id text NOT NULL REFERENCES users(id),
            wallet_owner_id text NOT NULL REFERENCES users(id),
            platform text NOT NULL CHECK (platform = 'douyin'),
            canonical_account_id text NOT NULL CHECK (btrim(canonical_account_id) <> ''),
            changes jsonb NOT NULL CHECK (
                jsonb_typeof(changes) = 'object' AND changes <> '{}'::jsonb
            ),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("""
        CREATE INDEX ix_diagnosis_profile_correction_scope
        ON account_diagnosis_profile_corrections
            (actor_id, wallet_owner_id, platform, canonical_account_id, revision DESC)
    """)
    # 迁移时仍在库中的旧指纹采用 M1 规范。M2 指纹带版本，往返升级不重新归类。
    op.execute("""
        UPDATE account_diagnosis_job_requests SET fingerprint = 'm1:' || fingerprint
        WHERE fingerprint ~ '^[0-9a-f]{64}$'
    """)


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return

    # 检查与删表持同一把锁，避免已授权的在途写入越过空表判断。
    op.execute("LOCK TABLE account_diagnosis_profile_corrections IN ACCESS EXCLUSIVE MODE NOWAIT")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM account_diagnosis_profile_corrections) THEN
                RAISE EXCEPTION '账号诊断画像纠正历史必须保留';
            END IF;
        END $$
    """)
    op.execute("LOCK TABLE account_diagnosis_job_requests IN SHARE ROW EXCLUSIVE MODE NOWAIT")
    op.execute("DROP TRIGGER account_diagnosis_m2_request_origin ON account_diagnosis_job_requests")
    op.execute("DROP FUNCTION account_diagnosis_m2_request_origin()")
    op.execute("""
        UPDATE account_diagnosis_job_requests SET fingerprint = substring(fingerprint FROM 4)
        WHERE fingerprint ~ '^m1:[0-9a-f]{64}$'
    """)
    op.execute("DROP TABLE account_diagnosis_profile_corrections")
