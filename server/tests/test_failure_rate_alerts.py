"""失败率告警（方案 P1-5）的真实 PG 泳道套件。

钉住统计口径本身：终局行进分母（客户取消与进行中不算）、窗口按最后状态
变化时间、口播展示码按状态映射（表里没有 error_code 列——P1-3 曾在此
处取列回归）、最小样本与阈值、runbook 分类/建议挂载。7 类任务各插一条
失败行，让 UNION 的每个分支真实执行——这正是历史回归（列不存在）的
防线。端点很薄（AdminReader + pg_transaction），由 TestClient 冒烟钉住。
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

os.environ.setdefault(
    "VIDEO_REPLICA_ADMIN_SESSION_HMAC_KEY",
    "test-key-for-failure-rate-alerts-minimum-48-bytes-long",
)

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pg_test_kit import (
    create_test_database,
    drop_test_database,
    require_pg_or_explicit_skip,
    upgrade_test_database_to_head,
)

from app.admin_auth_routes import AdminActor, get_admin_actor
from app.db_pg import DATABASE_URL_ENV, close_pg_pool
from app.db_portable import BusinessConnection
from app.failure_rate_alerts import (
    FAILURE_RATE_MIN_SAMPLE,
    FAILURE_RATE_THRESHOLD_PERCENT,
    FAILURE_RATE_WINDOW_MINUTES,
    build_failure_rate_report,
)
from app.failure_rate_alerts import router as admin_alerts_router

ALERTS_DB_NAME = "failure_rate_alerts_test"
_NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)

# 统计只读本轮种子涉及的表；CASCADE 负责清掉引用它们的行。alert_settings
# 的单行引用 users（接收人外键），显式列入让清理不依赖 CASCADE 推断。
_RESET_TABLES = (
    "alert_deliveries, audit_logs, character_generation_tasks, character_sheet_tasks, "
    "first_frame_tasks, source_frame_tasks, analysis_tasks, oral_tasks, "
    "oral_avatars, person_identities, character_versions, character_personas, "
    "assets, generation_tasks, generation_batches, replica_pipeline_tasks, projects, "
    "users, alert_settings"
)


def _pg_dsn() -> str:
    return os.environ.get(
        "TEST_POSTGRESQL_URL", "postgresql://testuser:testpass@localhost:5433/customer_v3_test"
    )


@pytest.fixture(scope="module")
def alerts_dsn() -> Iterator[str]:
    require_pg_or_explicit_skip(_pg_dsn())
    dsn = create_test_database(ALERTS_DB_NAME)
    upgrade_test_database_to_head(dsn)
    try:
        yield dsn
    finally:
        drop_test_database(ALERTS_DB_NAME)


@pytest.fixture()
def seeded(alerts_dsn: str) -> str:
    """清库并重建最小依赖（账号、项目、视频批次）。"""
    with psycopg.connect(alerts_dsn, autocommit=True) as conn:
        # append-only 审计触发器拒绝 TRUNCATE；隔离夹具库内按 P1-4 先例
        # 临时关闭触发器再清。
        conn.execute("SET session_replication_role = replica")
        conn.execute(f"TRUNCATE {_RESET_TABLES} CASCADE")
        conn.execute("SET session_replication_role = DEFAULT")
        conn.execute(
            "INSERT INTO users (id, username, display_name, role) VALUES "
            "('u-1', 'u-1', 'Owner', 'user')"
        )
        # 告警接收人候选（设置端点）需要真实的管理员账号：启用中的 admin /
        # auditor 可被选中，停用管理员与普通用户不进候选。
        conn.execute(
            "INSERT INTO users (id, username, display_name, role, is_active) VALUES "
            "('admin_u', 'admin_u', 'Admin', 'admin', 1), "
            "('auditor_u', 'auditor_u', 'Auditor', 'auditor', 1), "
            "('inactive_admin', 'inactive_admin', 'Off Duty', 'admin', 0)"
        )
        # 清理会连坐 alert_settings 单行（接收人外键引用 users）：重建 id=1
        # 行（默认口径与模块常量一致），设置页与报告读的正是它。
        conn.execute("INSERT INTO alert_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING")
        conn.execute("INSERT INTO projects (id, name, owner_user_id) VALUES ('p-1', 'P', 'u-1')")
        # 口播任务对人物与分身有外键：建最小依赖链（owner 与 created_by 同一账号）。
        conn.execute(
            "INSERT INTO person_identities ("
            " id, owner_user_id, display_name, authorization_status,"
            " source_quality_status, status, created_by"
            ") VALUES ('ident-1', 'u-1', '口播人物', 'AUTHORIZED', 'PASSED', 'ACTIVE', 'u-1')"
        )
        # 形象版本链（人物画像 → 版本）：角色视图任务对版本有外键，缺了会
        # ForeignKeyViolation。
        conn.execute(
            "INSERT INTO character_personas (id, identity_id, name) "
            "VALUES ('persona-1', 'ident-1', '张工')"
        )
        conn.execute(
            "INSERT INTO character_versions (id, persona_id, version_number) "
            "VALUES ('version-1', 'persona-1', 1)"
        )
        conn.execute(
            "INSERT INTO oral_avatars ("
            " id, identity_id, owner_user_id, title, status, source_kind, source_asset_id"
            ") VALUES ('avatar-1', 'ident-1', 'u-1', '口播分身', 'READY', 'IMAGE', 'source-1')"
        )
        # 源帧与拆解任务对素材有外键：建最小素材行。
        conn.execute(
            "INSERT INTO assets ("
            " id, project_id, kind, storage_uri, sha256, size_bytes, content_type,"
            " created_by_user_id"
            ") VALUES ('asset-1', 'p-1', 'material_image', 'fake://assets/asset-1.png', %s,"
            " 9, 'image/png', 'u-1')",
            ("a" * 64,),
        )
        conn.execute(
            "INSERT INTO generation_batches ("
            " id, project_id, created_by_user_id, idempotency_key, request_hash,"
            " request_snapshot_json, status"
            ") VALUES ('b-1', 'p-1', 'u-1', 'ik-b1', 'rh-b1', '{}', 'QUEUED')"
        )
    with psycopg.connect(alerts_dsn, autocommit=True) as raw:
        raw.execute(
            "UPDATE oral_avatars SET updated_at='2020-01-01T00:00:00+00:00' WHERE id='avatar-1'"
        )
    return alerts_dsn


def _fresh(minutes_ago: int = 10) -> str:
    return (_NOW - timedelta(minutes=minutes_ago)).isoformat()


def _video_task(
    dsn: str, task_id: str, status: str, *, updated_at: str, error_code: str | None = None
) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO generation_tasks ("
            " id, batch_id, generation_mode, provider, model, status, archive_status,"
            " quality_status, error_code, created_at, updated_at"
            ") VALUES (%s, 'b-1', 'I2V', 'metaso', 'MiniMax-H3', %s, 'PENDING',"
            " 'PENDING', %s, %s, %s)",
            (task_id, status, error_code, updated_at, updated_at),
        )


def _oral_task(
    dsn: str, task_id: str, status: str, *, updated_at: str, error_message: str | None = None
) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO oral_tasks ("
            " id, owner_user_id, identity_id, avatar_id, mode, title, status,"
            " estimated_cost_fen, idempotency_key, error_message, created_at, updated_at"
            ") VALUES (%s, 'u-1', 'ident-1', 'avatar-1', 'TTS', '口播', %s, 100, %s, %s,"
            " %s, %s)",
            (task_id, status, f"ik-{task_id}", error_message, updated_at, updated_at),
        )


def _pipeline_task(
    dsn: str,
    task_id: str,
    status: str,
    *,
    updated_at: str,
    failure_code: str | None = None,
    owner: str = "u-1",
    project: str = "p-1",
) -> None:
    detail = json.dumps({"failureCode": failure_code}) if failure_code is not None else None
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO replica_pipeline_tasks ("
            " id, owner_user_id, project_id, platform, video_id, request_hash, status,"
            " stage, idempotency_key, next_poll_at, stage_detail, created_at, updated_at"
            ") VALUES (%s, %s, %s, 'douyin', %s, 'rh-rp', %s, 'first_frame:failed',"
            " %s, %s, %s::jsonb, %s, %s)",
            (
                task_id,
                owner,
                project,
                f"v-{task_id}",
                status,
                f"ik-{task_id}",
                updated_at,
                detail,
                updated_at,
                updated_at,
            ),
        )


def _all_type_failed_task(dsn: str, record_type: str, *, updated_at: str) -> None:
    """8 类任务各插一条 FAILED：驱动 UNION 的每个分支真实执行。"""
    with psycopg.connect(dsn, autocommit=True) as conn:
        if record_type == "REPLICA_PIPELINE":
            conn.execute(
                "INSERT INTO replica_pipeline_tasks ("
                " id, owner_user_id, project_id, platform, video_id, request_hash, status,"
                " stage, idempotency_key, next_poll_at, stage_detail, created_at, updated_at"
                ") VALUES ('rp-1', 'u-1', 'p-1', 'douyin', 'v-rp', 'rh-rp', 'FAILED',"
                " 'first_frame:failed', 'ik-rp', %s,"
                ' \'{"failureCode": "FIRST_FRAME_OPENING_UNVERIFIED"}\'::jsonb, %s, %s)',
                (updated_at, updated_at, updated_at),
            )
        elif record_type == "FIRST_FRAME_IMAGE":
            conn.execute(
                "INSERT INTO first_frame_tasks ("
                " id, created_by_user_id, project_id, idempotency_key, request_hash,"
                " request_json, status, updated_at"
                ") VALUES ('ff-1', 'u-1', 'p-1', 'ik-ff', 'rh-ff', '{}', 'FAILED', %s)",
                (updated_at,),
            )
        elif record_type == "CHARACTER_SHEET_IMAGE":
            conn.execute(
                "INSERT INTO character_sheet_tasks ("
                " id, created_by_user_id, identity_id, idempotency_key, request_hash,"
                " request_json, operation, source_storage_uri, source_content_type,"
                " source_sha256, source_size_bytes, status, updated_at"
                ") VALUES ('cs-1', 'u-1', 'ident-1', 'ik-cs', 'rh-cs', '{}', 'CREATE',"
                " 'fake://uploads/source.png', 'image/png', %s, 9, 'FAILED', %s)",
                ("f" * 64, updated_at),
            )
        elif record_type == "CHARACTER_VIEW_IMAGE":
            conn.execute(
                "INSERT INTO character_generation_tasks ("
                " id, character_version_id, view_type, provider, model, idempotency_key,"
                " request_hash, candidate_number, status, created_by, updated_at"
                ") VALUES ('cv-1', 'version-1', 'FRONT_FACE', 'fake-image', 'fake-model',"
                " 'ik-cv', 'rh-cv', 1, 'FAILED', 'u-1', %s)",
                (updated_at,),
            )
        elif record_type == "SOURCE_FRAME_PROCESS":
            conn.execute(
                "INSERT INTO source_frame_tasks ("
                " id, project_id, asset_id, created_by_user_id, idempotency_key,"
                " request_hash, request_json, status, created_at, updated_at"
                ") VALUES ('sf-1', 'p-1', 'asset-1', 'u-1', 'ik-sf', 'rh-sf', '{}',"
                " 'FAILED', %s, %s)",
                (updated_at, updated_at),
            )
        elif record_type == "ANALYSIS":
            conn.execute(
                "INSERT INTO analysis_tasks ("
                " id, project_id, asset_id, created_by_user_id, duration_seconds, status,"
                " attempt, error_code, created_at, updated_at"
                ") VALUES ('an-1', 'p-1', 'asset-1', 'u-1', 8, 'FAILED', 1,"
                " 'ANALYSIS_PROVIDER_FAILED', %s, %s)",
                (updated_at, updated_at),
            )
        else:  # pragma: no cover - 测试自身使用错误
            raise AssertionError(f"unsupported record_type {record_type}")


def _report(dsn: str) -> object:
    with psycopg.connect(dsn) as raw:
        return build_failure_rate_report(BusinessConnection.postgres(raw), now=_NOW)


def _group(report: object, record_type: str) -> object:
    groups = getattr(report, "groups")
    return next(group for group in groups if group.record_type == record_type)


def test_video_window_keeps_offsets_and_naive_utc(seeded: str) -> None:
    # 窗口起点为 11:00 UTC。不同写入端的精度、偏移与查询时区不能改变边界。
    samples = [
        "2026-09-29 11:00:00",
        "2026-09-29 11:00:00.001+00",
        "2026-09-29 19:00:00+08",
        "2026-09-29 18:59:59.999999+08",
        "2026-09-29T19:00:00+08:00",
        "2026-09-29T11:00:00Z",
        "2026-09-29 10:59:59.999999",
        "2026-09-29T18:59:59+08",
        "2026-09-29T12:59:59+0200",
    ]
    for i, stamp in enumerate(samples):
        _video_task(seeded, f"edge-{i}", "FAILED", updated_at=stamp)
    with psycopg.connect(seeded) as raw:
        for zone in ("UTC", "Asia/Shanghai", "America/New_York"):
            raw.execute("SELECT set_config('TimeZone',%s,true)", (zone,))
            report = build_failure_rate_report(BusinessConnection.postgres(raw), now=_NOW)
            assert _group(report, "VIDEO").failed == 5


def test_video_batch_keeps_retry_trace_and_status_history(seeded: str) -> None:
    with psycopg.connect(seeded) as raw:
        raw.execute("SET LOCAL app.request_id='queued'")
        raw.execute("""
            INSERT INTO generation_tasks(id,batch_id,provider,model,status,retry_of_task_id)
            VALUES ('original','b-1','demo','demo','FAILED',NULL),
                   ('retry','b-1','demo','demo','RUNNING','original')
        """)
        raw.execute("SET LOCAL app.request_id='again'")
        raw.execute("""
            INSERT INTO generation_tasks(id,batch_id,provider,model,status,retry_of_task_id)
            VALUES ('second','b-1','demo','demo','QUEUED','retry');
            UPDATE generation_tasks SET status='FAILED' WHERE id='retry';
            UPDATE generation_tasks SET status=status WHERE id='retry'
        """)
        assert raw.execute("""
            SELECT task_id,parent_task_id,root_task_id,request_id,enqueue_request_id,batch_id
            FROM task_diagnostic_refs WHERE task_type='VIDEO' AND batch_id='b-1'
              AND task_id IN ('original','retry','second') ORDER BY task_id
        """).fetchall() == [
            ("original", None, "original", "queued", "queued", "b-1"),
            ("retry", "original", "original", "queued", "queued", "b-1"),
            ("second", "retry", "original", "queued", "again", "b-1"),
        ]
        assert raw.execute("""
            SELECT old_status,new_status FROM generation_record_status_events
            WHERE record_type='VIDEO' AND record_id='retry' ORDER BY old_status NULLS FIRST
        """).fetchall() == [(None, "RUNNING"), ("RUNNING", "FAILED")]
        raw.rollback()


def test_report_counts_terminal_rows_in_window(seeded: str) -> None:
    for index in range(8):
        _video_task(seeded, f"v-ok-{index}", "SUCCEEDED", updated_at=_fresh())
    _video_task(seeded, "v-bad-1", "FAILED", updated_at=_fresh(), error_code="PROVIDER_TERMINAL")
    _video_task(seeded, "v-bad-2", "FAILED", updated_at=_fresh(), error_code="PROVIDER_TERMINAL")
    # 进行中与客户取消不进分母。
    _video_task(seeded, "v-running", "RUNNING", updated_at=_fresh())
    _video_task(seeded, "v-cancel", "CANCELLED", updated_at=_fresh())
    # 窗口外（90 分钟前）的失败不计数。
    _video_task(
        seeded,
        "v-stale",
        "FAILED",
        updated_at=_fresh(minutes_ago=FAILURE_RATE_WINDOW_MINUTES + 30),
        error_code="PROVIDER_TERMINAL",
    )

    video = _group(_report(seeded), "VIDEO")
    assert video.total == 10
    assert video.failed == 2
    assert video.failure_rate_percent == 20.0
    assert video.exceeded is False
    assert [error.error_code for error in video.top_errors] == ["PROVIDER_TERMINAL"]
    assert video.top_errors[0].count == 2
    # runbook 挂载：分类/处理人/建议与生成记录同一份词典。
    assert video.top_errors[0].category == "PROVIDER_FAULT"
    assert video.top_errors[0].owner == "OPS"
    assert video.top_errors[0].advice


def test_all_record_types_are_covered(seeded: str) -> None:
    """8 类任务各一条失败：UNION 的每个分支都必须真实执行（列名回归防线）。"""
    for record_type in (
        "FIRST_FRAME_IMAGE",
        "CHARACTER_SHEET_IMAGE",
        "CHARACTER_VIEW_IMAGE",
        "SOURCE_FRAME_PROCESS",
        "ANALYSIS",
        "REPLICA_PIPELINE",
    ):
        _all_type_failed_task(seeded, record_type, updated_at=_fresh())
    _video_task(seeded, "v-1", "FAILED", updated_at=_fresh(), error_code="H3_PROVIDER_FAILED")
    _oral_task(seeded, "o-1", "FAILED", updated_at=_fresh(), error_message="上游拒绝")

    report = _report(seeded)
    assert {group.record_type for group in report.groups} == {
        "VIDEO",
        "ORAL_VIDEO",
        "FIRST_FRAME_IMAGE",
        "CHARACTER_SHEET_IMAGE",
        "CHARACTER_VIEW_IMAGE",
        "SOURCE_FRAME_PROCESS",
        "ANALYSIS",
        "REPLICA_PIPELINE",
    }
    for group in report.groups:
        assert group.total == 1
        assert group.failed == 1
        assert group.failure_rate_percent == 100.0
    pipeline = _group(report, "REPLICA_PIPELINE")
    assert [error.error_code for error in pipeline.top_errors] == ["FIRST_FRAME_OPENING_UNVERIFIED"]
    # 编排失败码已登记处置手册：分类、处理人与建议都可直接展示。
    assert pipeline.top_errors[0].category == "CUSTOMER_ASSET"
    assert pipeline.top_errors[0].owner == "SUPPORT"
    assert pipeline.top_errors[0].advice


def test_pipeline_status_mapping_counts_deliveries_and_skips_cancelled(seeded: str) -> None:
    """编排状态口径：交付与部分交付算成功，失败按 failureCode 计数；取消、过期与
    进行中都不进分母。"""
    _pipeline_task(seeded, "rp-ok", "DELIVERED", updated_at=_fresh())
    _pipeline_task(seeded, "rp-partial", "DELIVERED_PARTIAL", updated_at=_fresh())
    _pipeline_task(
        seeded,
        "rp-bad",
        "FAILED",
        updated_at=_fresh(),
        failure_code="FIRST_FRAME_SUBMISSION_UNCERTAIN",
    )
    _pipeline_task(seeded, "rp-cancel", "CANCELLED", updated_at=_fresh())
    _pipeline_task(seeded, "rp-expired", "EXPIRED", updated_at=_fresh())
    _pipeline_task(seeded, "rp-running", "FIRST_FRAMING", updated_at=_fresh())
    # 在途任务占用唯一的在途名额：排空态的行换个账号（同账号会撞唯一索引）。
    with psycopg.connect(seeded, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO users (id, username, display_name, role) "
            "VALUES ('u-2', 'u-2', 'Other', 'user') ON CONFLICT (id) DO NOTHING"
        )
    _pipeline_task(
        seeded,
        "rp-draining",
        "DRAINING",
        updated_at=_fresh(),
        failure_code="STAGE_FAILED",
        owner="u-2",
        project="p-2",
    )

    group = _group(_report(seeded), "REPLICA_PIPELINE")

    assert group.total == 3
    assert group.failed == 1
    assert group.failure_rate_percent == 33.3
    assert [(error.error_code, error.count) for error in group.top_errors] == [
        ("FIRST_FRAME_SUBMISSION_UNCERTAIN", 1)
    ]
    assert group.top_errors[0].category == "PROVIDER_FAULT"
    assert group.top_errors[0].owner == "OPS"
    assert group.top_errors[0].advice


def test_oral_error_code_maps_from_status(seeded: str) -> None:
    """口播表没有 error_code 列：展示码按状态映射，与记录组装同一口径。"""
    _oral_task(seeded, "o-failed", "FAILED", updated_at=_fresh(), error_message="生成失败")
    _oral_task(
        seeded, "o-uncertain", "SUBMISSION_UNCERTAIN", updated_at=_fresh(), error_message="未知"
    )
    _oral_task(seeded, "o-archive", "ARCHIVE_FAILED", updated_at=_fresh(), error_message="归档失败")
    _oral_task(seeded, "o-ok", "SUCCEEDED", updated_at=_fresh())

    oral = _group(_report(seeded), "ORAL_VIDEO")
    assert oral.total == 4
    assert oral.failed == 3
    codes = {error.error_code for error in oral.top_errors}
    assert codes == {"ORAL_TASK_FAILED", "ORAL_SUBMISSION_UNCERTAIN", "ORAL_ARCHIVE_FAILED"}
    archive_error = next(
        error for error in oral.top_errors if error.error_code == "ORAL_ARCHIVE_FAILED"
    )
    assert archive_error.category == "DEFECT"
    assert archive_error.owner == "OPS"


def test_threshold_respects_min_sample(seeded: str) -> None:
    for index in range(FAILURE_RATE_MIN_SAMPLE - 1):
        _video_task(
            seeded, f"v-{index}", "FAILED", updated_at=_fresh(), error_code="H3_PROVIDER_FAILED"
        )
    # 4/4 全失败仍不触发：样本不足时 100% 只是噪音，不是「突增」。
    report = _report(seeded)
    assert report.alerting is False
    assert _group(report, "VIDEO").exceeded is False

    _video_task(
        seeded,
        f"v-{FAILURE_RATE_MIN_SAMPLE - 1}",
        "FAILED",
        updated_at=_fresh(),
        error_code="H3_PROVIDER_FAILED",
    )
    crossed = _report(seeded)
    video = _group(crossed, "VIDEO")
    assert video.total == FAILURE_RATE_MIN_SAMPLE
    assert video.failure_rate_percent == 100.0
    assert video.exceeded is True
    assert crossed.alerting is True


def test_unknown_and_missing_error_codes_stay_fail_open(seeded: str) -> None:
    _video_task(
        seeded, "v-unknown", "FAILED", updated_at=_fresh(), error_code="NOT_REGISTERED_CODE"
    )
    _video_task(seeded, "v-null", "FAILED", updated_at=_fresh(), error_code=None)

    video = _group(_report(seeded), "VIDEO")
    assert video.failed == 2
    unknown = next(error for error in video.top_errors if error.error_code == "NOT_REGISTERED_CODE")
    assert unknown.category is None and unknown.owner is None and unknown.advice is None
    missing = next(error for error in video.top_errors if error.error_code is None)
    assert missing.count == 1


@pytest.fixture()
def api(seeded: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    close_pg_pool()
    monkeypatch.setenv(DATABASE_URL_ENV, seeded)
    app = FastAPI()
    app.include_router(admin_alerts_router)
    admin_actor = AdminActor(
        user_id="admin_u",
        username="admin_u",
        display_name="Admin",
        role="admin",
        is_super_admin=False,
        auth_method="password",
        session_id="sess-1",
        session_expires_at="2030-01-01T00:00:00Z",
        last_activity_at="2030-01-01T00:00:00Z",
    )
    app.dependency_overrides[get_admin_actor] = lambda: admin_actor
    with TestClient(app) as test_client:
        yield test_client
    close_pg_pool()


def test_route_returns_report_for_admin(api: TestClient, seeded: str) -> None:
    # 路由内部用当前时刻：种子必须落在真实「近 1 小时」里。
    now_fresh = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    _video_task(seeded, "v-route", "FAILED", updated_at=now_fresh, error_code="H3_PROVIDER_FAILED")

    response = api.get("/api/control/alerts/failure-rate")
    assert response.status_code == 200
    body = response.json()
    assert body["window_minutes"] == FAILURE_RATE_WINDOW_MINUTES
    assert body["threshold_percent"] == 30.0
    assert body["min_sample_size"] == FAILURE_RATE_MIN_SAMPLE
    assert body["recipient_user_id"] is None
    assert body["recipient_display_name"] is None
    assert body["alerting"] is False  # 1/1 样本不足
    assert body["groups"][0]["record_type"] == "VIDEO"
    assert body["groups"][0]["failed"] == 1
    assert body["groups"][0]["top_errors"][0]["error_code"] == "H3_PROVIDER_FAILED"


# ---------------------------------------------------------------------------
# 通知与告警设置（P2-4）：接收人与失败率口径的读写
# ---------------------------------------------------------------------------

_SETTINGS_PATH = "/api/control/settings/alerts"
_CANDIDATES_PATH = "/api/control/settings/alerts/recipient-candidates"
_IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"
_REPLAY_HEADER = "X-Idempotent-Replay"


def _put_settings(api: TestClient, *, key: str | None = None, **overrides: object) -> object:
    body: dict[str, object] = {
        "confirm": True,
        "reason": "调整告警口径",
        "recipient_user_id": None,
        "failure_rate_window_minutes": FAILURE_RATE_WINDOW_MINUTES,
        "failure_rate_threshold_percent": FAILURE_RATE_THRESHOLD_PERCENT,
        "failure_rate_min_sample": FAILURE_RATE_MIN_SAMPLE,
    }
    body.update(overrides)
    return api.put(
        _SETTINGS_PATH,
        headers={_IDEMPOTENCY_KEY_HEADER: key if key is not None else f"key-{uuid.uuid4()}"},
        json=body,
    )


def test_settings_route_returns_defaults(api: TestClient) -> None:
    response = api.get(_SETTINGS_PATH)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["recipient_user_id"] is None
    assert body["recipient_display_name"] is None
    assert body["failure_rate_window_minutes"] == FAILURE_RATE_WINDOW_MINUTES
    assert body["failure_rate_threshold_percent"] == FAILURE_RATE_THRESHOLD_PERCENT
    assert body["failure_rate_min_sample"] == FAILURE_RATE_MIN_SAMPLE
    assert body["updated_at"]  # 迁移默认 clock_timestamp 写入


def test_update_settings_round_trip_and_report_reflects(api: TestClient, seeded: str) -> None:
    # 90 分钟前的失败：默认 60 分钟窗口外；窗口改 120 后计入。
    _video_task(
        seeded,
        "v-old",
        "FAILED",
        updated_at=(datetime.now(UTC) - timedelta(minutes=90)).isoformat(),
        error_code="H3_PROVIDER_FAILED",
    )
    for index in range(2):
        _video_task(
            seeded,
            f"v-new-{index}",
            "FAILED",
            updated_at=(datetime.now(UTC) - timedelta(minutes=2)).isoformat(),
            error_code="H3_PROVIDER_FAILED",
        )

    before = api.get("/api/control/alerts/failure-rate").json()
    assert before["alerting"] is False  # 2/2 样本不足

    updated = _put_settings(
        api,
        recipient_user_id="auditor_u",
        failure_rate_window_minutes=120,
        failure_rate_threshold_percent=50.0,
        failure_rate_min_sample=2,
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["recipient_user_id"] == "auditor_u"
    assert body["recipient_display_name"] == "Auditor"
    assert body["failure_rate_window_minutes"] == 120
    assert body["failure_rate_threshold_percent"] == 50.0
    assert body["failure_rate_min_sample"] == 2

    # 报告立即反映新口径：120 分钟窗口把 90 分钟前的失败计入 → 3/3 ≥ 50%。
    after = api.get("/api/control/alerts/failure-rate").json()
    assert after["window_minutes"] == 120
    assert after["threshold_percent"] == 50.0
    assert after["min_sample_size"] == 2
    assert after["recipient_user_id"] == "auditor_u"
    assert after["recipient_display_name"] == "Auditor"
    assert after["total"] == 3
    assert after["alerting"] is True

    # 设置页与报告读同一行：GET 回读一致。
    round_trip = api.get(_SETTINGS_PATH).json()
    assert round_trip["recipient_user_id"] == "auditor_u"
    assert round_trip["failure_rate_window_minutes"] == 120


def test_update_settings_validates_recipient(api: TestClient) -> None:
    ghost = _put_settings(api, recipient_user_id="ghost")
    assert ghost.status_code == 400
    assert ghost.json()["detail"]["code"] == "ALERT_SETTINGS_VALIDATION_FAILED"

    # 普通用户不是管理端账号；停用的管理员也不能接告警。
    assert _put_settings(api, recipient_user_id="u-1").status_code == 400
    assert _put_settings(api, recipient_user_id="inactive_admin").status_code == 400

    # 显式清空是合法状态；空串等价清空。
    assert _put_settings(api, recipient_user_id="admin_u").status_code == 200
    cleared = _put_settings(api, recipient_user_id=None)
    assert cleared.status_code == 200
    assert cleared.json()["recipient_user_id"] is None
    assert _put_settings(api, recipient_user_id="admin_u").status_code == 200
    blank = _put_settings(api, recipient_user_id="   ")
    assert blank.status_code == 200
    assert blank.json()["recipient_user_id"] is None


def test_update_settings_requires_write_contract(api: TestClient) -> None:
    no_key = _put_settings(api, key="")
    assert no_key.status_code == 400
    assert no_key.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    no_confirm = _put_settings(api, confirm=False)
    assert no_confirm.status_code == 400
    assert no_confirm.json()["detail"]["code"] == "CONFIRMATION_REQUIRED"

    no_reason = _put_settings(api, reason="   ")
    assert no_reason.status_code == 400
    assert no_reason.json()["detail"]["code"] == "REASON_REQUIRED"


def test_update_settings_replay_and_conflict(api: TestClient) -> None:
    key = f"key-{uuid.uuid4()}"
    first = _put_settings(api, key=key, failure_rate_threshold_percent=45.0)
    assert first.status_code == 200, first.text

    replayed = _put_settings(api, key=key, failure_rate_threshold_percent=45.0)
    assert replayed.status_code == 200
    assert replayed.headers.get(_REPLAY_HEADER) == "true"
    assert replayed.json()["failure_rate_threshold_percent"] == 45.0

    conflict = _put_settings(api, key=key, failure_rate_threshold_percent=55.0)
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "IDEMPOTENCY_CONFLICT"


def test_update_settings_validates_ranges(api: TestClient) -> None:
    assert _put_settings(api, failure_rate_window_minutes=0).status_code == 422
    assert _put_settings(api, failure_rate_window_minutes=10081).status_code == 422
    assert _put_settings(api, failure_rate_threshold_percent=101).status_code == 422
    assert _put_settings(api, failure_rate_threshold_percent=-1).status_code == 422
    assert _put_settings(api, failure_rate_min_sample=0).status_code == 422


def test_update_settings_is_audited(api: TestClient, seeded: str) -> None:
    assert (
        _put_settings(
            api,
            recipient_user_id="auditor_u",
            failure_rate_threshold_percent=25.0,
            reason="把阈值收紧到 25%",
        ).status_code
        == 200
    )
    with psycopg.connect(seeded) as conn:
        row = conn.execute(
            "SELECT actor_user_id, entity_type, entity_id, metadata_json FROM audit_logs "
            "WHERE action = 'alerts.settings.update'"
        ).fetchone()
    assert row is not None
    assert row[0] == "admin_u"
    assert row[1] == "alert_settings"
    assert row[2] == "1"
    metadata = json.loads(row[3])
    assert metadata["reason"] == "把阈值收紧到 25%"
    assert metadata["old"]["failure_rate_threshold_percent"] == 30.0
    assert metadata["new"]["failure_rate_threshold_percent"] == 25.0
    assert metadata["new"]["recipient_user_id"] == "auditor_u"


def test_recipient_candidates_list_active_managers(api: TestClient) -> None:
    response = api.get(_CANDIDATES_PATH)
    assert response.status_code == 200
    items = response.json()["items"]
    assert [item["user_id"] for item in items] == ["admin_u", "auditor_u"]
    by_id = {item["user_id"]: item for item in items}
    assert by_id["admin_u"]["display_name"] == "Admin"
    assert by_id["auditor_u"]["role"] == "auditor"
    assert "inactive_admin" not in by_id
    assert "u-1" not in by_id


# ---------------------------------------------------------------------------
# 告警总览（方案 P2）：失败率 / 成本未配置 / 对账异常 / 高敏审计四合一
# ---------------------------------------------------------------------------


def test_alerts_overview_lists_all_four_sources(api: TestClient, seeded: str) -> None:
    """构造四类信号各一条，总览按 severity 给出四条告警。"""
    import psycopg as _psycopg

    from app.admin_audit_routes import SENSITIVE_EVENTS

    with _psycopg.connect(seeded, autocommit=True) as raw:
        # 高敏审计：一次密钥明文查看（SENSITIVE_EVENTS 内的动作）。
        raw.execute(
            "INSERT INTO audit_logs (id, actor_user_id, action, entity_type, entity_id, "
            "metadata_json) VALUES (%s, 'admin_u', %s, 'provider_settings', 'svc', '{}')",
            (str(uuid.uuid4()), sorted(SENSITIVE_EVENTS)[0]),
        )
        # 对账异常：钱包与流水分桶不齐（钱包有余额、账本无流水）。
        raw.execute(
            "INSERT INTO users (id, username, display_name, role, is_active) "
            "VALUES ('overview-user', 'overview-user', '总览客户', 'customer', 1) "
            "ON CONFLICT (id) DO NOTHING"
        )
        raw.execute(
            "INSERT INTO wallets (user_id, available_credits, reserved_credits) "
            "VALUES ('overview-user', 5, 0) ON CONFLICT DO NOTHING"
        )
    try:
        response = api.get("/api/control/alerts/overview")
        assert response.status_code == 200, response.text
        body = response.json()
        keys = {item["key"] for item in body["items"]}
        # 未配置成本单价：迁移库默认没配任何 tariff → 必然告警。
        assert "unconfigured_rates" in keys
        assert "reconciliation" in keys
        assert "sensitive_events" in keys
        # 失败率：夹具没有窗口内失败样本，不在告警之列（不冒充）。
        assert "failure_rate" not in keys
        for item in body["items"]:
            assert item["severity"] in {"danger", "warn"}
            assert item["count"] >= 1
            assert item["headline"]
        assert body["recipient_display_name"] is None
    finally:
        with _psycopg.connect(seeded, autocommit=True) as raw:
            raw.execute("DELETE FROM wallets WHERE user_id = 'overview-user'")


def test_provider_balance_error_becomes_danger_alert(api: TestClient, seeded: str) -> None:
    """上游视频服务返回余额不足时立即告警：12-01 的 402 持续 7 小时无人知晓，
    失败率窗口凑样本太慢，这类错误必须一条就报。"""
    import uuid

    import psycopg as _psycopg

    with _psycopg.connect(seeded, autocommit=True) as raw:
        before = api.get("/api/control/alerts/overview").json()
        assert "provider_balance_error" not in {item["key"] for item in before["items"]}
        raw.execute(
            "INSERT INTO external_call_logs "
            "(id, provider, endpoint_name, outcome, task_type, response_body) "
            "VALUES (%s, 'h3', 'video/generate', 'PROVIDER_ERROR', 'VIDEO', %s)",
            (
                str(uuid.uuid4()),
                '{"error":{"code":"insufficient_balance_error","message":"402"}}',
            ),
        )

    overview = api.get("/api/control/alerts/overview")
    assert overview.status_code == 200, overview.text
    items = {item["key"]: item for item in overview.json()["items"]}
    assert "provider_balance_error" in items
    item = items["provider_balance_error"]
    assert item["severity"] == "danger"
    assert item["count"] == 1
    assert "余额不足" in item["headline"]


def test_provider_balance_error_policy_defaults_to_an_hour_and_fixed_count() -> None:
    """余额不足按「窗口内出现过几次」统计：充值后不再新增错误，告警应在一小时内
    自行消退，而不是沿用 24 小时默认窗口、被每小时一封的摘要持续重发一天。
    这类错误出现一次就该报，数量阈值固定为 1。"""
    from pydantic import ValidationError

    from app.alert_policy import NotificationPolicy, policy_for

    assert policy_for("provider_balance_error", []).window_minutes == 60
    explicit = NotificationPolicy(key="provider_balance_error", window_minutes=30)
    assert explicit.window_minutes == 30
    with pytest.raises(ValidationError):
        NotificationPolicy(key="provider_balance_error", threshold_count=5)
    # 其余类别的默认窗口不受影响。
    assert policy_for("failure_rate", []).window_minutes == 1440


def test_alert_settings_accept_one_policy_per_category(api: TestClient) -> None:
    """告警已有九类：策略列表上限若停在 8，管理端补上第九行就会 422。"""
    saved = _put_settings(
        api,
        notification_policies=[
            {"key": key, "threshold_count": 1}
            for key in (
                "failure_rate",
                "unconfigured_rates",
                "reconciliation",
                "sensitive_events",
                "collection_budget",
                "provider_balance_error",
                "uncertain_generation_review",
                "first_frame_quality_rejection",
                "first_frame_choice_pending",
            )
        ],
    )
    assert saved.status_code == 200, saved.text
    assert "uncertain_generation_review" in saved.text
    assert "first_frame_choice_pending" in saved.text


def test_unknown_alert_policy_keys_do_not_break_loading() -> None:
    """更新的版本写入、本版本不认识的告警类别：加载时跳过。整体校验失败会让告警
    配置读不出来，回滚旧版本时整页告警随之失效（评审 F11）。"""

    class Conn:
        def execute(self, _sql: str) -> Conn:
            return self

        def fetchone(self) -> tuple[str, str]:
            return (
                json.dumps(
                    [
                        {"key": "failure_rate", "threshold_count": 1},
                        {"key": "some_future_alert", "threshold_count": 3},
                        {"key": "provider_balance_error", "threshold_count": 1},
                    ]
                ),
                "[]",
            )

    from app.alert_policy import load_alert_rules

    policies, rules = load_alert_rules(Conn())  # type: ignore[arg-type]
    assert [policy.key for policy in policies] == ["failure_rate", "provider_balance_error"]
    assert rules == []


def test_first_frame_alert_policies_have_sensible_defaults() -> None:
    """首帧结构性否决偶尔一张是模型波动，默认凑 4 张才报、窗口一天；等客户选图
    超时一条就要人跟，数量阈值固定为 1。"""
    from pydantic import ValidationError

    from app.alert_policy import NotificationPolicy, policy_for

    quality = policy_for("first_frame_quality_rejection", [])
    assert (quality.threshold_count, quality.window_minutes) == (4, 1440)
    assert (
        NotificationPolicy(key="first_frame_quality_rejection", threshold_count=9).threshold_count
        == 9
    )
    pending = policy_for("first_frame_choice_pending", [])
    assert (pending.threshold_count, pending.window_minutes) == (1, 1440)
    with pytest.raises(ValidationError):
        NotificationPolicy(key="first_frame_choice_pending", threshold_count=2)


def test_stale_uncertain_generation_review_becomes_danger_alert(
    api: TestClient, seeded: str
) -> None:
    """成片待核对超过时限在总览标红；刚进入待核对的不算，非该原因的待核对不算。"""
    old_since = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    fresh_since = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    with psycopg.connect(seeded, autocommit=True) as raw:
        for task_id, owner, project, code, since in (
            ("rp-stale", "u-1", "p-1", "SUBMISSION_UNCERTAIN", old_since),
            ("rp-fresh", "u-2", "p-2", "SUBMISSION_UNCERTAIN", fresh_since),
            ("rp-missing-batch", "u-3", "p-3", "GENERATION_BATCH_MISSING", old_since),
        ):
            raw.execute(
                "INSERT INTO users (id, username, display_name, role) "
                "VALUES (%s, %s, %s, 'customer') ON CONFLICT (id) DO NOTHING",
                (owner, owner, owner),
            )
            raw.execute(
                "INSERT INTO replica_pipeline_tasks ("
                " id, owner_user_id, project_id, platform, video_id, request_hash, status,"
                " stage, idempotency_key, next_poll_at, stage_detail, created_at, updated_at"
                ") VALUES (%s, %s, %s, 'douyin', %s, 'rh-rp', 'NEEDS_REVIEW', 'generate',"
                " %s, now(), %s::jsonb, now(), now())",
                (
                    task_id,
                    owner,
                    project,
                    f"v-{task_id}",
                    f"ik-{task_id}",
                    json.dumps({"generationReviewCode": code, "generationReviewSince": since}),
                ),
            )

    response = api.get("/api/control/alerts/overview")

    assert response.status_code == 200, response.text
    items = {item["key"]: item for item in response.json()["items"]}
    assert "uncertain_generation_review" in items
    item = items["uncertain_generation_review"]
    assert item["severity"] == "danger"
    assert item["count"] == 1
    assert "待核对" in item["headline"]
    assert "放弃入口" in item["detail"]


def test_oral_provider_credit_code_becomes_balance_alert(api: TestClient, seeded: str) -> None:
    """2026-12-30：口播线连续 5 条因服务商业务码「积分不足」失败，响应里没有
    insufficient_balance 字样，只认措辞的余额告警一条都没报。"""
    import uuid

    import psycopg as _psycopg

    with _psycopg.connect(seeded, autocommit=True) as raw:
        raw.execute(
            "INSERT INTO external_call_logs "
            "(id, provider, endpoint_name, outcome, task_type, provider_error_code, "
            " provider_message, response_body) "
            "VALUES (%s, 'hifly', 'oral/video', 'PROVIDER_ERROR', 'ORAL_VIDEO', '1002', %s, %s)",
            (
                str(uuid.uuid4()),
                "积分不足，请充值",
                '{"code":1002,"message":"积分不足，请充值"}',
            ),
        )

    response = api.get("/api/control/alerts/overview")

    assert response.status_code == 200, response.text
    items = {item["key"]: item for item in response.json()["items"]}
    item = items["provider_balance_error"]
    assert item["severity"] == "danger"
    assert item["count"] == 1
    # 说清是哪项服务，但不出现数据源供应商名称与原话。
    assert item["headline"] == "数字人口播服务余额不足，已出现付费调用被拒"
    assert "hifly" not in response.text
    assert "请充值，" not in item["detail"]


@pytest.mark.parametrize(
    "credit_code",
    ["1002", " 1002 ", "\t1002\n", "001002", "+1002"],
    ids=["plain", "padded", "tab-padded", "leading-zeros", "plus-sign"],
)
def test_oral_provider_credit_code_alone_is_enough_for_balance_alert(
    api: TestClient, seeded: str, credit_code: str
) -> None:
    """只靠已登记的业务码命中：响应与文案都不含「余额/积分」字样时也要报（评审 R2-08，
    此前的用例同时写了业务码与原话，删掉业务码匹配也照样通过）。业务码按落库原文比对，
    首尾带空白（含制表符、换行）、前导 0、正号同样算——调用日志原样落库，业务层解析
    才去空白转整数（评审 R5-06 / R6-06）。"""
    import uuid

    import psycopg as _psycopg

    with _psycopg.connect(seeded, autocommit=True) as raw:
        raw.execute(
            "INSERT INTO external_call_logs "
            "(id, provider, endpoint_name, outcome, task_type, provider_error_code, "
            " provider_message, response_body) "
            "VALUES (%s, 'hifly', 'oral/video', 'PROVIDER_ERROR', 'ORAL_VIDEO', %s, %s, %s)",
            (str(uuid.uuid4()), credit_code, "请求被拒绝", '{"code":" 1002 "}'),
        )

    items = {item["key"]: item for item in api.get("/api/control/alerts/overview").json()["items"]}
    assert (
        items["provider_balance_error"]["headline"] == "数字人口播服务余额不足，已出现付费调用被拒"
    )


def test_other_providers_credit_code_alone_is_not_a_balance_alert(
    api: TestClient, seeded: str
) -> None:
    """已登记的业务码只对登记的那家服务生效：别家回同样的码、响应里也没有余额文案，
    不能当余额不足报（评审 R6-06 的反例）。"""
    import uuid

    import psycopg as _psycopg

    with _psycopg.connect(seeded, autocommit=True) as raw:
        raw.execute(
            "INSERT INTO external_call_logs "
            "(id, provider, endpoint_name, outcome, task_type, provider_error_code, "
            " provider_message, response_body, http_status) "
            "VALUES (%s, 'apilio', 'image/edit', 'PROVIDER_ERROR', 'IMAGE_EDIT', '001002', "
            "%s, %s, 200)",
            (str(uuid.uuid4()), "请求被拒绝", '{"code":"001002"}'),
        )

    items = {item["key"]: item for item in api.get("/api/control/alerts/overview").json()["items"]}
    assert "provider_balance_error" not in items


def test_saving_alert_settings_keeps_policies_unknown_to_this_version(
    api: TestClient, seeded: str
) -> None:
    """更新的版本写入了本版本不认识的告警类别：读取接口不返回它，但值守在当前版本
    保存任意设置后它必须还在库里——策略数组整体覆盖，不带回就等于删掉（评审 R2-07）。"""
    import psycopg as _psycopg

    future = {
        "key": "some_future_alert",
        "enabled": False,
        "threshold_count": 3,
        "window_minutes": 60,
        "channel": "email",
        "recipient_user_id": "oncall",
    }
    with _psycopg.connect(seeded, autocommit=True) as raw:
        original = raw.execute(
            "SELECT notification_policies_json FROM alert_settings WHERE id = 1"
        ).fetchone()[0]
        raw.execute(
            "UPDATE alert_settings SET notification_policies_json = %s::jsonb WHERE id = 1",
            (json.dumps([{"key": "failure_rate", "threshold_count": 1}, future]),),
        )
    try:
        keys = [item["key"] for item in api.get(_SETTINGS_PATH).json()["notification_policies"]]
        assert keys == ["failure_rate"]

        saved = _put_settings(
            api,
            notification_policies=[
                {"key": "failure_rate", "threshold_count": 1},
                {"key": "provider_balance_error", "threshold_count": 1},
            ],
        )
        assert saved.status_code == 200, saved.text

        with _psycopg.connect(seeded, autocommit=True) as raw:
            stored = raw.execute(
                "SELECT notification_policies_json FROM alert_settings WHERE id = 1"
            ).fetchone()[0]
        by_key = {item["key"]: item for item in stored}
        assert by_key["some_future_alert"] == future
        assert by_key["provider_balance_error"]["threshold_count"] == 1
    finally:
        # 接口保存会带回不认识的条目，恢复原状只能直接写库。
        with _psycopg.connect(seeded, autocommit=True) as raw:
            raw.execute(
                "UPDATE alert_settings SET notification_policies_json = %s::jsonb WHERE id = 1",
                (json.dumps(original),),
            )


def test_balance_error_detected_by_http_status_or_plain_message(
    api: TestClient, seeded: str
) -> None:
    """HTTP 402 与「余额不足」原话都算：不能只认某一家响应体的字段名。"""
    import uuid

    import psycopg as _psycopg

    with _psycopg.connect(seeded, autocommit=True) as raw:
        for task_type, http_status, message in (
            ("VIDEO", 402, None),
            ("FIRST_FRAME_IMAGE", None, "账户余额不足"),
        ):
            raw.execute(
                "INSERT INTO external_call_logs "
                "(id, provider, endpoint_name, outcome, task_type, http_status, provider_message) "
                "VALUES (%s, 'x', 'x', 'PROVIDER_ERROR', %s, %s, %s)",
                (str(uuid.uuid4()), task_type, http_status, message),
            )

    items = {item["key"]: item for item in api.get("/api/control/alerts/overview").json()["items"]}
    item = items["provider_balance_error"]
    assert item["count"] == 2
    assert item["headline"].startswith("2 项服务（")
    assert "视频生成服务 1 次" in item["detail"]
    assert "首帧图像服务 1 次" in item["detail"]


def test_balance_alert_never_echoes_unknown_task_type(
    api: TestClient, seeded: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """认不出的任务类型用固定名称，响应与告警邮件里都不回显原标识：调用方给内部
    存储、充值渠道写的外部调用自带供应商标识，拼进文案就违反中性化红线（评审 F05）。
    多个认不出的类型归并成一项，不把同一名称报成多项。"""
    import psycopg as _psycopg

    sent: list[dict[str, object]] = []

    class _StubSender:
        def send_alert_digest(self, **kwargs: object) -> None:
            sent.append(dict(kwargs))

        def send_code(self, **kwargs: object) -> None: ...

        def send_password_reset_notice(self, **kwargs: object) -> None: ...

        def check_template(self) -> None: ...

    with _psycopg.connect(seeded, autocommit=True) as raw:
        raw.execute(
            "INSERT INTO users (id, username, display_name, role, is_active, "
            "email, email_verified_at) "
            "VALUES ('alert-recipient', 'alert-recipient', '值班接收人', 'admin', 1, "
            "'oncall@example.com', clock_timestamp()) ON CONFLICT (id) DO NOTHING"
        )
        raw.execute(
            """
            INSERT INTO alert_settings
                (id, recipient_user_id, failure_rate_window_minutes,
                 failure_rate_threshold_percent, failure_rate_min_sample,
                 updated_by_user_id, updated_at)
            VALUES (1, 'alert-recipient', 60, 30, 5, 'alert-recipient',
                    clock_timestamp())
            ON CONFLICT (id) DO UPDATE SET recipient_user_id = 'alert-recipient'
            """
        )
        raw.execute("DELETE FROM alert_deliveries")
        for task_type, http_status, message in (
            ("PAN123", 402, None),
            ("SOME_VENDOR_X", 402, None),
            ("another_vendor", None, "账户余额不足"),
            (None, None, "积分不足"),
        ):
            raw.execute(
                "INSERT INTO external_call_logs "
                "(id, provider, endpoint_name, outcome, task_type, http_status, provider_message) "
                "VALUES (%s, 'x', 'x', 'PROVIDER_ERROR', %s, %s, %s)",
                (str(uuid.uuid4()), task_type, http_status, message),
            )
    monkeypatch.setattr(
        "app.email_delivery.email_sender_from_settings", lambda conn: _StubSender(), raising=False
    )
    try:
        response = api.get("/api/control/alerts/overview?notify=1")
        assert response.status_code == 200, response.text
        items = {item["key"]: item for item in response.json()["items"]}
        item = items["provider_balance_error"]
        assert item["count"] == 4
        assert item["headline"] == "2 项服务（外部服务、素材存储服务）余额不足，已出现付费调用被拒"
        assert "（外部服务 3 次、素材存储服务 1 次）" in item["detail"]
        assert item["detail"].endswith("请尽快为对应服务账户充值。")

        assert len(sent) == 1
        digest = str(sent[0]["items"])
        assert "外部服务 3 次" in digest
        assert "素材存储服务" in digest
        for leaked in ("SOME_VENDOR_X", "another_vendor", "PAN123", "未记录类型"):
            assert leaked not in response.text
            assert leaked not in digest
    finally:
        with _psycopg.connect(seeded, autocommit=True) as raw:
            raw.execute("DELETE FROM alert_deliveries")
            raw.execute("DELETE FROM alert_settings")
            raw.execute("DELETE FROM users WHERE id = 'alert-recipient'")


@pytest.mark.parametrize(
    "task_type,http_status,message",
    [
        ("VIDEO", None, "insufficient permissions for this model"),
        ("VIDEO", None, "Insufficient audio duration: at least 2 seconds"),
        ("FIRST_FRAME_IMAGE", 403, "insufficient scope"),
        ("ANALYSIS", 500, "queue temporarily exhausted, retry later"),
    ],
)
def test_non_payment_failures_do_not_raise_balance_alert(
    api: TestClient, seeded: str, task_type: str, http_status: int | None, message: str
) -> None:
    """「insufficient」单独出现不算余额不足：权限不足、素材时长不足、配额临时耗尽
    都不是资金问题，误报高危余额告警会把值守引去充值（评审 F10）。"""
    import psycopg as _psycopg

    with _psycopg.connect(seeded, autocommit=True) as raw:
        raw.execute(
            "INSERT INTO external_call_logs "
            "(id, provider, endpoint_name, outcome, task_type, http_status, provider_message) "
            "VALUES (%s, 'x', 'x', 'PROVIDER_ERROR', %s, %s, %s)",
            (str(uuid.uuid4()), task_type, http_status, message),
        )

    items = {item["key"] for item in api.get("/api/control/alerts/overview").json()["items"]}
    assert "provider_balance_error" not in items


@pytest.mark.parametrize(
    "http_status,message",
    [
        (402, None),
        (None, "Insufficient credits for this request"),
        (None, "account out of balance"),
        (None, "insufficient-fund: please top up"),
    ],
)
def test_balance_error_wording_variants_raise_alert(
    api: TestClient, seeded: str, http_status: int | None, message: str | None
) -> None:
    import psycopg as _psycopg

    with _psycopg.connect(seeded, autocommit=True) as raw:
        raw.execute(
            "INSERT INTO external_call_logs "
            "(id, provider, endpoint_name, outcome, task_type, http_status, provider_message) "
            "VALUES (%s, 'x', 'x', 'PROVIDER_ERROR', 'VIDEO', %s, %s)",
            (str(uuid.uuid4()), http_status, message),
        )

    items = {item["key"]: item for item in api.get("/api/control/alerts/overview").json()["items"]}
    assert items["provider_balance_error"]["count"] == 1
    assert items["provider_balance_error"]["headline"] == "视频生成服务余额不足，已出现付费调用被拒"


def _seed_pipeline_first_frame(
    dsn: str,
    quality: dict[str, object] | None,
    *,
    key_prefix: str,
    payload_text: str | None = None,
) -> None:
    """一张出图成功的首帧：流水线的幂等键以 pipeline: 开头，手动项目不是。

    ``payload_text`` 直接指定候选版本的原文（造损坏数据用）。
    """
    version_id = f"ffc-{uuid.uuid4()}"
    task_id = f"fft-{uuid.uuid4()}"
    # versions 对 (project_id, kind, version_number) 唯一：每张候选各占一个版本号。
    version_number = uuid.uuid4().int % 1_000_000_000
    with psycopg.connect(dsn, autocommit=True) as raw:
        raw.execute(
            "INSERT INTO versions (id, project_id, kind, version_number, payload_json, "
            "created_by_user_id) VALUES (%s, 'p-1', 'first_frame_candidates', %s, %s, 'u-1')",
            (
                version_id,
                version_number,
                payload_text
                if payload_text is not None
                else json.dumps({"candidates": [{"asset_id": task_id, "quality": quality}]}),
            ),
        )
        raw.execute(
            "INSERT INTO first_frame_tasks (id, created_by_user_id, idempotency_key, "
            "request_hash, request_json, status, project_id, result_version_id) "
            "VALUES (%s, 'u-1', %s, %s, '{}', 'SUCCEEDED', 'p-1', %s)",
            (task_id, f"{key_prefix}:rplc-x:{task_id}", f"rh-{task_id}", version_id),
        )


def test_structural_first_frame_rejections_raise_warn_alert(api: TestClient, seeded: str) -> None:
    """2026-12-30：四张候选全因「只换头、未换装」被否，没有任何告警。默认 4 张起报；
    复核带候选、通过的候选与手动项目都不计入结构性否决。"""
    structural = {"passed": False, "issue_codes": ["HEAD_ONLY_REPLACEMENT", "OUTFIT_MISMATCH"]}
    review_band = {"passed": False, "issue_codes": ["IDENTITY_REVIEW"]}
    passed = {"passed": True}

    def keys() -> set[str]:
        return {item["key"] for item in api.get("/api/control/alerts/overview").json()["items"]}

    assert "first_frame_quality_rejection" not in keys()
    # 三张结构性否决不够默认阈值 4；复核带与通过的候选、手动项目都不计入。
    for quality in (structural, structural, structural, review_band, passed):
        _seed_pipeline_first_frame(seeded, quality, key_prefix="pipeline")
    _seed_pipeline_first_frame(seeded, structural, key_prefix="manual")
    assert "first_frame_quality_rejection" not in keys()

    _seed_pipeline_first_frame(seeded, structural, key_prefix="pipeline")

    items = {item["key"]: item for item in api.get("/api/control/alerts/overview").json()["items"]}
    item = items["first_frame_quality_rejection"]
    assert item["severity"] == "warn"
    assert item["count"] == 4
    assert "4 张复刻首帧" in item["headline"]
    assert "共 6 张，5 张未通过自动质检" in item["detail"]
    assert "只替换了局部头脸" in item["detail"]


def test_first_frame_quality_alert_skips_corrupt_candidate_payload(
    api: TestClient, seeded: str
) -> None:
    """候选版本原文损坏：告警总览不能因此整页报错，跳过这一张即可（评审 F14）。"""
    structural = {"passed": False, "issue_codes": ["HEAD_ONLY_REPLACEMENT"]}
    for _ in range(4):
        _seed_pipeline_first_frame(seeded, structural, key_prefix="pipeline")
    _seed_pipeline_first_frame(seeded, None, key_prefix="pipeline", payload_text="not-json{")
    # 合法 JSON 但末张候选没有质检：同样不计入分母。
    _seed_pipeline_first_frame(
        seeded, None, key_prefix="pipeline", payload_text='{"candidates": [{"asset_id": "a-9"}]}'
    )

    response = api.get("/api/control/alerts/overview")

    assert response.status_code == 200, response.text
    items = {item["key"]: item for item in response.json()["items"]}
    item = items["first_frame_quality_rejection"]
    assert item["count"] == 4
    assert "共 4 张，4 张未通过自动质检" in item["detail"]


def test_first_frame_choice_pending_over_two_hours_becomes_danger_alert(
    api: TestClient, seeded: str
) -> None:
    """等客户选首帧超过 2 小时标红；刚开始等的不算；还没轮到客户的不算；
    上线前就在等、没有起点的旧任务下一轮轮询会补上起点，这里先不计。
    候选已随输入变化失效的任务要单独说清「需重新生成」——它们没有图可选，
    提醒客户「选定一张」是把人往死路上引（评审 F13）。"""
    old_since = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    fresh_since = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    with psycopg.connect(seeded, autocommit=True) as raw:
        for task_id, owner, project, first_frame in (
            (
                "rp-choice-old",
                "u-1",
                "p-1",
                {"review": {"assetIds": ["a-1"]}, "reviewSince": old_since},
            ),
            (
                "rp-choice-fresh",
                "u-2",
                "p-2",
                {"review": {"assetIds": ["a-1"]}, "reviewSince": fresh_since},
            ),
            ("rp-choice-legacy", "u-3", "p-3", {"review": {"assetIds": ["a-1"]}}),
            ("rp-still-generating", "u-4", "p-4", {"reviewSince": old_since}),
            (
                "rp-choice-regenerate",
                "u-5",
                "p-5",
                {"review": {"assetIds": [], "inputsChanged": True}, "reviewSince": old_since},
            ),
            # 起点格式损坏：不能让整次告警总览报错，也不计入（评审 F14）。
            (
                "rp-choice-bad-since",
                "u-6",
                "p-6",
                {"review": {"assetIds": ["a-1"]}, "reviewSince": "2026-12-30Tbad"},
            ),
            # 观察超时留下的临时等待（首帧任务已被管理员恢复，流水线还没重新裁决）：
            # 旧的起点若计入，客户刚能操作就会被报成已等待数小时（评审 R3-02 / R2-04）。
            (
                "rp-choice-temp-wait",
                "u-7",
                "p-7",
                {
                    "review": {"assetIds": ["a-1"]},
                    "reviewSince": old_since,
                    "reviewReason": "UNCERTAIN_TIMEOUT",
                },
            ),
        ):
            raw.execute(
                "INSERT INTO users (id, username, display_name, role) "
                "VALUES (%s, %s, %s, 'customer') ON CONFLICT (id) DO NOTHING",
                (owner, owner, owner),
            )
            raw.execute(
                "INSERT INTO replica_pipeline_tasks ("
                " id, owner_user_id, project_id, platform, video_id, request_hash, status,"
                " stage, idempotency_key, next_poll_at, stage_detail, created_at, updated_at"
                ") VALUES (%s, %s, %s, 'douyin', %s, 'rh-rp', 'FIRST_FRAMING', 'first_frame',"
                " %s, now(), %s::jsonb, now(), now())",
                (
                    task_id,
                    owner,
                    project,
                    f"v-{task_id}",
                    f"ik-{task_id}",
                    json.dumps({"firstFrame": first_frame}),
                ),
            )

    response = api.get("/api/control/alerts/overview")

    assert response.status_code == 200, response.text
    items = {item["key"]: item for item in response.json()["items"]}
    item = items["first_frame_choice_pending"]
    assert item["severity"] == "danger"
    assert item["count"] == 2
    assert "2 条一键复刻等待客户选择首帧超过 2 小时" in item["headline"]
    assert "1 条卡片上已有候选" in item["detail"]
    assert "1 条此前的候选已失效，需要客户到原项目重新生成首帧" in item["detail"]
    # 执行期限从任务发起按有效运行时长算，不是从开始等选图算。
    assert "自发起起按有效运行时长累计 24 小时" in item["detail"]


def test_alert_delivery_configuration_lists_balance_alert(api: TestClient) -> None:
    """投递状态页的「各类别配置」若漏掉余额不足，值守就看不到也暂停不了这一类告警。"""
    report = api.get("/api/control/alerts/deliveries").json()
    assert "provider_balance_error" in {item["key"] for item in report["configuration"]}


def test_recent_internal_usage_without_cost_rate_is_included_in_alert(seeded: str) -> None:
    from app.billing_catalog import unconfigured_cost_services
    from app.failure_rate_alerts import build_alerts_overview
    from app.usage_billing import accept_platform_operation, begin_attempt, complete_attempt

    with psycopg.connect(seeded) as raw:
        conn = BusinessConnection.postgres(raw)
        initial = unconfigured_cost_services(conn)
        assert "quality_inspection" not in initial
        assert not {"viral_search", "viral_detail", "viral_copy"}.intersection(initial)
        for service in ("quality_inspection", "cos"):
            operation = accept_platform_operation(conn, service=service, source_id=service)
            attempt = begin_attempt(conn, operation_id=operation, attempt_key="request")
            complete_attempt(conn, attempt_id=attempt, usage=1)

        assert set(unconfigured_cost_services(conn)) - set(initial) == {"quality_inspection"}
        alert = next(
            item for item in build_alerts_overview(conn).items if item.key == "unconfigured_rates"
        )
        assert alert.count == len(initial) + 1
        assert "有实际用量的内部服务" in alert.detail
        raw.rollback()


def test_alerts_overview_flags_paid_without_charge_as_danger(api: TestClient, seeded: str) -> None:
    """已支付未入账是最危险的一类（客户付了钱没到账），severity 必须是 danger。"""
    import psycopg as _psycopg

    with _psycopg.connect(seeded, autocommit=True) as raw:
        raw.execute("DELETE FROM wallets WHERE user_id = 'overview-user'")
        raw.execute(
            "INSERT INTO users (id, username, display_name, role, is_active) "
            "VALUES ('overview-user', 'overview-user', '总览客户', 'customer', 1) "
            "ON CONFLICT (id) DO NOTHING"
        )
        raw.execute(
            """
            INSERT INTO recharge_orders (id, user_id, provider, amount_fen, credits,
                status, merchant_order_no, provider_trade_no,
                base_unit_price_fen_snapshot, charged_unit_price_fen_snapshot,
                min_recharge_fen_snapshot, recharge_step_fen_snapshot, paid_at, created_at)
            VALUES ('overview-orphan', 'overview-user', 'zpay', 10000, 10, 'PAID',
                    'BIZ-overview-orphan', 'trade-overview', 1000, 1000, 10000, 1000,
                    to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'),
                    to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'))
            """
        )
    try:
        response = api.get("/api/control/alerts/overview")
        assert response.status_code == 200
        recon = next(item for item in response.json()["items"] if item["key"] == "reconciliation")
        assert recon["severity"] == "danger"
        assert "已支付未入账 1" in recon["detail"]
    finally:
        with _psycopg.connect(seeded, autocommit=True) as raw:
            raw.execute("DELETE FROM recharge_orders WHERE id = 'overview-orphan'")


def test_alerts_overview_quiet_when_everything_is_clean(api: TestClient, seeded: str) -> None:
    """没有信号时总览为空列表——告警页不放「一切正常」的假条目。"""
    import psycopg as _psycopg

    from app.billing_catalog import SERVICES

    with _psycopg.connect(seeded, autocommit=True) as raw:
        raw.execute("DELETE FROM wallets WHERE user_id = 'overview-user'")
        # 全部对客科目配上成本单价，消掉 unconfigured_rates。
        for service in SERVICES:
            if SERVICES[service].customer_charge_allowed:
                raw.execute(
                    "INSERT INTO billing_tariffs (service, enabled, unit_credits, "
                    "unit_cost_fen) VALUES (%s, true, 1, 1) "
                    "ON CONFLICT (service) DO UPDATE SET unit_cost_fen = 1",
                    (service,),
                )
    try:
        response = api.get("/api/control/alerts/overview")
        assert response.status_code == 200
        assert response.json()["items"] == []
    finally:
        with _psycopg.connect(seeded, autocommit=True) as raw:
            raw.execute("DELETE FROM billing_tariffs")
            raw.execute("DELETE FROM recharge_orders WHERE id = 'overview-orphan'")
            raw.execute("DELETE FROM wallets WHERE user_id = 'overview-user'")
            raw.execute("DELETE FROM users WHERE id = 'overview-user'")


def test_alerts_overview_notify_sends_digest_once_per_hour(
    api: TestClient, seeded: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """notify=1：有 danger 告警且接收人配了邮箱时投递；同一小时不重发。"""
    import psycopg as _psycopg

    sent: list[dict[str, object]] = []

    class _StubSender:
        def send_alert_digest(self, **kwargs: object) -> None:
            sent.append(dict(kwargs))

        # 协议里的其它方法不被本路径触达；占位避免类型不符。
        def send_code(self, **kwargs: object) -> None: ...

        def send_password_reset_notice(self, **kwargs: object) -> None: ...

        def check_template(self) -> None: ...

    with _psycopg.connect(seeded, autocommit=True) as raw:
        raw.execute(
            "INSERT INTO users (id, username, display_name, role, is_active, "
            "email, email_verified_at) "
            "VALUES ('alert-recipient', 'alert-recipient', '值班接收人', 'admin', 1, "
            "'oncall@example.com', clock_timestamp()) ON CONFLICT (id) DO NOTHING"
        )
        raw.execute(
            """
            INSERT INTO alert_settings
                (id, recipient_user_id, failure_rate_window_minutes,
                 failure_rate_threshold_percent, failure_rate_min_sample,
                 updated_by_user_id, updated_at)
            VALUES (1, 'alert-recipient', 60, 30, 5, 'alert-recipient',
                    clock_timestamp())
            ON CONFLICT (id) DO UPDATE SET recipient_user_id = 'alert-recipient'
            """
        )
        raw.execute("DELETE FROM alert_deliveries")
        # 造一条 danger：PAID 订单无入账。
        raw.execute(
            "INSERT INTO users (id, username, display_name, role, is_active) "
            "VALUES ('digest-user', 'digest-user', '摘要客户', 'customer', 1) "
            "ON CONFLICT (id) DO NOTHING"
        )
        raw.execute(
            """
            INSERT INTO recharge_orders (id, user_id, provider, amount_fen, credits,
                status, merchant_order_no, provider_trade_no,
                base_unit_price_fen_snapshot, charged_unit_price_fen_snapshot,
                min_recharge_fen_snapshot, recharge_step_fen_snapshot, paid_at, created_at)
            VALUES ('digest-orphan', 'digest-user', 'zpay', 10000, 10, 'PAID',
                    'BIZ-digest-orphan', 'trade-digest', 1000, 1000, 10000, 1000,
                    to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'),
                    to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'))
            """
        )
    # 邮件通道打桩：直接替换 sender 工厂，绕过 provider_settings 的 Fernet 配置
    # （加密密钥不在本套件的作用域内）。
    # 局部导入在调用时解析 app.email_delivery 的属性，打桩该模块属性即可。
    monkeypatch.setattr(
        "app.email_delivery.email_sender_from_settings",
        lambda conn: _StubSender(),
        raising=False,
    )
    try:
        first = api.get("/api/control/alerts/overview?notify=1")
        assert first.status_code == 200, first.text
        second = api.get("/api/control/alerts/overview?notify=1")
        assert second.status_code == 200
        # 同一小时去重：只发一封。
        assert len(sent) == 1
        assert sent[0]["danger_count"] == 1
    finally:
        with _psycopg.connect(seeded, autocommit=True) as raw:
            raw.execute("DELETE FROM alert_deliveries")
            raw.execute("DELETE FROM recharge_orders WHERE id = 'digest-orphan'")
            raw.execute("DELETE FROM alert_settings")
            raw.execute("DELETE FROM users WHERE id IN ('alert-recipient','digest-user')")


# ---------------------------------------------------------------------------
# PR #35 评审修复：摘要邮件的去重只在确认发出之后记；Worker 定时推送
# ---------------------------------------------------------------------------


class _DigestSender:
    """记录 send_alert_digest 调用的桩；``fail_with`` 给定时模拟发信失败。"""

    def __init__(self, fail_with: str | None = None) -> None:
        self.sent: list[dict[str, object]] = []
        self.fail_with = fail_with

    def send_alert_digest(self, **kwargs: object) -> None:
        if self.fail_with is not None:
            from app.email_delivery import EmailDeliveryError

            raise EmailDeliveryError(self.fail_with)
        self.sent.append(dict(kwargs))

    def send_code(self, **kwargs: object) -> None: ...

    def send_password_reset_notice(self, **kwargs: object) -> None: ...

    def check_template(self) -> None: ...


def _seed_digest_scenario(dsn: str) -> None:
    """接收人配了邮箱 + 一条 danger 告警（PAID 订单无入账）。"""
    import psycopg as _psycopg

    with _psycopg.connect(dsn, autocommit=True) as raw:
        raw.execute(
            "INSERT INTO users (id, username, display_name, role, is_active, "
            "email, email_verified_at) "
            "VALUES ('alert-recipient', 'alert-recipient', '值班接收人', 'admin', 1, "
            "'oncall@example.com', clock_timestamp()) ON CONFLICT (id) DO NOTHING"
        )
        raw.execute(
            """
            INSERT INTO alert_settings
                (id, recipient_user_id, failure_rate_window_minutes,
                 failure_rate_threshold_percent, failure_rate_min_sample,
                 updated_by_user_id, updated_at)
            VALUES (1, 'alert-recipient', 60, 30, 5, 'alert-recipient',
                    clock_timestamp())
            ON CONFLICT (id) DO UPDATE SET recipient_user_id = 'alert-recipient'
            """
        )
        raw.execute("DELETE FROM alert_deliveries")
        raw.execute(
            "INSERT INTO users (id, username, display_name, role, is_active) "
            "VALUES ('digest-user', 'digest-user', '摘要客户', 'customer', 1) "
            "ON CONFLICT (id) DO NOTHING"
        )
        raw.execute(
            """
            INSERT INTO recharge_orders (id, user_id, provider, amount_fen, credits,
                status, merchant_order_no, provider_trade_no,
                base_unit_price_fen_snapshot, charged_unit_price_fen_snapshot,
                min_recharge_fen_snapshot, recharge_step_fen_snapshot, paid_at, created_at)
            VALUES ('digest-orphan', 'digest-user', 'zpay', 10000, 10, 'PAID',
                    'BIZ-digest-orphan', 'trade-digest', 1000, 1000, 10000, 1000,
                    to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'),
                    to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'))
            """
        )


def _clear_digest_scenario(dsn: str) -> None:
    import psycopg as _psycopg

    with _psycopg.connect(dsn, autocommit=True) as raw:
        raw.execute("DELETE FROM alert_deliveries")
        raw.execute("DELETE FROM recharge_orders WHERE id = 'digest-orphan'")
        raw.execute("DELETE FROM alert_settings")
        raw.execute("DELETE FROM users WHERE id IN ('alert-recipient','digest-user')")


def _dedup_rows(dsn: str) -> int:
    import psycopg as _psycopg

    with _psycopg.connect(dsn, autocommit=True) as raw:
        return int(
            raw.execute("SELECT count(*) FROM alert_deliveries WHERE state='SENT'").fetchone()[0]
        )


def test_alert_digest_dedup_is_recorded_only_after_a_confirmed_send(
    api: TestClient, seeded: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回归：先记去重再发，会让一次发送失败把接下来一小时的重试全部挡掉。"""
    _seed_digest_scenario(seeded)
    try:
        # 1) 发信通道没配：什么都没发，不记账。
        monkeypatch.setattr(
            "app.email_delivery.email_sender_from_settings", lambda conn: None, raising=False
        )
        assert api.get("/api/control/alerts/overview?notify=1").status_code == 200
        assert _dedup_rows(seeded) == 0

        # 2) 通道配了但发送失败：同样不记账。
        failing = _DigestSender(fail_with="Timeout")
        monkeypatch.setattr(
            "app.email_delivery.email_sender_from_settings", lambda conn: failing, raising=False
        )
        assert api.get("/api/control/alerts/overview?notify=1").status_code == 200
        assert failing.sent == []
        assert _dedup_rows(seeded) == 0

        # 3) 通道恢复后的下一次请求立刻能发出去（没有被上面的失败挡住），发出后才记账。
        working = _DigestSender()
        monkeypatch.setattr(
            "app.email_delivery.email_sender_from_settings", lambda conn: working, raising=False
        )
        assert api.get("/api/control/alerts/overview?notify=1").status_code == 200
        assert len(working.sent) == 1
        assert _dedup_rows(seeded) == 2

        # 4) 记账之后同一小时不重发。
        assert api.get("/api/control/alerts/overview?notify=1").status_code == 200
        assert len(working.sent) == 1
    finally:
        _clear_digest_scenario(seeded)


def test_dispatch_alert_digest_pushes_without_anyone_opening_the_console(
    api: TestClient, seeded: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回归：notify=1 只在有人请求总览时触发，无人值守时「推送通道」从不推。"""
    from app.failure_rate_alerts import dispatch_alert_digest

    _seed_digest_scenario(seeded)
    sender = _DigestSender()
    monkeypatch.setattr(
        "app.email_delivery.email_sender_from_settings", lambda conn: sender, raising=False
    )
    try:
        dispatch_alert_digest()
        assert len(sender.sent) == 1
        assert sender.sent[0]["danger_count"] == 1
        # 定时器再勤，同一小时也最多一封。
        dispatch_alert_digest()
        assert len(sender.sent) == 1
    finally:
        _clear_digest_scenario(seeded)


def test_concurrent_workers_send_a_single_digest_per_hour(
    api: TestClient, seeded: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回归（PR #37 评审 P1）：部署里是 4 个独立 worker 进程，各有各的进程内节流。

    「检查 → 发信 → 记账」若没有跨进程互斥，四个 worker 会同时看到「近一小时没发过」，
    各发一封。发信刻意拖慢，把这段竞态窗口拉开；结果必须仍然只有一封。
    """
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    from app.failure_rate_alerts import dispatch_alert_digest

    class _SlowSender(_DigestSender):
        def send_alert_digest(self, **kwargs: object) -> None:
            time.sleep(0.3)
            super().send_alert_digest(**kwargs)

    _seed_digest_scenario(seeded)
    sender = _SlowSender()
    monkeypatch.setattr(
        "app.email_delivery.email_sender_from_settings", lambda conn: sender, raising=False
    )
    workers = 4
    barrier = threading.Barrier(workers)

    def _tick() -> None:
        barrier.wait()
        dispatch_alert_digest()

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for future in [pool.submit(_tick) for _ in range(workers)]:
                future.result()
        assert len(sender.sent) == 1
        assert _dedup_rows(seeded) == 2
    finally:
        _clear_digest_scenario(seeded)


def test_failed_send_releases_the_claim_so_another_worker_can_retry(
    api: TestClient, seeded: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """认领发生在发信之前：发送失败必须撤销认领，否则一次抖动会挡掉后面一小时的重试。"""
    from app.failure_rate_alerts import dispatch_alert_digest

    _seed_digest_scenario(seeded)
    failing = _DigestSender(fail_with="Timeout")
    monkeypatch.setattr(
        "app.email_delivery.email_sender_from_settings", lambda conn: failing, raising=False
    )
    try:
        dispatch_alert_digest()
        assert failing.sent == []
        assert _dedup_rows(seeded) == 0

        working = _DigestSender()
        monkeypatch.setattr(
            "app.email_delivery.email_sender_from_settings", lambda conn: working, raising=False
        )
        dispatch_alert_digest()
        assert len(working.sent) == 1
        assert _dedup_rows(seeded) == 2
    finally:
        _clear_digest_scenario(seeded)


def test_dispatch_alert_digest_stays_silent_when_nothing_is_dangerous(
    api: TestClient, seeded: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.failure_rate_alerts import dispatch_alert_digest

    sender = _DigestSender()
    monkeypatch.setattr(
        "app.email_delivery.email_sender_from_settings", lambda conn: sender, raising=False
    )
    dispatch_alert_digest()
    assert sender.sent == []


def test_worker_alert_tick_is_throttled_and_never_blocks_the_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    import app.generation_worker as worker

    calls: list[int] = []
    monkeypatch.setattr(
        "app.failure_rate_alerts.dispatch_alert_digest", lambda: calls.append(1), raising=True
    )
    monkeypatch.setattr(worker, "_last_alert_digest_at", None)

    worker.dispatch_alert_digest_throttled()
    worker.dispatch_alert_digest_throttled()
    assert calls == [1]  # 第二次落在节流窗口内

    monkeypatch.setattr(
        worker, "_last_alert_digest_at", time.monotonic() - worker.ALERT_DIGEST_INTERVAL_SECONDS - 1
    )
    worker.dispatch_alert_digest_throttled()
    assert calls == [1, 1]  # 窗口过了才会再检查

    def boom() -> None:
        raise RuntimeError("smtp exploded")

    monkeypatch.setattr("app.failure_rate_alerts.dispatch_alert_digest", boom)
    monkeypatch.setattr(worker, "_last_alert_digest_at", None)
    worker.dispatch_alert_digest_throttled()  # 推送是旁路：异常不能外抛去拖住任务处理


@pytest.mark.parametrize(
    "key", ["unconfigured_rates", "reconciliation", "sensitive_events", "failure_rate"]
)
def test_each_alert_category_routes_and_deduplicates_with_fake_mail(
    api: TestClient, seeded: str, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    from app.failure_rate_alerts import AlertOverviewItem, AlertsOverview, notify_if_dangerous

    _seed_digest_scenario(seeded)
    sender = _DigestSender()
    monkeypatch.setattr("app.email_delivery.email_sender_from_settings", lambda conn: sender)
    overview = AlertsOverview(
        items=[
            AlertOverviewItem(
                key=key,
                severity="warn" if key != "failure_rate" else "danger",
                headline="合成类别告警",
                detail="仅假邮件渠道",
                count=2,
            )
        ],
        recipient_display_name="合成接收人",
        generated_at=datetime.now(UTC).isoformat(),
    )
    notify_if_dangerous(overview)
    notify_if_dangerous(overview)
    assert len(sender.sent) == 1
    assert "合成类别告警" in str(sender.sent[0]["items"])
    status = api.get("/api/control/alerts/deliveries").json()
    assert status["items"][0]["state"] == "SENT"
    assert status["items"][0]["attempts"] == 1
    assert "email" not in status["items"][0]


def test_independent_routes_preserve_existing_recipient_and_validate(
    api: TestClient, seeded: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.failure_rate_alerts import AlertOverviewItem, AlertsOverview, notify_if_dangerous

    _seed_digest_scenario(seeded)
    with psycopg.connect(seeded) as raw:
        raw.execute(
            "UPDATE users SET email='synthetic-other@example.invalid',"
            "email_verified_at=clock_timestamp() WHERE id='auditor_u'"
        )
    policies = [{"key": "sensitive_events", "recipient_user_id": "auditor_u", "threshold_count": 3}]
    saved = _put_settings(
        api,
        recipient_user_id="alert-recipient",
        notification_policies=policies,
        failure_rules=[
            {
                "record_type": "VIDEO",
                "error_code": "H3_PROVIDER_FAILED",
                "threshold_percent": 20,
                "min_sample_size": 10,
            }
        ],
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["recipient_user_id"] == "alert-recipient"
    with psycopg.connect(seeded) as raw:
        audit = raw.execute(
            "SELECT metadata_json FROM audit_logs WHERE action='alerts.settings.update' "
            "ORDER BY created_at DESC LIMIT 1"
        ).fetchone()[0]
        assert "notification_policies" in audit and "failure_rules" in audit
    sender = _DigestSender()
    monkeypatch.setattr("app.email_delivery.email_sender_from_settings", lambda conn: sender)
    overview = AlertsOverview(
        items=[
            AlertOverviewItem(key=key, severity="warn", headline=key, detail="合成渠道", count=3)
            for key in ["sensitive_events", "unconfigured_rates"]
        ],
        recipient_display_name=None,
        generated_at=datetime.now(UTC).isoformat(),
    )
    notify_if_dangerous(overview)
    assert {item["to"] for item in sender.sent} == {
        "oncall@example.com",
        "synthetic-other@example.invalid",
    }
    invalid = _put_settings(
        api, notification_policies=[{"key": "sensitive_events", "recipient_user_id": "u-1"}]
    )
    assert invalid.status_code == 400
    duplicate = _put_settings(
        api,
        failure_rules=[{"record_type": "VIDEO", "threshold_percent": 20, "min_sample_size": 5}] * 2,
    )
    assert duplicate.status_code == 422
    out_of_range = _put_settings(
        api, notification_policies=[{"key": "sensitive_events", "threshold_count": 0}]
    )
    assert out_of_range.status_code == 422


def test_code_rate_has_type_terminal_denominator_and_independent_threshold(
    api: TestClient, seeded: str
) -> None:
    for index in range(10):
        _video_task(
            seeded,
            f"rate-{index}",
            "FAILED" if index < 2 else "SUCCEEDED",
            updated_at=datetime.now(UTC).isoformat(),
            error_code="H3_PROVIDER_FAILED" if index < 2 else None,
        )
    saved = _put_settings(
        api,
        failure_rate_threshold_percent=90,
        failure_rules=[
            {
                "record_type": "VIDEO",
                "error_code": "H3_PROVIDER_FAILED",
                "threshold_percent": 20,
                "min_sample_size": 10,
            }
        ],
    )
    assert saved.status_code == 200, saved.text
    report = api.get("/api/control/alerts/failure-rate").json()
    group = next(g for g in report["groups"] if g["record_type"] == "VIDEO")
    assert group["exceeded"] is False
    code = group["top_errors"][0]
    assert (code["count"], code["total"], code["failure_rate_percent"], code["exceeded"]) == (
        2,
        10,
        20,
        True,
    )
    assert report["alerting"] is True
    saved = _put_settings(
        api,
        failure_rate_threshold_percent=90,
        failure_rules=[
            {
                "record_type": "VIDEO",
                "error_code": "H3_PROVIDER_FAILED",
                "threshold_percent": 20,
                "min_sample_size": 11,
            }
        ],
    )
    assert saved.status_code == 200
    assert api.get("/api/control/alerts/failure-rate").json()["alerting"] is False


def test_unconfigured_template_and_failed_mail_are_visible_and_retryable(
    api: TestClient, seeded: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.failure_rate_alerts import dispatch_alert_digest

    _seed_digest_scenario(seeded)
    sender = _DigestSender()
    sender.alert_digest_configured = False
    monkeypatch.setattr("app.email_delivery.email_sender_from_settings", lambda conn: sender)
    dispatch_alert_digest()
    assert sender.sent == []
    report = api.get("/api/control/alerts/deliveries").json()
    assert all(item["state"] == "UNCONFIGURED" for item in report["items"])
    assert all(not c["channel_configured"] for c in report["configuration"])
    failing = _DigestSender(fail_with="synthetic-timeout")
    monkeypatch.setattr("app.email_delivery.email_sender_from_settings", lambda conn: failing)
    dispatch_alert_digest()
    report = api.get("/api/control/alerts/deliveries").json()
    assert all(item["state"] == "FAILED" for item in report["items"])
    assert all(item["last_error"] == "EMAIL_DELIVERY_FAILED" for item in report["items"])
    working = _DigestSender()
    monkeypatch.setattr("app.email_delivery.email_sender_from_settings", lambda conn: working)
    dispatch_alert_digest()
    assert len(working.sent) == 1
    assert all(
        item["state"] == "SENT" and item["attempts"] == 2
        for item in api.get("/api/control/alerts/deliveries").json()["items"]
    )


@pytest.mark.parametrize(
    "usage,expected", [(79, False), (80, True), (99, True), (100, True), (0, False)]
)
def test_budget_eighty_percent_active_notification_monthly_dedup(
    api: TestClient, seeded: str, monkeypatch: pytest.MonkeyPatch, usage: int, expected: bool
) -> None:
    from app.failure_rate_alerts import dispatch_alert_digest

    _seed_digest_scenario(seeded)
    sender = _DigestSender()
    monkeypatch.setattr("app.email_delivery.email_sender_from_settings", lambda conn: sender)
    # 其他类别已各自测过，此处只隔离预算的阈值和月度投递名额。
    policies = [
        {"key": key, "enabled": key == "collection_budget"}
        for key in [
            "failure_rate",
            "unconfigured_rates",
            "reconciliation",
            "sensitive_events",
            "collection_budget",
        ]
    ]
    assert (
        _put_settings(
            api, recipient_user_id="alert-recipient", notification_policies=policies
        ).status_code
        == 200
    )
    budget = {
        "budget_usage_percent": usage,
        "month_unknown_cost_count": 3,
        "month_pending_cost_count": 2,
        "budget_period_start": "2026-10-01T00:00:00+08:00",
    }
    monkeypatch.setattr("app.viral_collection_budget.collection_budget", lambda conn: budget)
    dispatch_alert_digest()
    dispatch_alert_digest()
    assert len(sender.sent) == int(expected)
    if expected:
        assert "未知3条" in str(sender.sent[0]["items"])
        budget["budget_period_start"] = "2026-11-01T00:00:00+08:00"
        dispatch_alert_digest()
        assert len(sender.sent) == 2
