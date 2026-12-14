"""LEFT_45_FACE 视图类型迁移：真实 PostgreSQL 上验证 CHECK 扩展与安全回退。"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

os.environ.setdefault(
    "VIDEO_REPLICA_ADMIN_SESSION_HMAC_KEY",
    "test-key-for-left-45-face-migration-tests-48-bytes-minimum",
)

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from pg_test_kit import (
    create_test_database,
    drop_test_database,
    require_pg_or_explicit_skip,
    upgrade_test_database_to_head,
)

MIGRATION_DB_NAME = "character_left_45_face_migration_test"
PRIOR_REVISION = "20261203T1100_replica_pipeline_list_indexes"
NEW_REVISION = "20261205T1000_character_left_45_face_view"
SERVER_DIR = Path(__file__).resolve().parent.parent


def _config(dsn: str) -> Config:
    config = Config(str(SERVER_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(SERVER_DIR / "migrations"))
    config.set_main_option("sqlalchemy.url", dsn.replace("postgresql://", "postgresql+psycopg://"))
    return config


@pytest.fixture(scope="module")
def migration_dsn() -> Iterator[str]:
    require_pg_or_explicit_skip()
    dsn = create_test_database(MIGRATION_DB_NAME)
    try:
        yield dsn
    finally:
        drop_test_database(MIGRATION_DB_NAME)


def test_check_accepts_new_view_type_only_after_upgrade_and_refuses_lossy_downgrade(
    migration_dsn: str,
) -> None:
    # 先停在上一个 revision：此时 CHECK 还是旧枚举。
    command.upgrade(_config(migration_dsn), PRIOR_REVISION)
    with psycopg.connect(migration_dsn, autocommit=True) as pg:
        pg.execute(
            "INSERT INTO users (id, username, display_name, role) VALUES "
            "('user-mig', 'user-mig', '迁移用户', 'admin')"
        )
        pg.execute(
            "INSERT INTO person_identities (id, owner_user_id, display_name, "
            "authorization_status, source_quality_status, status, created_by) VALUES "
            "('identity-mig', 'user-mig', '迁移人物', 'AUTHORIZED', 'PASSED', 'ACTIVE', 'user-mig')"
        )
        pg.execute(
            "INSERT INTO character_personas (id, identity_id, name, created_by) VALUES "
            "('persona-mig', 'identity-mig', '迁移角色', 'user-mig')"
        )
        pg.execute(
            "INSERT INTO character_versions (id, persona_id, version_number, status, "
            "persona_snapshot_json) VALUES ('version-mig', 'persona-mig', 1, 'DRAFT', '{}')"
        )
        with pytest.raises(psycopg.errors.CheckViolation):
            pg.execute(
                "INSERT INTO character_assets (id, character_version_id, view_type, "
                "candidate_number) VALUES ('asset-mig-old', 'version-mig', "
                "'LEFT_45_FACE', 1)"
            )

    command.upgrade(_config(migration_dsn), NEW_REVISION)
    with psycopg.connect(migration_dsn, autocommit=True) as pg:
        pg.execute(
            "INSERT INTO character_assets (id, character_version_id, view_type, "
            "candidate_number) VALUES ('asset-mig-new', 'version-mig', 'LEFT_45_FACE', 1)"
        )
        # 存量 RIGHT_45 行仍被接受：枚举只扩展，不收窄。
        pg.execute(
            "INSERT INTO character_assets (id, character_version_id, view_type, "
            "candidate_number) VALUES ('asset-mig-right', 'version-mig', 'RIGHT_45', 1)"
        )
        with pytest.raises(psycopg.errors.CheckViolation):
            pg.execute(
                "INSERT INTO character_assets (id, character_version_id, view_type, "
                "candidate_number) VALUES ('asset-mig-bogus', 'version-mig', 'BOGUS', 1)"
            )

        # 已有新类型行时拒绝回退，避免把已发布资产截掉。
        with pytest.raises(RuntimeError, match="不能删除该视图类型"):
            command.downgrade(_config(migration_dsn), PRIOR_REVISION)
        pg.execute("DELETE FROM character_assets WHERE id = 'asset-mig-new'")

    command.downgrade(_config(migration_dsn), PRIOR_REVISION)
    # 往返目标锚定本迁移自身而非 "head"：head 会随后续迁移前移（例如
    # 20261211T1000_training_material_cover），断言只关心本迁移的往返语义。
    command.upgrade(_config(migration_dsn), NEW_REVISION)
    with psycopg.connect(migration_dsn, autocommit=True) as pg:
        version = pg.execute("SELECT version_num FROM alembic_version").fetchone()
    assert version is not None and version[0] == NEW_REVISION


def test_upgrade_test_database_to_head_runs_new_migration(migration_dsn: str) -> None:
    """常规测试夹具路径也能把新迁移跑到 head。"""
    command.downgrade(_config(migration_dsn), PRIOR_REVISION)
    upgrade_test_database_to_head(migration_dsn)
    with psycopg.connect(migration_dsn, autocommit=True) as pg:
        checks: list[Any] = pg.execute(
            "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conname IN ('ck_character_assets_view_type', "
            "'ck_character_generation_tasks_view_type') ORDER BY conname"
        ).fetchall()
    assert len(checks) == 2
    assert all("LEFT_45_FACE" in str(definition) for _, definition in checks)
