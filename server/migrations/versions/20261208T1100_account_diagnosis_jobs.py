"""追加账号诊断 V2 任务、阶段、外呼收据和不可变报告版本。"""

from alembic import op

revision = "20261208T1100_account_diagnosis_jobs"
down_revision = "20261205T1000_character_left_45_face_view"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # SQLite 兼容链继续推进版本，异步任务和账务表只用于 PostgreSQL。
    if op.get_bind().dialect.name != "postgresql":
        return

    op.execute("""
        CREATE TABLE account_diagnosis_jobs (
            id text PRIMARY KEY,
            report_id text NOT NULL UNIQUE,
            actor_id text NOT NULL REFERENCES users(id),
            wallet_owner_id text NOT NULL REFERENCES users(id),
            platform text NOT NULL CHECK (platform = 'douyin'),
            schema_version integer NOT NULL CHECK (schema_version = 2),
            config_version text NOT NULL,
            options_hash text NOT NULL,
            request_options jsonb NOT NULL,
            target_key text NOT NULL,
            canonical_account_id text,
            account_handle text,
            status text NOT NULL CHECK (
                status IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'PARTIAL', 'FAILED', 'CANCELED')
            ),
            lease_token text,
            lease_until timestamptz,
            attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            deadline timestamptz NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            completed_at timestamptz,
            report_snapshot_id text,
            cached_from_task_id text REFERENCES account_diagnosis_jobs(id),
            error_code text,
            retryable boolean NOT NULL DEFAULT false,
            is_free boolean NOT NULL,
            billing_operation_id text UNIQUE REFERENCES billing_operations(id),
            quoted_credits integer NOT NULL CHECK (quoted_credits >= 0),
            billed_credits integer NOT NULL DEFAULT 0 CHECK (
                billed_credits BETWEEN 0 AND quoted_credits
            ),
            CHECK (is_free = (billing_operation_id IS NULL)),
            CHECK ((status = 'RUNNING') = (lease_token IS NOT NULL AND lease_until IS NOT NULL)),
            CHECK ((status IN ('QUEUED', 'RUNNING')) = (completed_at IS NULL)),
            CHECK (status NOT IN ('SUCCEEDED', 'PARTIAL') OR report_snapshot_id IS NOT NULL)
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_diagnosis_job_inflight_owner
        ON account_diagnosis_jobs (wallet_owner_id)
        WHERE status IN ('QUEUED', 'RUNNING')
    """)
    op.execute("""
        CREATE INDEX ix_diagnosis_job_claim ON account_diagnosis_jobs (created_at, id)
        WHERE status IN ('QUEUED', 'RUNNING')
    """)
    op.execute("""
        CREATE INDEX ix_diagnosis_job_owner_created
        ON account_diagnosis_jobs (wallet_owner_id, created_at DESC)
    """)
    op.execute("""
        CREATE INDEX ix_diagnosis_job_cache
        ON account_diagnosis_jobs (actor_id, wallet_owner_id, platform,
            canonical_account_id, schema_version, config_version, options_hash, completed_at DESC)
        WHERE status = 'SUCCEEDED' AND cached_from_task_id IS NULL
    """)
    op.execute("""
        CREATE TABLE account_diagnosis_job_requests (
            actor_id text NOT NULL REFERENCES users(id),
            wallet_owner_id text NOT NULL REFERENCES users(id),
            request_key text NOT NULL,
            fingerprint text NOT NULL,
            task_id text NOT NULL REFERENCES account_diagnosis_jobs(id),
            PRIMARY KEY (wallet_owner_id, request_key)
        )
    """)
    op.execute("""
        CREATE TABLE account_diagnosis_job_phases (
            task_id text NOT NULL REFERENCES account_diagnosis_jobs(id),
            position integer NOT NULL CHECK (position BETWEEN 0 AND 5),
            status text NOT NULL DEFAULT 'pending' CHECK (
                status IN ('pending', 'running', 'succeeded', 'skipped', 'failed')
            ),
            processed integer NOT NULL DEFAULT 0 CHECK (processed >= 0),
            target integer CHECK (target >= processed),
            started_at timestamptz,
            completed_at timestamptz,
            error_code text,
            retryable boolean NOT NULL DEFAULT false,
            checkpoint jsonb,
            PRIMARY KEY (task_id, position)
        )
    """)
    op.execute("""
        CREATE TABLE account_diagnosis_job_reports (
            id text PRIMARY KEY,
            source_task_id text NOT NULL REFERENCES account_diagnosis_jobs(id),
            version integer NOT NULL CHECK (version IN (1, 2)),
            kind text NOT NULL CHECK (kind IN ('basic', 'final')),
            report_json jsonb NOT NULL CHECK (jsonb_typeof(report_json) = 'object'),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE (source_task_id, version)
        )
    """)
    op.execute("""
        ALTER TABLE account_diagnosis_jobs ADD CONSTRAINT fk_diagnosis_job_report_snapshot
        FOREIGN KEY (report_snapshot_id) REFERENCES account_diagnosis_job_reports(id)
    """)
    op.execute("""
        CREATE TABLE account_diagnosis_job_calls (
            task_id text NOT NULL,
            phase_position integer NOT NULL,
            sample_key text NOT NULL,
            operation_key text NOT NULL UNIQUE,
            status text NOT NULL CHECK (status IN ('started', 'succeeded', 'failed', 'uncertain')),
            started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            completed_at timestamptz,
            result_json jsonb,
            audit_ref text,
            PRIMARY KEY (task_id, phase_position, sample_key),
            FOREIGN KEY (task_id, phase_position)
                REFERENCES account_diagnosis_job_phases(task_id, position)
        )
    """)


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return

    # 受理先读任务表，随后才预约免费资格或积分。必须在检查前挡住业务事务，
    # 并将锁保留到 DDL 和 Alembic 版本号一起提交，避免删除带预约的任务。
    # 按父表、子表取锁；遇到活跃事务立即回滚，避免等待旧应用拿锁的反序。
    op.execute("""
        LOCK TABLE account_diagnosis_jobs, account_diagnosis_job_calls,
                   account_diagnosis_job_reports, account_diagnosis_job_phases,
                   account_diagnosis_job_requests
        IN ACCESS EXCLUSIVE MODE NOWAIT
    """)
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM account_diagnosis_jobs) THEN
                RAISE EXCEPTION 'account diagnosis V2 history must be kept; roll back the app';
            END IF;
        END $$
    """)
    op.drop_table("account_diagnosis_job_calls")
    op.drop_constraint(
        "fk_diagnosis_job_report_snapshot", "account_diagnosis_jobs", type_="foreignkey"
    )
    op.drop_table("account_diagnosis_job_reports")
    op.drop_table("account_diagnosis_job_phases")
    op.drop_table("account_diagnosis_job_requests")
    op.drop_table("account_diagnosis_jobs")
