"""快捷人物五视图补齐右下 45° 特写的独立单图类型。

Revision ID: 20261205T1000_character_left_45_face_view
Revises: 20261203T1100_replica_pipeline_list_indexes

合成图右下格一直按左 45° 特写出图，但资产裁剪只产出五类单图，这一格在任何
单图里都取不到。新增 ``LEFT_45_FACE`` 视图类型：新发布版本多一张单图，旧版本
仍按五类校验，不回填、不改名。
"""

from collections.abc import Callable

from alembic import op
from sqlalchemy import text

revision = "20261205T1000_character_left_45_face_view"
down_revision = "20261203T1100_replica_pipeline_list_indexes"
branch_labels = None
depends_on = None

_ASSETS = "character_assets"
_TASKS = "character_generation_tasks"
_CHECKS = (
    (
        "ck_character_generation_tasks_view_type",
        _TASKS,
        "view_type IN ('FRONT_FACE', 'FRONT_HALF', 'FRONT_FULL', 'LEFT_45', "
        "'RIGHT_45', 'LEFT_SIDE', 'RIGHT_SIDE')",
    ),
    (
        "ck_character_assets_view_type",
        _ASSETS,
        "view_type IN ('FRONT_FACE', 'FRONT_HALF', 'FRONT_FULL', 'LEFT_45', "
        "'RIGHT_45', 'LEFT_SIDE', 'RIGHT_SIDE', 'IMPORTED_REFERENCE')",
    ),
)


def upgrade() -> None:
    # 只扩展枚举：RIGHT_45/RIGHT_SIDE 是存量七资产人物的历史行，必须保留。
    _apply_view_checks(lambda predicate: predicate.rstrip(")") + ", 'LEFT_45_FACE')")


def downgrade() -> None:
    """回退前先确认没有新类型行；有则拒绝，避免把已发布人物资产截掉。"""
    bind = op.get_bind()
    for _name, table, _predicate in _CHECKS:
        left = bind.execute(
            text(f"SELECT count(*) FROM {table} WHERE view_type = 'LEFT_45_FACE'")  # noqa: S608
        ).scalar()
        if left:
            raise RuntimeError(
                f"{table} 已有 LEFT_45_FACE 行，不能删除该视图类型；请先迁移这些资产"
            )

    _apply_view_checks(lambda predicate: predicate)


def _apply_view_checks(predicate_for: Callable[[str], str]) -> None:
    """替换视图类型检查。

    SQLite 没有原位删除 CHECK 的语法，必须用复制表的批量模式；PostgreSQL 仍然原位替换，
    避免复制 ``character_assets`` 时动到指向它的外键。
    """
    if op.get_bind().dialect.name == "sqlite":
        for name, table, predicate in _CHECKS:
            with op.batch_alter_table(table) as batch:
                batch.drop_constraint(name, type_="check")
                batch.create_check_constraint(name, predicate_for(predicate))
        return
    for name, table, predicate in _CHECKS:
        op.drop_constraint(name, table, type_="check")
        op.create_check_constraint(name, table, predicate_for(predicate))
