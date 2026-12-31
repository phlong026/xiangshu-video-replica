"""培训素材自动封面：新增 ``cover_uri`` 列。

Revision ID: 20261211T1000_training_material_cover
Revises: 20261205T1000_character_left_45_face_view

上传视频时由服务端 ffmpeg 抽帧生成封面图（``cos://bucket/key`` 指向
``training-materials/{id}/cover.jpg``），图片素材直接复用原文件做封面。
``cover_uri`` 可空：生成失败（无 ffmpeg / 抽帧出错）的素材降级为占位图标，
客户列表以 ``has_cover`` 暴露该状态，前端按需签发封面直链。

历史行 ``cover_uri`` 留空由运维脚本（``backfill_training_material_covers``）
回填，不在此处做任何文件级操作——迁移只动 schema。
"""

from alembic import op

revision = "20261211T1000_training_material_cover"
down_revision = "20261205T1000_character_left_45_face_view"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("ALTER TABLE training_materials ADD COLUMN cover_uri TEXT")


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("ALTER TABLE training_materials DROP COLUMN cover_uri")
