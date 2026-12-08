"""同行 PNG 私有绑定与同版报告在同一事务写入。"""

from alembic import op

revision = "20261208T1300_diagnosis_peer_bindings"
down_revision = "20261208T1200_diagnosis_profile_corrections"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE account_diagnosis_job_reports
        ADD COLUMN peer_bindings jsonb CHECK (jsonb_typeof(peer_bindings) = 'object')
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE account_diagnosis_job_reports IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM account_diagnosis_job_reports WHERE peer_bindings IS NOT NULL)
            THEN RAISE EXCEPTION 'account diagnosis V2 history must be kept';
            END IF;
        END $$
    """)
    op.drop_column("account_diagnosis_job_reports", "peer_bindings")
