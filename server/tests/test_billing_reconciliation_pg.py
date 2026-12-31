"""T40 卡单积分核对与结算闭环：真实 PostgreSQL 矩阵。

reconcile_operations 的资格条件之外的悬留预留（成功缺成片秒数、口播缺交付
证据、first_frame 交付未收口、孤儿源任务）按 reason 入队；证据补齐后自动
收口、超时只升级人工（绝不自动退分）、底层已终态时被动对齐（迟到回调），
终态只写一次。每个用例独立 TRUNCATE 重建场景，库经 pg_test_kit 迁移到 head。
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path

os.environ.setdefault(
    "VIDEO_REPLICA_ADMIN_SESSION_HMAC_KEY",
    "test-key-for-billing-reconcile-tests-minimum-48-bytes-long-x",
)

import psycopg
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pg_test_kit import (
    create_test_database,
    drop_test_database,
    password_admin_session,
    require_pg_or_explicit_skip,
    upgrade_test_database_to_head,
)

from app.billing_reconciliation import (
    enqueue_stuck_billing_operations,
    list_reconciliation_items,
    next_step_for,
    process_reconciliation_items,
    resolve_reconciliation_item,
)
from app.db_pg import DATABASE_URL_ENV, close_pg_pool, pg_transaction
from app.db_portable import BusinessConnection
from app.script_rewrite import _rewrite_operation
from app.uncertain_auto_reopen import reopen_uncertain_script_rewrite_tasks
from app.usage_billing import (
    accept_operation,
    begin_attempt,
    finalize_pending_operation,
    find_operation,
    finish_operation,
    finish_source,
    reconcile_operations,
)

RECONCILE_DB_NAME = "billing_reconcile_test"

_RECONCILE_TABLES = (
    "billing_reconciliation_items, billing_operations, billing_attempts, "
    "wallet_transactions, wallets, generation_tasks, generation_batches, "
    "oral_tasks, first_frame_tasks, character_sheet_tasks, "
    "character_generation_tasks, character_personas, character_versions, "
    "person_identities, script_from_audio_tasks, script_rewrite_tasks, projects, runtime_settings, "
    "billing_tariffs, users"
)


@pytest.fixture(scope="module")
def reconcile_dsn() -> Iterator[str]:
    require_pg_or_explicit_skip()
    dsn = create_test_database(RECONCILE_DB_NAME)
    upgrade_test_database_to_head(dsn)
    try:
        yield dsn
    finally:
        drop_test_database(RECONCILE_DB_NAME)


@pytest.fixture()
def reconcile_db(reconcile_dsn: str, monkeypatch: pytest.MonkeyPatch) -> str:
    close_pg_pool()
    monkeypatch.setenv(DATABASE_URL_ENV, reconcile_dsn)
    monkeypatch.delenv("VIDEO_REPLICA_CUSTOMER_PRODUCTION", raising=False)
    # 缩短入队与重查窗口，让用例不必真等 60 分钟。
    monkeypatch.setenv("VIDEO_REPLICA_BILLING_STUCK_AFTER_MINUTES", "60")
    monkeypatch.setenv("VIDEO_REPLICA_BILLING_RECHECK_AFTER_MINUTES", "0")
    yield reconcile_dsn
    close_pg_pool()


def _reset(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as pg:
        pg.execute("SET session_replication_role = replica")
        pg.execute(f"TRUNCATE {_RECONCILE_TABLES} CASCADE")
        pg.execute("SET session_replication_role = DEFAULT")
        pg.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits) VALUES "
            "('video_768p',true,1),('video_2k',true,1),('oral',true,1),"
            "('first_frame',true,1),('character',true,1),('asr',true,1),('rewrite',true,1) "
            "ON CONFLICT(service) DO UPDATE SET enabled=true,unit_credits=1"
        )
        pg.execute(
            "INSERT INTO runtime_settings "
            "(id, max_generation_count_per_batch, max_concurrent_h3_tasks, "
            " internal_base_unit_price_fen, min_recharge_fen, recharge_step_fen, "
            " fair_queue_enabled) "
            "VALUES (1, 4, 100, 1000, 10000, 1000, true)"
        )
        pg.execute(
            "INSERT INTO users (id, username, display_name, role) VALUES (%s, %s, %s, %s)",
            ("user_1", "user_1", "User One", "employee"),
        )
        pg.execute(
            "INSERT INTO wallets (user_id, available_credits, reserved_credits) "
            "VALUES ('user_1', 1000, 0)"
        )


def _seed_pending_operation(
    dsn: str,
    *,
    operation_id: str,
    service: str,
    source_id: str,
    reserved: int = 30,
    age_hours: float = 2.0,
    module: str = "studio",
) -> None:
    """直接落一条超龄 PENDING 计费（绕过 accept_operation 的场景耦合）。

    队列扫描与收口都只读 billing_operations；钱包侧流水由 finish_operation
    自行写出，不依赖这条种子。
    """
    with psycopg.connect(dsn, autocommit=True) as pg:
        pg.execute(
            """
            INSERT INTO billing_operations (
                id, user_id, service, module, source_id, billing_round,
                pricing_snapshot_json, unit, budget_units, reserved_credits,
                funding_json, state, created_at
            ) VALUES (%s, 'user_1', %s, %s, %s, 1, %s, 'second', 30, %s,
                      %s, 'PENDING', now() - (%s * interval '1 hour'))
            """,
            (
                operation_id,
                service,
                module,
                source_id,
                json.dumps(
                    {
                        "service": service,
                        "enabled": True,
                        "unit_credits": 1,
                        "unit_rounding": "ceil",
                        "discount_basis_points": 10000,
                        "consumption_rounding": "ceil",
                        "points_per_yuan": 100,
                        "version": 1,
                    }
                ),
                reserved,
                json.dumps(
                    [
                        {
                            "lot_id": None,
                            "credits": reserved,
                            "lot_credits": reserved,
                            "amount_fen": None,
                        }
                    ]
                ),
                age_hours,
            ),
        )
        # accept_operation 会把预留额度从可用挪进暂扣；直接种子的场景同样要
        # 冻结钱包，否则 finish_operation 的「钱包预留积分不一致」守卫会拦。
        pg.execute(
            "UPDATE wallets SET available_credits = available_credits - %s, "
            "reserved_credits = reserved_credits + %s WHERE user_id = 'user_1'",
            (reserved, reserved),
        )


def _seed_video_task(dsn: str, *, task_id: str, status: str, seconds: int | None) -> None:
    with psycopg.connect(dsn, autocommit=True) as pg:
        pg.execute(
            "INSERT INTO projects (id, owner_user_id, name) VALUES (%s, 'user_1', %s)",
            (f"proj_{task_id}", f"proj_{task_id}"),
        )
        pg.execute(
            "INSERT INTO generation_batches ("
            " id, project_id, created_by_user_id, idempotency_key, "
            " request_hash, request_snapshot_json"
            ") VALUES (%s, %s, 'user_1', %s, 'hash', '{}')",
            (f"batch_{task_id}", f"proj_{task_id}", f"key_{task_id}"),
        )
        pg.execute(
            "INSERT INTO generation_tasks (id, batch_id, generation_mode, provider, "
            "model, status, actual_output_seconds) VALUES (%s, %s, 'I2V', 'fake_h3', "
            "'MiniMax-H3', %s, %s)",
            (task_id, f"batch_{task_id}", status, seconds),
        )


def _queue_rows(dsn: str) -> list[dict[str, object]]:
    with psycopg.connect(dsn, row_factory=psycopg.rows.dict_row) as pg:
        rows = pg.execute(
            "SELECT service, source_id, reason, state, check_count, resolution "
            "FROM billing_reconciliation_items ORDER BY source_id"
        ).fetchall()
    return [dict(r) for r in rows]


def test_console_queues_video_receipt_without_touching_frozen_credits(reconcile_db: str) -> None:
    from app.admin_billing_reconciliation_routes import router

    _reset(reconcile_db)
    _seed_video_task(
        reconcile_db,
        task_id="verify_video",
        status="SUBMISSION_UNCERTAIN",
        seconds=None,
    )
    _seed_pending_operation(
        reconcile_db,
        operation_id="verify_bill",
        service="video_768p",
        source_id="verify_video",
        reserved=30,
    )
    with psycopg.connect(reconcile_db, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO users (id,username,display_name,role) "
            "VALUES ('verify-admin','verify-admin','财务测试','admin')"
        )
        conn.execute(
            "UPDATE generation_tasks SET provider_task_id='fixture-receipt' WHERE id='verify_video'"
        )
    with pg_transaction() as raw:
        enqueue_stuck_billing_operations(BusinessConnection.postgres(raw))

    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        csrf = password_admin_session(client, "verify-admin").json()["csrf_token"]
        headers = {"X-Admin-CSRF": csrf}
        rows = client.get("/api/control/billing-reconciliation/queue", headers=headers).json()
        item = rows["items"][0]
        assert item["can_verify_generation"] is True
        path = f"/api/control/billing-reconciliation/items/{item['id']}/verify-generation"
        payload = {"confirm": True, "reason": "核对测试回执"}
        first = client.post(
            path, headers={**headers, "Idempotency-Key": "video-verify-1"}, json=payload
        )
        assert first.status_code == 202, first.text
        again = client.post(
            path, headers={**headers, "Idempotency-Key": "video-verify-2"}, json=payload
        )
        assert again.status_code == 202 and again.json() == first.json()
        assert (
            client.get("/api/control/billing-reconciliation/queue", headers=headers).json()[
                "items"
            ][0]["generation_check_status"]
            == "PENDING"
        )

        # 旧版队列可能以其他人的同号预留记录为依据，读写必须同时拒绝。
        with psycopg.connect(reconcile_db) as raw:
            raw.execute("UPDATE billing_reconciliation_items SET owner_user_id='verify-admin'")
        mismatched = client.get(
            "/api/control/billing-reconciliation/queue", headers=headers
        ).json()["items"][0]
        denied = client.post(
            path, headers={**headers, "Idempotency-Key": "video-verify-wrong"}, json=payload
        )
        assert (
            mismatched["can_verify_generation"],
            mismatched["generation_check_status"],
            denied.status_code,
        ) == (False, None, 409)

    with psycopg.connect(reconcile_db) as conn:
        assert conn.execute(
            "SELECT state FROM billing_operations WHERE id='verify_bill'"
        ).fetchone() == ("PENDING",)
        assert conn.execute(
            "SELECT reserved_credits FROM wallets WHERE user_id='user_1'"
        ).fetchone() == (30,)


def test_enqueue_classifies_stuck_reasons(reconcile_db: str) -> None:
    dsn = reconcile_db
    _reset(dsn)
    # 视频成功但缺成片秒数 → SUCCESS_MISSING_DURATION。
    _seed_video_task(dsn, task_id="video_nodur", status="SUCCEEDED", seconds=None)
    _seed_pending_operation(
        dsn, operation_id="op_nodur", service="video_768p", source_id="video_nodur"
    )
    # 口播成功但无交付证据（finalize 冻结分支）→ SUCCESS_EVIDENCE_MISSING。
    with psycopg.connect(dsn, autocommit=True) as pg:
        pg.execute(
            "INSERT INTO person_identities (id, owner_user_id, display_name, "
            "authorization_status, source_quality_status, status, created_by) VALUES "
            "('oral-identity', 'user_1', '口播人物', 'AUTHORIZED', 'PASSED', "
            "'ACTIVE', 'user_1')"
        )
        pg.execute(
            "INSERT INTO assets (id, kind, storage_uri, sha256, size_bytes, "
            "content_type, metadata_json) VALUES ('oral-avatar-src', 'character', "
            "'fake://avatars/src.png', %s, 9, 'image/png', '{}')",
            ("a" * 64,),
        )
        pg.execute(
            "INSERT INTO oral_avatars (id, identity_id, owner_user_id, title, status, "
            "source_kind, source_asset_id) VALUES ('oral-avatar', 'oral-identity', "
            "'user_1', '口播分身', 'READY', 'IMAGE', 'oral-avatar-src')"
        )
        pg.execute(
            "INSERT INTO oral_tasks (id, owner_user_id, identity_id, avatar_id, "
            "mode, title, script_text, status, estimated_cost_fen, idempotency_key, "
            "request_hash, billing_round) "
            "VALUES ('oral_stuck', 'user_1', 'oral-identity', 'oral-avatar', 'TTS', "
            "'卡单口播', '口播词', 'SUCCEEDED', 0, 'ik-oral-stuck', 'rh-oral-stuck', 1)"
        )
    _seed_pending_operation(dsn, operation_id="op_oral", service="oral", source_id="oral_stuck")
    # 源任务不存在（T38 孤儿）→ ORPHAN_SOURCE_MISSING。
    _seed_pending_operation(
        dsn,
        operation_id="op_orphan",
        service="character",
        source_id="task_gone",
        module="image",
    )
    # first_frame 成功但发布事务未收口 → DELIVERY_UNFINALIZED。
    with psycopg.connect(dsn, autocommit=True) as pg:
        pg.execute(
            "INSERT INTO projects (id, owner_user_id, name) VALUES ('proj_ff', 'user_1', 'ff')"
        )
        pg.execute(
            "INSERT INTO first_frame_tasks (id, created_by_user_id, project_id, "
            "idempotency_key, request_hash, request_json, status) "
            "VALUES ('ff_stuck', 'user_1', 'proj_ff', 'ik-ff-stuck', 'rh-ff-stuck', "
            "'{}', 'SUCCEEDED')"
        )
    _seed_pending_operation(
        dsn,
        operation_id="op_ff",
        service="first_frame",
        source_id="ff_stuck",
        module="image",
    )

    with pg_transaction() as raw:
        enqueued = enqueue_stuck_billing_operations(BusinessConnection.postgres(raw), limit=100)
    assert enqueued == 4
    rows = {str(r["source_id"]): r for r in _queue_rows(dsn)}
    assert rows["video_nodur"]["reason"] == "SUCCESS_MISSING_DURATION"
    assert rows["oral_stuck"]["reason"] == "SUCCESS_EVIDENCE_MISSING"
    assert rows["task_gone"]["reason"] == "ORPHAN_SOURCE_MISSING"
    assert rows["ff_stuck"]["reason"] == "DELIVERY_UNFINALIZED"

    # 重扫不重复建条目（部分唯一索引 + 幂等更新）。
    with pg_transaction() as raw:
        again = enqueue_stuck_billing_operations(BusinessConnection.postgres(raw), limit=100)
    assert again == 0
    assert len(_queue_rows(dsn)) == 4


def test_process_auto_settles_once_evidence_lands(reconcile_db: str) -> None:
    dsn = reconcile_db
    _reset(dsn)
    _seed_video_task(dsn, task_id="video_evidence", status="SUCCEEDED", seconds=None)
    _seed_pending_operation(
        dsn, operation_id="op_evidence", service="video_768p", source_id="video_evidence"
    )
    with pg_transaction() as raw:
        enqueue_stuck_billing_operations(BusinessConnection.postgres(raw))
    # 证据未落：不结算、不升级（未到 24h）、只记一次重查。
    with pg_transaction() as raw:
        stats = process_reconciliation_items(BusinessConnection.postgres(raw))
    assert stats["resolved"] == 0
    rows = _queue_rows(dsn)
    assert rows[0]["state"] == "OPEN"
    assert int(rows[0]["check_count"]) == 1
    with psycopg.connect(dsn) as pg:
        state = pg.execute(
            "SELECT state FROM billing_operations WHERE id='op_evidence'"
        ).fetchone()[0]
    assert state == "PENDING"

    # 证据落账（成片秒数回传 + 归档交付证据补齐）后自动收口，且终态只写一次。
    with psycopg.connect(dsn, autocommit=True) as pg:
        pg.execute(
            "INSERT INTO assets (id, kind, storage_uri, sha256, size_bytes, "
            "content_type, metadata_json) VALUES ('asset_video_evidence', 'video', "
            "'fake://videos/evidence.mp4', %s, 9, 'video/mp4', '{}')",
            ("b" * 64,),
        )
        pg.execute(
            "UPDATE generation_tasks SET actual_output_seconds = 20, "
            "archive_status = 'ARCHIVED', result_asset_id = 'asset_video_evidence' "
            "WHERE id='video_evidence'"
        )
    with pg_transaction() as raw:
        stats = process_reconciliation_items(BusinessConnection.postgres(raw))
    assert stats["resolved"] == 1
    rows = _queue_rows(dsn)
    assert rows[0]["state"] == "RESOLVED"
    with psycopg.connect(dsn) as pg:
        op = pg.execute(
            "SELECT state, charged_credits FROM billing_operations WHERE id='op_evidence'"
        ).fetchone()
    assert op[0] == "SUCCEEDED"
    assert int(op[1]) == 20
    # 重放 process 不再产生任何变化（终态只写一次）。
    with pg_transaction() as raw:
        replay = process_reconciliation_items(BusinessConnection.postgres(raw))
    assert replay["resolved"] == 0


def test_escalation_never_releases_and_late_callback_resolves(reconcile_db: str) -> None:
    dsn = reconcile_db
    _reset(dsn)
    # 孤儿预留 + 超过升级时限（created_at 25 小时前）。
    _seed_pending_operation(
        dsn,
        operation_id="op_orphan2",
        service="character",
        source_id="task_gone2",
        age_hours=25.0,
        module="image",
    )
    with pg_transaction() as raw:
        enqueue_stuck_billing_operations(BusinessConnection.postgres(raw))
    with pg_transaction() as raw:
        stats = process_reconciliation_items(BusinessConnection.postgres(raw))
    assert stats["escalated"] == 1
    rows = _queue_rows(dsn)
    assert rows[0]["state"] == "ESCALATED"
    # 升级不动账：预留仍 PENDING，绝不自动退分。
    with psycopg.connect(dsn) as pg:
        state = pg.execute("SELECT state FROM billing_operations WHERE id='op_orphan2'").fetchone()[
            0
        ]
    assert state == "PENDING"
    # 升级条目不再自动 finalize（人工接手边界）。
    with pg_transaction() as raw:
        again = process_reconciliation_items(BusinessConnection.postgres(raw))
    assert again["resolved"] == 0

    # 迟到回调：人工核对后底层计费落终态 → 队列被动对齐收口。
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        finish_operation(conn, operation_id="op_orphan2", units=0, succeeded=False, cancelled=True)
    with pg_transaction() as raw:
        stats = process_reconciliation_items(BusinessConnection.postgres(raw))
    assert stats["resolved"] == 1
    rows = _queue_rows(dsn)
    assert rows[0]["state"] == "RESOLVED"
    assert str(rows[0]["reason"]) == "ORPHAN_SOURCE_MISSING"


def test_manual_resolve_requires_terminal_billing(reconcile_db: str) -> None:
    dsn = reconcile_db
    _reset(dsn)
    _seed_pending_operation(
        dsn,
        operation_id="op_manual",
        service="character",
        source_id="task_gone3",
        age_hours=25.0,
        module="image",
    )
    with pg_transaction() as raw:
        enqueue_stuck_billing_operations(BusinessConnection.postgres(raw))
    with pg_transaction() as raw:
        items = list_reconciliation_items(
            BusinessConnection.postgres(raw), state="OPEN", service=None, limit=10, offset=0
        )
    item_id = str(items["items"][0]["id"])
    # 计费仍 PENDING：一句备注不能把没对清的钱标记解决。
    with pytest.raises(HTTPException) as exc:
        with pg_transaction() as raw:
            resolve_reconciliation_item(
                BusinessConnection.postgres(raw),
                item_id=item_id,
                actor_id="admin_1",
                note="口头确认已处理",
            )
    assert exc.value.status_code == 409

    # 底层收口后人工核对可关闭，并带上最终账务状态。
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        finish_operation(conn, operation_id="op_manual", units=0, succeeded=False)
    with pg_transaction() as raw:
        result = resolve_reconciliation_item(
            BusinessConnection.postgres(raw),
            item_id=item_id,
            actor_id="admin_1",
            note="已按失败核对，预留已释放",
        )
    assert result["state"] == "RESOLVED"
    assert result["billing_state"] == "FAILED"

    # 重复收口拒绝（幂等保护）。
    with pytest.raises(HTTPException) as repeat:
        with pg_transaction() as raw:
            resolve_reconciliation_item(
                BusinessConnection.postgres(raw),
                item_id=item_id,
                actor_id="admin_1",
                note="再来一次",
            )
    assert repeat.value.status_code == 409


def test_next_step_copy_never_promises_refund(reconcile_db: str) -> None:
    # 队列话术红线：升级只触发人工，不承诺退分。
    assert "请走审批" in next_step_for("ESCALATED", "ORPHAN_SOURCE_MISSING")
    assert "自动退" not in next_step_for("ESCALATED", "UNKNOWN_TIMEOUT")
    assert "人工" in next_step_for("ESCALATED", "UNKNOWN_TIMEOUT")


def test_escalated_item_is_not_duplicated_by_rescan(reconcile_db: str) -> None:
    """升级后的条目必须留在冲突目标里：重扫只刷新证据，绝不另建新行。

    生产事故（2026-09-30 起）：旧实现的部分唯一索引只护 OPEN，条目升级成
    ESCALATED 后即脱离保护，扫描每轮为同一卡单重建新行，新行继承计费行的
    created_at 后首轮重查即再升级，46 天放大出两万余条。回归锁：升级后再扫
    依然只有一条，且状态保持 ESCALATED（不复活成 OPEN 重走升级计时）。
    """
    dsn = reconcile_db
    _reset(dsn)
    _seed_pending_operation(
        dsn,
        operation_id="op_dup",
        service="video_768p",
        source_id="video_dup",
        age_hours=25.0,
    )
    _seed_video_task(dsn, task_id="video_dup", status="SUBMISSION_UNCERTAIN", seconds=None)
    with pg_transaction() as raw:
        enqueue_stuck_billing_operations(BusinessConnection.postgres(raw))
    with pg_transaction() as raw:
        stats = process_reconciliation_items(BusinessConnection.postgres(raw))
    assert stats["escalated"] == 1
    rows = _queue_rows(dsn)
    assert len(rows) == 1
    assert rows[0]["state"] == "ESCALATED"

    # 升级后重扫：命中 ESCALATED 冲突目标，原地更新，不新建、不重置状态。
    with pg_transaction() as raw:
        enqueued = enqueue_stuck_billing_operations(BusinessConnection.postgres(raw))
    assert enqueued == 0
    rows = _queue_rows(dsn)
    assert len(rows) == 1
    assert rows[0]["state"] == "ESCALATED"
    assert rows[0]["reason"] == "UNKNOWN_TIMEOUT"

    # 再走一轮重查也不产生第二条。
    with pg_transaction() as raw:
        process_reconciliation_items(BusinessConnection.postgres(raw))
    assert len(_queue_rows(dsn)) == 1


def test_recheck_cap_stops_rechecking(reconcile_db: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """熔断只限 ESCALATED：到限的升级条目退出重查集；OPEN 条目不受影响。"""
    dsn = reconcile_db
    _reset(dsn)
    # 升级条目（25h 前的未知结果）+ 活跃 OPEN 条目（2h 前的成功缺证据）。
    _seed_pending_operation(
        dsn,
        operation_id="op_cap",
        service="video_768p",
        source_id="video_cap",
        age_hours=25.0,
    )
    _seed_video_task(dsn, task_id="video_cap", status="SUBMISSION_UNCERTAIN", seconds=None)
    _seed_pending_operation(
        dsn,
        operation_id="op_open",
        service="video_768p",
        source_id="video_open",
        age_hours=2.0,
    )
    _seed_video_task(dsn, task_id="video_open", status="SUCCEEDED", seconds=None)
    with pg_transaction() as raw:
        enqueue_stuck_billing_operations(BusinessConnection.postgres(raw))
    monkeypatch.setenv("VIDEO_REPLICA_BILLING_RECHECK_MAX_COUNT", "1")
    with pg_transaction() as raw:
        first = process_reconciliation_items(BusinessConnection.postgres(raw))
    assert first["escalated"] == 1
    assert first["rechecked"] == 1
    rows = {str(r["source_id"]): r for r in _queue_rows(dsn)}
    assert rows["video_cap"]["state"] == "ESCALATED"
    assert int(rows["video_cap"]["check_count"]) == 1
    assert rows["video_open"]["state"] == "OPEN"
    assert int(rows["video_open"]["check_count"]) == 1

    # ESCALATED 已到上限 1：第二轮不再选中；OPEN 不看上限，照常重查。
    with pg_transaction() as raw:
        second = process_reconciliation_items(BusinessConnection.postgres(raw))
    assert second["rechecked"] == 1
    assert second["resolved"] == 0
    assert second["escalated"] == 0
    rows = {str(r["source_id"]): r for r in _queue_rows(dsn)}
    assert int(rows["video_cap"]["check_count"]) == 1
    assert int(rows["video_open"]["check_count"]) == 2

    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        conn.execute("UPDATE billing_reconciliation_items SET last_checked_at=now()")
        finish_operation(conn, operation_id="op_cap", units=0, succeeded=False, cancelled=True)
        late = process_reconciliation_items(conn)
    assert late == {"resolved": 1, "escalated": 0, "rechecked": 0}
    rows = {str(r["source_id"]): r for r in _queue_rows(dsn)}
    assert rows["video_cap"]["state"] == "RESOLVED"
    assert rows["video_cap"]["resolution"] == "AUTO_TERMINAL_CANCELLED"
    assert int(rows["video_cap"]["check_count"]) == 1


def test_scoped_billing_orphan_does_not_inherit_video_details(reconcile_db: str) -> None:
    _reset(reconcile_db)
    _seed_video_task(reconcile_db, task_id="same", status="SUCCEEDED", seconds=None)
    _seed_pending_operation(reconcile_db, operation_id="op", service="asr", source_id="same")
    with psycopg.connect(reconcile_db) as raw:
        assert enqueue_stuck_billing_operations(BusinessConnection.postgres(raw)) == 1
        reason, detail = raw.execute(
            "SELECT reason,detail_json::text FROM billing_reconciliation_items "
            "WHERE billing_operation_id='op'"
        ).fetchone()
        assert reason == "ORPHAN_SOURCE_MISSING"
        assert json.loads(detail) == {}


def test_scoped_billing_protected_first_frame_cannot_use_failed_video(reconcile_db: str) -> None:
    _reset(reconcile_db)
    _seed_video_task(reconcile_db, task_id="same", status="FAILED", seconds=None)
    _seed_pending_operation(
        reconcile_db, operation_id="op", service="first_frame", source_id="same"
    )
    with psycopg.connect(reconcile_db) as raw:
        raw.execute("""
            INSERT INTO first_frame_tasks(id,created_by_user_id,project_id,idempotency_key,
                request_hash,request_json,status)
            VALUES ('same','user_1','proj_same','ff','hash','{}','SUBMISSION_UNCERTAIN');
            INSERT INTO replica_pipeline_tasks(id,owner_user_id,project_id,platform,video_id,
                request_hash,status,stage,idempotency_key,next_poll_at,first_frame_task_id,stage_detail)
            VALUES ('pipeline','user_1','proj_same','upload','asset','hash','FIRST_FRAMING',
                'first_frame','receipt',now(),'same','{"totalAuthorization":{}}')
        """)
        conn = BusinessConnection.postgres(raw)
        assert reconcile_operations(conn) == 0
        assert not finalize_pending_operation(
            conn, operation_id="op", service="first_frame", source_id="same"
        )
        assert (
            raw.execute("SELECT state FROM billing_operations WHERE id='op'").fetchone()[0]
            == "PENDING"
        )
        assert raw.execute("SELECT count(*) FROM wallet_transactions").fetchone()[0] == 0


def _cutover_counts(conn: BusinessConnection, stage: str) -> dict[str, int]:
    path = Path(__file__).resolve().parents[2] / f"deploy/postgres/admin-billing-{stage}.sql"
    sql = path.read_text(encoding="utf-8")
    # 在当前测试事务内查看尚未提交的旧账。
    query = sql[sql.index("WITH ") : sql.rindex("ROLLBACK;")]
    return dict(conn.execute(query).fetchall())


def test_media_billing_lookup_does_not_join_rewrite_history(reconcile_db: str) -> None:
    _reset(reconcile_db)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        for service in ("video_768p", "character", "first_frame"):
            assert find_operation(conn, "rw", service=service, user_id="user_1") is None
        assert len(statements) == 3
        assert all("script_rewrite_tasks" not in sql for sql in statements)


def _rewrite_rounds(conn: BusinessConnection, status: str) -> tuple[str, str]:
    conn.execute("INSERT INTO projects(id,owner_user_id,name) VALUES ('p','user_1','P')")
    conn.execute(
        "INSERT INTO script_rewrite_tasks(id,project_id,created_by_user_id,idempotency_key,"
        "request_hash,request_json,status) VALUES ('rw','p','user_1','key','hash','{}',%s)",
        (status,),
    )
    first = accept_operation(conn, user_id="user_1", service="rewrite", source_id="rw", units=1)
    second = accept_operation(
        conn, user_id="user_1", service="rewrite", source_id="rw", units=1, billing_round=2
    )
    return first, second


@pytest.mark.parametrize("status", ["SUCCEEDED", "FAILED", "SUBMISSION_UNCERTAIN"])
def test_ambiguous_rewrite_rounds_stay_frozen(reconcile_db: str, status: str) -> None:
    _reset(reconcile_db)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        _rewrite_rounds(conn, status)
        settled = [reconcile_operations(conn), reconcile_operations(conn)]
        ledger = raw.execute(
            "SELECT billing_round,type,available_delta,reserved_delta FROM wallet_transactions "
            "ORDER BY billing_round,type"
        ).fetchall()
        assert [tuple(row) for row in ledger] == [(1, "RESERVE", -1, 1), (2, "RESERVE", -1, 1)]
        assert settled == [0, 0]
        assert tuple(
            raw.execute("SELECT available_credits,reserved_credits FROM wallets").fetchone()
        ) == (998, 2)


def test_ambiguous_rewrite_lookup_and_direct_finalize(reconcile_db: str) -> None:
    _reset(reconcile_db)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        first, second = _rewrite_rounds(conn, "SUCCEEDED")
        with pytest.raises(RuntimeError, match="Ambiguous rewrite billing operation"):
            _rewrite_operation(conn, "rw")
        for operation in (first, second):
            assert not finalize_pending_operation(
                conn, operation_id=operation, service="rewrite", source_id="rw"
            )


@pytest.mark.parametrize("bound", [False, True])
def test_rewrite_source_lookup_respects_binding(reconcile_db: str, bound: bool) -> None:
    _reset(reconcile_db)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        first, second = _rewrite_rounds(conn, "SUCCEEDED")
        if bound:
            raw.execute(
                "UPDATE script_rewrite_tasks SET billing_operation_id=%s WHERE id='rw'", (first,)
            )
            assert _rewrite_operation(conn, "rw") == first
        assert find_operation(conn, "rw", service="rewrite", user_id="user_1") == (
            first if bound else None
        )
        finish_source(conn, "rw", service="rewrite", user_id="user_1", units=1, succeeded=True)
        assert reconcile_operations(conn) == 0
        assert (
            raw.execute("SELECT state FROM billing_operations WHERE id=%s", (second,)).fetchone()[0]
            == "PENDING"
        )
        assert raw.execute(
            "SELECT count(*) FROM wallet_transactions WHERE type='SETTLE'"
        ).fetchone()[0] == int(bound)


def test_orphan_rewrite_rounds_are_not_settled_by_source(reconcile_db: str) -> None:
    _reset(reconcile_db)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        _rewrite_rounds(conn, "SUCCEEDED")
        raw.execute("DELETE FROM script_rewrite_tasks WHERE id='rw'")
        assert reconcile_operations(conn) == 0
        assert (
            finish_source(conn, "rw", service="rewrite", user_id="user_1", units=1, succeeded=True)
            is None
        )
        assert raw.execute("SELECT count(*) FROM wallet_transactions").fetchone()[0] == 2


@pytest.mark.parametrize(
    ("other_round", "status"),
    [(1, "SUCCEEDED"), (2, "SUCCEEDED"), (2, "SUBMISSION_UNCERTAIN")],
)
def test_rewrite_distinguishes_foreign_first_round_and_admin_retry(
    reconcile_db: str, other_round: int, status: str
) -> None:
    _reset(reconcile_db)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute(
            "INSERT INTO users(id,username,display_name,role) VALUES ('other','other','O','admin')"
        )
        raw.execute(
            "INSERT INTO wallets(user_id,available_credits,reserved_credits) VALUES ('other',100,0)"
        )
        raw.execute("INSERT INTO projects(id,owner_user_id,name) VALUES ('p','user_1','P')")
        raw.execute(
            "INSERT INTO script_rewrite_tasks(id,project_id,created_by_user_id,idempotency_key,"
            "request_hash,request_json,status,attempt,completed_at) VALUES "
            "('rw','p','user_1','key','hash','{}',%s,%s,now()-interval '2 hours')",
            (status, other_round - 1),
        )
        for actor, billing_round in (("user_1", 1), ("other", other_round)):
            accept_operation(
                conn,
                user_id=actor,
                service="rewrite",
                source_id="rw",
                units=1,
                billing_round=billing_round,
            )
        assert _cutover_counts(conn, "preflight")["rewrite_multi_pending_groups"] == 1
        assert _cutover_counts(conn, "postflight")["pending_rewrite_unresolved"] == other_round
        if status == "SUBMISSION_UNCERTAIN":
            outcome = reopen_uncertain_script_rewrite_tasks(
                conn, threshold_minutes=10, max_reopens=2
            )
            assert outcome == {"reopened": 0, "deferred": 1, "exhausted": 0}
        assert reconcile_operations(conn) == int(other_round == 1)
        assert reconcile_operations(conn) == 0
        if other_round == 2:
            with pytest.raises(RuntimeError, match="Ambiguous rewrite billing operation"):
                _rewrite_operation(conn, "rw")
        assert [
            tuple(row)
            for row in raw.execute("SELECT user_id,state FROM billing_operations ORDER BY user_id")
        ] == [("other", "PENDING"), ("user_1", "SUCCEEDED" if other_round == 1 else "PENDING")]
        if other_round == 1:
            assert _cutover_counts(conn, "preflight")["rewrite_multiple_settlements_review"] == 0
            other = raw.execute(
                "SELECT id FROM billing_operations WHERE user_id='other'"
            ).fetchone()
            finish_operation(conn, operation_id=other[0], units=1, succeeded=True)
            assert _cutover_counts(conn, "preflight")["rewrite_multiple_settlements_review"] == 1


@pytest.mark.parametrize("bound", [False, True])
def test_stale_unresolved_sources_queue_only_once(
    reconcile_db: str, bound: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset(reconcile_db)
    _seed_pending_operation(
        reconcile_db, operation_id="missing", service="analysis", source_id="absent"
    )
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        first, second = _rewrite_rounds(conn, "SUCCEEDED")
        if bound:
            raw.execute("UPDATE script_rewrite_tasks SET billing_operation_id=%s", (second,))
        assert enqueue_stuck_billing_operations(conn) == 1
    monkeypatch.setenv("VIDEO_REPLICA_BILLING_STUCK_AFTER_MINUTES", "0")
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        assert enqueue_stuck_billing_operations(conn) == (1 if bound else 2)
        assert enqueue_stuck_billing_operations(conn) == 0
        assert process_reconciliation_items(conn)["resolved"] == 0
        records = raw.execute(
            "SELECT billing_operation_id,reason FROM billing_reconciliation_items"
        )
        assert dict(records.fetchall()) == dict.fromkeys(
            ["missing", first] if bound else ["missing", first, second],
            "SOURCE_OWNERSHIP_UNRESOLVED",
        )
        assert raw.execute("SELECT count(*) FROM wallet_transactions").fetchone()[0] == 2


def test_ambiguous_rewrite_queue_cannot_close(reconcile_db: str) -> None:
    _reset(reconcile_db)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        first, _ = _rewrite_rounds(conn, "SUCCEEDED")
        raw.execute(
            "INSERT INTO billing_reconciliation_items(id,service,source_kind,source_id,"
            "billing_operation_id,owner_user_id,reason) VALUES "
            "('item','rewrite','rewrite','rw',%s,'user_1','SUCCESS_MISSING_DURATION')",
            (first,),
        )
        assert process_reconciliation_items(conn)["resolved"] == 0
        with pytest.raises(HTTPException) as exc:
            resolve_reconciliation_item(conn, item_id="item", actor_id="user_1", note="核对")
        assert exc.value.status_code == 409
        assert exc.value.detail["code"] == "BILLING_RECONCILE_NOT_CLOSEABLE"
        assert (
            raw.execute("SELECT count(*) FROM billing_operations WHERE state='PENDING'").fetchone()[
                0
            ]
            == 2
        )


@pytest.mark.parametrize(
    ("previous_success", "attempt", "settled"), [(False, 1, 1), (False, 0, 0), (True, 1, 0)]
)
def test_rewrite_history_requires_failed_predecessor(
    reconcile_db: str, previous_success: bool, attempt: int, settled: int
) -> None:
    _reset(reconcile_db)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        first, second = _rewrite_rounds(conn, "SUCCEEDED")
        finish_operation(
            conn, operation_id=first, units=int(previous_success), succeeded=previous_success
        )
        raw.execute("UPDATE script_rewrite_tasks SET attempt=%s WHERE id='rw'", (attempt,))
        assert _cutover_counts(conn, "postflight")["pending_rewrite_unresolved"] == 1 - settled
        assert reconcile_operations(conn) == settled
        assert reconcile_operations(conn) == 0
        assert raw.execute(
            "SELECT state FROM billing_operations WHERE id=%s", (second,)
        ).fetchone()[0] == ("SUCCEEDED" if settled else "PENDING")
        assert (
            raw.execute("SELECT count(*) FROM wallet_transactions WHERE type='SETTLE'").fetchone()[
                0
            ]
            == int(previous_success) + settled
        )


def test_rewrite_finalize_failure_preserves_reservation(
    reconcile_db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_after_posting(
        conn: BusinessConnection, *, operation_id: str, units: float, succeeded: bool
    ) -> None:
        finish_operation(conn, operation_id=operation_id, units=units, succeeded=succeeded)
        raise RuntimeError("结算异常")

    _reset(reconcile_db)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        first, _ = _rewrite_rounds(conn, "SUCCEEDED")
        raw.execute("UPDATE script_rewrite_tasks SET billing_operation_id=%s", (first,))
        with monkeypatch.context() as patch:
            patch.setattr("app.usage_billing.finish_operation", fail_after_posting)
            assert reconcile_operations(conn) == 0
        assert tuple(
            raw.execute("SELECT available_credits,reserved_credits FROM wallets").fetchone()
        ) == (998, 2)
        assert raw.execute("SELECT count(*) FROM wallet_transactions").fetchone()[0] == 2
        assert reconcile_operations(conn) == 1
        assert reconcile_operations(conn) == 0


def test_rewrite_ambiguity_does_not_consume_scan_limit(reconcile_db: str) -> None:
    _reset(reconcile_db)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        _rewrite_rounds(conn, "SUCCEEDED")
        raw.execute(
            "INSERT INTO script_rewrite_tasks(id,project_id,created_by_user_id,idempotency_key,"
            "request_hash,request_json,status) VALUES "
            "('other','p','user_1','key2','hash','{}','SUCCEEDED')"
        )
        other = accept_operation(
            conn, user_id="user_1", service="rewrite", source_id="other", units=1
        )
        assert _rewrite_operation(conn, "other") == other
        assert reconcile_operations(conn, limit=1) == 1
        assert (
            raw.execute("SELECT state FROM billing_operations WHERE id=%s", (other,)).fetchone()[0]
            == "SUCCEEDED"
        )
        assert reconcile_operations(conn, limit=1) == 0


@pytest.mark.parametrize("bound", [False, True])
def test_rewrite_reopen_only_releases_bound_round(reconcile_db: str, bound: bool) -> None:
    _reset(reconcile_db)
    with pg_transaction() as raw:
        conn = BusinessConnection.postgres(raw)
        first, second = _rewrite_rounds(conn, "SUBMISSION_UNCERTAIN")
        for operation in (first, second):
            begin_attempt(conn, operation_id=operation, attempt_key="provider")
        raw.execute(
            "UPDATE script_rewrite_tasks SET completed_at=now()-interval '2 hours',"
            "billing_operation_id=%s WHERE id='rw'",
            (second if bound else None,),
        )
        outcome = reopen_uncertain_script_rewrite_tasks(conn, threshold_minutes=10, max_reopens=2)
        assert outcome == {"reopened": int(bound), "deferred": int(not bound), "exhausted": 0}
        states = raw.execute(
            "SELECT state FROM billing_operations ORDER BY billing_round"
        ).fetchall()
        assert [row[0] for row in states] == (
            ["PENDING", "FAILED", "PENDING"] if bound else ["PENDING", "PENDING"]
        )
        releases = raw.execute(
            "SELECT billing_operation_id FROM wallet_transactions WHERE type='RELEASE'"
        ).fetchall()
        assert [row[0] for row in releases] == ([second] if bound else [])
        attempts = raw.execute(
            "SELECT a.state FROM billing_attempts a JOIN billing_operations o "
            "ON a.operation_id=o.id ORDER BY o.billing_round"
        ).fetchall()
        assert [row[0] for row in attempts] == ["PENDING", "UNKNOWN" if bound else "PENDING"]


@pytest.mark.parametrize("state", ["BATCH", "OPEN", "ESCALATED"])
def test_same_number_reconciliation_is_unique_per_operation(reconcile_db: str, state: str) -> None:
    _reset(reconcile_db)
    _seed_pending_operation(reconcile_db, operation_id="first", service="asr", source_id="shared")
    with psycopg.connect(reconcile_db) as raw:
        conn = BusinessConnection.postgres(raw)
        if state != "BATCH":
            assert enqueue_stuck_billing_operations(conn) == 1
            raw.execute("UPDATE billing_reconciliation_items SET state=%s", (state,))
        raw.execute("""
            INSERT INTO users(id, username, display_name, role) VALUES ('other','other','O','user');
            INSERT INTO billing_operations(id,user_id,service,module,source_id,billing_round,
                pricing_snapshot_json,unit,budget_units,reserved_credits,state,created_at)
            SELECT 'second','other',service,module,source_id,billing_round,
                pricing_snapshot_json,unit,budget_units,0,state,created_at
            FROM billing_operations WHERE id='first'
        """)
        raw.commit()
        if state == "BATCH":
            assert enqueue_stuck_billing_operations(conn) == 2
        else:
            with psycopg.connect(reconcile_db) as concurrent:
                concurrent.execute("SELECT id FROM billing_operations WHERE id='first' FOR UPDATE")
                assert enqueue_stuck_billing_operations(conn, limit=1) == 1
        assert enqueue_stuck_billing_operations(conn) == 0
        rows = raw.execute(
            "SELECT billing_operation_id,owner_user_id,state FROM billing_reconciliation_items "
            "ORDER BY billing_operation_id"
        ).fetchall()
        assert [tuple(row) for row in rows] == [
            ("first", "user_1", "OPEN" if state == "BATCH" else state),
            ("second", "other", "OPEN"),
        ]
