"""培训素材新写切换到 COS，并保留历史网盘行供隔离读取。

Revision ID: 20261203T1000_training_material_cos
Revises: 20261125T1500_billing_review

历史行继续保留 ``remote_file_id``，新增的 ``storage_uri`` 留空。新上传写入
完整 ``cos://bucket/key``，并把 ``remote_file_id`` 留空。两个定位字段严格互斥，
避免发布期间新旧应用短暂并存时产生无来源行或来源含义不明确的行。

降级只在所有行仍有历史网盘 ID 时成立。存在 COS-only 行时显式拒绝，让数据库
及 Alembic 版本保持原状，避免旧应用回滚后素材变成不可访问的静默数据损失。
"""

from alembic import op

revision = "20261203T1000_training_material_cos"
down_revision = "20261125T1500_billing_review"
branch_labels = None
depends_on = None

_LOCATOR_CONSTRAINT = "ck_training_materials_storage_locator"


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("ALTER TABLE training_materials ADD COLUMN storage_uri TEXT")
    op.execute("ALTER TABLE training_materials ALTER COLUMN remote_file_id DROP NOT NULL")
    op.execute(
        "ALTER TABLE training_materials "
        f"ADD CONSTRAINT {_LOCATOR_CONSTRAINT} CHECK ("
        "((remote_file_id IS NOT NULL) <> (storage_uri IS NOT NULL)) "
        "AND (storage_uri IS NULL OR ("
        "storage_uri LIKE 'cos://_%/_%' AND storage_uri NOT LIKE 'cos:///%')))"
    )


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("""
        LOCK TABLE training_materials IN ACCESS EXCLUSIVE MODE;
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM training_materials WHERE remote_file_id IS NULL) THEN
            RAISE EXCEPTION 'cannot downgrade: COS-only training materials exist';
          END IF;
        END
        $$;
    """)
    op.execute(f"ALTER TABLE training_materials DROP CONSTRAINT {_LOCATOR_CONSTRAINT}")
    op.execute("ALTER TABLE training_materials ALTER COLUMN remote_file_id SET NOT NULL")
    op.execute("ALTER TABLE training_materials DROP COLUMN storage_uri")
