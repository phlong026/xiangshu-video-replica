"""培训素材库改为「外链跳转素材 + 多级文件夹」。

Revision ID: 20261223T1000_training_material_links
Revises: 20261211T1000_training_material_cover

2026-12-23 拍板：素材库不再保存文件，改为存外部跳转网址；云存储读取链路
（上传、预览取链、自动封面、复制直链）整体下线。同步新增多级文件夹（管理端
创建、客户只读浏览），一条素材归属一个文件夹或未分类。

字段与约束：
- 新表 ``training_material_folders``：多级树（``parent_id`` 自引用，层级上限在
  API 层校验为 5 级）；删除文件夹时由业务层把子文件夹与素材上移一级。
- ``training_materials.external_url``：跳转网址（http/https，API 校验）。
- ``training_materials.folder_id``：所属文件夹，可空（未分类）。
- 旧存储定位列（``object_key``/``content_type``/``file_suffix``/``size_bytes``/
  ``sha256``/``kind``）改为可空：新素材不再有文件属性，旧行数据保留。
- 定位约束改为「存在任一来源」：历史存储行或新外链行；旧 ``storage_uri`` 与
  ``remote_file_id`` 互斥约束随之失效（新行两者皆空）。
- 存量行没有跳转网址，统一置为下架（待补网址）：客户侧列表本来就要求
  ``external_url IS NOT NULL``，下架约束进一步保证「无网址不可上架」。

降级为有损操作：库内存在外链素材（没有历史存储定位的行）时显式拒绝，避免
回退旧应用后这些行既不可预览也不可管理；清理外链素材后可回退。
"""

from alembic import op

revision = "20261223T1000_training_material_links"
down_revision = "20261211T1000_training_material_cover"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(
        """CREATE TABLE training_material_folders (
        id TEXT PRIMARY KEY,
        title TEXT NOT NULL CHECK(length(trim(title)) BETWEEN 1 AND 60),
        parent_id TEXT REFERENCES training_material_folders(id),
        sort_order INTEGER NOT NULL DEFAULT 0,
        created_by_user_id TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CHECK (parent_id IS NULL OR parent_id <> id)
    )"""
    )
    op.execute(
        "CREATE INDEX training_material_folders_parent_idx ON "
        "training_material_folders(parent_id, sort_order DESC, created_at DESC)"
    )
    op.execute("ALTER TABLE training_materials ADD COLUMN external_url TEXT")
    op.execute(
        "ALTER TABLE training_materials ADD COLUMN folder_id TEXT "
        "REFERENCES training_material_folders(id)"
    )
    for column in ("kind", "object_key", "content_type", "file_suffix", "size_bytes", "sha256"):
        op.execute(f"ALTER TABLE training_materials ALTER COLUMN {column} DROP NOT NULL")
    op.execute(
        "ALTER TABLE training_materials DROP CONSTRAINT ck_training_materials_storage_locator"
    )
    op.execute(
        "ALTER TABLE training_materials ADD CONSTRAINT ck_training_materials_external_url CHECK ("
        "external_url IS NULL OR (length(external_url) <= 2048 AND "
        "(external_url LIKE 'http://%' OR external_url LIKE 'https://%')))"
    )
    # 存量素材转为待补网址：没有外链的行先下架，运营补填网址后重新上架。
    op.execute("UPDATE training_materials SET visible = 0 WHERE external_url IS NULL")
    op.execute(
        "ALTER TABLE training_materials ADD CONSTRAINT ck_training_materials_published_url CHECK "
        "(external_url IS NOT NULL OR visible = 0)"
    )
    op.execute(
        "CREATE INDEX training_materials_folder_live_idx ON training_materials"
        "(deleted_at, visible, folder_id, sort_order DESC, created_at DESC)"
    )


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("""
        LOCK TABLE training_materials IN ACCESS EXCLUSIVE MODE;
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1 FROM training_materials
            WHERE storage_uri IS NULL AND remote_file_id IS NULL
          ) THEN
            RAISE EXCEPTION 'cannot downgrade: link-only training materials exist';
          END IF;
        END
        $$;
    """)
    op.execute("DROP INDEX training_materials_folder_live_idx")
    op.execute("ALTER TABLE training_materials DROP CONSTRAINT ck_training_materials_published_url")
    op.execute("ALTER TABLE training_materials DROP CONSTRAINT ck_training_materials_external_url")
    op.execute("ALTER TABLE training_materials DROP COLUMN folder_id")
    op.execute("ALTER TABLE training_materials DROP COLUMN external_url")
    for column in ("kind", "object_key", "content_type", "file_suffix", "size_bytes", "sha256"):
        op.execute(f"ALTER TABLE training_materials ALTER COLUMN {column} SET NOT NULL")
    op.execute(
        "ALTER TABLE training_materials ADD CONSTRAINT ck_training_materials_storage_locator "
        "CHECK (((remote_file_id IS NOT NULL) <> (storage_uri IS NOT NULL)) "
        "AND (storage_uri IS NULL OR (storage_uri LIKE 'cos://_%/_%' "
        "AND storage_uri NOT LIKE 'cos:///%')))"
    )
    op.execute("DROP TABLE training_material_folders")
