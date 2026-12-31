"""CW-059 — permission/RBAC-domain PostgreSQL route matrix (TEST-PG).

V3 收敛清单 CW-059 remaining work: ``补齐账务与全部任务测试的真实 PG 覆盖 …
旧测试 100% 映射``.  Segments 1–2 closed the 账务/支付/钱包 and 任务/生成/Worker
halves as raw-database constraint/concurrency matrices.  This module closes the
**权限 (RBAC)** sliver that ``docs/evidence/CW059-EVIDENCE.md`` §3.3 adjudicated
as belonging to CW-059, on a dedicated real-PostgreSQL database
(``cw059_rbac_test``, port-isolated at 5437) migrated to alembic head.

§3.3 pinned three ``test_rbac.py`` functions to CW-059.  Two are already proven
on real PostgreSQL elsewhere, so this file **references** them and does not
re-do them (DoD「剔除重复开发」):

* ``test_cross_user_wallet_is_owner_scoped_and_not_leakable`` (SES-05, wallet
  owner-scoping) → ``test_cw026_converged_auth.py::
  test_customer_session_reads_resolve_to_session_owner_only`` already proves on
  the converged customer-session PG lane that each session reads only its own
  ``/api/wallet`` and a displaced token is fenced with 401 ``SESSION_REPLACED``
  (a strictly stronger guarantee).  Registered in the Segment 1 matrix docstring.
* ``test_not_found_remap_preserves_deferred_postgres_denial_audit`` → a **pure
  in-memory unit test** of ``permissions.remap_security_denial`` (no database,
  backend-agnostic, so nothing to migrate); the *deferred PG denial-audit write*
  it guards is proven on real PostgreSQL by CW-010
  (``test_oral_domain.py`` / ``test_independent_creation.py``:
  ``pg_transaction`` catches ``AuditedSecurityDenial`` → ``persist_security_denial``
  → a durable ``audit_logs`` denial row).

The genuine gap — asserted **nowhere** on PostgreSQL (``PROJECT_DELETE_HAS_ACTIVE_TASKS``
appears only in the SQLite ``test_rbac.py``) — is
``test_project_delete_blocked_while_generation_tasks_are_active``: an in-flight
paid generation task must block ``DELETE /api/projects/{id}`` so its write-back is
not orphaned.  This file drives the **production route function** ``delete_project``
itself on a real PG ``BusinessConnection`` (never a copy of its SQL, never a
mocked database), proving both directions of the guard plus the PG-only
``customer_authorization_evidence`` transaction semantics that the SQLite lane
cannot express:

* every in-flight status the route's ``has_active_tasks`` predicate names
  (PENDING/SUBMITTING/QUEUED/RUNNING/ARCHIVING) → 409
  ``PROJECT_DELETE_HAS_ACTIVE_TASKS``, the project/task survive, and the
  authorization-evidence candidate written by ``require_project_access`` **rolls
  back** with the refused transaction (never a durable row on a 409);
* a terminal status (SUCCEEDED/FAILED) → 204, the project and its batch/task are
  removed by the FK cascade the route relies on, the delete is audited, and the
  PG-only authorization evidence **commits**.

Each test maps 1:1 to the legacy SQLite assertion it replaces; the mapping is
recorded in ``docs/evidence/CW059-EVIDENCE.md`` §3.3.
"""

from __future__ import annotations

from collections.abc import Iterator

import psycopg
import pytest
from fastapi import HTTPException
from pg_test_kit import (
    create_test_database,
    drop_test_database,
    require_pg_or_explicit_skip,
    upgrade_test_database_to_head,
)

from app import replica_pipeline as rp
from app.auth import CurrentUser
from app.db_portable import BusinessConnection
from app.rbac_routes import delete_project
from app.usage_billing import accept_operation, reconcile_operations

CW059_RBAC_DB_NAME = "cw059_rbac_test"

# Leaf-first DELETE order (the head schema guards append-only audit tables with a
# TRUNCATE trigger, so the scene reset walks explicit reverse-dependency DELETEs).
# customer_authorization_evidence is deliberately ABSENT: it is append-only — a
# row-level ``customer_authorization_evidence_refuse_rewrite`` trigger RAISEs on
# any DELETE/UPDATE (surfaced by the RED recorded in CW059-EVIDENCE §4), so it can
# never be reset. The evidence assertions below are therefore *delta*-based (row
# count before vs after the route call), which is both robust to that accumulation
# and a sharper proof of the transaction semantics: a refused delete rolls the
# authorization-evidence candidate back (delta 0), a committed delete persists it
# (delta +1). It stores only digests (no FK to users/projects), so leaving its
# rows in place never blocks the rest of the reset.
_CLEANUP_ORDER = (
    "audit_logs",
    # M6b #2：删除保护扩展到在途 pipeline 与首帧任务后，场景重置也要清这些表
    # （意图先于 pipeline；首帧/拆解先于 projects，保持叶→根顺序）。
    "replica_pipeline_submit_intents",
    "replica_pipeline_tasks",
    "first_frame_tasks",
    "analysis_tasks",
    "generation_tasks",
    "generation_batches",
    "projects",
    "users",
    "runtime_settings",
)

# The status sets delete_project's has_active_tasks predicate treats as in-flight
# (block) vs terminal (allow).  generation_tasks.status is an unconstrained text
# column; these are the exact literals the production query and the fair-queue
# counter (041_user_fair_queue) use.  M6b #2 追加提交未知/待核对两态。
_ACTIVE_STATUSES = (
    "PENDING",
    "SUBMITTING",
    "QUEUED",
    "RUNNING",
    "ARCHIVING",
    "SUBMISSION_UNCERTAIN",
    "NEEDS_ATTENTION",
)
_TERMINAL_STATUSES = ("SUCCEEDED", "FAILED")


# ---------------------------------------------------------------------------
# Fixtures — CW-007 kit helpers only (no hand-rolled DSN concatenation).
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def rbac_dsn() -> Iterator[str]:
    """A dedicated migrated PG database for the RBAC route matrix.

    ``require_pg_or_explicit_skip`` hard-gates (never a silent skip counting as
    evidence); ``create/drop_test_database`` are allowlist-guarded so cleanup can
    only ever touch ``cw059_rbac_test``.
    """
    require_pg_or_explicit_skip()
    dsn = create_test_database(CW059_RBAC_DB_NAME)
    upgrade_test_database_to_head(dsn)
    try:
        yield dsn
    finally:
        drop_test_database(CW059_RBAC_DB_NAME)


# ---------------------------------------------------------------------------
# Seed helpers — a single-owner project with one generation task, so the guard's
# decision is the only variable.
# ---------------------------------------------------------------------------


def _reset_and_seed(dsn: str, *, task_status: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        for table in _CLEANUP_ORDER:
            conn.execute(f"DELETE FROM {table}")
        conn.execute(
            "INSERT INTO runtime_settings ("
            " id, max_generation_count_per_batch, max_concurrent_h3_tasks,"
            " internal_base_unit_price_fen, min_recharge_fen, recharge_step_fen,"
            " fair_queue_enabled"
            ") VALUES (1, 4, 100, 1000, 10000, 1000, true)"
        )
        conn.execute(
            "INSERT INTO users (id, username, display_name, role) "
            "VALUES ('user_1', 'user_1', 'User One', 'employee')"
        )
        conn.execute(
            "INSERT INTO projects (id, name, owner_user_id) "
            "VALUES ('proj_1', 'CW-059 RBAC', 'user_1')"
        )
        conn.execute(
            "INSERT INTO generation_batches ("
            " id, project_id, created_by_user_id, idempotency_key, request_hash,"
            " request_snapshot_json, status, creation_kind"
            ") VALUES ('batch_1', 'proj_1', 'user_1', 'rbac-key-1', 'rbac-hash-1',"
            " '{}', 'QUEUED', 'replica')"
        )
        conn.execute(
            "INSERT INTO generation_tasks ("
            " id, batch_id, generation_mode, provider, model, status"
            ") VALUES ('task_1', 'batch_1', 'I2V', 'fake_h3', 'h3', %s)",
            (task_status,),
        )


def _owner_actor() -> CurrentUser:
    """The project owner: an ``employee`` — passes require_not_auditor and
    require_project_access without a denial."""
    return CurrentUser(id="user_1", username="user_1", display_name="User One", role="employee")


def _count(dsn: str, sql: str, params: tuple[object, ...] = ()) -> int:
    with psycopg.connect(dsn) as conn:
        row = conn.execute(sql, params).fetchone()
    assert row is not None
    return int(row[0])


# ---------------------------------------------------------------------------
# The guard, both directions, driving the real delete_project route on real PG.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("same_owner", "source_kind"), [(True, None), (False, None), (True, "analysis_task")]
)
def test_project_delete_preserves_ambiguous_analysis_source(
    rbac_dsn: str, same_owner: bool, source_kind: str | None
) -> None:
    _reset_and_seed(rbac_dsn, task_status="SUCCEEDED")
    with psycopg.connect(rbac_dsn) as raw, raw.transaction(force_rollback=True):
        conn = BusinessConnection.postgres(raw)
        raw.execute("""
            INSERT INTO users (id,username,display_name,role)
            VALUES ('user_2','user_2','Two','employee');
            INSERT INTO projects (id,name,owner_user_id) VALUES ('proj_2','Second','user_1');
            INSERT INTO assets (id,project_id,kind,storage_uri,sha256,size_bytes,content_type)
            VALUES ('a1','proj_1','generated_video','local://test/a1','a',0,'video/mp4'),
                   ('a2','proj_2','generated_video','local://test/a2','b',0,'video/mp4');
            INSERT INTO analysis_tasks(id,project_id,asset_id,created_by_user_id,
                duration_seconds,status)
            VALUES ('same','proj_2','a2','user_1',8,'FAILED');
            INSERT INTO wallets(user_id,available_credits,reserved_credits) VALUES ('user_1',100,0);
            INSERT INTO billing_tariffs(service,enabled,unit_credits) VALUES ('analysis',true,3)
            ON CONFLICT(service) DO UPDATE SET enabled=true,unit_credits=3;
        """)
        raw.execute(
            "INSERT INTO replica_prompt_tasks(id,project_id,asset_id,created_by_user_id,"
            "duration_seconds,status) "
            "VALUES ('same','proj_1','a1',%s,8,'SUCCEEDED')",
            ("user_1" if same_owner else "user_2",),
        )
        accept_operation(
            conn,
            user_id="user_1",
            service="analysis",
            source_id="same",
            units=1,
            source_kind=source_kind,
        )
        if same_owner and source_kind is None:
            assert reconcile_operations(conn) == 0
            with pytest.raises(HTTPException) as exc:
                delete_project(project_id="proj_1", conn=conn, actor=_owner_actor())
            assert exc.value.status_code == 409
            assert (
                raw.execute("SELECT count(*) FROM replica_prompt_tasks WHERE id='same'").fetchone()[
                    0
                ]
                == 1
            )
            assert reconcile_operations(conn) == 0
        else:
            assert (
                delete_project(project_id="proj_1", conn=conn, actor=_owner_actor()).status_code
                == 204
            )
            assert reconcile_operations(conn) == 1


@pytest.mark.parametrize("task_status", _ACTIVE_STATUSES)
def test_pg_project_delete_blocked_by_active_generation_task(
    rbac_dsn: str, task_status: str
) -> None:
    """An in-flight generation task blocks the project delete (409) and the
    refused transaction rolls back cleanly — the SQLite ``test_rbac.py::
    test_project_delete_blocked_while_generation_tasks_are_active`` invariant
    (which exercised only RUNNING) replayed against the production route on real
    PostgreSQL across every status the guard names."""
    _reset_and_seed(rbac_dsn, task_status=task_status)
    evidence_before = _count(rbac_dsn, "SELECT COUNT(*) FROM customer_authorization_evidence")

    with pytest.raises(HTTPException) as exc:
        # psycopg commits on clean exit / rolls back on exception, mirroring the
        # single fenced transaction the route runs inside in production.
        with psycopg.connect(rbac_dsn) as raw:
            delete_project(
                project_id="proj_1",
                conn=BusinessConnection.postgres(raw),
                actor=_owner_actor(),
            )

    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "PROJECT_DELETE_HAS_ACTIVE_TASKS"
    # The project and its in-flight task survive the refused delete.
    assert _count(rbac_dsn, "SELECT COUNT(*) FROM projects WHERE id = %s", ("proj_1",)) == 1
    assert _count(rbac_dsn, "SELECT COUNT(*) FROM generation_tasks WHERE id = %s", ("task_1",)) == 1
    # require_project_access wrote a PG-only authorization-evidence candidate, but
    # the 409 rolls the transaction back so it never becomes a durable row: the
    # append-only evidence count is unchanged (delta 0).
    assert (
        _count(rbac_dsn, "SELECT COUNT(*) FROM customer_authorization_evidence") == evidence_before
    )


@pytest.mark.parametrize("task_status", _TERMINAL_STATUSES)
def test_pg_project_delete_allowed_once_generation_task_terminal(
    rbac_dsn: str, task_status: str
) -> None:
    """Once the task settles (SUCCEEDED/FAILED) the same delete succeeds (204),
    the FK cascade removes the project's batch and task, the delete is audited,
    and the PG-only authorization evidence commits — the converse boundary that
    proves the guard is status-driven, not a blanket block."""
    _reset_and_seed(rbac_dsn, task_status=task_status)

    with psycopg.connect(rbac_dsn) as raw:
        response = delete_project(
            project_id="proj_1",
            conn=BusinessConnection.postgres(raw),
            actor=_owner_actor(),
        )

    assert response.status_code == 204
    # The project, its batch and its task are gone (the cascade the route relies
    # on: projects → generation_batches → generation_tasks).
    assert _count(rbac_dsn, "SELECT COUNT(*) FROM projects WHERE id = %s", ("proj_1",)) == 0
    assert (
        _count(rbac_dsn, "SELECT COUNT(*) FROM generation_batches WHERE id = %s", ("batch_1",)) == 0
    )
    assert _count(rbac_dsn, "SELECT COUNT(*) FROM generation_tasks WHERE id = %s", ("task_1",)) == 0
    # The delete is audited (audit_logs is reset per test, so this row is from THIS
    # committed transaction), and the PG-only owner-access authorization evidence is
    # durable: require_project_access writes a bounded digest pair deduplicated by
    # ON CONFLICT (resource_type, actor_digest, owner_digest) DO NOTHING, so exactly
    # one row exists for user_1 → user_1's project no matter how many terminal-status
    # deletes commit it (the second RED in CW059-EVIDENCE §4 surfaced this dedup).
    # The SQLite test can never assert it — recorded only when conn.is_postgres.
    assert (
        _count(rbac_dsn, "SELECT COUNT(*) FROM audit_logs WHERE action = %s", ("project.delete",))
        == 1
    )
    assert (
        _count(
            rbac_dsn,
            "SELECT COUNT(*) FROM customer_authorization_evidence WHERE resource_type = %s",
            ("project",),
        )
        == 1
    )


# ---------------------------------------------------------------------------
# M6b #2：删除保护扩展到在途 pipeline 与首帧任务（方案 §6 r2#5）
# ---------------------------------------------------------------------------


def _seed_pipeline(dsn: str, *, status: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(
            """
            INSERT INTO replica_pipeline_tasks (
                id, owner_user_id, project_id, platform, video_id, request_hash,
                status, stage, idempotency_key, next_poll_at, created_at, updated_at
            ) VALUES (
                'pipeline_1', 'user_1', 'proj_1', 'douyin', 'v1', 'pipeline-hash-1',
                %s, 'initiated', 'pipeline-idem-1', now(), now(), now()
            )
            """,
            (status,),
        )


def _seed_first_frame_task(dsn: str, *, status: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(
            """
            INSERT INTO first_frame_tasks (
                id, created_by_user_id, project_id, idempotency_key, request_hash,
                request_json, status
            ) VALUES (
                'ff_1', 'user_1', 'proj_1', 'ff-idem-1', 'ff-hash-1', '{}', %s
            )
            """,
            (status,),
        )


@pytest.mark.parametrize(
    "pipeline_status",
    (
        rp.STATUS_ENQUEUED,
        rp.STATUS_GENERATING,
        rp.STATUS_AWAIT_CONFIRM,
        rp.STATUS_NEEDS_REVIEW,
        rp.STATUS_DRAINING,
    ),
)
def test_pg_project_delete_blocked_by_active_pipeline(rbac_dsn: str, pipeline_status: str) -> None:
    """在途 pipeline 挡住物理删除：编排状态会因项目消失而悬空（方案 r2#5）."""
    _reset_and_seed(rbac_dsn, task_status="SUCCEEDED")
    _seed_pipeline(rbac_dsn, status=pipeline_status)

    with pytest.raises(HTTPException) as exc:
        with psycopg.connect(rbac_dsn) as raw:
            delete_project(
                project_id="proj_1",
                conn=BusinessConnection.postgres(raw),
                actor=_owner_actor(),
            )

    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "PROJECT_DELETE_HAS_ACTIVE_TASKS"
    assert _count(rbac_dsn, "SELECT COUNT(*) FROM projects WHERE id = %s", ("proj_1",)) == 1
    assert (
        _count(
            rbac_dsn,
            "SELECT COUNT(*) FROM replica_pipeline_tasks WHERE id = %s",
            ("pipeline_1",),
        )
        == 1
    )


@pytest.mark.parametrize(
    "pipeline_status",
    (
        rp.STATUS_FAILED,
        rp.STATUS_CANCELLED,
        rp.STATUS_EXPIRED,
        rp.STATUS_DELIVERED,
        rp.STATUS_DELIVERED_PARTIAL,
        rp.STATUS_NEEDS_REVIEW_SETTLED,
    ),
)
def test_pg_project_delete_allowed_after_pipeline_terminal(
    rbac_dsn: str, pipeline_status: str
) -> None:
    """pipeline 收口/终态后放行；pipeline 行按方案 §3.1 保留审计与授权证据."""
    _reset_and_seed(rbac_dsn, task_status="SUCCEEDED")
    _seed_pipeline(rbac_dsn, status=pipeline_status)

    with psycopg.connect(rbac_dsn) as raw:
        response = delete_project(
            project_id="proj_1",
            conn=BusinessConnection.postgres(raw),
            actor=_owner_actor(),
        )

    assert response.status_code == 204
    assert _count(rbac_dsn, "SELECT COUNT(*) FROM projects WHERE id = %s", ("proj_1",)) == 0
    # 无 FK：pipeline 行随项目删除保留（资金授权/审计证据）。
    assert (
        _count(
            rbac_dsn,
            "SELECT COUNT(*) FROM replica_pipeline_tasks WHERE id = %s",
            ("pipeline_1",),
        )
        == 1
    )


@pytest.mark.parametrize("ff_status", ("PENDING", "RUNNING", "SUBMISSION_UNCERTAIN"))
def test_pg_project_delete_blocked_by_open_first_frame_task(rbac_dsn: str, ff_status: str) -> None:
    """首帧在途/提交未知挡住删除：级联删除会销毁已付费调用的结算依据."""
    _reset_and_seed(rbac_dsn, task_status="SUCCEEDED")
    _seed_first_frame_task(rbac_dsn, status=ff_status)

    with pytest.raises(HTTPException) as exc:
        with psycopg.connect(rbac_dsn) as raw:
            delete_project(
                project_id="proj_1",
                conn=BusinessConnection.postgres(raw),
                actor=_owner_actor(),
            )

    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "PROJECT_DELETE_HAS_ACTIVE_TASKS"
    assert _count(rbac_dsn, "SELECT COUNT(*) FROM projects WHERE id = %s", ("proj_1",)) == 1
    assert _count(rbac_dsn, "SELECT COUNT(*) FROM first_frame_tasks WHERE id = %s", ("ff_1",)) == 1


@pytest.mark.parametrize("ff_status", ("SUCCEEDED", "FAILED"))
def test_pg_project_delete_allowed_after_first_frame_terminal(
    rbac_dsn: str, ff_status: str
) -> None:
    """首帧收口后放行；首帧行随项目级联删除（结算已完成）."""
    _reset_and_seed(rbac_dsn, task_status="SUCCEEDED")
    _seed_first_frame_task(rbac_dsn, status=ff_status)

    with psycopg.connect(rbac_dsn) as raw:
        response = delete_project(
            project_id="proj_1",
            conn=BusinessConnection.postgres(raw),
            actor=_owner_actor(),
        )

    assert response.status_code == 204
    assert _count(rbac_dsn, "SELECT COUNT(*) FROM projects WHERE id = %s", ("proj_1",)) == 0
    assert _count(rbac_dsn, "SELECT COUNT(*) FROM first_frame_tasks WHERE id = %s", ("ff_1",)) == 0


def test_pg_delete_wins_then_regenerate_cannot_create_orphan_batch(
    rbac_dsn: str,
) -> None:
    """删除-vs-重生成竞态·删除先赢方向（Codex r-P1 并发用例）.

    删除与新锁序串行化后：SETTLED pipeline 随项目删除（pipeline 行按 §3.1
    保留但项目/批次已级联清掉），此后重生成受理必须失败且**不产出孤儿批次**
    ——重生成 winners 方向（先翻 GENERATING）由 cw059 在途 pipeline 拒删用例
    反向覆盖，两侧同锁序（均 projects 先）由 PG 行锁保证互斥。
    """
    _reset_and_seed(rbac_dsn, task_status="SUCCEEDED")
    _seed_pipeline(rbac_dsn, status="NEEDS_REVIEW_SETTLED")

    with psycopg.connect(rbac_dsn) as raw:
        response = delete_project(
            project_id="proj_1",
            conn=BusinessConnection.postgres(raw),
            actor=_owner_actor(),
        )
    assert response.status_code == 204
    assert _count(rbac_dsn, "SELECT COUNT(*) FROM projects WHERE id = %s", ("proj_1",)) == 0

    # 项目已删：重生成受理必须失败（项目行锁落空/批次创建被 FK 拒绝/业务前置
    # 不满足皆可），关键不变量 = 不产出孤儿批次、pipeline 行按策略保留。
    from app.replica_pipeline_generation import regenerate_pipeline

    with pytest.raises(Exception):  # noqa: B017 - 不变量断言在下方计数
        with psycopg.connect(rbac_dsn) as raw:
            regenerate_pipeline(
                conn=BusinessConnection.postgres(raw),
                pipeline_id="pipeline_1",
                owner_user_id="user_1",
                quote_token="quote-token-deleted",
                max_credits=100,
            )
    assert (
        _count(
            rbac_dsn,
            "SELECT COUNT(*) FROM generation_batches WHERE project_id = %s",
            ("proj_1",),
        )
        == 0
    )
    assert (
        _count(
            rbac_dsn,
            "SELECT COUNT(*) FROM replica_pipeline_tasks WHERE id = %s",
            ("pipeline_1",),
        )
        == 1
    )


def test_company_content_needs_separate_support_authorization(rbac_dsn: str) -> None:
    from app.permissions import require_asset_access, require_project_access
    from app.rbac_routes import list_projects
    from app.tenant_service import create_member

    with psycopg.connect(rbac_dsn) as raw, raw.transaction(force_rollback=True):
        raw.execute(
            "INSERT INTO users (id,username,display_name,role) VALUES "
            "('company-test','company-test','甲公司','customer'),"
            "('legacy-test','legacy-test','原账号','customer'),"
            "('platform-test','platform-test','管理','admin')"
        )
        raw.execute("INSERT INTO wallets (user_id) VALUES ('company-test')")
        raw.execute(
            "INSERT INTO tenants (id,slug,name,valid_until) VALUES "
            "('company-test','scope-test','甲公司',now()+interval '30 days')"
        )
        uid = create_member(
            raw,
            tenant_id="company-test",
            username="member1",
            display_name="成员",
            password_hash="fixture",
        )
        db = BusinessConnection.postgres(raw)
        for prefix, owner in (("company", uid), ("personal", "legacy-test")):
            raw.execute(
                "INSERT INTO projects(id,owner_user_id,name) VALUES (%s,%s,'同名项目')",
                (prefix, owner),
            )
            for suffix, project in (("loose", None), ("attached", prefix)):
                raw.execute(
                    "INSERT INTO assets(id,project_id,kind,storage_uri,sha256,size_bytes,"
                    "content_type,created_by_user_id) "
                    "VALUES (%s,%s,'material_image',%s,%s,32,'image/png',%s)",
                    (
                        prefix + suffix,
                        project,
                        "local://" + prefix + suffix,
                        ("a" if prefix == "company" else "b") * 64,
                        owner,
                    ),
                )
        for role in ("admin", "auditor"):
            staff = CurrentUser("platform-test", "staff", "平台", role)
            visible = {r.id for r in list_projects(db, staff, limit=500, offset=0)}
            assert "personal" in visible and "company" not in visible
            assert require_project_access(db, actor=staff, project_id="personal", action="read")
            with pytest.raises(HTTPException) as err:
                require_project_access(db, actor=staff, project_id="company", action="read")
            assert err.value.status_code == 404
            for suffix in ("loose", "attached"):
                assert require_asset_access(
                    db, actor=staff, asset_id="personal" + suffix, action="read"
                )
                with pytest.raises(HTTPException) as err:
                    require_asset_access(
                        db, actor=staff, asset_id="company" + suffix, action="read"
                    )
                assert err.value.status_code == 404
        member = CurrentUser(uid, "member1", "成员", "customer")
        assert [r.id for r in list_projects(db, member, limit=1, offset=0)] == ["company"]
        assert require_asset_access(db, actor=member, asset_id="companyattached", action="read")
