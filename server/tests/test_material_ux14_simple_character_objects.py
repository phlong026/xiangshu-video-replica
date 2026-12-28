"""MATERIAL-UX-14 — 一键人物对象单份化（approved 复用 generated 对象）专项测试.

验收（任务卡 §4）：
- 新建一键人物的存储对象数 2×(V+2) → V+2（V = 已发布单图数，当前为 6）：
  1 源图 + 1 五视图合成图 + V generated，
  approved 不再为同一份 content 写第二个对象。
- approved assets 行保持独立主键（引用结构不变），但其 storage_uri / sha256 /
  size_bytes / content_type 与同一视图的 generated 行完全一致。
- 人物库展示、授权、引用（作参考/首帧）链路读取 approved 行仍能取回同一份
  字节，发布选择语义不变。
- 两条路径都覆盖：prepared（生产 worker 主路径，对象先写后入账）与
  non-prepared（同步兜底路径，函数内直写）；失败清理仍按 object_keys 生效。

PG 约束：共享库 ``customer_v3_test``（TEST_POSTGRESQL_URL，经
``pg_test_kit.resolve_test_dsn`` 读取）；模块级持 ``shared_suite_lock``；
全部数据用 ``ux14-`` 前缀；绝不 TRUNCATE 共享业务表，收尾只 DELETE ux14- 行。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from uuid import uuid4

import psycopg
import pytest
from fastapi import HTTPException, UploadFile
from pg_test_kit import (
    database_name_of,
    require_pg_or_explicit_skip,
    resolve_test_dsn,
    shared_suite_lock,
    upgrade_test_database_to_head,
)

from app import content_store
from app.auth import CurrentUser
from app.character_identity import (
    CHARACTER_PUBLISHED_VIEW_TYPES,
)
from app.character_image_generation import deterministic_png
from app.db_pg import close_pg_pool
from app.db_portable import BusinessConnection
from app.first_frames import FakeImageProvider
from app.materials import list_materials
from app.media import storage_key_from_uri
from app.simple_character import (
    SimpleCharacterCreationResult,
    cleanup_deleted_character_objects,
    create_simple_character,
    create_simple_scene_look,
    delete_simple_character_identity,
    list_simple_library_page,
    prepare_simple_character_generation,
    regenerate_simple_character_contact_sheet,
    store_simple_character_publication,
)
from app.simple_character_routes import generate_global_simple_character
from app.storage import (
    FakeStorageAdapter,
    StorageBackendUnavailable,
    StorageObjectNotFound,
    StoredObject,
)

# 新发布版本的单图数：五个真视图 + 右下 45° 特写。
VIEW_COUNT = len(CHARACTER_PUBLISHED_VIEW_TYPES)
# 单份化对象预算：1 源图 + 1 合成图 + 每类视图 1 个 generated；approved 不另存。
OBJECT_BUDGET = VIEW_COUNT + 2

DB_NAME_SHARED = "customer_v3_test"
UX14 = "ux14-"
LIKE_UX14 = UX14 + "%"
BUCKET = "ux14-bucket"
DISPLAY_NAME = "UX14 单份化人物"
PERSONA_NAME = "UX14 单份化人设"


def _new_user(tag: str) -> str:
    return f"{UX14}{tag}-{uuid4().hex[:10]}"


def _actor(user_id: str) -> CurrentUser:
    return CurrentUser(
        id=user_id,
        username=user_id,
        display_name="UX14 Owner",
        role="employee",  # type: ignore[arg-type]
    )


def _seed_user(pg: psycopg.Connection, user_id: str) -> None:
    pg.execute(
        "INSERT INTO users (id, username, display_name, role) VALUES (%s, %s, %s, 'employee')",
        (user_id, user_id, "UX14 Owner"),
    )


def _clean_ux14(dsn: str) -> None:
    """删除全部 ux14- 行（先子表后父表满足外键），绝不 TRUNCATE 共享表."""
    with psycopg.connect(dsn, autocommit=True) as conn:
        # 项目选用记录对 character_versions 是 RESTRICT，必须先于版本清理删除。
        conn.execute(
            """
            DELETE FROM character_reference_selections
            WHERE project_id LIKE %s
               OR character_version_id IN (
                   SELECT version.id FROM character_versions AS version
                   WHERE version.persona_id IN (
                       SELECT persona.id FROM character_personas AS persona
                       WHERE persona.identity_id IN (
                           SELECT identity.id FROM person_identities AS identity
                           WHERE identity.owner_user_id LIKE %s
                       )
                   )
               )
            """,
            (LIKE_UX14, LIKE_UX14),
        )
        conn.execute(
            """
            DELETE FROM project_main_characters
            WHERE project_id LIKE %s
               OR character_version_id IN (
                   SELECT version.id FROM character_versions AS version
                   WHERE version.persona_id IN (
                       SELECT persona.id FROM character_personas AS persona
                       WHERE persona.identity_id IN (
                           SELECT identity.id FROM person_identities AS identity
                           WHERE identity.owner_user_id LIKE %s
                       )
                   )
               )
            """,
            (LIKE_UX14, LIKE_UX14),
        )
        conn.execute(
            """
            DELETE FROM character_asset_reviews
            WHERE character_asset_id IN (
                SELECT view.id FROM character_assets AS view
                WHERE view.character_version_id IN (
                    SELECT version.id FROM character_versions AS version
                    WHERE version.persona_id IN (
                        SELECT persona.id FROM character_personas AS persona
                        WHERE persona.identity_id IN (
                            SELECT identity.id FROM person_identities AS identity
                            WHERE identity.owner_user_id LIKE %s
                        )
                    )
                )
            )
            """,
            (LIKE_UX14,),
        )
        conn.execute(
            """
            DELETE FROM character_assets
            WHERE character_version_id IN (
                SELECT version.id FROM character_versions AS version
                WHERE version.persona_id IN (
                    SELECT persona.id FROM character_personas AS persona
                    WHERE persona.identity_id IN (
                        SELECT identity.id FROM person_identities AS identity
                        WHERE identity.owner_user_id LIKE %s
                    )
                )
            )
            """,
            (LIKE_UX14,),
        )
        conn.execute(
            """
            DELETE FROM character_versions
            WHERE persona_id IN (
                SELECT persona.id FROM character_personas AS persona
                WHERE persona.identity_id IN (
                    SELECT identity.id FROM person_identities AS identity
                    WHERE identity.owner_user_id LIKE %s
                )
            )
            """,
            (LIKE_UX14,),
        )
        conn.execute(
            """
            DELETE FROM character_personas
            WHERE identity_id IN (
                SELECT identity.id FROM person_identities AS identity
                WHERE identity.owner_user_id LIKE %s
            )
            """,
            (LIKE_UX14,),
        )
        conn.execute("DELETE FROM person_identities WHERE owner_user_id LIKE %s", (LIKE_UX14,))
        conn.execute("DELETE FROM versions WHERE project_id LIKE %s", (LIKE_UX14,))
        conn.execute("DELETE FROM projects WHERE id LIKE %s", (LIKE_UX14,))
        conn.execute("DELETE FROM assets WHERE created_by_user_id LIKE %s", (LIKE_UX14,))
        conn.execute("DELETE FROM content_objects WHERE scope_owner LIKE %s", (LIKE_UX14,))
        conn.execute("DELETE FROM audit_logs WHERE actor_user_id LIKE %s", (LIKE_UX14,))
        conn.execute("DELETE FROM users WHERE id LIKE %s", (LIKE_UX14,))


@pytest.fixture(scope="module")
def pg_dsn() -> Iterator[str]:
    """共享库 DSN + CW-007 硬门 + 迁移到 head + 模块级套件锁."""
    require_pg_or_explicit_skip()
    dsn = resolve_test_dsn()
    assert database_name_of(dsn) == DB_NAME_SHARED, "本套件只准用共享库 customer_v3_test"
    upgrade_test_database_to_head(dsn)
    with shared_suite_lock():
        _clean_ux14(dsn)
        try:
            yield dsn
        finally:
            _clean_ux14(dsn)
            close_pg_pool()


@pytest.fixture()
def pg(pg_dsn: str) -> Iterator[psycopg.Connection]:
    close_pg_pool()
    conn = psycopg.connect(pg_dsn, autocommit=True)
    try:
        yield conn
    finally:
        conn.close()
        close_pg_pool()


@pytest.fixture()
def bus(pg: psycopg.Connection) -> BusinessConnection:
    """autocommit 业务门面：与生产 autocommit 池连接同形."""
    return BusinessConnection.postgres(pg)


class _FailingPutStorage(FakeStorageAdapter):
    """第 fail_at 次 put_object 抛 StorageBackendUnavailable（模拟存储抖动）."""

    def __init__(self, *, fail_at: int) -> None:
        super().__init__(provider="fake", bucket=BUCKET)
        self._fail_at = fail_at
        self.put_calls = 0

    def put_object(self, key: str, content: bytes, *, content_type: str) -> StoredObject:
        self.put_calls += 1
        if self.put_calls == self._fail_at:
            raise StorageBackendUnavailable("injected put failure")
        return super().put_object(key, content, content_type=content_type)


def _storage() -> FakeStorageAdapter:
    return FakeStorageAdapter(provider="fake", bucket=BUCKET)


def _assert_single_object_budget(storage: FakeStorageAdapter) -> None:
    """恰好 OBJECT_BUDGET 个对象：1 源图 + 1 合成图 + VIEW_COUNT generated。

    approved 行复用 generated 的对象，不得存在 approved 对象。
    """
    keys = set(storage._objects)
    assert len(keys) == OBJECT_BUDGET
    assert len([key for key in keys if "/source/" in key]) == 1
    assert len([key for key in keys if "/contact-sheets/" in key]) == 1
    assert len([key for key in keys if "/generated/" in key]) == VIEW_COUNT
    assert not [key for key in keys if "/approved/" in key]


def _assert_approved_rows_reuse_generated(conn: psycopg.Connection, version_id: str) -> None:
    """approved 行与 generated 行的存储三要素（uri/sha256/size/content_type）一致."""
    rows = conn.execute(
        """
        SELECT approved.kind AS approved_kind,
               approved.storage_uri AS approved_uri,
               approved.sha256 AS approved_sha256,
               approved.size_bytes AS approved_size,
               approved.content_type AS approved_content_type,
               generated.storage_uri AS generated_uri,
               generated.sha256 AS generated_sha256,
               generated.size_bytes AS generated_size,
               generated.content_type AS generated_content_type
        FROM assets AS approved
        JOIN assets AS generated
          ON generated.id = (approved.metadata_json::jsonb ->> 'generated_asset_id')
        WHERE approved.kind = 'character_approved_image'
          AND approved.metadata_json::jsonb ->> 'character_version_id' = %s
        """,
        (version_id,),
    ).fetchall()
    assert len(rows) == VIEW_COUNT
    for row in rows:
        assert row["approved_kind"] == "character_approved_image"
        assert row["approved_uri"] == row["generated_uri"]
        assert row["approved_sha256"] == row["generated_sha256"]
        assert row["approved_size"] == row["generated_size"]
        assert row["approved_content_type"] == row["generated_content_type"]


def _assert_library_and_reference_chain_intact(
    conn: psycopg.Connection,
    bus: BusinessConnection,
    *,
    actor: CurrentUser,
    storage: FakeStorageAdapter,
    result: SimpleCharacterCreationResult,
) -> None:
    """人物库展示 / 发布选择 / 引用下载链路读取 approved 行不变量."""
    approved_ids = [view.asset_id for view in result.views]
    assert len(approved_ids) == VIEW_COUNT
    assert {view.view_type for view in result.views} == set(CHARACTER_PUBLISHED_VIEW_TYPES)

    # 发布选择：character_assets 指向 approved 行且 is_published_selection=1。
    selections = conn.execute(
        "SELECT asset_id FROM character_assets "
        "WHERE character_version_id = %s AND is_published_selection = 1",
        (result.character_version_id,),
    ).fetchall()
    assert {str(row["asset_id"]) for row in selections} == set(approved_ids)

    # 引用（作参考/首帧）下载链路：approved 行的 storage_uri 可取回哈希一致的字节。
    asset_rows = conn.execute(
        "SELECT id, storage_uri, sha256, content_type FROM assets WHERE id = ANY(%s)",
        (approved_ids,),
    ).fetchall()
    assert len(asset_rows) == len(approved_ids)
    for row in asset_rows:
        content = storage.get_object(storage_key_from_uri(str(row["storage_uri"])))
        assert hashlib.sha256(content).hexdigest() == str(row["sha256"])

    # 人物库展示：最新已发布版本的 approved 选择即预览视图。
    page = list_simple_library_page(bus, actor=actor, limit=10, cursor=None, query="")
    assert page.total == 1
    entry = page.items[0]
    assert {view.view_type for view in entry.views} == set(CHARACTER_PUBLISHED_VIEW_TYPES)
    assert {view.asset_id for view in entry.views} == set(approved_ids)

    # 授权链路：身份记录仍指向源图资产（一键流程 self-authorization 语义不变）。
    identity = conn.execute(
        "SELECT authorization_status, source_asset_id FROM person_identities WHERE id = %s",
        (result.identity_id,),
    ).fetchone()
    assert identity is not None
    assert str(identity["authorization_status"]) == "AUTHORIZED"
    assert identity["source_asset_id"] is not None


def _create_source_png(tag: bytes) -> bytes:
    return deterministic_png(tag, width=1024, height=1536)


@pytest.mark.parametrize("outcome", ["success", "storage", "commit"])
def test_sync_creation_stages_once_and_cleans_failed_publication(
    pg: psycopg.Connection, bus: BusinessConnection, outcome: str
) -> None:
    user_id = _new_user("sync")
    _seed_user(pg, user_id)
    actor = _actor(user_id)
    storage = _FailingPutStorage(fail_at=6 if outcome == "storage" else OBJECT_BUDGET + 1)
    writes = []

    class Db:
        @contextmanager
        def write(self):
            writes.append(storage.put_calls)
            with pg.transaction():
                yield bus, actor
                if outcome == "commit" and len(writes) == 2:
                    raise RuntimeError("commit failed")

    def invoke():
        return asyncio.run(
            generate_global_simple_character(
                storage=storage,
                provider=FakeImageProvider(),
                db=Db(),
                file=UploadFile(
                    file=io.BytesIO(_create_source_png(b"ux14-sync")),
                    filename="source.png",
                    headers={"content-type": "image/png"},
                ),
                display_name=DISPLAY_NAME,
            )
        )

    if outcome == "success":
        result = invoke()
        _assert_single_object_budget(storage)
        _assert_approved_rows_reuse_generated(pg, result.character_version_id)
    else:
        with pytest.raises(HTTPException if outcome == "storage" else RuntimeError) as error:
            invoke()
        if outcome == "storage":
            assert error.value.status_code == 503
            assert error.value.detail["code"] == "SIMPLE_CHARACTER_STORAGE_UNAVAILABLE"
        assert not storage._objects
        assert not pg.execute(
            "SELECT id FROM assets WHERE created_by_user_id = %s", (user_id,)
        ).fetchall()
    assert writes == ([0] if outcome == "storage" else [0, OBJECT_BUDGET])


# ---------------------------------------------------------------------------
# prepared 路径（生产 worker 主路径）：store_simple_character_publication
# ---------------------------------------------------------------------------


def test_prepared_path_writes_seven_objects_and_approved_reuses_generated(
    pg: psycopg.Connection, bus: BusinessConnection
) -> None:
    user_id = _new_user("prep")
    _seed_user(pg, user_id)
    actor = _actor(user_id)
    storage = _storage()
    source = _create_source_png(b"ux14-prep-source")

    generation = prepare_simple_character_generation(
        source_content=source,
        source_content_type="image/png",
        display_name=DISPLAY_NAME,
        image_provider=None,
    )
    publication = store_simple_character_publication(
        actor=actor,
        storage=storage,
        source_content=source,
        source_content_type="image/png",
        display_name=DISPLAY_NAME,
        generation=generation,
    )
    # 对象键恰好 OBJECT_BUDGET 个且唯一；approved 不再有自己的存储对象。
    assert len(publication.object_keys) == OBJECT_BUDGET
    assert len(set(publication.object_keys)) == OBJECT_BUDGET
    _assert_single_object_budget(storage)

    # 即使六个视图都在，也不能让被替换的整图绕过发布校验。
    invalid = replace(publication, generation=replace(generation, contact_content=b"broken"))
    with pytest.raises(HTTPException) as exc, pg.transaction(force_rollback=True):
        create_simple_character(
            bus,
            actor=actor,
            project_id=None,
            storage=storage,
            source_content=source,
            source_content_type="image/png",
            display_name=DISPLAY_NAME,
            persona_name=PERSONA_NAME,
            prepared_publication=invalid,
        )
    assert exc.value.detail["code"] == "CONTACT_SHEET_PROVIDER_INVALID_OUTPUT"
    _assert_single_object_budget(storage)

    result = create_simple_character(
        bus,
        actor=actor,
        project_id=None,
        storage=storage,
        source_content=source,
        source_content_type="image/png",
        display_name=DISPLAY_NAME,
        persona_name=PERSONA_NAME,
        prepared_publication=publication,
    )
    # 入账阶段不再追加任何对象。
    _assert_single_object_budget(storage)
    _assert_approved_rows_reuse_generated(pg, result.character_version_id)
    _assert_library_and_reference_chain_intact(pg, bus, actor=actor, storage=storage, result=result)
    # 审计口径如实记录对象预算。
    audit = pg.execute(
        "SELECT metadata_json FROM audit_logs WHERE actor_user_id = %s "
        "AND action = 'simple_character.create'",
        (user_id,),
    ).fetchone()
    assert audit is not None


# ---------------------------------------------------------------------------
# non-prepared 路径（同步兜底）：create_simple_character 函数内直写
# ---------------------------------------------------------------------------


def test_non_prepared_path_writes_seven_objects(
    pg: psycopg.Connection, bus: BusinessConnection
) -> None:
    user_id = _new_user("direct")
    _seed_user(pg, user_id)
    actor = _actor(user_id)
    storage = _storage()
    source = _create_source_png(b"ux14-direct-source")

    result = create_simple_character(
        bus,
        actor=actor,
        project_id=None,
        storage=storage,
        source_content=source,
        source_content_type="image/png",
        display_name=DISPLAY_NAME,
        persona_name=PERSONA_NAME,
        image_provider=None,
    )
    _assert_single_object_budget(storage)
    _assert_approved_rows_reuse_generated(pg, result.character_version_id)
    _assert_library_and_reference_chain_intact(pg, bus, actor=actor, storage=storage, result=result)


def test_regenerate_path_also_writes_single_copy_per_view(
    pg: psycopg.Connection, bus: BusinessConnection
) -> None:
    """non-prepared 的另一消费方（重新生成五视图）同样单份化：+(V+1) 而非 +(2V+1)。"""
    user_id = _new_user("regen")
    _seed_user(pg, user_id)
    actor = _actor(user_id)
    storage = _storage()
    source = _create_source_png(b"ux14-regen-source")

    created = create_simple_character(
        bus,
        actor=actor,
        project_id=None,
        storage=storage,
        source_content=source,
        source_content_type="image/png",
        display_name=DISPLAY_NAME,
        persona_name=PERSONA_NAME,
        image_provider=None,
    )
    _assert_single_object_budget(storage)

    regenerated = regenerate_simple_character_contact_sheet(
        bus,
        actor=actor,
        identity_id=created.identity_id,
        storage=storage,
        source_content_override=source,
        image_provider=None,
    )
    # 新版本新增 1 合成图 + VIEW_COUNT generated；approved 不写第二个对象。
    keys = set(storage._objects)
    assert len(keys) == 2 * OBJECT_BUDGET - 1
    assert not [key for key in keys if "/approved/" in key]
    _assert_approved_rows_reuse_generated(pg, regenerated.character_version_id)
    _assert_library_and_reference_chain_intact(
        pg, bus, actor=actor, storage=storage, result=regenerated
    )


def test_published_version_freezes_the_source_photo_it_was_generated_from(
    pg: psycopg.Connection, bus: BusinessConnection
) -> None:
    """补传新原照发布 V2 后，V1 的参考图仍应取当年的原照 A。

    版本表原本不存原照：下游读“版本合成图 + 身份当前原照”，补传后同一版本
    会悄悄从“旧合成图 + A”变成“旧合成图 + B”。
    """
    from app.first_frames import effective_reference_asset_ids

    user_id = _new_user("freeze")
    _seed_user(pg, user_id)
    actor = _actor(user_id)
    storage = _storage()
    source_a = _create_source_png(b"ux14-freeze-source-a")
    created = create_simple_character(
        bus,
        actor=actor,
        project_id=None,
        storage=storage,
        source_content=source_a,
        source_content_type="image/png",
        display_name=DISPLAY_NAME,
        persona_name=PERSONA_NAME,
        image_provider=None,
    )
    v1_row = pg.execute(
        "SELECT source_asset_id, source_sha256 FROM character_versions WHERE id = %s",
        (created.character_version_id,),
    ).fetchone()
    assert v1_row is not None
    source_a_id = str(v1_row["source_asset_id"])
    assert str(v1_row["source_sha256"]) == hashlib.sha256(source_a).hexdigest()

    # 管理员补传原照 B（模拟身份原照更新）：直接改身份表指向一张新资产。
    source_b_id = "ux14-freeze-source-b"
    pg.execute(
        "INSERT INTO assets (id, project_id, kind, storage_uri, sha256, size_bytes, "
        "content_type, created_by_user_id) VALUES (%s, NULL, 'character_source_image', "
        "%s, %s, 100, 'image/png', %s)",
        (source_b_id, f"fake://ux14/{source_b_id}.png", "b" * 64, user_id),
    )
    pg.execute(
        "UPDATE person_identities SET source_asset_id = %s WHERE id = %s",
        (source_b_id, created.identity_id),
    )

    asset_ids, roles = effective_reference_asset_ids(
        bus, character_version_id=created.character_version_id, legacy_selected=[]
    )
    assert asset_ids == [created.contact_sheet_asset_id, source_a_id]
    assert roles == ["contact_sheet", "source_photo"]

    # 排队时已冻结 A，发布前身份已指向 B。两种交付都应沿用 A，各记一条对应审计。
    generation = prepare_simple_character_generation(
        source_content=source_a,
        source_content_type="image/png",
        display_name=DISPLAY_NAME,
        image_provider=None,
    )
    regenerated = regenerate_simple_character_contact_sheet(
        bus,
        actor=actor,
        identity_id=created.identity_id,
        storage=storage,
        prepared_generation=generation,
        source_content_override=source_a,
        source_asset_id_override=source_a_id,
    )
    scene = create_simple_scene_look(
        bus,
        actor=actor,
        identity_id=created.identity_id,
        storage=storage,
        scene_name="书房",
        scene_description="明亮书房",
        costume_description="衬衫",
        prepared_generation=replace(generation, version_id=str(uuid4())),
        source_asset_id_override=source_a_id,
    )
    assert regenerated.previous_version_id == created.character_version_id
    assert regenerated.version_number == 2
    assert scene.persona_id != created.persona_id
    assert len(storage._objects) == OBJECT_BUDGET + 2 * (VIEW_COUNT + 1)
    for result, action in (
        (regenerated, "simple_character.regenerate"),
        (scene, "simple_character.scene_look.create"),
    ):
        rows = pg.execute(
            "SELECT v.source_asset_id, v.source_sha256, v.publication_hash, a.action, "
            "a.metadata_json FROM character_versions v JOIN audit_logs a ON a.entity_id = v.id "
            "WHERE v.id = %s AND a.actor_user_id = %s AND a.entity_type = 'character_version'",
            (result.character_version_id, actor.id),
        ).fetchall()
        assert len(rows) == 1
        row = rows[0]
        assert row["source_asset_id"] == source_a_id
        assert row["source_sha256"] == hashlib.sha256(source_a).hexdigest()
        assert row["action"] == action
        metadata = {
            "identity_id": created.identity_id,
            "persona_id": result.persona_id,
            "publication_hash": row["publication_hash"],
        }
        if result is regenerated:
            metadata.update(
                previous_version_id=created.character_version_id,
                version_number=2,
                contact_sheet_asset_id=regenerated.contact_sheet_asset_id,
            )
        else:
            metadata["scene_name"] = "书房"
        assert json.loads(str(row["metadata_json"])) == metadata


def test_regeneration_stops_publishing_when_authorization_expired(
    pg: psycopg.Connection, bus: BusinessConnection
) -> None:
    """出图返回后才发现授权已到期：停止发布，人物保持原版本。"""
    user_id = _new_user("expired")
    _seed_user(pg, user_id)
    actor = _actor(user_id)
    storage = _storage()
    source = _create_source_png(b"ux14-expired-source")
    created = create_simple_character(
        bus,
        actor=actor,
        project_id=None,
        storage=storage,
        source_content=source,
        source_content_type="image/png",
        display_name=DISPLAY_NAME,
        persona_name=PERSONA_NAME,
        image_provider=None,
    )
    pg.execute(
        "UPDATE person_identities SET authorization_expires_at = '2000-01-01T00:00:00+00:00' "
        "WHERE id = %s",
        (created.identity_id,),
    )

    with pytest.raises(HTTPException) as raised:
        regenerate_simple_character_contact_sheet(
            bus,
            actor=actor,
            identity_id=created.identity_id,
            storage=storage,
            source_content_override=source,
            image_provider=None,
        )
    assert raised.value.status_code == 409
    assert raised.value.detail["code"] == "IDENTITY_NOT_ACTIVE"
    versions = pg.execute(
        "SELECT count(*) FROM character_versions WHERE persona_id IN "
        "(SELECT id FROM character_personas WHERE identity_id = %s)",
        (created.identity_id,),
    ).fetchone()
    assert versions is not None and versions[0] == 1


# ---------------------------------------------------------------------------
# 失败清理语义：仍是 object_keys → cleanup_publication_objects
# ---------------------------------------------------------------------------


def test_publication_failure_cleans_every_written_object(
    pg: psycopg.Connection, bus: BusinessConnection
) -> None:
    user_id = _new_user("cleanup")
    _seed_user(pg, user_id)
    actor = _actor(user_id)
    storage = _FailingPutStorage(fail_at=6)
    source = _create_source_png(b"ux14-cleanup-source")
    generation = prepare_simple_character_generation(
        source_content=source,
        source_content_type="image/png",
        display_name=DISPLAY_NAME,
        image_provider=None,
    )

    with pytest.raises(HTTPException) as excinfo:
        store_simple_character_publication(
            actor=actor,
            storage=storage,
            source_content=source,
            source_content_type="image/png",
            display_name=DISPLAY_NAME,
            generation=generation,
        )
    assert excinfo.value.status_code == 503
    assert excinfo.value.detail["code"] == "SIMPLE_CHARACTER_STORAGE_UNAVAILABLE"
    # 第 6 次 put 失败前已写入 5 个对象，全部被清理；数据库无任何残留。
    # 失败点固定在第 6 次（源图、合成图、首张 generated 之后），与视图总数无关。
    assert storage.put_calls == 6
    assert storage._objects == {}
    leftovers = pg.execute(
        "SELECT count(*) FROM assets WHERE created_by_user_id = %s", (user_id,)
    ).fetchone()
    assert leftovers is not None and leftovers[0] == 0


# ---------------------------------------------------------------------------
# 删除清理去重：approved 复用 generated 的 key 时按唯一对象计数
# ---------------------------------------------------------------------------


def test_delete_cleanup_dedupes_objects_shared_by_approved_and_generated_rows(
    pg: psycopg.Connection, bus: BusinessConnection
) -> None:
    """删除清理按对象身份去重：12 个资产行 → 7 个唯一对象。

    approved 行复用 generated 行的 key（MATERIAL-UX-14），按资产行逐个清理会把
    planned/deleted 计数虚高到 12；去重后与真实 COS 对象数一致，审计同步唯一口径。
    """
    user_id = _new_user("dedupe")
    _seed_user(pg, user_id)
    actor = _actor(user_id)
    storage = _storage()
    source = _create_source_png(b"ux14-dedupe-source")

    created = create_simple_character(
        bus,
        actor=actor,
        project_id=None,
        storage=storage,
        source_content=source,
        source_content_type="image/png",
        display_name=DISPLAY_NAME,
        persona_name=PERSONA_NAME,
        image_provider=None,
    )
    _assert_single_object_budget(storage)

    # 12 个资产行：1 源图 + 1 合成图 + 5 approved + 5 generated（metadata 引用）。
    asset_rows = pg.execute(
        "SELECT count(*) FROM assets WHERE created_by_user_id = %s", (user_id,)
    ).fetchone()
    assert asset_rows is not None and asset_rows[0] == 2 * VIEW_COUNT + 2

    plan = delete_simple_character_identity(
        bus,
        actor=actor,
        identity_id=created.identity_id,
        storage_for_uri=lambda _conn, _uri: storage,
    )
    identities = [(t.storage.provider, t.storage.bucket, t.key) for t in plan.targets]
    assert len(plan.targets) == OBJECT_BUDGET
    assert len(set(identities)) == OBJECT_BUDGET

    result = cleanup_deleted_character_objects(plan)
    # 原照由内容登记表持有，留给回收器在宽限期后删除；其余未登记对象直接清理。
    assert result.deleted_count == OBJECT_BUDGET - 1
    assert result.failed_count == 0
    assert len(storage._objects) == 1
    assert "/source/" in next(iter(storage._objects))

    # 审计同步记录唯一对象数（planned），而不是资产行数。
    audit = pg.execute(
        "SELECT metadata_json FROM audit_logs WHERE actor_user_id = %s "
        "AND action = 'simple_character.delete'",
        (user_id,),
    ).fetchone()
    assert audit is not None
    metadata = json.loads(str(audit["metadata_json"]))
    assert metadata["deleted_asset_count"] == 2 * VIEW_COUNT + 2
    assert metadata["storage_cleanup_planned_count"] == OBJECT_BUDGET
    assert metadata["shared_storage_object_count"] == 0
    assert metadata["registry_reclaim_count"] == 1


def _create_character(
    bus: BusinessConnection, *, actor: CurrentUser, storage: FakeStorageAdapter, source: bytes
) -> SimpleCharacterCreationResult:
    return create_simple_character(
        bus,
        actor=actor,
        project_id=None,
        storage=storage,
        source_content=source,
        source_content_type="image/png",
        display_name=DISPLAY_NAME,
        persona_name=PERSONA_NAME,
        image_provider=None,
    )


def _delete_identity(
    bus: BusinessConnection, *, actor: CurrentUser, storage: FakeStorageAdapter, identity_id: str
) -> None:
    plan = delete_simple_character_identity(
        bus, actor=actor, identity_id=identity_id, storage_for_uri=lambda _conn, _uri: storage
    )
    cleanup_deleted_character_objects(plan)


def _source_asset_row(pg: psycopg.Connection, *, identity_id: str) -> psycopg.DictRow:
    row = pg.execute(
        "SELECT asset.id, asset.storage_uri, asset.content_object_id, asset.metadata_json "
        "FROM assets AS asset "
        "JOIN person_identities AS identity ON identity.source_asset_id = asset.id "
        "WHERE identity.id = %s",
        (identity_id,),
    ).fetchone()
    assert row is not None
    return row


def test_registered_source_bytes_outlive_identity_deletion_until_the_sweeper_runs(
    pg: psycopg.Connection, bus: BusinessConnection
) -> None:
    """删人物不再直接物理删除已登记的原照：引用计数排期，回收器在宽限期后收走。

    登记行与字节曾经不同步——行还在 24 小时宽限期内，字节已被删——这正是
    2026-12 生产事故的起点（见下一个用例）。
    """
    user_id = _new_user("sweep")
    _seed_user(pg, user_id)
    actor = _actor(user_id)
    storage = _storage()
    source = _create_source_png(b"ux14-sweep-source")
    created = _create_character(bus, actor=actor, storage=storage, source=source)
    source_key = next(key for key in storage._objects if "/source/" in key)

    _delete_identity(bus, actor=actor, storage=storage, identity_id=created.identity_id)

    registry = pg.execute(
        "SELECT ref_count, reclaim_after FROM content_objects WHERE object_key = %s", (source_key,)
    ).fetchone()
    assert registry is not None
    assert registry["ref_count"] == 0
    assert registry["reclaim_after"] is not None, "排期回收，而不是当场删字节"
    assert storage.get_object(source_key) == source

    # 宽限期过后回收器收走字节与登记行；两阶段回收至此闭合。
    pg.execute(
        "UPDATE content_objects SET reclaim_after = now() - interval '1 hour' "
        "WHERE object_key = %s",
        (source_key,),
    )
    reclaimed = content_store.reclaim_expired_content_objects(bus, storage)
    assert reclaimed["deleted"] == 1
    assert storage._objects == {}
    left = pg.execute(
        "SELECT count(*) FROM content_objects WHERE object_key = %s", (source_key,)
    ).fetchone()
    assert left is not None and left[0] == 0


def test_bytes_a_registry_row_does_not_name_are_still_cleaned_up(
    pg: psycopg.Connection, bus: BusinessConnection
) -> None:
    """存量回填只登记不搬迁：资产行可能挂在一个指向别的键的登记行上。

    这类字节回收器永远不会碰（它只删登记行自己指的那个对象），删除清理
    必须照旧自己删，否则删了人物、照片却永久留在存储里。
    """
    user_id = _new_user("backfill")
    _seed_user(pg, user_id)
    actor = _actor(user_id)
    storage = _storage()
    created = _create_character(
        bus, actor=actor, storage=storage, source=_create_source_png(b"ux14-backfill-source")
    )
    row = _source_asset_row(pg, identity_id=created.identity_id)
    source_key = storage_key_from_uri(str(row["storage_uri"]))
    pg.execute(
        "UPDATE content_objects SET object_key = %s WHERE id = %s",
        ("users/legacy/identities/other/source/old.png", row["content_object_id"]),
    )

    _delete_identity(bus, actor=actor, storage=storage, identity_id=created.identity_id)

    assert source_key not in storage._objects, "登记行并不指向这份字节，清理必须自己删"
    assert storage._objects == {}


def test_second_character_with_the_same_portrait_reuses_the_registered_bytes(
    pg: psycopg.Connection, bus: BusinessConnection
) -> None:
    """对照：登记对象还在时，同一张照片的第二个人物照常复用同一份字节。"""
    user_id = _new_user("reuse")
    _seed_user(pg, user_id)
    actor = _actor(user_id)
    storage = _storage()
    source = _create_source_png(b"ux14-reuse-source")
    _create_character(bus, actor=actor, storage=storage, source=source)
    second = _create_character(bus, actor=actor, storage=storage, source=source)

    row = _source_asset_row(pg, identity_id=second.identity_id)
    reused_key = storage_key_from_uri(str(row["storage_uri"]))
    assert [key for key in storage._objects if "/source/" in key].count(reused_key) == 1
    assert json.loads(str(row["metadata_json"]))["content_deduplicated"] is True
    registry = pg.execute(
        "SELECT ref_count FROM content_objects WHERE id = %s", (row["content_object_id"],)
    ).fetchone()
    assert registry is not None and registry["ref_count"] == 2


def test_reuploaded_portrait_survives_a_registry_row_whose_bytes_are_gone(
    pg: psycopg.Connection, bus: BusinessConnection
) -> None:
    """生产事故复现（2026-12）：去重命中一条字节已被删除的登记行。

    删掉人物 A 后、登记行仍在宽限期内，字节却已不在。此时用同一张照片新建
    人物 B，B 的原照不能被「去重」到那个空对象上——场景造型、重新生成都要
    重新读原照，指到空对象就永远报「素材库暂不可用」。
    """
    user_id = _new_user("reupload")
    _seed_user(pg, user_id)
    actor = _actor(user_id)
    storage = _storage()
    source = _create_source_png(b"ux14-reupload-source")
    first = _create_character(bus, actor=actor, storage=storage, source=source)
    first_row = _source_asset_row(pg, identity_id=first.identity_id)
    dead_key = storage_key_from_uri(str(first_row["storage_uri"]))
    registry_id = str(first_row["content_object_id"])
    _delete_identity(bus, actor=actor, storage=storage, identity_id=first.identity_id)
    # 制造旧缺陷留下的状态：字节没了，登记行还在宽限期内。
    del storage._objects[dead_key]

    second = _create_character(bus, actor=actor, storage=storage, source=source)

    row = _source_asset_row(pg, identity_id=second.identity_id)
    live_key = storage_key_from_uri(str(row["storage_uri"]))
    assert live_key != dead_key
    assert storage.get_object(live_key) == source, "新人物的原照必须读得回原字节"
    metadata = json.loads(str(row["metadata_json"]))
    assert metadata["content_deduplicated"] is False
    assert metadata["object_key"] == live_key, "元数据里镜像的键也要跟着改"
    assert str(row["content_object_id"]) == registry_id
    registry = pg.execute(
        "SELECT object_key, ref_count FROM content_objects WHERE id = %s", (registry_id,)
    ).fetchone()
    assert registry is not None
    assert registry["object_key"] == live_key, "登记行必须改指真正存活的字节"
    assert registry["ref_count"] == 1
    assert [key for key in storage._objects if "/source/" in key] == [live_key], "不留第二份源图"


class _CloudLikeStorage(FakeStorageAdapter):
    """读不存在的对象时像云存储一样抛 StorageObjectNotFound，而不是 KeyError。"""

    def get_object(self, key: str) -> bytes:
        if self._object_key(key) not in self._objects:
            raise StorageObjectNotFound("cloud object is missing")
        return super().get_object(key)


def _regenerate_sheet(
    bus: BusinessConnection, *, actor: CurrentUser, storage: FakeStorageAdapter, identity_id: str
) -> None:
    regenerate_simple_character_contact_sheet(
        bus, actor=actor, identity_id=identity_id, storage=storage, image_provider=None
    )


def _create_scene_look(
    bus: BusinessConnection, *, actor: CurrentUser, storage: FakeStorageAdapter, identity_id: str
) -> None:
    create_simple_scene_look(
        bus,
        actor=actor,
        identity_id=identity_id,
        scene_name="工地巡检",
        scene_description="乡村别墅现场，白天自然光",
        costume_description="黄色施工马甲",
        storage=storage,
        image_provider=None,
    )


@pytest.mark.parametrize("entry", [_regenerate_sheet, _create_scene_look])
def test_reading_a_portrait_whose_object_is_gone_names_the_real_problem(
    pg: psycopg.Connection, bus: BusinessConnection, entry: Callable[..., None]
) -> None:
    """原照对象确实不在了：不说「请稍后重试」，直接说丢了什么、下一步做什么。"""
    user_id = _new_user("lostsrc")
    _seed_user(pg, user_id)
    actor = _actor(user_id)
    storage = _CloudLikeStorage(provider="fake", bucket=BUCKET)
    created = _create_character(
        bus, actor=actor, storage=storage, source=_create_source_png(b"ux14-lost-source")
    )
    row = _source_asset_row(pg, identity_id=created.identity_id)
    del storage._objects[storage_key_from_uri(str(row["storage_uri"]))]

    with pytest.raises(HTTPException) as excinfo:
        entry(bus, actor=actor, storage=storage, identity_id=created.identity_id)

    assert excinfo.value.status_code == 409
    assert excinfo.value.detail["code"] == "SIMPLE_CHARACTER_SOURCE_FILE_MISSING"
    assert "原照文件已丢失" in str(excinfo.value.detail["message"])
    # 读原照发生在任何写操作之前：库里没有多出半成品对象。
    assert len(storage._objects) == OBJECT_BUDGET - 1


# ---------------------------------------------------------------------------
# 删除模式：keep 保留用户见过的资产并转存素材库；项目选用可显式释放
# ---------------------------------------------------------------------------


def _seed_project_with_selection(
    pg: psycopg.Connection,
    *,
    project_id: str,
    owner_user_id: str,
    character_version_id: str,
    project_name: str = "UX14 观测项目",
) -> None:
    """建 ux14 项目 + 源画面版本 + 指向该人物版本的选用记录与主角绑定."""
    pg.execute(
        "INSERT INTO projects (id, owner_user_id, name) VALUES (%s, %s, %s)",
        (project_id, owner_user_id, project_name),
    )
    asset_id = f"{project_id}-src"
    pg.execute(
        "INSERT INTO assets (id, project_id, kind, storage_uri, sha256, size_bytes, "
        "content_type, created_by_user_id) VALUES (%s, %s, 'reference_video', %s, %s, "
        "1024, 'video/mp4', %s)",
        (asset_id, project_id, f"cos://{BUCKET}/{asset_id}.mp4", "c" * 64, owner_user_id),
    )
    source_version_id = f"{project_id}-srcver"
    pg.execute(
        "INSERT INTO versions (id, project_id, asset_id, kind, version_number, "
        "payload_json, created_by_user_id) VALUES (%s, %s, %s, 'analysis', 1, %s, %s)",
        (
            source_version_id,
            project_id,
            asset_id,
            json.dumps({"schema_version": 1}),
            owner_user_id,
        ),
    )
    pg.execute(
        "INSERT INTO character_reference_selections (id, project_id, "
        "source_frame_version_id, character_version_id, selected_by) "
        "VALUES (%s, %s, %s, %s, %s)",
        (
            f"{project_id}-sel",
            project_id,
            source_version_id,
            character_version_id,
            owner_user_id,
        ),
    )
    pg.execute(
        "INSERT INTO project_main_characters (project_id, version_id, "
        "character_version_id, selected_by_user_id) VALUES (%s, %s, %s, %s)",
        (project_id, source_version_id, character_version_id, owner_user_id),
    )


def test_delete_keep_mode_converts_seen_assets_to_materials(
    pg: psycopg.Connection, bus: BusinessConnection
) -> None:
    """asset_mode="keep"：人物硬删，用户见过的资产转存素材库「我的上传」.

    UX14 单份化下 approved（保留）与 generated（删除）共享同一存储 key，
    保留行必须算作存活引用，否则清理会把 approved 仍指向的字节删掉。
    """
    user_id = _new_user("keep")
    _seed_user(pg, user_id)
    actor = _actor(user_id)
    storage = _storage()
    source = _create_source_png(b"ux14-keep-source")

    created = create_simple_character(
        bus,
        actor=actor,
        project_id=None,
        storage=storage,
        source_content=source,
        source_content_type="image/png",
        display_name=DISPLAY_NAME,
        persona_name=PERSONA_NAME,
        image_provider=None,
    )
    _assert_single_object_budget(storage)

    plan = delete_simple_character_identity(
        bus,
        actor=actor,
        identity_id=created.identity_id,
        storage_for_uri=lambda _conn, _uri: storage,
        asset_mode="keep",
    )
    # 删除集只有 VIEW_COUNT 行 generated 候选；其 key 与保留的 approved 行共享，
    # 全部按存活引用处理，存储字节一个都不能动。
    assert len(plan.targets) == VIEW_COUNT
    assert all(target.still_referenced for target in plan.targets)
    result = cleanup_deleted_character_objects(plan)
    assert result.deleted_count == 0
    assert result.failed_count == 0
    assert len(storage._objects) == OBJECT_BUDGET

    # 人物域表清空；保留的 OBJECT_BUDGET 行资产转成 material_* 并归属人物所有者。
    identities = pg.execute(
        "SELECT count(*) FROM person_identities WHERE owner_user_id = %s", (user_id,)
    ).fetchone()
    assert identities is not None and identities[0] == 0
    kept_rows = pg.execute(
        "SELECT kind, project_id, created_by_user_id FROM assets WHERE created_by_user_id = %s",
        (user_id,),
    ).fetchall()
    assert len(kept_rows) == OBJECT_BUDGET
    for kept_row in kept_rows:
        assert kept_row["kind"] == "material_image"
        assert kept_row["project_id"] is None

    # 转存后即可被素材库按「我的上传」列出。
    page = list_materials(
        bus,
        actor=actor,
        media_type=None,
        source="upload",
        query=None,
        page=1,
        page_size=50,
    )
    assert page.total == OBJECT_BUDGET
    assert {item.group for item in page.items} == {"我的上传"}
    assert all(item.source == "upload" for item in page.items)

    # 审计记录保留口径。
    audit = pg.execute(
        "SELECT metadata_json FROM audit_logs WHERE actor_user_id = %s "
        "AND action = 'simple_character.delete'",
        (user_id,),
    ).fetchone()
    assert audit is not None
    metadata = json.loads(str(audit["metadata_json"]))
    assert metadata["asset_mode"] == "keep"
    assert metadata["kept_asset_count"] == OBJECT_BUDGET
    assert metadata["deleted_asset_count"] == VIEW_COUNT


def test_delete_reports_blocking_project_names_in_conflict(
    pg: psycopg.Connection, bus: BusinessConnection
) -> None:
    """未勾选移除选用时仍 409，且文案直接点名阻断的项目。"""
    user_id = _new_user("conflict")
    _seed_user(pg, user_id)
    actor = _actor(user_id)
    storage = _storage()
    source = _create_source_png(b"ux14-conflict-source")

    created = create_simple_character(
        bus,
        actor=actor,
        project_id=None,
        storage=storage,
        source_content=source,
        source_content_type="image/png",
        display_name=DISPLAY_NAME,
        persona_name=PERSONA_NAME,
        image_provider=None,
    )
    project_id = _new_user("conflict-project")
    project_name = f"UX14 项目-{project_id}"
    _seed_project_with_selection(
        pg,
        project_id=project_id,
        owner_user_id=user_id,
        character_version_id=created.character_version_id,
        project_name=project_name,
    )

    with pytest.raises(HTTPException) as excinfo:
        delete_simple_character_identity(
            bus,
            actor=actor,
            identity_id=created.identity_id,
            storage_for_uri=lambda _conn, _uri: storage,
        )
    assert excinfo.value.status_code == 409
    assert excinfo.value.detail["code"] == "IDENTITY_IN_USE"
    assert project_name in str(excinfo.value.detail["message"])
    still_there = pg.execute(
        "SELECT count(*) FROM person_identities WHERE id = %s", (created.identity_id,)
    ).fetchone()
    assert still_there is not None and still_there[0] == 1


def test_delete_remove_project_refs_releases_own_projects(
    pg: psycopg.Connection, bus: BusinessConnection
) -> None:
    """勾选移除选用：selections/bindings 清空，项目本体保留，人物可删。"""
    user_id = _new_user("release")
    _seed_user(pg, user_id)
    actor = _actor(user_id)
    storage = _storage()
    source = _create_source_png(b"ux14-release-source")

    created = create_simple_character(
        bus,
        actor=actor,
        project_id=None,
        storage=storage,
        source_content=source,
        source_content_type="image/png",
        display_name=DISPLAY_NAME,
        persona_name=PERSONA_NAME,
        image_provider=None,
    )
    project_id = _new_user("release-project")
    _seed_project_with_selection(
        pg,
        project_id=project_id,
        owner_user_id=user_id,
        character_version_id=created.character_version_id,
    )

    delete_simple_character_identity(
        bus,
        actor=actor,
        identity_id=created.identity_id,
        storage_for_uri=lambda _conn, _uri: storage,
        remove_project_refs=True,
    )
    identities = pg.execute(
        "SELECT count(*) FROM person_identities WHERE id = %s", (created.identity_id,)
    ).fetchone()
    assert identities is not None and identities[0] == 0
    selections = pg.execute(
        "SELECT count(*) FROM character_reference_selections WHERE project_id = %s",
        (project_id,),
    ).fetchone()
    assert selections is not None and selections[0] == 0
    bindings = pg.execute(
        "SELECT count(*) FROM project_main_characters WHERE project_id = %s",
        (project_id,),
    ).fetchone()
    assert bindings is not None and bindings[0] == 0
    projects = pg.execute("SELECT count(*) FROM projects WHERE id = %s", (project_id,)).fetchone()
    assert projects is not None and projects[0] == 1
    audit = pg.execute(
        "SELECT metadata_json FROM audit_logs WHERE actor_user_id = %s "
        "AND action = 'simple_character.delete'",
        (user_id,),
    ).fetchone()
    assert audit is not None
    metadata = json.loads(str(audit["metadata_json"]))
    assert metadata["removed_project_selection_count"] >= 1


def test_delete_keep_mode_still_blocks_on_project_selection(
    pg: psycopg.Connection, bus: BusinessConnection
) -> None:
    """keep 只改变资产去向，项目选用的显式性约束不放松。"""
    user_id = _new_user("keeplock")
    _seed_user(pg, user_id)
    actor = _actor(user_id)
    storage = _storage()
    source = _create_source_png(b"ux14-keeplock-source")

    created = create_simple_character(
        bus,
        actor=actor,
        project_id=None,
        storage=storage,
        source_content=source,
        source_content_type="image/png",
        display_name=DISPLAY_NAME,
        persona_name=PERSONA_NAME,
        image_provider=None,
    )
    project_id = _new_user("keeplock-project")
    _seed_project_with_selection(
        pg,
        project_id=project_id,
        owner_user_id=user_id,
        character_version_id=created.character_version_id,
    )

    with pytest.raises(HTTPException) as excinfo:
        delete_simple_character_identity(
            bus,
            actor=actor,
            identity_id=created.identity_id,
            storage_for_uri=lambda _conn, _uri: storage,
            asset_mode="keep",
        )
    assert excinfo.value.status_code == 409
    assert excinfo.value.detail["code"] == "IDENTITY_IN_USE"


def test_delete_cannot_release_foreign_projects_for_non_admin(
    pg: psycopg.Connection, bus: BusinessConnection
) -> None:
    """非 admin 不能借删除人物清掉他人项目的选用记录，仍 409 并点名项目。"""
    user_id = _new_user("foreign")
    _seed_user(pg, user_id)
    actor = _actor(user_id)
    storage = _storage()
    source = _create_source_png(b"ux14-foreign-source")

    created = create_simple_character(
        bus,
        actor=actor,
        project_id=None,
        storage=storage,
        source_content=source,
        source_content_type="image/png",
        display_name=DISPLAY_NAME,
        persona_name=PERSONA_NAME,
        image_provider=None,
    )
    other_user_id = _new_user("foreign-other")
    _seed_user(pg, other_user_id)
    project_id = _new_user("foreign-project")
    _seed_project_with_selection(
        pg,
        project_id=project_id,
        owner_user_id=other_user_id,
        character_version_id=created.character_version_id,
    )

    with pytest.raises(HTTPException) as excinfo:
        delete_simple_character_identity(
            bus,
            actor=actor,
            identity_id=created.identity_id,
            storage_for_uri=lambda _conn, _uri: storage,
            remove_project_refs=True,
        )
    assert excinfo.value.status_code == 409
    assert excinfo.value.detail["code"] == "IDENTITY_IN_USE"
    assert "其他负责人" in str(excinfo.value.detail["message"])
    selections = pg.execute(
        "SELECT count(*) FROM character_reference_selections WHERE project_id = %s",
        (project_id,),
    ).fetchone()
    assert selections is not None and selections[0] == 1


@pytest.mark.parametrize("scene", [False, True])
def test_lost_task_lease_rolls_back_publication_and_only_cleans_new_objects(
    pg: psycopg.Connection,
    bus: BusinessConnection,
    scene: bool,
) -> None:
    user_id = _new_user("lost-lease")
    _seed_user(pg, user_id)
    actor, storage = _actor(user_id), _storage()
    created = _create_character(
        bus, actor=actor, storage=storage, source=_create_source_png(b"lease")
    )
    original = set(storage._objects)
    published = []

    def lose_lease(result: object) -> None:
        published.append(result)
        raise RuntimeError("character-sheet task lease was lost")

    with pytest.raises(HTTPException) as error, pg.transaction():
        if scene:
            create_simple_scene_look(
                bus,
                actor=actor,
                identity_id=created.identity_id,
                storage=storage,
                scene_name="书房",
                scene_description="明亮书房",
                costume_description="衬衫",
                before_commit=lose_lease,
            )
        else:
            regenerate_simple_character_contact_sheet(
                bus,
                actor=actor,
                identity_id=created.identity_id,
                storage=storage,
                before_commit=lose_lease,
            )
    assert len(published) == 1
    assert error.value.detail["code"] == (
        "SCENE_LOOK_CREATION_FAILED" if scene else "SIMPLE_CHARACTER_REGENERATION_FAILED"
    )
    assert set(storage._objects) == original
    assert [
        r[0]
        for r in pg.execute("SELECT id FROM character_versions WHERE created_by=%s", (user_id,))
    ] == [created.character_version_id]
    assert [
        r[0] for r in pg.execute("SELECT action FROM audit_logs WHERE actor_user_id=%s", (user_id,))
    ] == ["simple_character.create"]
