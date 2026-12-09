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


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return

    op.execute("DROP TABLE account_diagnosis_profile_corrections")
