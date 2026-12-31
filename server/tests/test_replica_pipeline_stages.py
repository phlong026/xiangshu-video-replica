"""M3 五阶段执行器：状态迁移、子任务观察、失败出口与子步骤机.

验收基线（docs/复刻全自动链路实施任务清单-2026-11-11.md M3）：
- 每阶段成功推进与确定性失败出口（retryable 透传）；
- 导入完成即入队拆解并一次迁移（不空转一轮）；
- 文案桥接：original_script 直用 / 空文案 no_narration；
- 首帧子步骤机：源帧抽取→开场帧选定→候选→质检首位自动确认（AUTO_PIPELINE）；
- 编译冲突不自动代答：转失败出口。

大部分用例桩化域原语以测编排驱动逻辑；小数秒回归用真实编译、报价、
建批次和预占验证跨域时长一致，外部媒体与供应商入口不执行。
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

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
from app import replica_pipeline_stages as stages
from app.db_portable import BusinessConnection, BusinessRow
from app.replica_pipeline_confirm import freeze_confirm_quote as real_freeze_confirm_quote
from app.replica_pipeline_stages import _version_payload as real_version_payload
from app.replica_pipeline_stages import _video_duration_ms as real_video_duration_ms

DATABASE = "rplc_pipeline_stages_test"


def _authorized_snapshot(
    service: str,
    *,
    unit: str,
    units: int,
    credits: int,
    owner: str,
) -> dict[str, object]:
    return {
        "service": service,
        "version": 1,
        "unit": unit,
        "units": str(units),
        "enabled": True,
        "unit_credits": str(credits / units),
        "unit_rounding": "ceil",
        "credits": credits,
        "discount_basis_points": 10_000,
        "discount_rate": None,
        "discount_source": None,
        "consumption_rounding": "ceil",
        "points_per_yuan": 100,
        "free_reason": None,
        "quote_wallet_owner_id": owner,
        "quote_actor_user_id": owner,
        "quote_max_credits": credits,
        "quote_quantity": 1,
        "quote_expires_at": 1,
    }


def _total_authorization(pipeline_id: str, owner: str, *, duration: int = 8) -> dict[str, object]:
    generation_credits = duration * 2
    return {
        "pipelineId": pipeline_id,
        "authorizedAt": "2026-12-03T07:00:00+00:00",
        "walletOwnerId": owner,
        "durationSeconds": duration,
        "totalCredits": 8 + 12 + generation_credits,
        "analysisSnapshot": _authorized_snapshot(
            "analysis", unit="call", units=1, credits=8, owner=owner
        ),
        "firstFrameSnapshot": _authorized_snapshot(
            "first_frame", unit="image", units=3, credits=12, owner=owner
        ),
        "generationSnapshot": _authorized_snapshot(
            "video_768p_long" if duration > 15 else "video_768p",
            unit="second",
            units=duration,
            credits=generation_credits,
            owner=owner,
        ),
    }


def _seed_user(conn: BusinessConnection, user_id: str, *, role: str = "customer") -> None:
    conn.execute(
        "INSERT INTO users (id, username, display_name, role) VALUES (%s, %s, %s, %s) "
        "ON CONFLICT (id) DO NOTHING",
        (user_id, user_id, user_id, role),
    )


def _seed_pipeline(
    conn: BusinessConnection,
    *,
    status: str,
    slot: str,
    character_version_id: str | None = "char-1",
    stage_detail: dict[str, object] | None = None,
) -> str:
    _seed_user(conn, f"u-{slot}")
    pipeline_id = f"rplc-stg-{slot}"
    conn.execute(
        "INSERT INTO projects (id, owner_user_id, name) VALUES (%s, %s, %s) "
        "ON CONFLICT (id) DO NOTHING",
        (f"p-{slot}", f"u-{slot}", "全自动复刻"),
    )
    conn.execute(
        """
        INSERT INTO replica_pipeline_tasks (
            id, owner_user_id, project_id, platform, video_id, request_hash,
            status, stage, character_version_id, project_fingerprint,
            idempotency_key, next_poll_at, stage_detail
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'fp', %s, now(), %s)
        """,
        (
            pipeline_id,
            f"u-{slot}",
            f"p-{slot}",
            "douyin",
            "v1",
            "hash-1",
            status,
            rp.STAGE_INITIATED,
            character_version_id,
            f"idem-{slot}",
            None if stage_detail is None else __import__("json").dumps(stage_detail),
        ),
    )
    return pipeline_id


@pytest.fixture(scope="module", autouse=True)
def _require_pg() -> None:
    require_pg_or_explicit_skip()


@pytest.fixture(scope="module")
def dsn() -> Iterator[str]:
    dsn = create_test_database(DATABASE)
    upgrade_test_database_to_head(dsn)
    try:
        yield dsn
    finally:
        drop_test_database(DATABASE)


@pytest.fixture()
def biz(dsn: str) -> Iterator[BusinessConnection]:
    with psycopg.connect(dsn) as raw:
        yield BusinessConnection.postgres(raw)


@pytest.fixture(autouse=True)
def _clear_pipelines(biz: BusinessConnection) -> None:
    """每测清场：acquire 按 next_poll_at 选最旧可领行，遗留行会抢走领取."""
    biz.execute("DELETE FROM replica_pipeline_tasks")
    # drive_pipeline_once 的总开关门（M6）：测试默认放行；开关语义由
    # test_replica_pipeline_routes 专门覆盖。
    biz.execute("INSERT INTO runtime_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING")
    biz.execute("UPDATE runtime_settings SET replica_pipeline_enabled = true WHERE id = 1")


@pytest.fixture(autouse=True)
def _stub_domains(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """桩掉全部域原语；测试按需覆盖 registry 里的桩."""
    registry: dict[str, Any] = {}

    def fake_duration(conn: object, platform: str, video_id: str, **kwargs: Any) -> int:
        return registry.get("duration_ms", 8000)

    def fake_enqueue_import(conn: object, **kwargs: Any) -> dict[str, Any]:
        registry["import_enqueue_kwargs"] = kwargs
        return {"id": "imp-1"}

    def fake_enqueue_analysis(conn: object, **kwargs: Any) -> tuple[dict[str, Any], bool]:
        registry["analysis_enqueue_kwargs"] = kwargs
        return {"id": "ana-1"}, True

    def fake_create_script(conn: object, **kwargs: Any) -> dict[str, Any]:
        registry["script_request"] = kwargs["request"]
        return {"id": "scr-1"}

    def fake_enqueue_source_frame(conn: object, **kwargs: Any) -> dict[str, Any]:
        registry["source_enqueue_kwargs"] = kwargs
        # 开场 0.25 秒内没有可用画面时会再补抽一次：每次调用给新任务号，按 sf-N 区分两轮。
        count = registry.get("source_enqueue_count", 0) + 1
        registry["source_enqueue_count"] = count
        return {"id": f"sf-{count}"}

    def fake_confirm_source(conn: object, **kwargs: Any) -> dict[str, Any]:
        registry["source_confirm_kwargs"] = kwargs
        return {"id": "sfs-1"}

    def fake_enqueue_first_frame(conn: object, **kwargs: Any) -> dict[str, Any]:
        registry["first_frame_enqueue_kwargs"] = kwargs
        # 全自动链路逐张入队：每次调用给新任务号，测试按 ff-N 观察各张的结果。
        count = registry.get("first_frame_enqueue_count", 0) + 1
        registry["first_frame_enqueue_count"] = count
        registry.setdefault("first_frame_enqueue_calls", []).append(kwargs)
        return {"id": f"ff-{count}"}

    def fake_confirm_first_frame(conn: object, **kwargs: Any) -> dict[str, Any]:
        registry["first_frame_confirm_kwargs"] = kwargs
        return {"id": "ffs-1"}

    def fake_compile(conn: object, **kwargs: Any) -> dict[str, Any]:
        registry["compile_request"] = kwargs["request"]
        if "compile_error" in registry:
            raise registry["compile_error"]
        return {"id": "pv-1"}

    def fake_sub_status(
        conn: object, table: str, task_id: str
    ) -> tuple[str, dict[str, Any]] | None:
        key = (table, task_id)
        value = registry.get("sub_status", {}).get(key)
        if value is None:
            return None
        status, row = value
        return status, row

    def fake_version_payload(conn: object, version_id: str) -> dict[str, object] | None:
        payloads = registry.get("version_payload", {})
        if version_id in payloads:
            return payloads[version_id]
        if version_id == "shot-1":
            return {"duration_seconds": registry.get("duration_ms", 8000) / 1000}
        return None

    def fake_character_binding(conn: object, **kwargs: Any) -> Any:
        return registry.get("reference_selection")

    def fake_freeze_quote(conn: object, **kwargs: Any) -> dict[str, object]:
        if "quote_error" in registry:
            raise registry["quote_error"]
        return {"fingerprint": "fp-1", "quantity": 1, "durationSeconds": kwargs["duration_seconds"]}

    def fake_choose_character(conn: object, **kwargs: Any) -> dict[str, object]:
        registry["choose_character_kwargs"] = kwargs
        return {"version_id": "mc-1"}

    def fake_create_reference(conn: object, **kwargs: Any) -> Any:
        from types import SimpleNamespace

        registry["create_reference_kwargs"] = kwargs
        return SimpleNamespace(character_version_id="char-1", id="ref-1")

    monkeypatch.setattr(stages, "_video_duration_ms", fake_duration)
    monkeypatch.setattr(stages, "enqueue_viral_import_task", fake_enqueue_import)
    monkeypatch.setattr(stages, "enqueue_analysis_task", fake_enqueue_analysis)
    monkeypatch.setattr(stages, "create_script_version", fake_create_script)
    monkeypatch.setattr(stages, "enqueue_source_frame_task", fake_enqueue_source_frame)
    monkeypatch.setattr(stages, "confirm_source_frame", fake_confirm_source)
    monkeypatch.setattr(stages, "enqueue_first_frame_task", fake_enqueue_first_frame)
    monkeypatch.setattr(stages, "confirm_first_frame", fake_confirm_first_frame)
    monkeypatch.setattr(stages, "compile_prompt_version", fake_compile)
    monkeypatch.setattr(stages, "_sub_task_status", fake_sub_status)
    monkeypatch.setattr(stages, "_version_payload", fake_version_payload)

    # 首帧有效性与当前候选池：默认「确认仍然有效、没有有效候选」，用例按需配置。
    def fake_require_confirmed(conn: object, **kwargs: Any) -> dict[str, Any]:
        registry["confirmed_checks"] = registry.get("confirmed_checks", 0) + 1
        if "confirm_check_error" in registry:
            raise registry["confirm_check_error"]
        invalid = registry.get("invalid_first_frame_assets")
        if isinstance(invalid, (set, frozenset, list, tuple)) and (
            kwargs.get("first_frame_asset_id") in invalid
        ):
            raise HTTPException(409, detail={"code": "FIRST_FRAME_CONFIRMATION_REQUIRED"})

        return {"character_version_id": registry.get("confirmed_version", "char-1")}

    def fake_current_candidates(conn: object, **kwargs: Any) -> dict[str, Any]:
        configured = registry.get("current_first_frame_candidates")
        if configured is None:
            raise HTTPException(409, detail={"code": "FIRST_FRAME_CANDIDATES_NOT_FOUND"})
        return configured

    monkeypatch.setattr(stages, "confirmed_first_frame_sources", fake_require_confirmed)
    monkeypatch.setattr(stages, "current_first_frame_candidates", fake_current_candidates)
    monkeypatch.setattr(
        stages, "current_character_reference_selection_for_generation", fake_character_binding
    )
    import app.replica_pipeline_confirm as confirm_module

    monkeypatch.setattr(confirm_module, "freeze_confirm_quote", fake_freeze_quote)
    # 桩 stages 模块属性（stages 顶部集中导入域原语，函数内不再延迟 import）。
    monkeypatch.setattr(stages, "choose_project_character_version", fake_choose_character)
    monkeypatch.setattr(stages, "create_character_reference_selection", fake_create_reference)
    return registry


def _release_for_next_round(biz: BusinessConnection, pipeline_id: str) -> None:
    """模拟 worker 的 waiting 收尾（真实路径是 rp.set_next_poll + 退避到期）.

    测试不等 30s 退避：直接置 next_poll_at=now() 并清租约。
    """
    biz.execute(
        "UPDATE replica_pipeline_tasks SET locked_by = NULL, locked_until = NULL, "
        "next_poll_at = now() WHERE id = %s",
        (pipeline_id,),
    )


def _acquire(biz: BusinessConnection, *, slot: str) -> rp.ReplicaPipelineLease:
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None and lease.id == f"rplc-stg-{slot}"
    return lease


def _authorized_to_candidates(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    *,
    slot: str,
    group_of_four: bool = False,
) -> str:
    """带总价授权跑到 FIRST_FRAMING 并入队第一张候选：返回 pipeline id。

    group_of_four 把第一镜头改成四人同框（源帧语义与镜头人数一起改）。
    """
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot=slot)
    detail = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()["stage_detail"]
    detail["totalAuthorization"] = _total_authorization(pipeline_id, f"u-{slot}", duration=8)
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail = %s WHERE id = %s",
        (json.dumps(detail), pipeline_id),
    )
    if group_of_four:
        _stub_domains["version_payload"]["shot-1"]["shots"][0].update(
            person_count=4, subject="最左侧穿红衣的讲解者"
        )
        for candidate in _stub_domains["version_payload"]["sfc-1"]["candidates"]:
            candidate["semantic_assessment"]["person_count"] = 4
    stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))
    _release_for_next_round(biz, pipeline_id)
    stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))
    _release_for_next_round(biz, pipeline_id)
    return pipeline_id


def _candidate_succeeded(_stub_domains: dict[str, Any], number: int, candidates: list[Any]) -> None:
    """第 number 张候选任务成功，候选版本 ffc-N 的候选池为 candidates。"""
    _stub_domains["sub_status"][("first_frame_tasks", f"ff-{number}")] = (
        "SUCCEEDED",
        {"result_version_id": f"ffc-{number}", "error_code": None, "retryable": 0},
    )
    _stub_domains["version_payload"][f"ffc-{number}"] = {"candidates": candidates}


def _rejected_pool(number: int) -> list[Any]:
    """第 number 张出图后的候选池：同输入绑定的候选逐张结转（付费 3 张 + 免费 3 张）。"""
    pool = [
        {"asset_id": f"paid-{index}", "quality": {"passed": False}}
        for index in range(1, min(number, 3) + 1)
    ]
    pool += [
        {"asset_id": f"free-{index}", "quality": {"passed": False}}
        for index in range(1, max(0, number - 3) + 1)
    ]
    return pool


def test_enqueued_enqueues_import_and_advances(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    biz.execute("DELETE FROM replica_pipeline_tasks")
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_ENQUEUED, slot="enq")
    lease = _acquire(biz, slot="enq")
    result = stages.run_pipeline_stage(biz, lease)
    assert result.kind == "advanced"
    row = biz.execute(
        "SELECT status, import_task_id, stage FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    assert row["status"] == rp.STATUS_IMPORTING
    assert row["import_task_id"] == "imp-1"
    # 操作键派生幂等键（pipeline:{id}:import:{retry_no}）。
    kwargs = _stub_domains["import_enqueue_kwargs"]
    assert kwargs["idempotency_key"] == f"pipeline:{pipeline_id}:import:0"


def test_import_recovery_keeps_retry_budget_and_waits(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_IMPORTING, slot="recover-import")
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_retry_no = 1 WHERE id = %s", (pipeline_id,)
    )
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot="recover-import")) == "waiting"
    row = biz.execute(
        """
        SELECT status, import_task_id, stage_retry_no, locked_by, next_poll_at > now() AS deferred
        FROM replica_pipeline_tasks WHERE id = %s
        """,
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    assert row["status"] == rp.STATUS_IMPORTING and row["stage_retry_no"] == 1
    assert row["import_task_id"] == "imp-1" and row["locked_by"] is None and row["deferred"]
    kwargs = _stub_domains["import_enqueue_kwargs"]
    assert kwargs["idempotency_key"] == f"pipeline:{pipeline_id}:import:1"
    assert kwargs["request"].purpose == "replica"


def test_advance_preserves_bound_import(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_ENQUEUED, slot="bound-import")
    biz.execute(
        "UPDATE replica_pipeline_tasks SET import_task_id = 'bound' WHERE id = %s", (pipeline_id,)
    )
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot="bound-import")) == "advanced"
    row = biz.execute(
        "SELECT status, stage, import_task_id FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    assert row["status"] == rp.STATUS_IMPORTING and row["stage"] == rp.STAGE_IMPORT
    assert row["import_task_id"] == "bound"


def test_authorized_analysis_uses_frozen_snapshot(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    pipeline_id = "rplc-stg-analysis-authorized"
    _seed_pipeline(
        biz,
        status=rp.STATUS_IMPORTING,
        slot="analysis-authorized",
        stage_detail={
            "totalAuthorization": _total_authorization(
                pipeline_id, "u-analysis-authorized", duration=8
            )
        },
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET import_task_id = 'imp-authorized' WHERE id = %s",
        (pipeline_id,),
    )
    _stub_domains["sub_status"] = {
        ("viral_import_tasks", "imp-authorized"): (
            "SUCCEEDED",
            {"source_asset_id": "asset-authorized"},
        )
    }
    result = stages.run_pipeline_stage(biz, _acquire(biz, slot="analysis-authorized"))
    assert result.kind == "advanced"
    pricing = _stub_domains["analysis_enqueue_kwargs"]["pricing_snapshot"]
    assert pricing["service"] == "analysis"
    assert pricing["credits"] == 8 and pricing["quote_max_credits"] == 8


def test_authorized_analysis_rejects_source_duration_drift_before_paid_enqueue(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    pipeline_id = "rplc-stg-analysis-drift"
    _stub_domains["duration_ms"] = 9_000
    _seed_pipeline(
        biz,
        status=rp.STATUS_IMPORTING,
        slot="analysis-drift",
        stage_detail={
            "totalAuthorization": _total_authorization(pipeline_id, "u-analysis-drift", duration=8)
        },
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET import_task_id='imp-drift' WHERE id=%s",
        (pipeline_id,),
    )
    _stub_domains["sub_status"] = {
        ("viral_import_tasks", "imp-drift"): (
            "SUCCEEDED",
            {"source_asset_id": "asset-drift"},
        )
    }
    result = stages.run_pipeline_stage(biz, _acquire(biz, slot="analysis-drift"))
    assert result.kind == "failed"
    assert result.failure_code == "REPLICA_AUTHORIZATION_MISMATCH"
    assert "analysis_enqueue_kwargs" not in _stub_domains


def test_authorized_analysis_transient_failure_retries_under_frozen_snapshot(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """拆解服务商瞬断（可重试）在总价授权链路内先重试：失败的那次已释放预占，
    重跑仍按同一份冻结快照入队，成功时才结算一次。"""
    slot = "analysis-authorized-retry"
    pipeline_id = f"rplc-stg-{slot}"
    _seed_pipeline(
        biz,
        status=rp.STATUS_ANALYZING,
        slot=slot,
        stage_detail={
            "sourceAssetId": "asset-1",
            "totalAuthorization": _total_authorization(pipeline_id, f"u-{slot}", duration=8),
        },
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET analysis_task_id = 'ana-1' WHERE id = %s",
        (pipeline_id,),
    )
    _stub_domains["sub_status"] = {
        ("analysis_tasks", "ana-1"): (
            "FAILED",
            {
                "error_code": "ANALYSIS_PROVIDER_UNREACHABLE",
                "error_message_redacted": "拆解服务不可达。",
                "retryable": 1,
            },
        )
    }

    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "retrying"

    row = biz.execute(
        "SELECT status, stage_retry_no, analysis_task_id FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row["status"] == rp.STATUS_ANALYZING
    assert int(row["stage_retry_no"]) == 1
    assert row["analysis_task_id"] is None

    _release_for_next_round(biz, pipeline_id)
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "waiting"

    kwargs = _stub_domains["analysis_enqueue_kwargs"]
    assert kwargs["request_id"] == rp.stage_operation_key(pipeline_id, rp.STAGE_ANALYZE, 1)
    pricing = kwargs["pricing_snapshot"]
    assert pricing["service"] == "analysis" and pricing["credits"] == 8
    assert pricing["quote_max_credits"] == 8


def test_authorized_analysis_deterministic_failure_is_not_retried(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """确定性拆解失败（不可重试）不进入重试：直接落失败出口。"""
    slot = "analysis-authorized-deterministic"
    pipeline_id = f"rplc-stg-{slot}"
    _seed_pipeline(
        biz,
        status=rp.STATUS_ANALYZING,
        slot=slot,
        stage_detail={
            "sourceAssetId": "asset-1",
            "totalAuthorization": _total_authorization(pipeline_id, f"u-{slot}", duration=8),
        },
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET analysis_task_id = 'ana-1' WHERE id = %s",
        (pipeline_id,),
    )
    _stub_domains["sub_status"] = {
        ("analysis_tasks", "ana-1"): (
            "FAILED",
            {
                "error_code": "ANALYSIS_PROVIDER_SETTINGS_REQUIRED",
                "error_message_redacted": "拆解服务未配置。",
                "retryable": 0,
            },
        )
    }

    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "failed"

    row = biz.execute(
        "SELECT status, stage_retry_no, stage_detail FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row["status"] == rp.STATUS_FAILED
    assert int(row["stage_retry_no"]) == 0
    assert row["stage_detail"]["failureCode"] == "ANALYSIS_PROVIDER_SETTINGS_REQUIRED"
    assert "analysis_enqueue_kwargs" not in _stub_domains


def test_authorized_analysis_real_reservation_ignores_later_catalog_price(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.analysis import enqueue_analysis_task

    slot = "analysis-frozen-real"
    pipeline_id, _asset_id = _seed_uploaded_pipeline(
        biz, slot=slot, status=rp.STATUS_ANALYZING, seconds=8, credits=100
    )
    detail = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id=%s", (pipeline_id,)
    ).fetchone()["stage_detail"]
    detail["totalAuthorization"] = _total_authorization(pipeline_id, f"u-{slot}", duration=8)
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail=%s WHERE id=%s",
        (json.dumps(detail), pipeline_id),
    )
    # 当前目录价是 2，授权快照是 8；后台只能预占已授权的 8。
    monkeypatch.setattr(stages, "enqueue_analysis_task", enqueue_analysis_task)
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "waiting"
    operation = biz.execute(
        "SELECT reserved_credits, pricing_snapshot_json FROM billing_operations "
        "WHERE user_id=%s AND service='analysis'",
        (f"u-{slot}",),
    ).fetchone()
    assert operation is not None and int(operation["reserved_credits"]) == 8
    snapshot = json.loads(str(operation["pricing_snapshot_json"]))
    assert snapshot["quote_max_credits"] == 8 and snapshot["credits"] == 8
    wallet = biz.execute(
        "SELECT available_credits, reserved_credits FROM wallets WHERE user_id=%s",
        (f"u-{slot}",),
    ).fetchone()
    assert wallet is not None
    assert int(wallet["available_credits"]) == 92 and int(wallet["reserved_credits"]) == 8


def _seed_uploaded_pipeline(
    biz: BusinessConnection,
    *,
    slot: str,
    status: str,
    seconds: float = 8.123456,
    credits: int = 100,
) -> tuple[str, str]:
    asset_id = f"upload-source-{slot}"
    pipeline_id = _seed_pipeline(
        biz,
        status=status,
        slot=slot,
        stage_detail={"sourceAssetId": asset_id, "sourceDurationMs": seconds * 1000},
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET platform = 'upload', video_id = %s WHERE id = %s",
        (asset_id, pipeline_id),
    )
    biz.execute(
        "INSERT INTO assets (id, project_id, kind, storage_uri, sha256, size_bytes, "
        "content_type, metadata_json, created_by_user_id) VALUES "
        "(%s, %s, 'reference_video', %s, 'test-hash', 100, 'video/mp4', %s, %s) "
        "ON CONFLICT (id) DO UPDATE SET sha256 = 'test-hash', size_bytes = 100, "
        "metadata_json = EXCLUDED.metadata_json",
        (
            asset_id,
            f"p-{slot}",
            f"local://test/{asset_id}.mp4",
            json.dumps({"duration_seconds": seconds, "upload_status": "COMPLETE"}),
            f"u-{slot}",
        ),
    )
    biz.execute(
        "INSERT INTO billing_tariffs (service, enabled, unit_credits, unit_rounding) "
        "VALUES ('analysis', true, 2, 'ceil') ON CONFLICT (service) "
        "DO UPDATE SET enabled = true, unit_credits = 2"
    )
    biz.execute(
        "INSERT INTO wallets (user_id, available_credits, reserved_credits) VALUES (%s, %s, 0) "
        "ON CONFLICT (user_id) DO UPDATE SET available_credits = EXCLUDED.available_credits, "
        "reserved_credits = 0",
        (f"u-{slot}", credits),
    )
    return pipeline_id, asset_id


@pytest.mark.parametrize("has_imported_duration", [False, True])
def test_link_analysis_uses_personal_source_duration_without_changing_catalog(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    has_imported_duration: bool,
) -> None:
    from app.analysis import enqueue_analysis_task

    slot = f"personal-duration-{has_imported_duration}"
    pipeline_id, asset_id = _seed_uploaded_pipeline(
        biz, slot=slot, status=rp.STATUS_IMPORTING, seconds=20
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET platform='douyin', video_id=%s, "
        "import_task_id='personal-import' WHERE id=%s",
        (slot, pipeline_id),
    )
    if not has_imported_duration:
        # 兼容尚未记录时长的旧导入资产，回落本人的成功解析回执。
        biz.execute("UPDATE assets SET metadata_json='{}' WHERE id=%s", (asset_id,))
    biz.execute(
        "INSERT INTO viral_videos (platform, video_id, title, duration_ms) "
        "VALUES ('douyin', %s, '运营标题', 6000)",
        (slot,),
    )
    biz.execute(
        "INSERT INTO viral_link_resolution_receipts (id, owner_user_id, "
        "idempotency_key, normalized_url, purpose, request_hash, status, "
        "lease_owner, lease_expires_at, response_json) "
        "VALUES (%s, %s, %s, 'https://example.com/video', 'replica', 'hash', "
        "'SUCCEEDED', 'test', now(), %s)",
        (
            f"receipt-{slot}",
            f"u-{slot}",
            f"receipt-{slot}",
            json.dumps(
                {
                    "item": {
                        "platform": "douyin",
                        "videoId": slot,
                        "durationMs": 31000 if has_imported_duration else 20000,
                    }
                }
            ),
        ),
    )
    monkeypatch.setattr(stages, "_video_duration_ms", real_video_duration_ms)
    monkeypatch.setattr(stages, "enqueue_analysis_task", enqueue_analysis_task)
    _stub_domains["sub_status"] = {
        ("viral_import_tasks", "personal-import"): ("SUCCEEDED", {"source_asset_id": asset_id})
    }
    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))
    assert result.kind == "advanced"
    task = biz.execute(
        "SELECT duration_seconds FROM analysis_tasks WHERE project_id=%s", (f"p-{slot}",)
    ).fetchone()
    # 导入已完成后再次解析得到其他时长，不能改写本次素材的分析/计费长度。
    assert task is not None and float(task["duration_seconds"]) == 20
    shared = biz.execute(
        "SELECT title, duration_ms FROM viral_videos WHERE platform='douyin' AND video_id=%s",
        (slot,),
    ).fetchone()
    assert shared is not None and shared["title"] == "运营标题" and shared["duration_ms"] == 6000


def test_uploaded_worker_skips_import_and_recovers_completed_analysis_without_recharging(
    biz: BusinessConnection, _stub_domains: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.analysis import enqueue_analysis_task

    slot = "upload-resume"
    pipeline_id, asset_id = _seed_uploaded_pipeline(biz, slot=slot, status=rp.STATUS_ENQUEUED)
    monkeypatch.setattr(stages, "enqueue_analysis_task", enqueue_analysis_task)
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "advanced"
    row = biz.execute(
        "SELECT status, import_task_id FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert (
        row is not None and row["status"] == rp.STATUS_IMPORTING and row["import_task_id"] is None
    )
    assert "import_enqueue_kwargs" not in _stub_domains

    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "advanced"
    task = biz.execute(
        "SELECT * FROM analysis_tasks WHERE project_id = %s", (f"p-{slot}",)
    ).fetchone()
    assert task is not None and task["asset_id"] == asset_id
    assert float(task["duration_seconds"]) == 8.123456
    assert task["request_id"] == f"pipeline:{pipeline_id}:analyze:0"
    assert (
        biz.execute(
            "SELECT count(*) FROM viral_import_tasks WHERE project_id = %s", (f"p-{slot}",)
        ).fetchone()[0]
        == 0
    )

    # 子任务已经成功而父引用丢失：恢复原收据，不重新创建付费分析。
    biz.execute("UPDATE analysis_tasks SET status = 'SUCCEEDED' WHERE id = %s", (task["id"],))
    biz.execute(
        "UPDATE replica_pipeline_tasks SET analysis_task_id = NULL WHERE id = %s", (pipeline_id,)
    )
    biz.execute("UPDATE assets SET metadata_json = '{}' WHERE id = %s", (asset_id,))
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "waiting"
    row = biz.execute(
        "SELECT analysis_task_id, stage_detail FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None and row["analysis_task_id"] == task["id"]
    assert row["stage_detail"]["sourceAssetId"] == asset_id
    assert (
        biz.execute(
            "SELECT count(*) FROM analysis_tasks WHERE project_id = %s", (f"p-{slot}",)
        ).fetchone()[0]
        == 1
    )
    assert (
        biz.execute(
            "SELECT count(*) FROM billing_operations WHERE user_id = %s AND service = 'analysis'",
            (f"u-{slot}",),
        ).fetchone()[0]
        == 1
    )
    wallet = biz.execute(
        "SELECT available_credits, reserved_credits FROM wallets WHERE user_id = %s", (f"u-{slot}",)
    ).fetchone()
    assert (
        wallet is not None and wallet["available_credits"] == 98 and wallet["reserved_credits"] == 2
    )


@pytest.mark.parametrize("status", [rp.STATUS_IMPORTING, rp.STATUS_ANALYZING])
@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("missing", "ASSET_NOT_FOUND"),
        ("pending", "REFERENCE_VIDEO_NOT_READY"),
        ("unknown", "ANALYSIS_DURATION_UNAVAILABLE"),
        ("short", "SOURCE_TOO_SHORT_FOR_GENERATION"),
        ("long", "SOURCE_TOO_LONG_FOR_GENERATION"),
        ("long-tier-disabled", "LONG_DURATION_TIER_DISABLED"),
    ],
)
def test_uploaded_worker_rechecks_source_before_first_analysis_and_retry(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    status: str,
    case: str,
    code: str,
) -> None:
    slot = f"upload-check-{status}-{case}"
    pipeline_id, asset_id = _seed_uploaded_pipeline(biz, slot=slot, status=status)
    if case == "missing":
        biz.execute("DELETE FROM assets WHERE id = %s", (asset_id,))
    elif case == "pending":
        biz.execute("UPDATE assets SET sha256 = '', size_bytes = 0 WHERE id = %s", (asset_id,))
    else:
        duration = {"short": 3.9995, "long": 30.001, "long-tier-disabled": 15.001}.get(case)
        biz.execute(
            "UPDATE assets SET metadata_json = %s WHERE id = %s",
            (json.dumps({} if duration is None else {"duration_seconds": duration}), asset_id),
        )
        if case == "long-tier-disabled":
            biz.execute(
                "UPDATE billing_tariffs SET enabled = false WHERE service = 'video_768p_long'"
            )
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "failed"
    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None and row["status"] == rp.STATUS_FAILED
    assert row["stage_detail"]["failureCode"] == code
    assert "analysis_enqueue_kwargs" not in _stub_domains


def test_uploaded_pipeline_never_adopts_manual_analysis_in_progress(
    biz: BusinessConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.analysis import enqueue_analysis_task

    slot = "manual-analysis"
    pipeline_id, asset_id = _seed_uploaded_pipeline(biz, slot=slot, status=rp.STATUS_IMPORTING)
    monkeypatch.setattr(stages, "enqueue_analysis_task", enqueue_analysis_task)
    manual, created = enqueue_analysis_task(
        biz,
        project_id=f"p-{slot}",
        asset_id=asset_id,
        created_by_user_id=f"u-{slot}",
        duration_seconds=8.123456,
        request_id="manual-request",
    )
    assert created
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "failed"
    row = biz.execute(
        "SELECT status, stage_detail, analysis_task_id FROM replica_pipeline_tasks WHERE id=%s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None and row["status"] == rp.STATUS_FAILED
    assert row["analysis_task_id"] is None
    assert row["stage_detail"]["failureCode"] == "ANALYSIS_CONTEXT_CONFLICT"
    tasks = biz.execute(
        "SELECT id, status FROM analysis_tasks WHERE project_id=%s", (f"p-{slot}",)
    ).fetchall()
    assert [(task["id"], task["status"]) for task in tasks] == [(manual["id"], "PENDING")]
    receipts = biz.execute(
        "SELECT source_id FROM billing_operations WHERE user_id=%s", (f"u-{slot}",)
    ).fetchall()
    assert [receipt["source_id"] for receipt in receipts] == [manual["id"]]


def test_uploaded_analysis_credit_rejection_rolls_back_unfunded_child(
    biz: BusinessConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.analysis import enqueue_analysis_task

    slot = "upload-no-credit"
    pipeline_id, _asset_id = _seed_uploaded_pipeline(
        biz, slot=slot, status=rp.STATUS_IMPORTING, credits=0
    )
    monkeypatch.setattr(stages, "enqueue_analysis_task", enqueue_analysis_task)
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "failed"
    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None and row["status"] == rp.STATUS_FAILED
    assert row["stage_detail"]["failureCode"] == "INSUFFICIENT_CREDITS"
    assert "积分不足" in row["stage_detail"]["failureMessage"]
    assert (
        biz.execute(
            "SELECT count(*) FROM analysis_tasks WHERE project_id = %s", (f"p-{slot}",)
        ).fetchone()[0]
        == 0
    )
    assert (
        biz.execute(
            "SELECT count(*) FROM billing_operations WHERE user_id = %s", (f"u-{slot}",)
        ).fetchone()[0]
        == 0
    )


def test_uploaded_analysis_explicit_retry_uses_next_operation_key(
    biz: BusinessConnection, _stub_domains: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.analysis import enqueue_analysis_task

    slot = "upload-retry"
    pipeline_id, asset_id = _seed_uploaded_pipeline(biz, slot=slot, status=rp.STATUS_IMPORTING)
    monkeypatch.setattr(stages, "enqueue_analysis_task", enqueue_analysis_task)
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "advanced"
    task = biz.execute(
        "SELECT * FROM analysis_tasks WHERE project_id = %s", (f"p-{slot}",)
    ).fetchone()
    assert task is not None
    biz.execute("UPDATE analysis_tasks SET status = 'FAILED' WHERE id = %s", (task["id"],))
    _stub_domains["sub_status"] = {
        ("analysis_tasks", str(task["id"])): (
            "FAILED",
            {"error_code": "ANALYSIS_TIMEOUT", "error_message_redacted": "超时", "retryable": 1},
        )
    }
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "retrying"
    _release_for_next_round(biz, pipeline_id)
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "waiting"
    tasks = biz.execute(
        "SELECT asset_id, request_id FROM analysis_tasks WHERE project_id = %s "
        "ORDER BY created_at, id",
        (f"p-{slot}",),
    ).fetchall()
    assert len(tasks) == 2 and all(task["asset_id"] == asset_id for task in tasks)
    assert {task["request_id"] for task in tasks} == {
        f"pipeline:{pipeline_id}:analyze:0",
        f"pipeline:{pipeline_id}:analyze:1",
    }


def test_import_running_waits(biz: BusinessConnection, _stub_domains: dict[str, Any]) -> None:
    biz.execute("DELETE FROM replica_pipeline_tasks")
    _seed_pipeline(biz, status=rp.STATUS_IMPORTING, slot="impw")
    biz.execute(
        "UPDATE replica_pipeline_tasks SET import_task_id = 'imp-1' WHERE id = %s",
        ("rplc-stg-impw",),
    )
    _stub_domains["sub_status"] = {("viral_import_tasks", "imp-1"): ("RUNNING", {})}
    lease = _acquire(biz, slot="impw")
    assert stages.run_pipeline_stage(biz, lease).kind == "waiting"


def test_import_success_enqueues_analysis_same_round(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    biz.execute("DELETE FROM replica_pipeline_tasks")
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_IMPORTING, slot="imps")
    biz.execute(
        "UPDATE replica_pipeline_tasks SET import_task_id = 'imp-1' WHERE id = %s",
        (pipeline_id,),
    )
    _stub_domains["sub_status"] = {
        ("viral_import_tasks", "imp-1"): (
            "SUCCEEDED",
            {"source_asset_id": "asset-1", "error_code": None, "retryable": 0},
        )
    }
    lease = _acquire(biz, slot="imps")
    assert stages.run_pipeline_stage(biz, lease).kind == "advanced"
    row = biz.execute(
        "SELECT status, analysis_task_id, stage_detail FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    assert row["status"] == rp.STATUS_ANALYZING and row["analysis_task_id"] == "ana-1"
    detail = row["stage_detail"] if isinstance(row["stage_detail"], dict) else {}
    assert detail.get("sourceAssetId") == "asset-1"


def test_import_failure_surfaces_retryable(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    biz.execute("DELETE FROM replica_pipeline_tasks")
    _seed_pipeline(biz, status=rp.STATUS_IMPORTING, slot="impf")
    biz.execute(
        "UPDATE replica_pipeline_tasks SET import_task_id = 'imp-1' WHERE id = %s",
        ("rplc-stg-impf",),
    )
    _stub_domains["sub_status"] = {
        ("viral_import_tasks", "imp-1"): (
            "FAILED",
            {"error_code": "IMPORT_TIMEOUT", "error_message_redacted": "超时", "retryable": 1},
        )
    }
    lease = _acquire(biz, slot="impf")
    result = stages.run_pipeline_stage(biz, lease)
    assert result.kind == "failed"
    assert result.failure_code == "IMPORT_TIMEOUT" and result.retryable


def test_analysis_success_advances_to_script(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    biz.execute("DELETE FROM replica_pipeline_tasks")
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_ANALYZING, slot="ana")
    biz.execute(
        "UPDATE replica_pipeline_tasks SET analysis_task_id = 'ana-1' WHERE id = %s",
        (pipeline_id,),
    )
    # 真实契约（评审 A-r1#1）：result_version_id 是 analysis 版本；shot card
    # 通过 payload.source_analysis_version_id 反查——用真库 versions 行验证。
    import json as _json

    biz.execute(
        "INSERT INTO versions (id, project_id, asset_id, kind, version_number, "
        "payload_json, created_by_user_id) VALUES (%s, %s, NULL, 'analysis', 1, %s, %s) "
        "ON CONFLICT (id) DO NOTHING",
        ("ana-ver-1", "p-ana", _json.dumps({"analysis": {"original_script": "文案"}}), "u-ana"),
    )
    biz.execute(
        "INSERT INTO versions (id, project_id, asset_id, kind, version_number, "
        "payload_json, created_by_user_id) VALUES (%s, %s, NULL, 'shot_card', 2, %s, %s) "
        "ON CONFLICT (id) DO NOTHING",
        (
            "shot-1",
            "p-ana",
            _json.dumps({"source_analysis_version_id": "ana-ver-1", "shots": []}),
            "u-ana",
        ),
    )
    _stub_domains["sub_status"] = {
        ("analysis_tasks", "ana-1"): (
            "SUCCEEDED",
            {"result_version_id": "ana-ver-1", "error_code": None, "retryable": 0},
        )
    }
    lease = _acquire(biz, slot="ana")
    assert stages.run_pipeline_stage(biz, lease).kind == "advanced"
    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None and row["status"] == rp.STATUS_SCRIPT_VERSIONING
    detail = row["stage_detail"] if isinstance(row["stage_detail"], dict) else {}
    assert detail.get("analysisVersionId") == "ana-ver-1"
    assert detail.get("shotCardVersionId") == "shot-1"


def test_analysis_conflict_keeps_results_and_uses_corrected_latest_card(
    biz: BusinessConnection, _stub_domains: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    slot = "motion-review"
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_ANALYZING, slot=slot)
    biz.execute(
        "UPDATE replica_pipeline_tasks SET analysis_task_id='review-analysis' WHERE id=%s",
        (pipeline_id,),
    )
    analysis_id = "motion-review-analysis"
    shot = {
        "shot_id": "s1",
        "start_time": 0,
        "end_time": 8,
        "person_count": 1,
        "action": "人物从院子走向门口",
        "spoken_text": "核对后的文案",
        "motion": {"subject_motion_state": "STATIC", "subject_direction": "none"},
    }
    biz.execute(
        "INSERT INTO versions(id,project_id,kind,version_number,payload_json) "
        "VALUES(%s,%s,'analysis',1,%s)",
        (analysis_id, f"p-{slot}", json.dumps({"analysis": {"original_script": "旧文案"}})),
    )
    payload = {
        "source_analysis_version_id": analysis_id,
        "duration_seconds": 8,
        "original_script": "核对后的文案",
        "shots": [shot],
    }
    biz.execute(
        "INSERT INTO versions(id,project_id,kind,version_number,payload_json) "
        "VALUES('review-card-1',%s,'shot_card',1,%s)",
        (f"p-{slot}", json.dumps(payload)),
    )
    _stub_domains["sub_status"] = {
        ("analysis_tasks", "review-analysis"): ("SUCCEEDED", {"result_version_id": analysis_id})
    }
    monkeypatch.setattr(stages, "_version_payload", real_version_payload)
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "waiting"
    row = biz.execute("SELECT * FROM replica_pipeline_tasks WHERE id=%s", (pipeline_id,)).fetchone()
    assert row is not None and row["status"] == rp.STATUS_ANALYZING
    assert row["stage_detail"]["storyboardReview"]["issues"][0]["shot_id"] == "s1"
    assert "first_frame_enqueue_kwargs" not in _stub_domains
    assert "analysis_enqueue_kwargs" not in _stub_domains
    assert row["suspended_at"] is None

    # 保存新卡后，只向前推进；已有拆解和任务编号不会被清空或重复提交。
    shot["motion"] = {"subject_motion_state": "WALKING", "subject_direction": "away_from_camera"}
    biz.execute(
        "INSERT INTO versions(id,project_id,kind,version_number,payload_json) "
        "VALUES('review-card-2',%s,'shot_card',2,%s)",
        (f"p-{slot}", json.dumps(payload)),
    )
    _release_for_next_round(biz, pipeline_id)
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "advanced"
    row = biz.execute("SELECT * FROM replica_pipeline_tasks WHERE id=%s", (pipeline_id,)).fetchone()
    assert row is not None and row["status"] == rp.STATUS_SCRIPT_VERSIONING
    assert row["analysis_task_id"] == "review-analysis"
    assert row["stage_detail"]["shotCardVersionId"] == "review-card-2"
    assert "storyboardReview" not in row["stage_detail"]
    _release_for_next_round(biz, pipeline_id)
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "advanced"
    assert _stub_domains["script_request"].text == "核对后的文案"


def test_resume_consumes_analysis_completed_during_suspension(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """挂起期间子任务完成 → 重开恢复 → 编排消费产物断点续跑（M6b #3）.

    验收口径（方案 §5.3/§9）：挂起不清空已落库产物；恢复后按子任务引用的
    result_version_id 继续推进，不产生孤儿引用，也不重复付费。
    """
    import json as _json

    biz.execute("DELETE FROM replica_pipeline_tasks")
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_ANALYZING, slot="susp-ana")
    biz.execute(
        "UPDATE replica_pipeline_tasks SET analysis_task_id = 'ana-susp',"
        " suspended_at = now() - interval '5 minutes' WHERE id = %s",
        (pipeline_id,),
    )
    # 子任务在挂起窗口内完成并落库版本（产物已在版本链中）。
    biz.execute(
        "INSERT INTO versions (id, project_id, asset_id, kind, version_number, "
        "payload_json, created_by_user_id) VALUES (%s, %s, NULL, 'analysis', 1, %s, %s) "
        "ON CONFLICT (id) DO NOTHING",
        (
            "ana-susp-ver",
            "p-susp-ana",
            _json.dumps({"analysis": {"original_script": "挂起期间完成"}}),
            "u-susp-ana",
        ),
    )
    biz.execute(
        "INSERT INTO versions (id, project_id, asset_id, kind, version_number, "
        "payload_json, created_by_user_id) VALUES (%s, %s, NULL, 'shot_card', 2, %s, %s) "
        "ON CONFLICT (id) DO NOTHING",
        (
            "shot-susp",
            "p-susp-ana",
            _json.dumps({"source_analysis_version_id": "ana-susp-ver", "shots": []}),
            "u-susp-ana",
        ),
    )
    # 开关重开：清挂起屏障并重设轮询（累计挂起时长）。
    rp.resume_from_suspension(biz, pipeline_id)
    biz.commit()
    _stub_domains["sub_status"] = {
        ("analysis_tasks", "ana-susp"): (
            "SUCCEEDED",
            {"result_version_id": "ana-susp-ver", "error_code": None, "retryable": 0},
        )
    }
    lease = _acquire(biz, slot="susp-ana")
    assert stages.run_pipeline_stage(biz, lease).kind == "advanced"
    row = biz.execute(
        "SELECT status, suspended_at, stage_detail FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    assert row["status"] == rp.STATUS_SCRIPT_VERSIONING
    assert row["suspended_at"] is None
    detail = row["stage_detail"] if isinstance(row["stage_detail"], dict) else {}
    assert detail.get("analysisVersionId") == "ana-susp-ver"
    assert detail.get("shotCardVersionId") == "shot-susp"


def test_script_bridge_uses_original_script(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    biz.execute("DELETE FROM replica_pipeline_tasks")
    pipeline_id = _seed_pipeline(
        biz,
        status=rp.STATUS_SCRIPT_VERSIONING,
        slot="scr",
        stage_detail={"shotCardVersionId": "shot-1", "analysisVersionId": "ana-ver-1"},
    )
    _stub_domains["version_payload"] = {
        "ana-ver-1": {"analysis": {"original_script": "  口播文案  "}}
    }
    lease = _acquire(biz, slot="scr")
    assert stages.run_pipeline_stage(biz, lease).kind == "advanced"
    request = _stub_domains["script_request"]
    assert request.source == "original" and request.text == "口播文案"
    row = biz.execute(
        "SELECT status, script_version_id FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    assert row["status"] == rp.STATUS_FIRST_FRAMING and row["script_version_id"] == "scr-1"


def test_script_bridge_conflict_stops_without_repeating_paid_work(
    biz: BusinessConnection, _stub_domains: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import HTTPException

    pipeline_id = _seed_pipeline(
        biz,
        status=rp.STATUS_SCRIPT_VERSIONING,
        slot="script-conflict",
        stage_detail={"shotCardVersionId": "shot-1", "analysisVersionId": "ana-ver-1"},
    )
    _stub_domains["version_payload"] = {"ana-ver-1": {"analysis": {"original_script": "文案"}}}

    def stale_script(conn: BusinessConnection, **kwargs: Any) -> None:
        raise HTTPException(409, detail={"code": "SHOT_CARD_STALE", "message": "internal detail"})

    monkeypatch.setattr(stages, "create_script_version", stale_script)
    lease = _acquire(biz, slot="script-conflict")
    assert stages.drive_pipeline_once(biz, lease) == "failed"
    row = biz.execute(
        "SELECT * FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None and row["status"] == rp.STATUS_FAILED
    assert row["stage_detail"]["failureCode"] == "SHOT_CARD_STALE"
    assert "分镜" in row["stage_detail"]["failureMessage"]
    assert row["stage_detail"]["retryable"] is False
    assert row["locked_by"] is None and row["finished_at"] is not None
    assert row["script_version_id"] is None and row["first_frame_task_id"] is None
    assert rp.acquire_replica_pipeline(biz, worker_id="w2") is None


def test_script_bridge_empty_copy_uses_no_narration(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    biz.execute("DELETE FROM replica_pipeline_tasks")
    _seed_pipeline(
        biz,
        status=rp.STATUS_SCRIPT_VERSIONING,
        slot="scr0",
        stage_detail={"shotCardVersionId": "shot-1", "analysisVersionId": "ana-ver-1"},
    )
    _stub_domains["version_payload"] = {"ana-ver-1": {"analysis": {"original_script": ""}}}
    lease = _acquire(biz, slot="scr0")
    assert stages.run_pipeline_stage(biz, lease).kind == "advanced"
    assert _stub_domains["script_request"].source == "no_narration"


def _seed_first_framing_done_stages(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    *,
    slot: str,
) -> str:
    """跑到 FIRST_FRAMING 并完成源帧段：返回 pipeline id（候选待入队）."""
    pipeline_id = _seed_pipeline(
        biz,
        status=rp.STATUS_FIRST_FRAMING,
        slot=slot,
        stage_detail={
            "sourceAssetId": "asset-1",
            "shotCardVersionId": "shot-1",
            "analysisVersionId": "ana-ver-1",
        },
    )
    _stub_domains["sub_status"] = {
        ("source_frame_tasks", "sf-1"): (
            "SUCCEEDED",
            {"result_version_id": "sfc-1", "error_code": None, "retryable": 0},
        )
    }
    _stub_domains["version_payload"] = {
        "shot-1": {
            "duration_seconds": _stub_domains.get("duration_ms", 8000) / 1000,
            "shots": [{"start_time": 0, "end_time": 8, "person_count": 1, "subject": "讲解人"}],
        },
        "sfc-1": {
            "candidates": [
                {
                    "asset_id": "sfb",
                    "timestamp_seconds": 2.0,
                    "semantic_assessment": {
                        "person_count": 1,
                        "motion_blur_detected": False,
                    },
                },
                {
                    "asset_id": "sfa",
                    "timestamp_seconds": 0.0,
                    "semantic_assessment": {
                        "person_count": 1,
                        "motion_blur_detected": False,
                    },
                },
            ]
        },
    }
    return pipeline_id


@pytest.mark.parametrize(
    ("function_name", "code"),
    [
        ("enqueue_source_frame_task", "SOURCE_FRAME_TASK_IDEMPOTENCY_CONFLICT"),
        ("confirm_source_frame", "SOURCE_FRAME_CANDIDATE_NOT_FOUND"),
        ("confirm_first_frame", "FIRST_FRAME_CANDIDATES_STALE"),
    ],
)
def test_first_frame_input_changes_stop_without_repeating_work(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    function_name: str,
    code: str,
) -> None:
    from fastapi import HTTPException

    slot = f"ff-stale-{function_name}"
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot=slot)

    def stale(*args: Any, **kwargs: Any) -> None:
        raise HTTPException(409, detail={"code": code, "message": "internal stale input"})

    monkeypatch.setattr(stages, function_name, stale)
    if function_name != "enqueue_source_frame_task":
        assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "waiting"
        _release_for_next_round(biz, pipeline_id)
    if function_name == "confirm_first_frame":
        assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "waiting"
        _release_for_next_round(biz, pipeline_id)
        _stub_domains["sub_status"][("first_frame_tasks", "ff-1")] = (
            "SUCCEEDED",
            {"result_version_id": "ffc-1"},
        )
        _stub_domains["version_payload"]["ffc-1"] = {
            "candidates": [{"asset_id": "first", "quality": {"passed": True}}]
        }
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "failed"
    result = biz.execute(
        "SELECT status, stage_detail, locked_by FROM replica_pipeline_tasks WHERE id=%s",
        (pipeline_id,),
    ).fetchone()
    assert result["status"] == rp.STATUS_FAILED and result["locked_by"] is None
    assert result["stage_detail"]["failureCode"] == code
    assert "internal" not in result["stage_detail"]["failureMessage"]
    assert "compile_request" not in _stub_domains


def test_first_framing_source_stage_picks_opening_frame(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    biz.execute("DELETE FROM replica_pipeline_tasks")
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot="ff1")
    # 第一轮：入队源帧任务（waiting）。
    lease = _acquire(biz, slot="ff1")
    assert stages.run_pipeline_stage(biz, lease).kind == "waiting"
    _release_for_next_round(biz, pipeline_id)
    # 第二轮：源帧完成 → 选开场帧（timestamp 最小者 sfa）→ 入队候选（waiting）。
    lease = _acquire(biz, slot="ff1")
    result = stages.run_pipeline_stage(biz, lease)
    assert result.kind == "waiting", result
    kwargs = _stub_domains["source_confirm_kwargs"]
    assert kwargs["source_frame_asset_id"] == "sfa"
    assert _stub_domains["first_frame_enqueue_kwargs"]["quantity"] == 3
    assert _stub_domains["first_frame_enqueue_kwargs"]["shot_card_version_id"] == "shot-1"
    row = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None
    detail = row["stage_detail"] if isinstance(row["stage_detail"], dict) else {}
    first_frame = detail.get("firstFrame", {})
    assert first_frame.get("substage") == "candidates"
    assert first_frame.get("candidateTaskId") == "ff-1"


@pytest.mark.parametrize(
    "subject", ["多人", "一家人", "一家四口", "四个人", "4人", "男子", "讲解者", "女子", "左侧两人"]
)
def test_first_framing_rejects_generic_multi_person_subject_before_paid_generation(
    biz: BusinessConnection, _stub_domains: dict[str, Any], subject: str
) -> None:
    biz.execute("DELETE FROM replica_pipeline_tasks")
    slot = f"ff-generic-{len(subject)}-{ord(subject[0])}"
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot=slot)
    _stub_domains["version_payload"]["shot-1"]["shots"][0].update(
        {"person_count": 4, "subject": subject}
    )
    stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))
    _release_for_next_round(biz, pipeline_id)

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "failed"
    assert result.failure_code == "FIRST_FRAME_OPENING_UNVERIFIED"
    assert "first_frame_enqueue_kwargs" not in _stub_domains


def test_group_target_resolves_only_a_distinguishable_visible_primary() -> None:
    shot = {
        "subject": "讲解者",
        "person_count": 2,
        "facts": {
            "primary_subject_id": "s1",
            "subjects": [
                {"subject_id": "s1", "kind": "PERSON", "visibility": "VISIBLE", "label": "讲解者"},
                {"subject_id": "s2", "kind": "PERSON", "visibility": "VISIBLE", "label": "游客"},
            ],
        },
    }
    # 角色称呼没有视觉线索，但标签在画面里唯一，结构化事实足以定位（2026-12-19 口径）。
    assert stages._opening_subject_is_specific(shot)
    # 标签重复时结构化事实分不出主角指谁。
    shot["facts"]["subjects"][1]["label"] = "讲解者"
    assert not stages._opening_subject_is_specific(shot)
    shot["facts"]["subjects"][1]["label"] = "游客"
    shot["subject"] = "最左侧的讲解者"
    shot["facts"]["subjects"][0]["label"] = shot["subject"]
    assert stages._opening_subject_is_specific(shot)
    shot["facts"]["subjects"][1]["label"] = shot["subject"]
    assert not stages._opening_subject_is_specific(shot)
    shot["facts"]["subjects"][1]["label"] = "游客"
    shot["facts"]["subjects"][0]["visibility"] = "OFFSCREEN"
    assert not stages._opening_subject_is_specific(shot)


@pytest.mark.parametrize(
    ("label", "other", "specific"),
    [
        ("穿白色衬衫的男讲解员", "穿蓝色衬衫的男讲解员", True),
        ("穿红外套的女子", "穿灰西装的男子", True),
        ("画面偏左的主讲人", "画面偏右的游客", True),
        ("穿黑色上衣的男士", "穿黑色上衣的讲解员", False),
        # 同色同款的否决只认「穿 + 颜色紧接款式」：上一行被拒；下面两行分别是换了
        # 动词、省略「穿」字的同色描述，认不出就不否决。这是已知边界而非目标，
        # 用对称用例钉住，改规则时必须连带改这里。
        ("穿白色衬衫的男讲解员", "白衬衫的同事", False),
        ("白衣男子", "穿白衣的男子", True),
        ("穿白色上衣的两个人", "穿灰衣的男子", False),
        ("穿红色外套的男子和同事", "游客", False),
        # 结构化事实已确认主角标签唯一后，弱描述也算可定位（2026-12-19 口径变更）：
        # 「穿上衣的男子」靠标签区分角色，「白色建筑前的男子」本身就是位置描述。
        ("穿上衣的男子", "游客", True),
        ("穿蓝色衬衫的男讲解员", "穿蓝色衬衫的男讲解员", False),
        ("白色建筑前的男子", "游客", True),
        ("穿黑色外套的男子", "一名黑衣游客", False),
        ("穿白衬衫的男子", "穿同款同色衬衫的另一名男子", False),
        ("画面偏左的白衣男子", "画面偏左穿白衣的男子", False),
        ("画面偏左的男子", "左侧的游客", False),
        ("画面居中的讲解员", "中间的讲解员", False),
        ("穿红外套的两位讲解员", "游客", False),
        ("穿红外套的两名讲解员", "游客", False),
        ("穿红外套的三位导游", "游客", False),
        ("穿红外套的两位", "游客", False),
        ("穿白色上衣的男士", "穿白色短袖的男子", False),
        ("最左侧穿白色上衣的男士", "右侧穿白色短袖的男子", True),
        # 共用位置词不是一票否决：描述里还有词表线索，或衣着颜色能区分，照样可定位。
        ("中间戴着安全帽的主持人", "中间的游客", True),
        ("画面偏左穿红色外套的男子", "画面偏左的游客", True),
        # 「和 / 与 / 以及」连接衣着、配饰、道具时不是多人并列（2026-12-23 生产误杀）。
        ("画面前景身穿黄色反光背心与黑色短袖的男子", "背景施工人员", True),
        ("戴安全帽与墨镜的主讲人", "游客", True),
        ("手持话筒与花束的主持人", "游客", True),
        ("穿西装和衬衫的男子", "游客", True),
        # 并列词出现在衣着修饰语之外，仍按多人并列拦下。
        ("穿红色外套的男子与同事", "游客", False),
        ("穿红色外套的男子以及同事", "游客", False),
        ("男子与女子", "游客", False),
        ("穿西装与打领带的男子和同事", "游客", False),
    ],
)
def test_opening_subject_rejects_only_true_ambiguity(
    label: str, other: str, specific: bool
) -> None:
    shot = {
        "subject": label,
        "person_count": 2,
        "facts": {
            "primary_subject_id": "p1",
            "subjects": [
                {"subject_id": "p1", "kind": "PERSON", "visibility": "VISIBLE", "label": label},
                {"subject_id": "p2", "kind": "PERSON", "visibility": "PARTIAL", "label": other},
            ],
        },
    }
    assert stages._opening_subject_is_specific(shot) is specific
    shot["facts"]["primary_subject_id"] = "p2"
    assert not stages._opening_subject_is_specific(shot)


@pytest.mark.parametrize(
    ("label", "others"),
    [
        # 2026-12 生产取证：一键复刻 15 条「主体未确认」全部满足结构化唯一主角条件，
        # 却被词表误拒——动词表只认「穿着/戴着」、服饰表只认固定款式、定位表不含「左前方」。
        ("主讲人", ["后景施工工人"]),
        ("戴白色安全帽的女性主讲人", ["右后方背景中的施工人员"]),
        ("戴白色安全帽的女主持", ["背景戴安全帽工人"]),
        ("骑车男子", ["后座女子"]),
        ("驾驶电动车的男子", ["电动车后座的女子"]),
        ("穿黄色反光背心的骑车男子", ["坐在后座穿黄色反光背心的女子"]),
        ("穿驼色西装的主讲女性", ["背景穿橙色工装的工人"]),
        (
            "穿棕色外套米色短裙的主讲女子",
            ["左侧墙根下坐着的老人甲", "左侧墙根下坐着的老人乙", "左侧更边缘处坐着的老人丙"],
        ),
        ("穿棕色短外套的讲解女子", ["背景路边坐着的老人甲", "背景路边坐着的老人乙"]),
        ("穿格子长袖衬衫的年轻村民", ["穿深绿色外套的老年村民"]),
        ("穿黄色反光背心的主讲男子", ["左后方施工现场工人"]),
        (
            "主讲人（穿深色西装男子）",
            [
                "主讲人左后方中年男子甲",
                "主讲人左后方中年男子乙",
                "主讲人右后方中年男子丙",
                "主讲人右后方中年男子丁",
                "画面右边缘中年男子戊",
            ],
        ),
        (
            "画面左前方穿深灰色开衫的老妇人",
            [
                "中间穿米色盘扣上衣的老妇人",
                "右后方穿蓝色短袖衬衫的男子",
                "右前景穿橙色短袖的男士背影",
            ],
        ),
        ("画面中央身穿驼色西装套装、系领巾的女士", ["主讲人身后身穿橙色连体工装的施工人员"]),
    ],
)
def test_opening_subject_trusts_unique_primary_from_structured_facts(
    label: str, others: list[str]
) -> None:
    subjects = [{"subject_id": "p1", "kind": "PERSON", "visibility": "VISIBLE", "label": label}]
    subjects += [
        {
            "subject_id": f"p{i + 2}",
            "kind": "PERSON",
            "visibility": "PARTIAL" if i == len(others) - 1 else "VISIBLE",
            "label": other,
        }
        for i, other in enumerate(others)
    ]
    shot = {
        "subject": label,
        "person_count": len(subjects),
        "facts": {"primary_subject_id": "p1", "subjects": subjects},
    }
    assert stages._opening_subject_is_specific(shot)
    # 主角不是画面里标签对应的那个人时，结构化事实不再背书。
    shot["facts"]["primary_subject_id"] = "p2"
    assert not stages._opening_subject_is_specific(shot)


def test_opening_subject_without_facts_still_requires_listed_visual_cue() -> None:
    shot = {"subject": "戴白色安全帽的主讲人", "person_count": 2}
    assert not stages._opening_subject_is_specific(shot)
    shot["subject"] = "戴着安全帽的主讲人"
    assert stages._opening_subject_is_specific(shot)
    # 没有结构化事实时没有「单个主体」的背书，顿号是这条路径上唯一的多人并列守卫。
    shot["subject"] = "左侧的男子、女子"
    assert not stages._opening_subject_is_specific(shot)
    # 衣着修饰语里的「与」连接的是衣物，不是多人并列。
    shot["subject"] = "身穿黄色反光背心与黑色短袖的男子"
    assert stages._opening_subject_is_specific(shot)
    shot["subject"] = "左侧的男子与女子"
    assert not stages._opening_subject_is_specific(shot)


@pytest.mark.parametrize("with_facts", [True, False])
def test_first_framing_gate_follows_structured_facts(
    biz: BusinessConnection, _stub_domains: dict[str, Any], with_facts: bool
) -> None:
    biz.execute("DELETE FROM replica_pipeline_tasks")
    slot = f"ff-structured-subject-{int(with_facts)}"
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot=slot)
    label = "戴白色安全帽的女性主讲人"
    opening = _stub_domains["version_payload"]["shot-1"]["shots"][0]
    opening.update(person_count=2, subject=label)
    if with_facts:
        opening["facts"] = {
            "primary_subject_id": "p1",
            "subjects": [
                {"subject_id": "p1", "kind": "PERSON", "visibility": "VISIBLE", "label": label},
                {
                    "subject_id": "p2",
                    "kind": "PERSON",
                    "visibility": "VISIBLE",
                    "label": "右后方背景中的施工人员",
                },
            ],
        }
    _stub_domains["version_payload"]["sfc-1"]["candidates"] = [
        {
            "asset_id": "sfa",
            "timestamp_seconds": 0.0,
            "semantic_assessment": {"person_count": 2, "motion_blur_detected": False},
        }
    ]

    # 第一轮只入队源帧抽取；第二轮源帧完成，才轮到主体闸门。
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    _release_for_next_round(biz, pipeline_id)
    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    if with_facts:
        # 描述没命中任何词表，但结构化事实已确认主角：闸门放行，确认开场帧继续准备首帧。
        assert result.kind == "waiting", result
        assert _stub_domains["source_confirm_kwargs"]["source_frame_asset_id"] == "sfa"
    else:
        # 同一段描述没有结构化事实背书时，闸门仍在付费前拦住。
        assert result.kind == "failed"
        assert result.failure_code == "FIRST_FRAME_OPENING_UNVERIFIED"
        assert "source_confirm_kwargs" not in _stub_domains


def test_first_framing_tries_clear_aligned_opening_in_same_extraction(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    biz.execute("DELETE FROM replica_pipeline_tasks")
    slot = "ff-opening-selection"
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot=slot)
    opening = _stub_domains["version_payload"]["shot-1"]["shots"][0]
    opening.update(person_count=2, subject="最左侧的主讲人", end_time=0.21)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    requested = _stub_domains["source_enqueue_kwargs"]["timestamps_seconds"]
    assert requested and len(requested) <= 5
    assert len({t for t in requested if 0 <= t < 0.21}) >= 3
    assert requested[0] == 0
    _release_for_next_round(biz, pipeline_id)
    versions = _stub_domains["version_payload"]
    versions["sfc-1"] = {
        "semantic_quality_status": "VERIFIED",
        "candidates": [
            {
                "asset_id": key,
                "timestamp_seconds": t,
                "semantic_assessment": {
                    "person_count": people,
                    "motion_blur_detected": blurred,
                    "face_clarity_score": clarity,
                    "unobstructed_score": clarity,
                    "person_visibility_score": clarity,
                    "pose_suitability_score": clarity,
                },
            }
            for key, t, people, blurred, clarity in [
                ("empty", 0, 0, False, 1.0),
                ("blur", 0.06, 2, True, 1.0),
                ("unclear", 0.12, 2, False, 0.38),
                ("best", 0.18, 2, False, 0.88),
                ("cut", 0.24, 2, False, 1.0),
                ("late", 0.5, 2, False, 1.0),
            ]
        ],
    }
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    assert _stub_domains["source_confirm_kwargs"]["source_frame_asset_id"] == "best"
    assert _stub_domains["first_frame_enqueue_kwargs"]["quantity"] == 3


def test_first_framing_counts_people_in_the_selected_frame(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """分镜统计整段镜头的人数；开场这一帧有人且清晰即可，人数以画面实测为准。"""
    biz.execute("DELETE FROM replica_pipeline_tasks")
    slot = "ff-frame-count"
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot=slot)
    _stub_domains["version_payload"]["shot-1"]["shots"][0].update(
        person_count=4, subject="最左侧穿红衣的讲解者"
    )
    _stub_domains["version_payload"]["sfc-1"] = {
        "semantic_quality_status": "VERIFIED",
        "candidates": [
            {
                "asset_id": key,
                "timestamp_seconds": timestamp,
                "semantic_assessment": {
                    "person_count": people,
                    "motion_blur_detected": blurred,
                    "face_clarity_score": clarity,
                },
            }
            for key, timestamp, people, blurred, clarity in [
                ("crowded", 0.0, 6, False, 0.3),
                ("empty", 0.06, 0, False, 0.9),
                ("blurred", 0.12, 2, True, 0.9),
                ("fewer", 0.18, 2, False, 0.9),
            ]
        ],
    }
    stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))
    _release_for_next_round(biz, pipeline_id)

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    # 分镜 4 人，画面实测 6 人或 2 人都可用（选更清晰的）；无人和模糊的画面仍然排除。
    assert result.kind == "waiting", result
    assert _stub_domains["source_confirm_kwargs"]["source_frame_asset_id"] == "fewer"
    row = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row["stage_detail"]["firstFrame"]["expectedPersonCount"] == 2
    # 开场 0.25 秒内已有可用画面：不补抽。
    assert _stub_domains["source_enqueue_count"] == 1


def _blurred_candidate(key: str, timestamp: float, people: int = 1) -> dict[str, Any]:
    return {
        "asset_id": key,
        "timestamp_seconds": timestamp,
        "semantic_assessment": {"person_count": people, "motion_blur_detected": True},
    }


def _clear_candidate(
    key: str, timestamp: float, people: int = 1, clarity: float | None = None
) -> dict[str, Any]:
    assessment: dict[str, Any] = {"person_count": people, "motion_blur_detected": False}
    if clarity is not None:
        assessment["face_clarity_score"] = clarity
    return {"asset_id": key, "timestamp_seconds": timestamp, "semantic_assessment": assessment}


def test_first_framing_extracts_later_frames_when_the_opening_has_no_usable_frame(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """开场 0.25 秒内没有清晰且有人的画面时往后补抽一次；0.45 秒那一帧可用就选它。"""
    from app.source_frames import REPLICA_OPENING_FALLBACK_TIMESTAMPS

    biz.execute("DELETE FROM replica_pipeline_tasks")
    slot = "ff-later-frames"
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot=slot)
    _stub_domains["version_payload"]["sfc-1"]["candidates"] = [_blurred_candidate("blurred", 0.0)]
    stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))
    _release_for_next_round(biz, pipeline_id)

    # 第二轮：开场五帧都不可用，只补抽 0.3–0.9 秒，不选帧、不付费。
    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))
    assert result.kind == "waiting", result
    kwargs = _stub_domains["source_enqueue_kwargs"]
    assert kwargs["timestamps_seconds"] == REPLICA_OPENING_FALLBACK_TIMESTAMPS
    assert kwargs["idempotency_key"] == rp.stage_operation_key(
        pipeline_id, f"{rp.STAGE_FIRST_FRAME}:source:fallback", 0
    )
    assert "source_confirm_kwargs" not in _stub_domains
    assert "first_frame_enqueue_kwargs" not in _stub_domains
    row = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row["stage_detail"]["firstFrame"]["sourceFrameFallbackTaskId"] == "sf-2"

    _stub_domains["sub_status"][("source_frame_tasks", "sf-2")] = (
        "SUCCEEDED",
        {"result_version_id": "sfc-2", "error_code": None, "retryable": 0},
    )
    _stub_domains["version_payload"]["sfc-2"] = {
        "semantic_quality_status": "VERIFIED",
        "candidates": [
            _blurred_candidate("still-blurred", 0.3),
            _clear_candidate("later", 0.45),
            # 补抽的画面同样要落在第一镜头内、不晚于 1 秒。给它们最高的清晰度：
            # 排序按清晰度优先，没被排除的话胜出的会是它们而不是 0.45 秒这一帧。
            _clear_candidate("past-the-tolerance", 1.2, clarity=0.99),
            _clear_candidate("past-the-shot", 9.0, clarity=0.99),
        ],
    }
    _release_for_next_round(biz, pipeline_id)

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "waiting", result
    assert _stub_domains["source_confirm_kwargs"]["source_frame_asset_id"] == "later"
    assert _stub_domains["first_frame_enqueue_kwargs"]["quantity"] == 3
    row = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    first_frame = row["stage_detail"]["firstFrame"]
    assert first_frame["sourceFrameTimeSeconds"] == 0.45
    assert first_frame["expectedPersonCount"] == 1


@pytest.mark.parametrize("end_time", [0.2, 0.28])
def test_first_framing_skips_later_frames_when_the_first_shot_is_too_short(
    biz: BusinessConnection, _stub_domains: dict[str, Any], end_time: float
) -> None:
    """第一镜头还没到补抽的最早一帧（0.3 秒）就结束时，没有可补抽的区间，不白抽白检。"""
    biz.execute("DELETE FROM replica_pipeline_tasks")
    slot = f"ff-short-opening-{end_time}"
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot=slot)
    _stub_domains["version_payload"]["shot-1"]["shots"][0]["end_time"] = end_time
    _stub_domains["version_payload"]["sfc-1"]["candidates"] = [_blurred_candidate("blurred", 0.0)]
    stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))
    _release_for_next_round(biz, pipeline_id)

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "failed"
    assert result.failure_code == "FIRST_FRAME_ALIGNMENT_REQUIRED"
    assert _stub_domains["source_enqueue_count"] == 1


def test_first_framing_explains_when_no_later_frame_shows_a_clear_person(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """开场 0.25 秒内和补抽的 0.3–0.9 秒都没有清晰且有人的画面时才停下。"""
    biz.execute("DELETE FROM replica_pipeline_tasks")
    slot = "ff-no-clear-person"
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot=slot)
    _stub_domains["version_payload"]["sfc-1"]["candidates"] = [
        _clear_candidate("empty", 0.0, people=0),
        _blurred_candidate("blurred", 0.06),
    ]
    stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))
    _release_for_next_round(biz, pipeline_id)

    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    _stub_domains["sub_status"][("source_frame_tasks", "sf-2")] = (
        "SUCCEEDED",
        {"result_version_id": "sfc-2", "error_code": None, "retryable": 0},
    )
    _stub_domains["version_payload"]["sfc-2"] = {
        "semantic_quality_status": "VERIFIED",
        "candidates": [
            _clear_candidate("still-empty", 0.3, people=0),
            _blurred_candidate("still-blurred", 0.6),
        ],
    }
    _release_for_next_round(biz, pipeline_id)

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "failed"
    assert result.failure_code == "FIRST_FRAME_ALIGNMENT_REQUIRED"
    assert "1 秒" in result.failure_message
    assert "清晰" in result.failure_message and "有人" in result.failure_message
    assert "source_confirm_kwargs" not in _stub_domains
    assert "first_frame_enqueue_kwargs" not in _stub_domains


@pytest.mark.parametrize("quality", ["UNAVAILABLE", "NOT_REQUESTED"])
def test_partial_inspection_cannot_authorize_first_frame(
    biz: BusinessConnection, _stub_domains: dict[str, Any], quality: str
) -> None:
    biz.execute("DELETE FROM replica_pipeline_tasks")
    slot = "ff-partial-check"
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot=slot)
    _stub_domains["version_payload"]["sfc-1"]["semantic_quality_status"] = quality
    stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))
    _release_for_next_round(biz, pipeline_id)
    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))
    assert result.failure_code == "FIRST_FRAME_ALIGNMENT_REQUIRED"
    # 逐帧检查没做成（模型没返回）是瞬时故障，可重试；检查器没配置是确定性的。
    assert result.retryable is (quality == "UNAVAILABLE")
    assert "source_confirm_kwargs" not in _stub_domains
    assert "first_frame_enqueue_kwargs" not in _stub_domains


def test_unavailable_frame_inspection_retries_before_failing(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """逐帧检查没做成时先重新抽帧重检，重试预算内检查恢复就照常推进。"""
    slot = "ff-inspect-retry"
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot=slot)
    _stub_domains["version_payload"]["sfc-1"]["semantic_quality_status"] = "UNAVAILABLE"
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "waiting"
    _release_for_next_round(biz, pipeline_id)

    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "retrying"

    row = biz.execute(
        "SELECT status, stage, stage_retry_no, first_frame_task_id, stage_detail "
        "FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row["status"] == rp.STATUS_FIRST_FRAMING
    assert row["stage_retry_no"] == 1
    assert "sourceFrameTaskId" not in row["stage_detail"]["firstFrame"]
    assert "source_confirm_kwargs" not in _stub_domains
    assert _stub_domains["source_enqueue_count"] == 1

    # 重试：按新的尝试序号重新入队抽帧任务，操作键换新键。
    _release_for_next_round(biz, pipeline_id)
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "waiting"
    assert _stub_domains["source_enqueue_count"] == 2
    assert _stub_domains["source_enqueue_kwargs"]["idempotency_key"] == rp.stage_operation_key(
        pipeline_id, f"{rp.STAGE_FIRST_FRAME}:source", 1
    )

    # 重试后的新任务 sf-2 检查恢复：按新版本照常选帧、进入候选阶段。
    _stub_domains["sub_status"][("source_frame_tasks", "sf-2")] = (
        "SUCCEEDED",
        {"result_version_id": "sfc-2", "error_code": None, "retryable": 0},
    )
    _stub_domains["version_payload"]["sfc-2"] = {
        **_stub_domains["version_payload"]["sfc-1"],
        "semantic_quality_status": "VERIFIED",
    }
    _release_for_next_round(biz, pipeline_id)

    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "waiting"

    assert _stub_domains["source_confirm_kwargs"]["source_frame_asset_id"] == "sfa"
    assert _stub_domains["first_frame_enqueue_kwargs"]["quantity"] == 3
    row = biz.execute(
        "SELECT stage_retry_no, stage_detail FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    # 重试计数在阶段推进时才清零；首帧阶段内保持本次已用次数。
    assert row["stage_retry_no"] == 1
    assert row["stage_detail"]["firstFrame"]["substage"] == "candidates"


def test_unavailable_frame_inspection_fails_after_retry_budget(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """逐帧检查一直做不成：用完重试预算后按原错误码转手动，不发起付费首帧。"""
    slot = "ff-inspect-exhausted"
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot=slot)
    _stub_domains["version_payload"]["sfc-1"]["semantic_quality_status"] = "UNAVAILABLE"
    for number in (2, 3):
        _stub_domains["sub_status"][("source_frame_tasks", f"sf-{number}")] = (
            "SUCCEEDED",
            {"result_version_id": f"sfc-{number}", "error_code": None, "retryable": 0},
        )
        _stub_domains["version_payload"][f"sfc-{number}"] = {
            **_stub_domains["version_payload"]["sfc-1"],
            "semantic_quality_status": "UNAVAILABLE",
        }

    outcomes: list[str] = []
    for _ in range(6):
        _release_for_next_round(biz, pipeline_id)
        outcomes.append(stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)))

    # 入队→检查不可用→重试，两轮重试预算用完后落失败出口。
    assert outcomes == ["waiting", "retrying", "waiting", "retrying", "waiting", "failed"]
    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row["status"] == rp.STATUS_FAILED
    assert row["stage_detail"]["failureCode"] == "FIRST_FRAME_ALIGNMENT_REQUIRED"
    assert "first_frame_enqueue_kwargs" not in _stub_domains
    assert "source_confirm_kwargs" not in _stub_domains


def test_first_framing_requires_person_count_evidence_before_paid_generation(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    biz.execute("DELETE FROM replica_pipeline_tasks")
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot="ff-no-evidence")
    _stub_domains["version_payload"]["sfc-1"]["candidates"] = [
        {"asset_id": "sfa", "timestamp_seconds": 0.0}
    ]
    stages.run_pipeline_stage(biz, _acquire(biz, slot="ff-no-evidence"))
    _release_for_next_round(biz, pipeline_id)

    # 补抽一次之后仍然没有逐帧人数证据：不确认选帧，不发起付费首帧。
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot="ff-no-evidence")).kind == "waiting"
    _stub_domains["sub_status"][("source_frame_tasks", "sf-2")] = (
        "SUCCEEDED",
        {"result_version_id": "sfc-2", "error_code": None, "retryable": 0},
    )
    _stub_domains["version_payload"]["sfc-2"] = {
        "candidates": [{"asset_id": "later", "timestamp_seconds": 0.3}]
    }
    _release_for_next_round(biz, pipeline_id)

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot="ff-no-evidence"))

    assert result.kind == "failed"
    assert result.failure_code == "FIRST_FRAME_ALIGNMENT_REQUIRED"
    assert "source_confirm_kwargs" not in _stub_domains
    assert "first_frame_enqueue_kwargs" not in _stub_domains


def test_authorized_first_frame_uses_frozen_three_image_snapshot(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot="ff-authorized")
    detail = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()["stage_detail"]
    detail["totalAuthorization"] = _total_authorization(pipeline_id, "u-ff-authorized", duration=8)
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail = %s WHERE id = %s",
        (json.dumps(detail), pipeline_id),
    )
    stages.run_pipeline_stage(biz, _acquire(biz, slot="ff-authorized"))
    _release_for_next_round(biz, pipeline_id)
    stages.run_pipeline_stage(biz, _acquire(biz, slot="ff-authorized"))
    pricing = _stub_domains["first_frame_enqueue_kwargs"]["pricing_snapshot"]
    assert pricing["service"] == "first_frame"
    assert pricing["units"] == "3" and pricing["credits"] == 12
    assert pricing["quote_quantity"] == 1
    assert _stub_domains["first_frame_enqueue_kwargs"]["pipeline_id"] == pipeline_id
    # 冻结的仍是「最多三张」的报价预算；实际逐张生成、按张结算。
    assert _stub_domains["first_frame_enqueue_kwargs"]["quantity"] == 1
    assert _stub_domains["first_frame_enqueue_kwargs"]["compensated"] is False


def _seed_authorized_storyboard_review(
    biz: BusinessConnection, _stub_domains: dict[str, Any], *, slot: str
) -> tuple[str, dict[str, Any]]:
    """授权链路跑到「分镜一致性待确认」：返回 pipeline id 与有冲突的分镜 payload。"""
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_ANALYZING, slot=slot)
    biz.execute(
        "UPDATE replica_pipeline_tasks SET analysis_task_id='authorized-analysis', "
        "stage_detail=%s WHERE id=%s",
        (
            json.dumps(
                {"totalAuthorization": _total_authorization(pipeline_id, f"u-{slot}", duration=8)}
            ),
            pipeline_id,
        ),
    )
    _stub_domains["sub_status"] = {
        ("analysis_tasks", "authorized-analysis"): (
            "SUCCEEDED",
            {"result_version_id": "authorized-analysis-v1"},
        )
    }
    shot_payload = {
        "source_analysis_version_id": "authorized-analysis-v1",
        "original_script": "核对后的文案",
        "shots": [
            {
                "shot_id": "s1",
                "start_time": 0,
                "end_time": 8,
                "person_count": 1,
                "action": "人物从院子走向门口",
                "spoken_text": "核对后的文案",
                "motion": {
                    "subject_motion_state": "STATIC",
                    "subject_direction": "none",
                },
            }
        ],
    }
    biz.execute(
        "INSERT INTO versions(id, project_id, kind, version_number, payload_json) "
        "VALUES(%s, %s, 'shot_card', 1, %s)",
        (f"{slot}-shot", f"p-{slot}", json.dumps(shot_payload)),
    )
    _stub_domains["version_payload"] = {f"{slot}-shot": shot_payload}
    return pipeline_id, shot_payload


def test_authorized_storyboard_conflict_waits_for_customer_fix(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """授权链路分镜不一致时等客户在原项目改好分镜自动继续，不再直接判失败。"""
    slot = "authorized-review"
    pipeline_id, shot_payload = _seed_authorized_storyboard_review(biz, _stub_domains, slot=slot)

    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "waiting"

    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None and row["status"] == rp.STATUS_ANALYZING
    review = row["stage_detail"]["storyboardReview"]
    assert review["issues"] and review["issues"][0]["shot_id"] == "s1"
    assert review["storyboardReviewSince"]
    assert "first_frame_enqueue_kwargs" not in _stub_domains

    # 客户在原项目把运动状态改对并保存新分镜卡：下一轮自动继续，不重新拆解。
    fixed_payload = json.loads(json.dumps(shot_payload))
    fixed_payload["shots"][0]["motion"] = {
        "subject_motion_state": "WALKING",
        "subject_direction": "away_from_camera",
    }
    biz.execute(
        "INSERT INTO versions(id, project_id, kind, version_number, payload_json) "
        "VALUES(%s, %s, 'shot_card', 2, %s)",
        (f"{slot}-shot-2", f"p-{slot}", json.dumps(fixed_payload)),
    )
    _stub_domains["version_payload"][f"{slot}-shot-2"] = fixed_payload
    _release_for_next_round(biz, pipeline_id)

    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "advanced"

    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None and row["status"] == rp.STATUS_SCRIPT_VERSIONING
    assert row["stage_detail"]["shotCardVersionId"] == f"{slot}-shot-2"
    assert "storyboardReview" not in row["stage_detail"]
    assert "analysis_enqueue_kwargs" not in _stub_domains


def test_authorized_storyboard_review_wait_is_bounded(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """客户迟迟不改分镜：超过等待上限后按原错误码转手动，不无限占在途名额。"""
    slot = "authorized-review-timeout"
    pipeline_id, _payload = _seed_authorized_storyboard_review(biz, _stub_domains, slot=slot)
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "waiting"

    stale = datetime.now(UTC) - timedelta(seconds=stages.STORYBOARD_REVIEW_WAIT_SECONDS + 60)
    biz.execute(
        "UPDATE replica_pipeline_tasks "
        "SET stage_detail = jsonb_set(stage_detail, "
        "'{storyboardReview,storyboardReviewSince}', to_jsonb(%s::text)) WHERE id = %s",
        (stale.isoformat(), pipeline_id),
    )
    _release_for_next_round(biz, pipeline_id)

    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "failed"

    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None and row["status"] == rp.STATUS_FAILED
    assert row["stage_detail"]["failureCode"] == "STORYBOARD_REVIEW_REQUIRED"
    assert "first_frame_enqueue_kwargs" not in _stub_domains


def test_first_framing_auto_confirms_quality_passed_candidate(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    biz.execute("DELETE FROM replica_pipeline_tasks")
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot="ff2")
    lease = _acquire(biz, slot="ff2")
    stages.run_pipeline_stage(biz, lease)  # 入队源帧
    _release_for_next_round(biz, pipeline_id)
    lease = _acquire(biz, slot="ff2")
    stages.run_pipeline_stage(biz, lease)  # 源帧完成 → 入队候选
    _release_for_next_round(biz, pipeline_id)
    _stub_domains["sub_status"][("first_frame_tasks", "ff-1")] = (
        "SUCCEEDED",
        {"result_version_id": "ffc-1", "error_code": None, "retryable": 0},
    )
    _stub_domains["version_payload"]["ffc-1"] = {
        "candidates": [
            {"asset_id": "bad", "quality": {"passed": False}},
            {"asset_id": "good", "quality": {"passed": True}},
        ]
    }
    lease = _acquire(biz, slot="ff2")
    assert stages.run_pipeline_stage(biz, lease).kind == "advanced"
    kwargs = _stub_domains["first_frame_confirm_kwargs"]
    # 质检通过首位胜出；来源如实记录 AUTO_PIPELINE（r2#2）。
    assert kwargs["first_frame_asset_id"] == "good"
    assert kwargs["review_mode"] == "AUTO_PIPELINE"
    # 有质检通过证据：不得使用 override（评审 A-r2#2）。
    assert not kwargs.get("quality_override")
    row = biz.execute(
        "SELECT status FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None and row["status"] == rp.STATUS_COMPOSING


def test_first_framing_all_quality_rejected_fails(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    biz.execute("DELETE FROM replica_pipeline_tasks")
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot="ff3")
    lease = _acquire(biz, slot="ff3")
    stages.run_pipeline_stage(biz, lease)
    _release_for_next_round(biz, pipeline_id)
    lease = _acquire(biz, slot="ff3")
    stages.run_pipeline_stage(biz, lease)
    _release_for_next_round(biz, pipeline_id)
    _stub_domains["sub_status"][("first_frame_tasks", "ff-1")] = (
        "SUCCEEDED",
        {"result_version_id": "ffc-1", "error_code": None, "retryable": 0},
    )
    _stub_domains["version_payload"]["ffc-1"] = {
        "candidates": [{"asset_id": "bad", "quality": {"passed": False}}]
    }
    lease = _acquire(biz, slot="ff3")
    result = stages.run_pipeline_stage(biz, lease)
    assert result.kind == "failed" and result.failure_code == "FIRST_FRAME_QUALITY_REJECTED"


@pytest.mark.parametrize(
    "quality",
    [
        {
            "passed": True,
            "inspection": {"person_count": 3, "other_people_preserved": True},
        },
        {"passed": True, "inspection": {"person_count": 4}},
        {"passed": True},
        {"passed": "false", "inspection": {"person_count": 4, "other_people_preserved": True}},
    ],
)
def test_authorized_multi_person_candidate_requires_current_quality_evidence(
    biz: BusinessConnection, _stub_domains: dict[str, Any], quality: dict[str, Any]
) -> None:
    pipeline_id = _authorized_to_candidates(
        biz, _stub_domains, slot="ff-multi-evidence", group_of_four=True
    )
    _stub_domains["current_first_frame_candidates"] = {
        "id": "ffc-6",
        "payload_json": json.dumps({"candidates": [{"asset_id": "legacy-pass"}]}),
    }

    # 缺少多人证据的「通过」不能被自动采用：逐张试完付费与免费预算后转人工。
    for number in range(1, 7):
        _candidate_succeeded(
            _stub_domains, number, [{"asset_id": "legacy-pass", "quality": quality}]
        )
        result = stages.run_pipeline_stage(biz, _acquire(biz, slot="ff-multi-evidence"))
        assert result.kind == "waiting"
        _release_for_next_round(biz, pipeline_id)

    assert "first_frame_confirm_kwargs" not in _stub_domains
    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row["status"] == rp.STATUS_FIRST_FRAMING
    first_frame = row["stage_detail"]["firstFrame"]
    assert first_frame["review"]["assetIds"] == ["legacy-pass"]


def test_authorized_candidate_count_follows_the_selected_frame(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """候选人数跟选定源画面的实测人数核对，不再按分镜对整段镜头的统计。"""
    slot = "ff-measured-evidence"
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot=slot)
    detail = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()["stage_detail"]
    detail["totalAuthorization"] = _total_authorization(pipeline_id, f"u-{slot}", duration=8)
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail = %s WHERE id = %s",
        (json.dumps(detail), pipeline_id),
    )
    # 分镜记 4 人（另两人稍后才入镜），开场这一帧实测只有 2 人。
    _stub_domains["version_payload"]["shot-1"]["shots"][0].update(
        person_count=4, subject="最左侧穿红衣的讲解者"
    )
    for candidate in _stub_domains["version_payload"]["sfc-1"]["candidates"]:
        candidate["semantic_assessment"]["person_count"] = 2
    for _ in range(2):
        assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
        _release_for_next_round(biz, pipeline_id)
    row = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row["stage_detail"]["firstFrame"]["expectedPersonCount"] == 2

    # 按画面人数画的候选通过；按分镜人数多画两个人的候选不通过。
    _candidate_succeeded(
        _stub_domains,
        1,
        [
            {
                "asset_id": "drawn-to-storyboard",
                "quality": {
                    "passed": True,
                    "inspection": {"person_count": 4, "other_people_preserved": True},
                },
            },
            {
                "asset_id": "matches-frame",
                "quality": {
                    "passed": True,
                    "inspection": {"person_count": 2, "other_people_preserved": True},
                },
            },
        ],
    )
    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "advanced", result
    assert _stub_domains["first_frame_confirm_kwargs"]["first_frame_asset_id"] == "matches-frame"


def test_first_framing_without_quality_requires_human_selection(
    biz: BusinessConnection, _stub_domains: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """没有质检证据时，须由用户确认已生成的同一批候选。"""
    biz.execute("DELETE FROM replica_pipeline_tasks")
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot="ff4")
    lease = _acquire(biz, slot="ff4")
    stages.run_pipeline_stage(biz, lease)
    _release_for_next_round(biz, pipeline_id)
    lease = _acquire(biz, slot="ff4")
    stages.run_pipeline_stage(biz, lease)
    _release_for_next_round(biz, pipeline_id)
    _stub_domains["sub_status"][("first_frame_tasks", "ff-1")] = (
        "SUCCEEDED",
        {"result_version_id": "ffc-1", "error_code": None, "retryable": 0},
    )
    _stub_domains["version_payload"]["ffc-1"] = {
        "candidates": [{"asset_id": "first"}, {"asset_id": "second"}]
    }
    lease = _acquire(biz, slot="ff4")
    assert stages.run_pipeline_stage(biz, lease).kind == "waiting"
    assert "first_frame_confirm_kwargs" not in _stub_domains
    row = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None
    detail = row["stage_detail"] if isinstance(row["stage_detail"], dict) else {}
    first_frame = detail.get("firstFrame", {})
    assert first_frame.get("qualityAvailable") is False
    assert first_frame["review"] == {
        "candidatesVersionId": "ffc-1",
        "assetIds": ["first", "second"],
    }
    monkeypatch.setattr(
        stages,
        "latest_version",
        lambda *_args: {
            "id": "selected-by-user",
            "payload_json": json.dumps(
                {
                    "review_mode": "HUMAN_CONFIRMATION",
                    "first_frame_candidates_version_id": "ffc-1",
                    "first_frame_asset_id": "second",
                }
            ),
        },
    )
    _release_for_next_round(biz, pipeline_id)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot="ff4")).kind == "advanced"
    assert "first_frame_confirm_kwargs" not in _stub_domains


def test_authorized_first_frame_without_quality_exits_instead_of_waiting_forever(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot="ff-no-quality-auth")
    detail = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()["stage_detail"]
    detail["totalAuthorization"] = _total_authorization(
        pipeline_id, "u-ff-no-quality-auth", duration=8
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail = %s WHERE id = %s",
        (json.dumps(detail), pipeline_id),
    )
    stages.run_pipeline_stage(biz, _acquire(biz, slot="ff-no-quality-auth"))
    _release_for_next_round(biz, pipeline_id)
    stages.run_pipeline_stage(biz, _acquire(biz, slot="ff-no-quality-auth"))
    _release_for_next_round(biz, pipeline_id)
    _stub_domains["sub_status"][("first_frame_tasks", "ff-1")] = (
        "SUCCEEDED",
        {"result_version_id": "ffc-no-quality", "error_code": None, "retryable": 0},
    )
    _stub_domains["version_payload"]["ffc-no-quality"] = {
        "candidates": [{"asset_id": "first"}, {"asset_id": "second"}]
    }
    result = stages.run_pipeline_stage(biz, _acquire(biz, slot="ff-no-quality-auth"))
    assert result.kind == "failed"
    assert result.failure_code == "FIRST_FRAME_QUALITY_UNAVAILABLE"
    assert "first_frame_confirm_kwargs" not in _stub_domains


def test_authorized_first_frame_generates_one_image_at_a_time_and_stops_at_first_pass(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """2026-12-04 生产实测：一次向上游要三张会在网关排队约十分钟（中位 708 秒），
    单张只要 54 秒；而「取首张通过」根本用不上后出的图。"""
    slot = "ff-single-pass"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    first = _stub_domains["first_frame_enqueue_kwargs"]
    assert first["quantity"] == 1

    _candidate_succeeded(_stub_domains, 1, [{"asset_id": "bad", "quality": {"passed": False}}])
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    second = _stub_domains["first_frame_enqueue_kwargs"]
    assert second["quantity"] == 1
    assert second["idempotency_key"] != first["idempotency_key"]
    row = biz.execute(
        "SELECT first_frame_task_id, stage_detail FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    # 被替换的上一张计入 history：确认卡的费用汇总按全部尝试 source 聚合。
    assert row["first_frame_task_id"] == "ff-2"
    assert row["stage_detail"]["history"] == ["ff-1"]
    assert row["stage_detail"]["firstFrame"]["paidCandidateTasks"] == 2
    _release_for_next_round(biz, pipeline_id)

    # 新候选版本带着候选池（上一张 + 新图）：首张通过者胜出，不再继续出图。
    _candidate_succeeded(
        _stub_domains,
        2,
        [
            {"asset_id": "bad", "quality": {"passed": False}},
            {"asset_id": "good", "quality": {"passed": True}},
        ],
    )
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "advanced"
    kwargs = _stub_domains["first_frame_confirm_kwargs"]
    assert kwargs["first_frame_asset_id"] == "good"
    assert kwargs["review_mode"] == "AUTO_PIPELINE"
    assert _stub_domains["first_frame_enqueue_count"] == 2


def test_authorized_first_frame_regenerates_for_free_then_asks_human_to_choose(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """三张候选全部不过：平台承担再生成一轮，仍不过转人工选图，不再直接判失败。"""
    slot = "ff-free-regen"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    _stub_domains["current_first_frame_candidates"] = {
        "id": "ffc-6",
        "payload_json": json.dumps({"candidates": _rejected_pool(6)}),
    }

    for number in range(1, 7):
        _candidate_succeeded(_stub_domains, number, _rejected_pool(number))
        result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))
        assert result.kind == "waiting"
        _release_for_next_round(biz, pipeline_id)
    assert _stub_domains["first_frame_enqueue_count"] == 6
    compensated = [
        call for call in _stub_domains["first_frame_enqueue_calls"] if call["compensated"]
    ]
    assert [call["quantity"] for call in compensated] == [1, 1, 1]

    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row["status"] == rp.STATUS_FIRST_FRAMING
    first_frame = row["stage_detail"]["firstFrame"]
    assert first_frame["paidCandidateTasks"] == 3
    assert first_frame["freeCandidateTasks"] == 3
    assert first_frame["review"] == {
        "candidatesVersionId": "ffc-6",
        "assetIds": ["paid-1", "paid-2", "paid-3", "free-1", "free-2", "free-3"],
    }
    assert "first_frame_confirm_kwargs" not in _stub_domains

    monkeypatch.setattr(
        stages,
        "latest_version",
        lambda *_args: {
            "id": "selected-by-user",
            "asset_id": "free-2",
            "created_by_user_id": f"u-{slot}",
            "payload_json": json.dumps(
                {
                    "review_mode": "HUMAN_CONFIRMATION",
                    "first_frame_candidates_version_id": "ffc-6",
                    "first_frame_asset_id": "free-2",
                    "reviewed_by_user_id": f"u-{slot}",
                }
            ),
        },
    )
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "advanced"
    assert "first_frame_confirm_kwargs" not in _stub_domains
    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row["status"] == rp.STATUS_COMPOSING
    assert row["stage_detail"]["firstFrame"]["firstFrameAssetId"] == "free-2"


def test_authorized_first_frame_transient_failure_moves_to_next_image_within_budget(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """可重试的单张失败（如上游超时）会释放该张预占，预算内换下一张即可，
    不必让整条复刻失败；预算用尽仍失败才按原错误码失败。"""
    slot = "ff-transient"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    failed = {
        "result_version_id": None,
        "error_code": "FIRST_FRAME_PROVIDER_TIMEOUT",
        "error_message_redacted": "图像服务响应超时。",
        "retryable": 1,
    }

    for number in (1, 2):
        _stub_domains["sub_status"][("first_frame_tasks", f"ff-{number}")] = ("FAILED", failed)
        result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))
        assert result.kind == "waiting"
        _release_for_next_round(biz, pipeline_id)
    assert _stub_domains["first_frame_enqueue_count"] == 3
    assert _stub_domains["first_frame_enqueue_kwargs"]["compensated"] is False

    _stub_domains["sub_status"][("first_frame_tasks", "ff-3")] = ("FAILED", failed)
    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))
    assert result.kind == "failed"
    assert result.failure_code == "FIRST_FRAME_PROVIDER_TIMEOUT"
    assert _stub_domains["first_frame_enqueue_count"] == 3


def test_authorized_first_frame_deterministic_failure_is_not_retried(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    slot = "ff-deterministic"
    _authorized_to_candidates(biz, _stub_domains, slot=slot)
    _stub_domains["sub_status"][("first_frame_tasks", "ff-1")] = (
        "FAILED",
        {
            "result_version_id": None,
            "error_code": "FIRST_FRAME_AUTO_INSPECTION_NOT_AUTHORIZED",
            "error_message_redacted": "自动首帧质检与当前复刻任务不匹配。",
            "retryable": 0,
        },
    )

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "failed"
    assert result.failure_code == "FIRST_FRAME_AUTO_INSPECTION_NOT_AUTHORIZED"
    assert _stub_domains["first_frame_enqueue_count"] == 1


def test_authorized_first_frame_free_regeneration_failure_falls_back_to_human(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """平台承担的这一张没出图且不可重试：不再追加投入，带着已有候选转人工。"""
    slot = "ff-free-failed"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    _stub_domains["current_first_frame_candidates"] = {
        "id": "ffc-3",
        "payload_json": json.dumps({"candidates": _rejected_pool(3)}),
    }
    for number in (1, 2, 3):
        _candidate_succeeded(_stub_domains, number, _rejected_pool(number))
        assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
        _release_for_next_round(biz, pipeline_id)
    assert _stub_domains["first_frame_enqueue_kwargs"]["compensated"] is True
    _stub_domains["sub_status"][("first_frame_tasks", "ff-4")] = (
        "FAILED",
        {
            "result_version_id": None,
            "error_code": "FIRST_FRAME_AUTO_INSPECTION_NOT_AUTHORIZED",
            "error_message_redacted": "自动首帧质检与当前复刻任务不匹配。",
            "retryable": 0,
        },
    )

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "waiting"
    assert _stub_domains["first_frame_enqueue_count"] == 4
    row = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row["stage_detail"]["firstFrame"]["review"] == {
        "candidatesVersionId": "ffc-3",
        "assetIds": ["paid-1", "paid-2", "paid-3"],
    }


def test_authorized_first_frame_compensated_transient_failure_gets_one_more_attempt(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """2026-12-30 生产：平台承担的那张上游回报成功但没有图（可重试），此前直接转人工，
    等于一张候选都没补。现在补发一张（仍计入平台额度），只补一次。"""
    slot = "ff-free-transient"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    _stub_domains["current_first_frame_candidates"] = {
        "id": "ffc-3",
        "payload_json": json.dumps({"candidates": _rejected_pool(3)}),
    }
    for number in (1, 2, 3):
        _candidate_succeeded(_stub_domains, number, _rejected_pool(number))
        assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
        _release_for_next_round(biz, pipeline_id)
    transient = {
        "result_version_id": None,
        "error_code": "IMAGE_TASK_PROVIDER_FAILED",
        "error_message_redacted": "图像服务返回了不可用的结果，请重新生成。",
        "retryable": 1,
    }
    _stub_domains["sub_status"][("first_frame_tasks", "ff-4")] = ("FAILED", transient)

    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"

    assert _stub_domains["first_frame_enqueue_count"] == 5
    retry = _stub_domains["first_frame_enqueue_kwargs"]
    assert retry["compensated"] is True
    assert (
        retry["idempotency_key"] != _stub_domains["first_frame_enqueue_calls"][3]["idempotency_key"]
    )
    row = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    first_frame = row["stage_detail"]["firstFrame"]
    assert first_frame["freeCandidateTasks"] == 2
    assert first_frame["compensatedRetried"] is True
    assert "review" not in first_frame

    # 补发的那张仍失败：不再投入，带着已有候选转人工。
    _release_for_next_round(biz, pipeline_id)
    _stub_domains["sub_status"][("first_frame_tasks", "ff-5")] = ("FAILED", transient)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    assert _stub_domains["first_frame_enqueue_count"] == 5
    row = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row["stage_detail"]["firstFrame"]["review"]["assetIds"] == [
        "paid-1",
        "paid-2",
        "paid-3",
    ]


_STRUCTURAL_ISSUES = ["HEAD_ONLY_REPLACEMENT", "OUTFIT_MISMATCH"]


def _structural_pool(number: int, issue_codes: list[str]) -> list[Any]:
    """第 number 张出图后的候选池：每张都因同一组问题被否。"""
    return [
        {"asset_id": f"paid-{index}", "quality": {"passed": False, "issue_codes": issue_codes}}
        for index in range(1, number + 1)
    ]


def test_authorized_first_frame_stops_after_two_structural_rejections(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """2026-12-30 生产：只换头/未换装连出 4 张同因候选，第 3 张付费与平台额度全部烧完
    仍要人工选图。现在第 2 张带上一张的质检修正要求，连续两张同因即转人工。"""
    slot = "ff-structural-stop"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    assert _stub_domains["first_frame_enqueue_kwargs"]["retry_guidance"] is None
    _stub_domains["current_first_frame_candidates"] = {
        "id": "ffc-2",
        "payload_json": json.dumps({"candidates": _structural_pool(2, _STRUCTURAL_ISSUES)}),
    }

    _candidate_succeeded(_stub_domains, 1, _structural_pool(1, _STRUCTURAL_ISSUES))
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    second = _stub_domains["first_frame_enqueue_kwargs"]
    assert second["compensated"] is False
    # 此前 quality_retry_prompt 从未接入：重试全是同一提示词的盲重试。
    assert "自动质检未通过，第 2 次生成必须修正以下问题" in second["retry_guidance"]
    assert "禁止只换脸或只覆盖头部" in second["retry_guidance"]
    assert "服装必须完整符合指定造型" in second["retry_guidance"]
    row = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row["stage_detail"]["firstFrame"]["structuralRejections"] == 1
    assert row["stage_detail"]["firstFrame"]["lastIssueCodes"] == _STRUCTURAL_ISSUES

    _release_for_next_round(biz, pipeline_id)
    _candidate_succeeded(_stub_domains, 2, _structural_pool(2, _STRUCTURAL_ISSUES))
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"

    assert _stub_domains["first_frame_enqueue_count"] == 2
    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row["status"] == rp.STATUS_FIRST_FRAMING
    first_frame = row["stage_detail"]["firstFrame"]
    assert first_frame["paidCandidateTasks"] == 2
    assert first_frame.get("freeCandidateTasks", 0) == 0
    assert first_frame["structuralRejections"] == 2
    assert first_frame["autoRetryStopped"] == "STRUCTURAL_QUALITY_FAILURE"
    assert first_frame["review"] == {
        "candidatesVersionId": "ffc-2",
        "assetIds": ["paid-1", "paid-2"],
    }
    assert "first_frame_confirm_kwargs" not in _stub_domains


def test_authorized_first_frame_structural_streak_resets_on_other_rejection(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """「连续」才算确定性：中间夹了一张别的原因，说明重试并非徒劳，照常走预算。"""
    slot = "ff-structural-reset"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    _stub_domains["current_first_frame_candidates"] = {
        "id": "ffc-3",
        "payload_json": json.dumps({"candidates": _rejected_pool(3)}),
    }
    _candidate_succeeded(_stub_domains, 1, _structural_pool(1, _STRUCTURAL_ISSUES))
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    _release_for_next_round(biz, pipeline_id)
    review_only = _structural_pool(1, ["IDENTITY_REVIEW"])
    review_only[0]["asset_id"] = "paid-2"
    _candidate_succeeded(_stub_domains, 2, [*_structural_pool(1, _STRUCTURAL_ISSUES), *review_only])
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    _release_for_next_round(biz, pipeline_id)
    third = _structural_pool(1, _STRUCTURAL_ISSUES)
    third[0]["asset_id"] = "paid-3"
    _candidate_succeeded(_stub_domains, 3, [*_structural_pool(2, _STRUCTURAL_ISSUES), *third])

    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"

    assert _stub_domains["first_frame_enqueue_count"] == 4
    assert _stub_domains["first_frame_enqueue_kwargs"]["compensated"] is True
    row = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    first_frame = row["stage_detail"]["firstFrame"]
    assert first_frame["structuralRejections"] == 1
    assert "autoRetryStopped" not in first_frame
    # 复核带候选也带上修正要求，不再盲重试。
    assert (
        "人物身份特征需更贴近角色参考图"
        in _stub_domains["first_frame_enqueue_calls"][2]["retry_guidance"]
    )


def test_authorized_first_frame_keeps_budget_for_identity_review_rejections(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """身份相似度处于复核带的候选不计入结构性早停：这类重试有相当概率通过。"""
    slot = "ff-review-band"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    pool = _structural_pool(6, ["IDENTITY_REVIEW"])
    for index, candidate in enumerate(pool[3:], start=1):
        candidate["asset_id"] = f"free-{index}"
    _stub_domains["current_first_frame_candidates"] = {
        "id": "ffc-6",
        "payload_json": json.dumps({"candidates": pool}),
    }
    for number in range(1, 7):
        _candidate_succeeded(_stub_domains, number, pool[:number])
        assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
        _release_for_next_round(biz, pipeline_id)

    assert _stub_domains["first_frame_enqueue_count"] == 6
    row = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    first_frame = row["stage_detail"]["firstFrame"]
    assert first_frame["paidCandidateTasks"] == 3
    assert first_frame["freeCandidateTasks"] == 3
    assert first_frame["structuralRejections"] == 0
    assert "autoRetryStopped" not in first_frame
    assert first_frame["review"]["assetIds"] == [
        "paid-1",
        "paid-2",
        "paid-3",
        "free-1",
        "free-2",
        "free-3",
    ]


def _first_frame_detail(biz: BusinessConnection, pipeline_id: str) -> dict[str, Any]:
    row = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    first_frame: dict[str, Any] = row["stage_detail"]["firstFrame"]
    return first_frame


_TRANSIENT_FAILURE = {
    "result_version_id": None,
    "error_code": "IMAGE_TASK_PROVIDER_FAILED",
    "error_message_redacted": "图像服务返回了不可用的结果，请重新生成。",
    "retryable": 1,
}


def test_authorized_first_frame_compensated_failure_does_not_exceed_free_budget(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """平台额度（含失败的本张）已经用满时，第三张平台承担的候选首次失败也不补发：
    补发本身要再占一张额度，否则 3+3 的预算会被突破成 3+4（评审 F01）。"""
    slot = "ff-free-exhausted"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    pool = _structural_pool(5, ["IDENTITY_REVIEW"])
    for index, candidate in enumerate(pool[3:], start=1):
        candidate["asset_id"] = f"free-{index}"
    _stub_domains["current_first_frame_candidates"] = {
        "id": "ffc-5",
        "payload_json": json.dumps({"candidates": pool}),
    }
    for number in range(1, 6):
        _candidate_succeeded(_stub_domains, number, pool[:number])
        assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
        _release_for_next_round(biz, pipeline_id)
    assert _stub_domains["first_frame_enqueue_kwargs"]["compensated"] is True
    _stub_domains["sub_status"][("first_frame_tasks", "ff-6")] = ("FAILED", _TRANSIENT_FAILURE)

    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"

    assert _stub_domains["first_frame_enqueue_count"] == 6
    first_frame = _first_frame_detail(biz, pipeline_id)
    assert first_frame["paidCandidateTasks"] == 3
    assert first_frame["freeCandidateTasks"] == 3
    assert "compensatedRetried" not in first_frame
    assert first_frame["review"]["assetIds"] == [
        "paid-1",
        "paid-2",
        "paid-3",
        "free-1",
        "free-2",
    ]


def test_authorized_first_frame_transient_retry_keeps_the_same_correction(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """带修正要求的一张技术性失败（超时）后，重试原样带上同一份修正要求：
    请求哈希不变，才能命中失败前驱留下的可恢复候选检查点（评审 F04）。"""
    slot = "ff-transient-guidance"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    _candidate_succeeded(_stub_domains, 1, _structural_pool(1, _STRUCTURAL_ISSUES))
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    guidance = _stub_domains["first_frame_enqueue_kwargs"]["retry_guidance"]
    assert "禁止只换脸或只覆盖头部" in guidance
    _release_for_next_round(biz, pipeline_id)
    _stub_domains["sub_status"][("first_frame_tasks", "ff-2")] = ("FAILED", _TRANSIENT_FAILURE)

    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"

    assert _stub_domains["first_frame_enqueue_count"] == 3
    retry = _stub_domains["first_frame_enqueue_kwargs"]
    assert retry["compensated"] is False
    assert retry["retry_guidance"] == guidance
    first_frame = _first_frame_detail(biz, pipeline_id)
    assert first_frame["paidCandidateTasks"] == 3
    assert first_frame["structuralRejections"] == 1
    assert first_frame["candidateGuidance"] == guidance


def test_authorized_first_frame_polling_after_early_stop_does_not_reconsume_the_candidate(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """早停转人工后，每 30 秒一次的轮询只等客户确认：同一张候选的终态不能再被
    消费第二次（结构性否决计数逐轮累加），等待起点也不能被刷新（评审 F02）。"""
    slot = "ff-early-stop-poll"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    _stub_domains["current_first_frame_candidates"] = {
        "id": "ffc-2",
        "payload_json": json.dumps({"candidates": _structural_pool(2, _STRUCTURAL_ISSUES)}),
    }
    _candidate_succeeded(_stub_domains, 1, _structural_pool(1, _STRUCTURAL_ISSUES))
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    _release_for_next_round(biz, pipeline_id)
    _candidate_succeeded(_stub_domains, 2, _structural_pool(2, _STRUCTURAL_ISSUES))
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    before = _first_frame_detail(biz, pipeline_id)
    assert before["structuralRejections"] == 2
    assert before["autoRetryStopped"] == "STRUCTURAL_QUALITY_FAILURE"

    for _ in range(2):
        _release_for_next_round(biz, pipeline_id)
        assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"

    assert _stub_domains["first_frame_enqueue_count"] == 2
    assert _first_frame_detail(biz, pipeline_id) == before


def test_authorized_first_frame_legacy_wait_is_not_re_enqueued_after_upgrade(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """升级前就已带着候选转人工的任务：没有「已补发过」的新标记，平台承担的那张
    仍是可重试失败。升级后首轮轮询不能把它当成需要补发而重新入队（评审 F02）。"""
    slot = "ff-legacy-wait"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    _stub_domains["current_first_frame_candidates"] = {
        "id": "ffc-3",
        "payload_json": json.dumps({"candidates": _rejected_pool(3)}),
    }
    _stub_domains["sub_status"][("first_frame_tasks", "ff-1")] = ("FAILED", _TRANSIENT_FAILURE)
    row = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    detail = row["stage_detail"]
    detail["firstFrame"].update(
        {
            "paidCandidateTasks": 3,
            "freeCandidateTasks": 1,
            "candidateTaskCompensated": True,
            "review": {"candidatesVersionId": "ffc-3", "assetIds": ["paid-1", "paid-2", "paid-3"]},
        }
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail = %s WHERE id = %s",
        (json.dumps(detail), pipeline_id),
    )

    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"

    assert _stub_domains["first_frame_enqueue_count"] == 1
    first_frame = _first_frame_detail(biz, pipeline_id)
    assert "compensatedRetried" not in first_frame
    assert first_frame["freeCandidateTasks"] == 1
    assert first_frame["review"]["assetIds"] == ["paid-1", "paid-2", "paid-3"]


def _authorized_waiting_for_first_frame_choice(
    biz: BusinessConnection, _stub_domains: dict[str, Any], *, slot: str
) -> str:
    """带总价授权跑到「等客户选首帧」：六张候选都未通过质检，候选池仍然有效。"""
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    _stub_domains["current_first_frame_candidates"] = {
        "id": "ffc-6",
        "payload_json": json.dumps({"candidates": _rejected_pool(6)}),
    }
    for number in range(1, 7):
        _candidate_succeeded(_stub_domains, number, _rejected_pool(number))
        assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
        _release_for_next_round(biz, pipeline_id)
    return pipeline_id


def _human_first_frame_selection(slot: str, *, asset_id: str, version_id: str) -> dict[str, Any]:
    """客户在别处（卡片或原项目）写下的一条人工确认记录。"""
    return {
        "id": f"sel-{asset_id}",
        "asset_id": asset_id,
        "created_by_user_id": f"u-{slot}",
        "payload_json": json.dumps(
            {
                "review_mode": "HUMAN_CONFIRMATION",
                "first_frame_candidates_version_id": version_id,
                "first_frame_asset_id": asset_id,
                "reviewed_by_user_id": f"u-{slot}",
            }
        ),
    }


def test_authorized_first_frame_adopts_confirmation_made_in_original_project(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """客户没在卡片上选，而是进原项目重做首帧并在那里确认：采纳这条确认继续推进。

    2026-12 生产上三位客户都是这样把首帧做出来的，但当时流水线只认自己那批
    候选版本上的确认，客户在原项目的确认永远对不上。
    """
    slot = "ff-adopt-manual"
    pipeline_id = _authorized_waiting_for_first_frame_choice(biz, _stub_domains, slot=slot)
    selection = _human_first_frame_selection(slot, asset_id="manual-9", version_id="ffc-manual")
    monkeypatch.setattr(stages, "latest_version", lambda *_args: selection)

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "advanced"
    assert _stub_domains["first_frame_enqueue_count"] == 6
    assert "first_frame_confirm_kwargs" not in _stub_domains
    row = biz.execute(
        "SELECT status, stage, stage_detail FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row["status"] == rp.STATUS_COMPOSING
    assert row["stage"] == rp.STAGE_COMPOSE
    first_frame = row["stage_detail"]["firstFrame"]
    assert first_frame["firstFrameAssetId"] == "manual-9"
    assert first_frame["firstFrameSelectionVersionId"] == "sel-manual-9"
    assert "review" not in first_frame


def test_first_frame_choice_wait_keeps_a_stable_start_and_clears_it_on_advance(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """等选图的起点只在开始等待时记一次。

    消息中心的已读判定和「等待选图超时」告警都拿它当发生时刻：30 秒一轮的轮询
    不能把它刷新，否则已读的提醒会反复变回未读、超时告警永远不触发。客户选定后
    随等待标记一起清掉，下一段等待重新起算。
    """
    slot = "ff-review-since"
    pipeline_id = _authorized_waiting_for_first_frame_choice(biz, _stub_domains, slot=slot)

    def first_frame() -> dict[str, Any]:
        row = biz.execute(
            "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
        ).fetchone()
        return row["stage_detail"]["firstFrame"]

    since = first_frame()["reviewSince"]
    datetime.fromisoformat(since)

    _release_for_next_round(biz, pipeline_id)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    assert first_frame()["reviewSince"] == since

    # 上线前就在等选图的旧任务没有起点：下一轮轮询补上，而不是一直缺着。
    biz.execute(
        "UPDATE replica_pipeline_tasks "
        "SET stage_detail = stage_detail #- '{firstFrame,reviewSince}' WHERE id = %s",
        (pipeline_id,),
    )
    _release_for_next_round(biz, pipeline_id)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    assert first_frame()["reviewSince"]

    selection = _human_first_frame_selection(slot, asset_id="manual-9", version_id="ffc-manual")
    monkeypatch.setattr(stages, "latest_version", lambda *_args: selection)
    _release_for_next_round(biz, pipeline_id)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "advanced"
    assert "reviewSince" not in first_frame()


@pytest.mark.parametrize("version", ["char-1", "different-look", None])
def test_new_pipeline_only_adopts_manual_frames_of_the_authorized_scene(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    version: str | None,
) -> None:
    slot = f"manual-scene-{version}"
    pipeline_id = _authorized_waiting_for_first_frame_choice(biz, _stub_domains, slot=slot)
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail=stage_detail || "
        "'{\"sceneLookRequired\":true}'::jsonb WHERE id=%s",
        (pipeline_id,),
    )
    selection = _human_first_frame_selection(slot, asset_id="manual", version_id="ffc-manual")
    monkeypatch.setattr(stages, "latest_version", lambda *_args: selection)
    _stub_domains["confirmed_version"] = version
    _stub_domains["current_first_frame_candidates"] = {
        "id": "ffc-manual",
        "payload_json": json.dumps(
            {"character_version_id": version, "candidates": [{"asset_id": "manual"}]}
        ),
    }
    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))
    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id=%s", (pipeline_id,)
    ).fetchone()
    frame = row["stage_detail"]["firstFrame"]
    if version == "char-1":
        assert result.kind == "advanced" and row["status"] == rp.STATUS_COMPOSING
        assert frame["firstFrameAssetId"] == "manual"
    else:
        assert result.kind == "waiting" and row["status"] == rp.STATUS_FIRST_FRAMING
        assert frame["review"]["assetIds"] == []
        assert "firstFrameAssetId" not in frame
    assert _stub_domains["first_frame_enqueue_count"] == 6
    assert "compile_request" not in _stub_domains


@pytest.mark.parametrize("change_at", ["confirmation", "compile"])
def test_authorized_scene_change_before_paid_video_returns_to_review(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    change_at: str,
) -> None:
    slot = f"scene-change-{change_at}"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    _candidate_succeeded(_stub_domains, 1, [{"asset_id": "auto-1", "quality": {"passed": True}}])
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "advanced"
    _release_for_next_round(biz, pipeline_id)
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail=stage_detail || "
        '\'{"sceneLookRequired":true,"scriptVersionId":"script-1"}\'::jsonb WHERE id=%s',
        (pipeline_id,),
    )
    _stub_domains["confirmed_version"] = (
        "different-look" if change_at == "confirmation" else "char-1"
    )

    def changed_prompt(*args: Any, **kwargs: Any) -> dict[str, str]:
        assert change_at == "compile", "确认时已换场景，应在编译前停止"
        return {"id": "pv-other", "payload_json": '{"character_version_id":"other"}'}

    monkeypatch.setattr(stages, "compile_prompt_version", changed_prompt)
    monkeypatch.setattr(
        stages, "auto_confirm_authorized_pipeline", lambda *a, **kw: pytest.fail("不应创建成片批次")
    )
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "advanced"
    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id=%s", (pipeline_id,)
    ).fetchone()
    assert row["status"] == rp.STATUS_FIRST_FRAMING
    assert row["stage_detail"]["firstFrame"]["reviewRequired"] is True
    assert _stub_domains["first_frame_enqueue_count"] == 1


def test_authorized_first_frame_ignores_confirmation_that_is_no_longer_valid(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """客户随后又改了输入：之前那条确认已失效，不能带着它去合成，也不新建候选。"""
    slot = "ff-adopt-stale"
    pipeline_id = _authorized_waiting_for_first_frame_choice(biz, _stub_domains, slot=slot)
    selection = _human_first_frame_selection(slot, asset_id="manual-9", version_id="ffc-manual")
    monkeypatch.setattr(stages, "latest_version", lambda *_args: selection)
    _stub_domains["invalid_first_frame_assets"] = {"manual-9"}

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "waiting"
    assert _stub_domains["first_frame_enqueue_count"] == 6
    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row["status"] == rp.STATUS_FIRST_FRAMING
    assert "firstFrameAssetId" not in row["stage_detail"]["firstFrame"]


def test_authorized_first_frame_ignores_automatic_selection_as_human_choice(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """自动选定不是人工确认：不能冒充客户的选择把流水线推过人工选图这一步。"""
    slot = "ff-adopt-auto"
    _authorized_waiting_for_first_frame_choice(biz, _stub_domains, slot=slot)
    selection = _human_first_frame_selection(slot, asset_id="paid-1", version_id="ffc-6")
    selection["payload_json"] = json.dumps(
        {
            "review_mode": "AUTO_PIPELINE",
            "first_frame_candidates_version_id": "ffc-6",
            "first_frame_asset_id": "paid-1",
        }
    )
    monkeypatch.setattr(stages, "latest_version", lambda *_args: selection)

    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"


def test_authorized_review_follows_the_newest_valid_candidates(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """客户在原项目重新生成了候选：卡片换成最新一批，方便客户直接在卡片上选。"""
    slot = "ff-review-refresh"
    pipeline_id = _authorized_waiting_for_first_frame_choice(biz, _stub_domains, slot=slot)
    _stub_domains["current_first_frame_candidates"] = {
        "id": "ffc-9",
        "payload_json": json.dumps(
            {"candidates": [*_rejected_pool(6), {"asset_id": "manual-7"}, {"asset_id": "manual-8"}]}
        ),
    }

    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"

    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    review = row["stage_detail"]["firstFrame"]["review"]
    assert review["candidatesVersionId"] == "ffc-9"
    assert review["assetIds"][-2:] == ["manual-7", "manual-8"]
    assert "inputsChanged" not in review


def test_authorized_review_flags_changed_inputs_when_no_candidate_is_valid(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """输入换了、旧候选整体失效：卡片标明需要重新生成，流水线继续等而不是判失败。"""
    slot = "ff-review-stale"
    pipeline_id = _authorized_waiting_for_first_frame_choice(biz, _stub_domains, slot=slot)
    _stub_domains["current_first_frame_candidates"] = None

    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"

    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row["status"] == rp.STATUS_FIRST_FRAMING
    review = row["stage_detail"]["firstFrame"]["review"]
    assert review["assetIds"] == []
    assert review["inputsChanged"] is True
    assert review["candidatesVersionId"] == "ffc-6"
    assert _stub_domains["first_frame_enqueue_count"] == 6


def test_authorized_auto_choice_that_went_stale_waits_for_a_human_choice(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """自动选中的候选在确认后失效：回到等客户选择，下一轮不会把同一张再选一遍。"""
    slot = "ff-auto-stale"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    _candidate_succeeded(_stub_domains, 1, [{"asset_id": "auto-1", "quality": {"passed": True}}])
    _stub_domains["invalid_first_frame_assets"] = {"auto-1"}

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "waiting"
    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row["status"] == rp.STATUS_FIRST_FRAMING
    first_frame = row["stage_detail"]["firstFrame"]
    assert first_frame["reviewRequired"] is True
    assert "firstFrameAssetId" not in first_frame
    assert first_frame["review"]["inputsChanged"] is True
    assert _stub_domains["confirmed_checks"] == 1

    _release_for_next_round(biz, pipeline_id)
    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "waiting"
    assert _stub_domains["first_frame_enqueue_count"] == 1
    # 下一轮直接进「等客户选择」，没有再去确认同一张过期候选。
    assert _stub_domains["confirmed_checks"] == 1
    assert _stub_domains["first_frame_confirm_kwargs"]["first_frame_asset_id"] == "auto-1"


def test_compose_returns_to_first_frame_choice_when_confirmed_frame_went_stale(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """合成前发现首帧失效：回到首帧阶段等客户重新选定，客户有效确认一到就继续合成。

    2026-12 生产上这里直接判失败（FIRST_FRAME_CONFIRMATION_REQUIRED）。
    """
    slot = "compose-stale-frame"
    biz.execute("DELETE FROM replica_pipeline_tasks")
    pipeline_id = "rplc-stg-compose-stale-frame"
    _seed_pipeline(
        biz,
        status=rp.STATUS_COMPOSING,
        slot=slot,
        stage_detail={
            "shotCardVersionId": "shot-1",
            "scriptVersionId": "scr-1",
            "firstFrame": {
                "substage": "candidates",
                "sourceFrameSelectionVersionId": "sfs-1",
                "candidateTaskId": "ff-1",
                "candidatesVersionId": "ffc-1",
                "firstFrameAssetId": "ff-stale",
                "firstFrameSelectionVersionId": "sel-stale",
            },
            "totalAuthorization": _total_authorization(pipeline_id, f"u-{slot}", duration=8),
        },
    )
    _stub_domains["invalid_first_frame_assets"] = {"ff-stale"}
    _stub_domains.setdefault("sub_status", {})[("first_frame_tasks", "ff-1")] = (
        "SUCCEEDED",
        {"result_version_id": "ffc-1", "error_code": None, "retryable": 0},
    )

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "advanced"
    assert "compile_request" not in _stub_domains
    row = biz.execute(
        "SELECT status, stage, stage_detail FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row["status"] == rp.STATUS_FIRST_FRAMING
    assert row["stage"] == rp.STAGE_FIRST_FRAME
    first_frame = row["stage_detail"]["firstFrame"]
    assert first_frame["reviewRequired"] is True
    assert "firstFrameAssetId" not in first_frame
    assert "firstFrameSelectionVersionId" not in first_frame

    # 客户用当前输入重新选定（卡片或原项目均可）：采纳并进入合成。
    monkeypatch.setattr(
        stages,
        "latest_version",
        lambda *_args: _human_first_frame_selection(slot, asset_id="ff-fresh", version_id="ffc-2"),
    )

    def fake_auto_confirm(conn: BusinessConnection, **kwargs: Any) -> dict[str, object]:
        _stub_domains["auto_confirm_kwargs"] = kwargs
        conn.execute(
            "UPDATE replica_pipeline_tasks SET status = %s, stage = %s, "
            "prompt_version_id = %s, batch_id = 'batch-auto', locked_by = NULL, "
            "locked_until = NULL WHERE id = %s",
            (rp.STATUS_GENERATING, rp.STAGE_GENERATE, kwargs["prompt_version_id"], pipeline_id),
        )
        return {"pipelineId": pipeline_id, "batchId": "batch-auto", "status": rp.STATUS_GENERATING}

    monkeypatch.setattr(
        stages, "auto_confirm_authorized_pipeline", fake_auto_confirm, raising=False
    )
    _release_for_next_round(biz, pipeline_id)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "advanced"
    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row["status"] == rp.STATUS_COMPOSING
    assert row["stage_detail"]["firstFrame"]["firstFrameAssetId"] == "ff-fresh"
    assert "reviewRequired" not in row["stage_detail"]["firstFrame"]

    # 合成用的是客户刚选定的首帧。
    _release_for_next_round(biz, pipeline_id)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "advanced"
    assert _stub_domains["compile_request"].first_frame_asset_id == "ff-fresh"
    row = biz.execute(
        "SELECT status FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row["status"] == rp.STATUS_GENERATING


def test_compose_still_fails_on_non_stale_first_frame_errors(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """越权、素材不存在等确定性首帧错误不走回退：照旧由编译转成失败出口。"""
    slot = "compose-forbidden-frame"
    biz.execute("DELETE FROM replica_pipeline_tasks")
    pipeline_id = "rplc-stg-compose-forbidden-frame"
    _seed_pipeline(
        biz,
        status=rp.STATUS_COMPOSING,
        slot=slot,
        stage_detail={
            "shotCardVersionId": "shot-1",
            "scriptVersionId": "scr-1",
            "firstFrame": {"firstFrameAssetId": "ff-forbidden"},
            "totalAuthorization": _total_authorization(pipeline_id, f"u-{slot}", duration=8),
        },
    )
    forbidden = HTTPException(
        403, detail={"code": "ASSET_ACCESS_DENIED", "message": "internal detail"}
    )
    _stub_domains["confirm_check_error"] = forbidden
    _stub_domains["compile_error"] = forbidden

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "failed"
    assert result.failure_code == "ASSET_ACCESS_DENIED"
    row = biz.execute(
        "SELECT status FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row["status"] == rp.STATUS_COMPOSING


def _park_first_frame_task_as_uncertain(_stub_domains: dict[str, Any], number: int = 1) -> None:
    """第 number 张首帧任务停在「提交结果待核对」（只能由管理员核对收口）。"""
    _stub_domains["sub_status"][("first_frame_tasks", f"ff-{number}")] = (
        "SUBMISSION_UNCERTAIN",
        {
            "result_version_id": None,
            "error_code": "IMAGE_TASK_LEASE_EXPIRED",
            "error_message_redacted": "任务执行中断，已停止自动重试，请联系管理员核对。",
            "retryable": 0,
        },
    )


def _rewind_uncertain_since(biz: BusinessConnection, pipeline_id: str, *, hours: int) -> None:
    """把待核对的观察起点拨回 hours 小时前，模拟管理员一直没有核对。"""
    row = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    detail = row["stage_detail"]
    detail["firstFrame"]["uncertainSince"] = (
        datetime.now(UTC) - timedelta(hours=hours)
    ).isoformat()
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail = %s WHERE id = %s",
        (json.dumps(detail), pipeline_id),
    )


def test_authorized_uncertain_first_frame_waits_for_reconcile_then_fails(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """首帧任务停在待核对：先限期等管理员核对（不新建候选、不重复付费）；
    超过观察上限且一张候选都没有时明确失败，不再无限等待。"""
    slot = "ff-uncertain"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    _park_first_frame_task_as_uncertain(_stub_domains)

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))
    assert result.kind == "waiting"
    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row["status"] == rp.STATUS_FIRST_FRAMING
    assert row["stage_detail"]["firstFrame"]["uncertainTaskId"] == "ff-1"
    assert row["stage_detail"]["firstFrame"]["uncertainSince"]
    assert _stub_domains["first_frame_enqueue_count"] == 1

    _release_for_next_round(biz, pipeline_id)
    _rewind_uncertain_since(biz, pipeline_id, hours=3)

    assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "failed"

    assert _stub_domains["first_frame_enqueue_count"] == 1
    row = biz.execute(
        "SELECT status, stage, stage_detail, finished_at FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row["status"] == rp.STATUS_FAILED
    assert row["stage"].endswith(":failed")
    assert row["stage_detail"]["failureCode"] == "FIRST_FRAME_SUBMISSION_UNCERTAIN"
    assert row["finished_at"] is not None


def test_authorized_uncertain_first_frame_with_candidates_falls_back_to_human(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """已有候选时待核对任务超时：带着现有候选转人工选图，而不是整条复刻失败。"""
    slot = "ff-uncertain-pool"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    _stub_domains["current_first_frame_candidates"] = {
        "id": "ffc-3",
        "payload_json": json.dumps({"candidates": _rejected_pool(3)}),
    }
    for number in (1, 2, 3):
        _candidate_succeeded(_stub_domains, number, _rejected_pool(number))
        assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
        _release_for_next_round(biz, pipeline_id)
    assert _stub_domains["first_frame_enqueue_kwargs"]["compensated"] is True
    _park_first_frame_task_as_uncertain(_stub_domains, number=4)

    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    _release_for_next_round(biz, pipeline_id)
    _rewind_uncertain_since(biz, pipeline_id, hours=3)
    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "waiting"
    assert _stub_domains["first_frame_enqueue_count"] == 4
    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row["status"] == rp.STATUS_FIRST_FRAMING
    first_frame = row["stage_detail"]["firstFrame"]
    assert first_frame["review"] == {
        "candidatesVersionId": "ffc-3",
        "assetIds": ["paid-1", "paid-2", "paid-3"],
    }
    # 观察超时写下的等待带着来源：首帧任务之后被核对恢复时要据此作废。
    assert first_frame["reviewReason"] == "UNCERTAIN_TIMEOUT"
    assert "uncertainSince" not in first_frame


def _park_first_frame_task_until_watch_expires(
    biz: BusinessConnection, _stub_domains: dict[str, Any], *, slot: str
) -> str:
    """三张付费候选都被否，第四张（平台承担）停在待核对，观察期满转人工选图。"""
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    _stub_domains["current_first_frame_candidates"] = {
        "id": "ffc-3",
        "payload_json": json.dumps({"candidates": _rejected_pool(3)}),
    }
    for number in (1, 2, 3):
        _candidate_succeeded(_stub_domains, number, _rejected_pool(number))
        assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
        _release_for_next_round(biz, pipeline_id)
    _park_first_frame_task_as_uncertain(_stub_domains, number=4)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    _release_for_next_round(biz, pipeline_id)
    _rewind_uncertain_since(biz, pipeline_id, hours=3)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    first_frame = _first_frame_detail(biz, pipeline_id)
    assert first_frame["review"]["assetIds"] == ["paid-1", "paid-2", "paid-3"]
    assert first_frame["reviewReason"] == "UNCERTAIN_TIMEOUT"
    return pipeline_id


@pytest.mark.parametrize(
    "outcome", ["resumed_running", "passed", "failed_retryable", "failed_final"]
)
def test_authorized_first_frame_reconciled_after_watch_timeout_is_decided_again(
    biz: BusinessConnection, _stub_domains: dict[str, Any], outcome: str
) -> None:
    """观察超时写下的等待是临时的：管理员核对后首帧任务有了新状态，要按正常裁决
    处理——恢复后出的候选通过质检就自动确认，不能被「已转人工」的短路拦住（评审
    R2-01）；等待起点随临时标记一起清掉，真要再转人工时从客户可操作的时刻起算
    （评审 R2-04）。"""
    slot = f"ff-uncertain-{outcome}"
    pipeline_id = _park_first_frame_task_until_watch_expires(biz, _stub_domains, slot=slot)
    old_since = _first_frame_detail(biz, pipeline_id)["reviewSince"]
    assert old_since

    def after_reconcile(status: str, task: dict[str, Any]) -> dict[str, Any]:
        _release_for_next_round(biz, pipeline_id)
        _stub_domains["sub_status"][("first_frame_tasks", "ff-4")] = (status, task)
        result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))
        return {"result": result, "first_frame": _first_frame_detail(biz, pipeline_id)}

    if outcome == "resumed_running":
        # 核对后恢复：任务重新在途，临时等待标记作废，不再对外投影选图待办。
        observed = after_reconcile("RUNNING", {})
        assert observed["result"].kind == "waiting"
        assert "review" not in observed["first_frame"]
        assert "reviewSince" not in observed["first_frame"]
        assert "reviewReason" not in observed["first_frame"]
        assert _stub_domains["first_frame_enqueue_count"] == 4
        return

    if outcome == "passed":
        _candidate_succeeded(
            _stub_domains, 4, [{"asset_id": "free-1", "quality": {"passed": True}}]
        )
        observed = after_reconcile(
            "SUCCEEDED",
            {"result_version_id": "ffc-4", "error_code": None, "retryable": 0},
        )
        assert observed["result"].kind == "advanced"
        assert _stub_domains["first_frame_confirm_kwargs"]["first_frame_asset_id"] == "free-1"
        assert "review" not in observed["first_frame"]
        return

    failed: dict[str, Any] = (
        dict(_TRANSIENT_FAILURE)
        if outcome == "failed_retryable"
        else {
            "result_version_id": None,
            "error_code": "FIRST_FRAME_AUTO_INSPECTION_NOT_AUTHORIZED",
            "error_message_redacted": "自动首帧质检与当前复刻任务不匹配。",
            "retryable": 0,
        }
    )
    observed = after_reconcile("FAILED", failed)
    assert observed["result"].kind == "waiting"
    if outcome == "failed_retryable":
        # 平台承担那张可重试失败：照常补发一张，而不是带着旧候选干等。
        assert _stub_domains["first_frame_enqueue_count"] == 5
        assert _stub_domains["first_frame_enqueue_kwargs"]["compensated"] is True
        assert "review" not in observed["first_frame"]
        assert observed["first_frame"]["compensatedRetried"] is True
        return
    # 不可重试：这才是真正的转人工，等待起点是现在，不是观察超时的那一刻。
    assert _stub_domains["first_frame_enqueue_count"] == 4
    assert observed["first_frame"]["review"]["assetIds"] == ["paid-1", "paid-2", "paid-3"]
    assert "reviewReason" not in observed["first_frame"]
    assert observed["first_frame"]["reviewSince"] != old_since


def _park_paid_candidate_until_watch_expires(
    biz: BusinessConnection, _stub_domains: dict[str, Any], *, slot: str, number: int
) -> str:
    """前 number-1 张付费候选都被否，第 number 张（付费）停在待核对，观察期满转人工选图。"""
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    _stub_domains["current_first_frame_candidates"] = {
        "id": f"ffc-{number - 1}",
        "payload_json": json.dumps({"candidates": _rejected_pool(number - 1)}),
    }
    for index in range(1, number):
        _candidate_succeeded(_stub_domains, index, _rejected_pool(index))
        assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
        _release_for_next_round(biz, pipeline_id)
    _park_first_frame_task_as_uncertain(_stub_domains, number=number)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    _release_for_next_round(biz, pipeline_id)
    _rewind_uncertain_since(biz, pipeline_id, hours=3)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    _release_for_next_round(biz, pipeline_id)
    first_frame = _first_frame_detail(biz, pipeline_id)
    assert first_frame["reviewReason"] == "UNCERTAIN_TIMEOUT"
    return pipeline_id


_FINAL_FAILURE: dict[str, Any] = {
    "result_version_id": None,
    "error_code": "FIRST_FRAME_AUTO_INSPECTION_NOT_AUTHORIZED",
    "error_message_redacted": "自动首帧质检与当前复刻任务不匹配。",
    "retryable": 0,
}


@pytest.mark.parametrize(
    ("number", "failed"),
    [
        (2, _FINAL_FAILURE),
        (3, dict(_TRANSIENT_FAILURE)),
    ],
    ids=["second-paid-final-failure", "third-paid-retryable-but-budget-spent"],
)
def test_authorized_first_frame_resumed_paid_failure_keeps_candidates_for_human_choice(
    biz: BusinessConnection, _stub_domains: dict[str, Any], number: int, failed: dict[str, Any]
) -> None:
    """观察超时的临时等待之后，付费候选被管理员恢复成「没有重试机会」的失败（不可重试，
    或可重试但付费额度已用满）：带着已有候选转人工。此前直接判整条复刻失败——客户等了
    整个观察窗口、明明已有候选却拿不到选图入口（评审 R3-01）。"""
    slot = f"ff-resumed-paid-{number}"
    pipeline_id = _park_paid_candidate_until_watch_expires(
        biz, _stub_domains, slot=slot, number=number
    )
    old_since = _first_frame_detail(biz, pipeline_id)["reviewSince"]
    _stub_domains["sub_status"][("first_frame_tasks", f"ff-{number}")] = ("FAILED", failed)
    enqueued = _stub_domains["first_frame_enqueue_count"]

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "waiting"
    assert _stub_domains["first_frame_enqueue_count"] == enqueued
    first_frame = _first_frame_detail(biz, pipeline_id)
    assert first_frame["review"]["assetIds"] == [f"paid-{index}" for index in range(1, number)]
    # 这才是真正的转人工：不带临时来源，等待起点从现在算。
    assert "reviewReason" not in first_frame
    assert first_frame["reviewSince"] != old_since
    assert "uncertainWaitResolvedSince" not in first_frame


def test_authorized_first_frame_resumed_paid_failure_without_candidates_still_fails(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """从没出过候选（观察期满后候选又整体失效）时照旧失败：转人工没有图可选，结算
    规则也不因为这次修复改变（评审 R3-01 的边界）。"""
    slot = "ff-resumed-paid-no-candidates"
    pipeline_id = _park_paid_candidate_until_watch_expires(biz, _stub_domains, slot=slot, number=2)
    row = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    row["stage_detail"]["firstFrame"].pop("candidatesVersionId")
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail = %s WHERE id = %s",
        (json.dumps(row["stage_detail"]), pipeline_id),
    )
    _stub_domains["sub_status"][("first_frame_tasks", "ff-2")] = ("FAILED", dict(_FINAL_FAILURE))

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "failed"


@pytest.mark.parametrize(
    ("number", "reconciled"),
    [
        (2, "failed"),
        (3, "failed"),
        (4, "failed"),
    ],
    ids=["paid-final-failure", "budget-spent", "platform-funded-failed"],
)
def test_authorized_first_frame_resumed_transfer_to_human_does_not_revive_an_earlier_choice(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    number: int,
    reconciled: str,
) -> None:
    """恢复裁决带着候选转人工时，等待开始之前就已经存在的有效人工确认不能被转人工那
    一步采纳回来（评审 R5-01）：决策 11 要的是「带着候选转人工并重新登记等待起点」，不是
    直接推进合成。之后每一轮轮询同样排除它，直到客户在等待开始之后重新选；重新选了就
    采纳。付费候选恢复成没有重试机会的失败（第 2 张不可重试、第 3 张可重试但付费额度
    已用满）、平台承担的那张恢复成失败，三条转人工的路都一样。"""
    slot = f"ff-resumed-old-pick-{number}-{reconciled}"
    pipeline_id = _park_paid_candidate_until_watch_expires(
        biz, _stub_domains, slot=slot, number=number
    )
    # 等待开始前 3 小时，客户在原项目确认过一张（对当前输入仍然有效）。
    _record_human_pick_in_database(biz, slot=slot, asset_id=f"old-pick-{slot}", minutes_ago=180)
    wait_started = _first_frame_detail(biz, pipeline_id)["reviewSince"]
    failed = _FINAL_FAILURE if number in (2, 4) else dict(_TRANSIENT_FAILURE)
    _stub_domains["sub_status"][("first_frame_tasks", f"ff-{number}")] = ("FAILED", failed)
    enqueued = _stub_domains["first_frame_enqueue_count"]

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "waiting"
    assert _stub_domains["first_frame_enqueue_count"] == enqueued
    first_frame = _first_frame_detail(biz, pipeline_id)
    assert first_frame["review"]["assetIds"]
    # 转人工时记下「只认这之后的新确认」，等待起点从现在算。
    assert first_frame["selectionNotBefore"] == wait_started
    assert first_frame["reviewSince"] != wait_started
    assert "reviewReason" not in first_frame
    assert "uncertainWaitResolvedSince" not in first_frame
    assert "firstFrameAssetId" not in first_frame
    # 下一轮轮询（人工等待的短路）：旧确认仍然不被采纳。
    _release_for_next_round(biz, pipeline_id)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    assert "firstFrameAssetId" not in _first_frame_detail(biz, pipeline_id)
    # 客户在等待开始之后重新选了：采纳并推进，标记随等待一起清掉。
    _release_for_next_round(biz, pipeline_id)
    _record_human_pick_in_database(biz, slot=slot, asset_id=f"new-pick-{slot}", minutes_ago=0)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "advanced"
    first_frame = _first_frame_detail(biz, pipeline_id)
    assert first_frame["firstFrameAssetId"] == f"new-pick-{slot}"
    assert "selectionNotBefore" not in first_frame
    assert "review" not in first_frame


def test_authorized_first_frame_normal_transfer_to_human_still_adopts_an_earlier_choice(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """对照：没进过待核对的普通流程转人工（平台承担的那张没出图），客户在此之前做过的
    有效确认照旧立即采纳——这是既有行为，「只认等待开始之后」的起点只给接在临时等待 /
    待核对之后的那一段等待用（评审 R5-01 的边界）。"""
    slot = "ff-normal-old-pick"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    _stub_domains["current_first_frame_candidates"] = {
        "id": "ffc-3",
        "payload_json": json.dumps({"candidates": _rejected_pool(3)}),
    }
    for number in (1, 2, 3):
        _candidate_succeeded(_stub_domains, number, _rejected_pool(number))
        assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
        _release_for_next_round(biz, pipeline_id)
    # 平台承担的那张出图前，客户在原项目确认过一张。
    _record_human_pick_in_database(biz, slot=slot, asset_id="early-pick", minutes_ago=5)

    # 平台承担的那张没出图且不可重试：转人工，客户五分钟前的确认直接采纳。
    _stub_domains["sub_status"][("first_frame_tasks", "ff-4")] = ("FAILED", dict(_FINAL_FAILURE))
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "advanced"
    first_frame = _first_frame_detail(biz, pipeline_id)
    assert first_frame["firstFrameAssetId"] == "early-pick"
    assert "selectionNotBefore" not in first_frame
    assert "review" not in first_frame


@pytest.mark.parametrize("picked", [True, False], ids=["picked", "none"])
def test_authorized_first_frame_watch_expiry_adopts_a_choice_even_without_pipeline_candidates(
    biz: BusinessConnection, _stub_domains: dict[str, Any], picked: bool
) -> None:
    """首张流水线候选就进待核对：客户在观察期间于原项目另外生成并确认了首帧，期满时
    直接采纳推进——先于「流水线自己有没有出过候选」判断，不再判整条复刻失败（评审
    R5-02，决策 13 的另一半）。没人选才照旧失败。"""
    slot = f"ff-expiry-no-candidates-{picked}"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    _park_first_frame_task_as_uncertain(_stub_domains, number=1)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    _release_for_next_round(biz, pipeline_id)
    assert "candidatesVersionId" not in _first_frame_detail(biz, pipeline_id)
    if picked:
        _record_human_pick_in_database(biz, slot=slot, asset_id=f"pick-{slot}", minutes_ago=0)
    _rewind_uncertain_since(biz, pipeline_id, hours=3)

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    if not picked:
        assert result.kind == "failed"
        return
    assert result.kind == "advanced"
    first_frame = _first_frame_detail(biz, pipeline_id)
    assert first_frame["firstFrameAssetId"] == f"pick-{slot}"
    assert "uncertainSince" not in first_frame
    assert "review" not in first_frame
    assert _stub_domains["first_frame_enqueue_count"] == 1


@pytest.mark.parametrize(
    ("picked", "minutes_ago"),
    [(True, 30), (True, 0), (False, 0)],
    ids=["picked-before-watch", "picked-during-watch", "none"],
)
def test_authorized_first_frame_reconciled_within_window_without_candidates_adopts_a_valid_choice(
    biz: BusinessConnection, _stub_domains: dict[str, Any], picked: bool, minutes_ago: int
) -> None:
    """首张候选就进待核对、管理员在观察窗口内就核对成失败（没有重试机会）：流水线一张
    候选都没出过，本该照旧判失败；但客户手里有对当前输入仍然有效的人工确认时先采纳
    ——与观察期满那条路一致（评审 R5-02），管理员早一步核对不该反而让客户失败。这里的
    确认不分早晚：没有候选就没有「转人工选图」可等，失败才是替代结局。"""
    slot = f"ff-in-window-no-candidates-{minutes_ago}-{picked}"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    _park_first_frame_task_as_uncertain(_stub_domains, number=1)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    _release_for_next_round(biz, pipeline_id)
    if picked:
        _record_human_pick_in_database(
            biz, slot=slot, asset_id=f"pick-{slot}", minutes_ago=minutes_ago
        )
    _stub_domains["sub_status"][("first_frame_tasks", "ff-1")] = ("FAILED", dict(_FINAL_FAILURE))
    enqueued = _stub_domains["first_frame_enqueue_count"]

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    if not picked:
        assert result.kind == "failed"
        return
    assert result.kind == "advanced"
    first_frame = _first_frame_detail(biz, pipeline_id)
    assert first_frame["firstFrameAssetId"] == f"pick-{slot}"
    assert "uncertainWaitResolvedSince" not in first_frame
    assert "selectionNotBefore" not in first_frame
    assert "review" not in first_frame
    assert _stub_domains["first_frame_enqueue_count"] == enqueued


@pytest.mark.parametrize(
    ("reconciled", "picked"),
    [
        ("failed", "none"),
        ("failed", "after-parked"),
        ("resumed", "none"),
    ],
    ids=["failed-no-choice", "failed-picked-before-first-look", "resumed-to-running"],
)
def test_authorized_first_frame_reconciled_before_the_pipeline_looked_resumes_the_same_way(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    reconciled: str,
    picked: str,
) -> None:
    """任务进入待核对与流水线第一次看到之间有空档：管理员在空档里就核对完的话，流水线
    自己没登记过待核对的起点，恢复出来的终态被当成普通失败——付费额度已用满时直接判
    整条复刻失败，客户在这段时间做的确认也被当成旧确认（评审 R6-01）。核对收口时替
    流水线记下起点（``image_tasks._record_pipeline_uncertain_start``，这里直接调同一个
    函数），下一轮照常按「接在待核对之后」裁决：付费额度已用满的失败带着候选转人工、
    转人工只认起点之后的确认；客户在起点之后（哪怕流水线还没看过）确认的先采纳；核对
    成继续生成的重新在途、标记留到裁决。"""
    from app.image_tasks import _record_pipeline_uncertain_start

    slot = f"ff-reconciled-unseen-{reconciled}-{picked}"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    _stub_domains["current_first_frame_candidates"] = {
        "id": "ffc-2",
        "payload_json": json.dumps({"candidates": _rejected_pool(2)}),
    }
    for number in (1, 2):
        _candidate_succeeded(_stub_domains, number, _rejected_pool(number))
        assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
        _release_for_next_round(biz, pipeline_id)
    # 第三张（付费）在流水线看到之前就进入待核对、又被管理员核对：起点是 3 分钟前。
    parked_at = (datetime.now(UTC) - timedelta(minutes=3)).isoformat()
    _record_pipeline_uncertain_start(biz, task_id="ff-3", parked_at=parked_at)
    assert _first_frame_detail(biz, pipeline_id)["uncertainTaskId"] == "ff-3"
    if picked == "after-parked":
        _record_human_pick_in_database(biz, slot=slot, asset_id=f"pick-{slot}", minutes_ago=1)
    if reconciled == "failed":
        _stub_domains["sub_status"][("first_frame_tasks", "ff-3")] = (
            "FAILED",
            dict(_FINAL_FAILURE),
        )
    else:
        _stub_domains["sub_status"][("first_frame_tasks", "ff-3")] = ("PENDING", {"retryable": 0})
    enqueued = _stub_domains["first_frame_enqueue_count"]

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    first_frame = _first_frame_detail(biz, pipeline_id)
    assert _stub_domains["first_frame_enqueue_count"] == enqueued
    assert "uncertainSince" not in first_frame
    assert "uncertainTaskId" not in first_frame
    if reconciled == "resumed":
        # 重新在途：标记留到这一轮裁决真正发生。
        assert result.kind == "waiting"
        assert first_frame["uncertainWaitResolvedSince"] == parked_at
        assert "review" not in first_frame
        return
    if picked == "after-parked":
        assert result.kind == "advanced"
        assert first_frame["firstFrameAssetId"] == f"pick-{slot}"
        return
    assert result.kind == "waiting"
    assert first_frame["review"]["assetIds"] == ["paid-1", "paid-2"]
    assert first_frame["selectionNotBefore"] == parked_at
    assert "reviewReason" not in first_frame
    assert "firstFrameAssetId" not in first_frame


def _record_human_pick_in_database(
    biz: BusinessConnection, *, slot: str, asset_id: str, minutes_ago: int
) -> BusinessRow:
    """客户在原项目确认首帧：写一条真实的确认版本，不桩版本读取。

    确认时间由数据库生成——``versions.created_at`` 是 text 列，读出来是文本型的 UTC
    字面量（评审 R4-01：只认 datetime 的实现会让真实库里的确认永远不被采纳）。
    ``minutes_ago`` 把它拨到几分钟前。
    """
    from app.analysis import insert_version

    project_id, user_id = f"p-{slot}", f"u-{slot}"
    biz.execute(
        "INSERT INTO assets (id, project_id, kind, storage_uri, sha256, size_bytes, "
        "content_type, created_by_user_id) VALUES (%s, %s, 'first_frame', %s, 'test-hash', "
        "10, 'image/png', %s) ON CONFLICT (id) DO NOTHING",
        (asset_id, project_id, f"local://test/{asset_id}", user_id),
    )
    selection = insert_version(
        biz,
        project_id=project_id,
        asset_id=asset_id,
        kind="first_frame_selection",
        created_by_user_id=user_id,
        payload={
            "review_mode": "HUMAN_CONFIRMATION",
            "first_frame_candidates_version_id": "ffc-1",
            "first_frame_asset_id": asset_id,
            "reviewed_by_user_id": user_id,
        },
    )
    biz.execute(
        "UPDATE versions SET created_at = "
        "(clock_timestamp() - (%s * interval '1 minute'))::text WHERE id = %s",
        (minutes_ago, selection["id"]),
    )
    return selection


@pytest.mark.parametrize("picked_during_wait", [True, False])
def test_authorized_first_frame_resumed_after_watch_timeout_adopts_choice_made_while_waiting(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    picked_during_wait: bool,
) -> None:
    """客户在临时等待期间选了图：管理员恢复核对后，哪怕这张其实出图成功且能通过质检，
    也先采纳客户的选择，不再自动改选或追加生成（评审 R3-02）。等待开始之前的旧确认
    不借这次恢复翻出来，照常裁决。确认时间按真实库读出来的文本解析（评审 R4-01）。"""
    slot = f"ff-resumed-picked-{picked_during_wait}"
    pipeline_id = _park_paid_candidate_until_watch_expires(biz, _stub_domains, slot=slot, number=2)
    pick_id = f"pick-{slot}"
    selection = _record_human_pick_in_database(
        biz, slot=slot, asset_id=pick_id, minutes_ago=0 if picked_during_wait else 30
    )
    stored = biz.execute(
        "SELECT created_at FROM versions WHERE id = %s", (selection["id"],)
    ).fetchone()
    assert isinstance(stored["created_at"], str)
    _candidate_succeeded(_stub_domains, 2, [{"asset_id": "paid-2", "quality": {"passed": True}}])
    _stub_domains["sub_status"][("first_frame_tasks", "ff-2")] = (
        "SUCCEEDED",
        {"result_version_id": "ffc-2", "error_code": None, "retryable": 0},
    )

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "advanced"
    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row["status"] == rp.STATUS_COMPOSING
    first_frame = row["stage_detail"]["firstFrame"]
    assert "review" not in first_frame
    assert "uncertainWaitResolvedSince" not in first_frame
    assert _stub_domains["first_frame_enqueue_count"] == 2
    if picked_during_wait:
        assert first_frame["firstFrameAssetId"] == pick_id
        assert first_frame["firstFrameSelectionVersionId"] == selection["id"]
        assert "first_frame_confirm_kwargs" not in _stub_domains
    else:
        assert first_frame["firstFrameAssetId"] == "paid-2"
        assert _stub_domains["first_frame_confirm_kwargs"]["first_frame_asset_id"] == "paid-2"


@pytest.mark.parametrize("picked_before_expiry", [True, False], ids=["picked-in-watch", "none"])
def test_authorized_first_frame_watch_expiry_adopts_a_choice_made_while_uncertain(
    biz: BusinessConnection, _stub_domains: dict[str, Any], picked_before_expiry: bool
) -> None:
    """观察期满那一刻，客户在观察期间已经选了图就直接采纳并推进——客户明明选了图，不该
    再等管理员核对（既有行为，评审 R4-02 按决策保留）；没选才登记临时等待，临时等待
    期间再选的，下一次观察期满同样采纳，始终没选就一直是临时等待、不入队也不采纳。"""
    slot = f"ff-expiry-pick-{picked_before_expiry}"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    pick_id = f"pick-{slot}"
    _stub_domains["current_first_frame_candidates"] = {
        "id": "ffc-1",
        "payload_json": json.dumps({"candidates": _rejected_pool(1)}),
    }
    _candidate_succeeded(_stub_domains, 1, _rejected_pool(1))
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    _release_for_next_round(biz, pipeline_id)
    _park_first_frame_task_as_uncertain(_stub_domains, number=2)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    _release_for_next_round(biz, pipeline_id)
    if picked_before_expiry:
        _record_human_pick_in_database(biz, slot=slot, asset_id=pick_id, minutes_ago=0)
    _rewind_uncertain_since(biz, pipeline_id, hours=3)

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    if picked_before_expiry:
        assert result.kind == "advanced"
        first_frame = _first_frame_detail(biz, pipeline_id)
        assert first_frame["firstFrameAssetId"] == pick_id
        assert "review" not in first_frame
        assert _stub_domains["first_frame_enqueue_count"] == 2
        return
    # 没选：登记临时等待；再过一轮观察期还是没选，仍是临时等待，不入队、不推进。
    assert result.kind == "waiting"
    assert rp.first_frame_wait_is_temporary(_first_frame_detail(biz, pipeline_id))
    _release_for_next_round(biz, pipeline_id)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    _release_for_next_round(biz, pipeline_id)
    _rewind_uncertain_since(biz, pipeline_id, hours=3)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    row = biz.execute(
        "SELECT status FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row["status"] == rp.STATUS_FIRST_FRAMING
    assert _stub_domains["first_frame_enqueue_count"] == 2
    # 临时等待期间客户在原项目选了图：下一次观察期满就采纳，不用等管理员。
    _release_for_next_round(biz, pipeline_id)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    _release_for_next_round(biz, pipeline_id)
    _record_human_pick_in_database(biz, slot=slot, asset_id=pick_id, minutes_ago=0)
    _rewind_uncertain_since(biz, pipeline_id, hours=3)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "advanced"
    first_frame = _first_frame_detail(biz, pipeline_id)
    assert first_frame["firstFrameAssetId"] == pick_id
    assert "reviewReason" not in first_frame
    assert _stub_domains["first_frame_enqueue_count"] == 2


@pytest.mark.parametrize("outcome", ["picked", "passed", "paid_final_failure", "running"])
def test_authorized_first_frame_reconciled_within_the_watch_window_resumes_the_same_way(
    biz: BusinessConnection, _stub_domains: dict[str, Any], outcome: str
) -> None:
    """观察窗口内就被管理员核对恢复（没等到观察期满，没有临时等待）：这一轮裁决同样按
    「接在待核对之后」处理——客户在待核对期间选了图先采纳；没选就照常裁决，付费候选
    恢复成没有重试机会的失败时带着已有候选转人工（评审 R3-01 / R3-02 的另一半）。"""
    slot = f"ff-in-window-{outcome}"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    pick_id = f"pick-{slot}"
    _stub_domains["current_first_frame_candidates"] = {
        "id": "ffc-1",
        "payload_json": json.dumps({"candidates": _rejected_pool(1)}),
    }
    _candidate_succeeded(_stub_domains, 1, _rejected_pool(1))
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    _release_for_next_round(biz, pipeline_id)
    _park_first_frame_task_as_uncertain(_stub_domains, number=2)
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    _release_for_next_round(biz, pipeline_id)
    if outcome == "picked":
        _record_human_pick_in_database(biz, slot=slot, asset_id=pick_id, minutes_ago=0)
        _candidate_succeeded(
            _stub_domains, 2, [{"asset_id": "paid-2", "quality": {"passed": True}}]
        )
        _stub_domains["sub_status"][("first_frame_tasks", "ff-2")] = (
            "SUCCEEDED",
            {"result_version_id": "ffc-2", "error_code": None, "retryable": 0},
        )
    elif outcome == "passed":
        _candidate_succeeded(
            _stub_domains, 2, [{"asset_id": "paid-2", "quality": {"passed": True}}]
        )
        _stub_domains["sub_status"][("first_frame_tasks", "ff-2")] = (
            "SUCCEEDED",
            {"result_version_id": "ffc-2", "error_code": None, "retryable": 0},
        )
    elif outcome == "paid_final_failure":
        _stub_domains["sub_status"][("first_frame_tasks", "ff-2")] = (
            "FAILED",
            dict(_FINAL_FAILURE),
        )
    else:
        _stub_domains["sub_status"][("first_frame_tasks", "ff-2")] = ("RUNNING", {})

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    first_frame = _first_frame_detail(biz, pipeline_id)
    assert "uncertainSince" not in first_frame
    assert "uncertainTaskId" not in first_frame
    assert _stub_domains["first_frame_enqueue_count"] == 2
    if outcome == "running":
        # 重新在途：标记留到这一轮裁决真正发生，期间不投影待办。
        assert result.kind == "waiting"
        assert isinstance(first_frame["uncertainWaitResolvedSince"], str)
        assert "review" not in first_frame
        return
    assert "uncertainWaitResolvedSince" not in first_frame
    if outcome == "picked":
        assert result.kind == "advanced"
        assert first_frame["firstFrameAssetId"] == pick_id
        assert "first_frame_confirm_kwargs" not in _stub_domains
    elif outcome == "passed":
        assert result.kind == "advanced"
        assert first_frame["firstFrameAssetId"] == "paid-2"
    else:
        assert result.kind == "waiting"
        assert first_frame["review"]["assetIds"] == ["paid-1"]
        assert "reviewReason" not in first_frame


def test_authorized_first_frame_legacy_watch_wait_without_reason_becomes_temporary(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """升级前（观察期满直接转人工、不带来源的版本）留下的等待：任务还在待核对的等待
    只可能是观察超时写下的，首轮轮询补上临时来源，之后按临时等待处理——否则管理员
    恢复核对后会被「已转人工」的短路拦住，新终态永远不裁决（评审 R4-05）。"""
    slot = "ff-legacy-watch-wait"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    _stub_domains["current_first_frame_candidates"] = {
        "id": "ffc-1",
        "payload_json": json.dumps({"candidates": _rejected_pool(1)}),
    }
    _candidate_succeeded(_stub_domains, 1, _rejected_pool(1))
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    _release_for_next_round(biz, pipeline_id)
    _park_first_frame_task_as_uncertain(_stub_domains, number=2)
    row = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    legacy = row["stage_detail"]["firstFrame"]
    # 旧版本观察期满后写下的等待：有 review，没有来源、没有起点，观察标记也已清掉。
    legacy["review"] = {"candidatesVersionId": "ffc-1", "assetIds": ["paid-1"]}
    legacy.pop("uncertainSince", None)
    legacy.pop("uncertainTaskId", None)
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail = %s WHERE id = %s",
        (json.dumps(row["stage_detail"]), pipeline_id),
    )

    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"

    first_frame = _first_frame_detail(biz, pipeline_id)
    assert rp.first_frame_wait_is_temporary(first_frame)
    assert isinstance(first_frame["reviewSince"], str)
    assert _stub_domains["first_frame_enqueue_count"] == 2
    # 真正的转人工（任务早已终态）不受影响：不会被补成临时等待。
    _release_for_next_round(biz, pipeline_id)
    _stub_domains["sub_status"][("first_frame_tasks", "ff-2")] = (
        "FAILED",
        dict(_FINAL_FAILURE),
    )
    row = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    row["stage_detail"]["firstFrame"]["reviewReason"] = None
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail = %s WHERE id = %s",
        (json.dumps(row["stage_detail"]), pipeline_id),
    )
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    observed = _first_frame_detail(biz, pipeline_id)
    assert not rp.first_frame_wait_is_temporary(observed)
    assert observed["reviewReason"] is None


def test_authorized_first_frame_pass_resets_structural_streak(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """连续结构性否决是这一轮重试的连击：出图通过即归零，否则任务交付后管理端还挂着
    「连续结构性否决 1 张」（评审 R2-05）。"""
    slot = "ff-streak-pass"
    pipeline_id = _authorized_to_candidates(biz, _stub_domains, slot=slot)
    _candidate_succeeded(_stub_domains, 1, _structural_pool(1, _STRUCTURAL_ISSUES))
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    assert _first_frame_detail(biz, pipeline_id)["structuralRejections"] == 1
    _release_for_next_round(biz, pipeline_id)
    _candidate_succeeded(
        _stub_domains,
        2,
        [
            *_structural_pool(1, _STRUCTURAL_ISSUES),
            {"asset_id": "paid-2", "quality": {"passed": True}},
        ],
    )

    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "advanced"
    first_frame = _first_frame_detail(biz, pipeline_id)
    assert first_frame["structuralRejections"] == 0
    assert "lastIssueCodes" not in first_frame
    assert first_frame["firstFrameAssetId"] == "paid-2"


def test_authorized_review_lets_customer_pick_once_new_candidates_exist(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """候选随输入变化整体失效后，客户在原项目重新生成出一批全新的有效候选：此时
    有图可选，就不再标「输入已变化、请重新生成」——此前会一直沿用，卡片一边提示
    重新生成一边摆着可选的新候选（评审 R2-06）。"""
    slot = "ff-review-regenerated"
    pipeline_id = _authorized_waiting_for_first_frame_choice(biz, _stub_domains, slot=slot)
    _stub_domains["current_first_frame_candidates"] = None
    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    review = _first_frame_detail(biz, pipeline_id)["review"]
    assert review["assetIds"] == []
    assert review["inputsChanged"] is True
    _release_for_next_round(biz, pipeline_id)
    _stub_domains["current_first_frame_candidates"] = {
        "id": "ffc-fresh",
        "payload_json": json.dumps(
            {"candidates": [{"asset_id": "fresh-1"}, {"asset_id": "fresh-2"}]}
        ),
    }

    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"

    review = _first_frame_detail(biz, pipeline_id)["review"]
    assert review == {"candidatesVersionId": "ffc-fresh", "assetIds": ["fresh-1", "fresh-2"]}


@pytest.mark.parametrize("seconds", [4, 8, 15, 16, 30])
def test_compose_advances_to_await_confirm(
    biz: BusinessConnection, _stub_domains: dict[str, Any], seconds: int
) -> None:
    _stub_domains["duration_ms"] = seconds * 1000
    biz.execute("DELETE FROM replica_pipeline_tasks")
    pipeline_id = _seed_pipeline(
        biz,
        status=rp.STATUS_COMPOSING,
        slot="cmp",
        stage_detail={
            "shotCardVersionId": "shot-1",
            "scriptVersionId": "scr-1",
            "firstFrame": {"firstFrameAssetId": "ff-asset"},
        },
    )
    lease = _acquire(biz, slot="cmp")
    assert stages.run_pipeline_stage(biz, lease).kind == "advanced"
    request = _stub_domains["compile_request"]
    assert request.resolution == "768P" and request.timeline_policy == "preserve"
    assert request.output_duration_seconds == seconds
    row = biz.execute(
        "SELECT status, prompt_version_id, quote_snapshot "
        "FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    assert row["status"] == rp.STATUS_AWAIT_CONFIRM and row["prompt_version_id"] == "pv-1"
    assert row["quote_snapshot"]["durationSeconds"] == seconds


def test_authorized_compose_auto_confirms_without_second_quote(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipeline_id = "rplc-stg-cmp-auto"
    detail = {
        "shotCardVersionId": "shot-1",
        "scriptVersionId": "scr-1",
        "firstFrame": {"firstFrameAssetId": "ff-asset"},
        "totalAuthorization": _total_authorization(pipeline_id, "u-cmp-auto", duration=8),
    }
    _seed_pipeline(
        biz,
        status=rp.STATUS_COMPOSING,
        slot="cmp-auto",
        stage_detail=detail,
    )

    def fake_auto_confirm(conn: BusinessConnection, **kwargs: Any) -> dict[str, object]:
        _stub_domains["auto_confirm_kwargs"] = kwargs
        conn.execute(
            "UPDATE replica_pipeline_tasks SET status = %s, stage = %s, "
            "prompt_version_id = %s, batch_id = 'batch-auto', locked_by = NULL, "
            "locked_until = NULL WHERE id = %s",
            (rp.STATUS_GENERATING, rp.STAGE_GENERATE, kwargs["prompt_version_id"], pipeline_id),
        )
        return {"pipelineId": pipeline_id, "batchId": "batch-auto", "status": rp.STATUS_GENERATING}

    monkeypatch.setattr(
        stages, "auto_confirm_authorized_pipeline", fake_auto_confirm, raising=False
    )
    result = stages.run_pipeline_stage(biz, _acquire(biz, slot="cmp-auto"))
    assert result.kind == "advanced"
    assert _stub_domains["auto_confirm_kwargs"]["duration_seconds"] == 8
    assert "quote_error" not in _stub_domains
    row = biz.execute(
        "SELECT status, prompt_version_id, batch_id, quote_snapshot "
        "FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    assert row["status"] == rp.STATUS_GENERATING
    assert row["prompt_version_id"] == "pv-1" and row["batch_id"] == "batch-auto"
    assert row["quote_snapshot"] is None


def test_authorized_duration_follows_frozen_authorization_when_storyboard_rounds_shorter(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """授权 10 秒、分镜实测 8.2 秒（取整 9）：按授权时长入队，不因边界秒差判授权不符。"""
    slot = "ff-duration-align"
    _stub_domains["duration_ms"] = 8200
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot=slot)
    assert _stub_domains["version_payload"]["shot-1"]["duration_seconds"] == 8.2
    detail = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()["stage_detail"]
    detail["totalAuthorization"] = _total_authorization(pipeline_id, f"u-{slot}", duration=10)
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail = %s WHERE id = %s",
        (json.dumps(detail), pipeline_id),
    )

    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    _release_for_next_round(biz, pipeline_id)
    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "waiting", result
    assert _stub_domains["first_frame_enqueue_kwargs"]["pipeline_id"] == pipeline_id
    assert _stub_domains["first_frame_enqueue_kwargs"]["quantity"] == 1


def test_authorized_duration_longer_than_frozen_authorization_fails_clearly(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """分镜实测 8.6 秒（取整 9）超过授权 8 秒：不硬凑，按授权不符明确失败。"""
    slot = "ff-duration-too-long"
    _stub_domains["duration_ms"] = 8600
    pipeline_id = _seed_first_framing_done_stages(biz, _stub_domains, slot=slot)
    detail = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()["stage_detail"]
    detail["totalAuthorization"] = _total_authorization(pipeline_id, f"u-{slot}", duration=8)
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail = %s WHERE id = %s",
        (json.dumps(detail), pipeline_id),
    )

    assert stages.run_pipeline_stage(biz, _acquire(biz, slot=slot)).kind == "waiting"
    _release_for_next_round(biz, pipeline_id)
    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "failed"
    assert result.failure_code == "REPLICA_AUTHORIZATION_MISMATCH"
    assert "时长" in result.failure_message
    assert "first_frame_enqueue_kwargs" not in _stub_domains


def test_authorized_compose_uses_authorized_duration_over_storyboard_rounding(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """合成阶段同样以授权时长为口径：分镜 8.2 秒、授权 10 秒时按 10 秒编译与入队。"""
    slot = "cmp-duration"
    pipeline_id = f"rplc-stg-{slot}"
    _stub_domains["duration_ms"] = 8200
    _seed_pipeline(
        biz,
        status=rp.STATUS_COMPOSING,
        slot=slot,
        stage_detail={
            "shotCardVersionId": "shot-1",
            "scriptVersionId": "scr-1",
            "firstFrame": {"firstFrameAssetId": "ff-asset"},
            "totalAuthorization": _total_authorization(pipeline_id, f"u-{slot}", duration=10),
        },
    )

    def fake_auto_confirm(conn: BusinessConnection, **kwargs: Any) -> dict[str, object]:
        _stub_domains["auto_confirm_kwargs"] = kwargs
        conn.execute(
            "UPDATE replica_pipeline_tasks SET status = %s, stage = %s, "
            "prompt_version_id = %s, batch_id = 'batch-auto', locked_by = NULL, "
            "locked_until = NULL WHERE id = %s",
            (rp.STATUS_GENERATING, rp.STAGE_GENERATE, kwargs["prompt_version_id"], pipeline_id),
        )
        return {"pipelineId": pipeline_id, "batchId": "batch-auto", "status": rp.STATUS_GENERATING}

    monkeypatch.setattr(
        stages, "auto_confirm_authorized_pipeline", fake_auto_confirm, raising=False
    )
    result = stages.run_pipeline_stage(biz, _acquire(biz, slot=slot))

    assert result.kind == "advanced", result
    assert _stub_domains["compile_request"].output_duration_seconds == 10
    assert _stub_domains["auto_confirm_kwargs"]["duration_seconds"] == 10


def test_authorized_compose_suspends_before_batch_when_switch_is_off(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    pipeline_id = "rplc-stg-cmp-suspended"
    _seed_pipeline(
        biz,
        status=rp.STATUS_COMPOSING,
        slot="cmp-suspended",
        stage_detail={
            "shotCardVersionId": "shot-1",
            "scriptVersionId": "scr-1",
            "firstFrame": {"firstFrameAssetId": "ff-asset"},
            "totalAuthorization": _total_authorization(pipeline_id, "u-cmp-suspended", duration=8),
        },
    )
    biz.execute("UPDATE runtime_settings SET replica_pipeline_enabled=false WHERE id=1")
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot="cmp-suspended")) == "suspended"
    assert "compile_request" not in _stub_domains
    assert "auto_confirm_kwargs" not in _stub_domains
    row = biz.execute(
        "SELECT status, suspended_at, batch_id FROM replica_pipeline_tasks WHERE id=%s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None and row["status"] == rp.STATUS_COMPOSING
    assert row["suspended_at"] is not None and row["batch_id"] is None


@pytest.mark.parametrize(
    ("source_seconds", "output_seconds", "uploaded"),
    [
        (4.0, 4, False),
        (15.0, 15, False),
        (15.001, 16, False),
        (16.1, 17, False),
        (16.5, 17, False),
        (29.4, 30, False),
        (30.0, 30, False),
        pytest.param(16.1, 17, True, id="upload-metadata-missing"),
    ],
)
def test_fractional_timeline_compiles_quotes_and_queues_same_duration(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    source_seconds: float,
    output_seconds: int,
    uploaded: bool,
) -> None:
    """真编译器不得触发压缩确认；报价、任务与预占共同使用向上取整后的秒数。"""
    from cryptography.fernet import Fernet

    from app import generation
    from app import replica_pipeline_confirm as confirm
    from app.analysis import (
        FakeGemini,
        analyze_video,
        create_analysis_version,
        create_shot_card_version,
        insert_version,
    )
    from app.auth import CurrentUser

    slot = f"real-{source_seconds}" + ("-upload" if uploaded else "")
    project_id, user_id = f"p-{slot}", f"u-{slot}"
    source_id, frame_id = f"source-{slot}", f"frame-{slot}"
    pipeline_id = _seed_pipeline(
        biz,
        status=rp.STATUS_FIRST_FRAMING if uploaded else rp.STATUS_COMPOSING,
        slot=slot,
    )
    actor = CurrentUser(id=user_id, username=user_id, display_name="测试", role="customer")
    for asset_id, kind, content_type in (
        (source_id, "reference_video", "video/mp4"),
        (frame_id, "first_frame", "image/png"),
    ):
        biz.execute(
            "INSERT INTO assets (id, project_id, kind, storage_uri, sha256, size_bytes, "
            "content_type, created_by_user_id) VALUES (%s, %s, %s, %s, 'test-hash', 10, %s, %s)",
            (asset_id, project_id, kind, f"local://test/{asset_id}", content_type, user_id),
        )
    biz.execute(
        "UPDATE assets SET metadata_json = %s WHERE id = %s",
        (json.dumps({"duration_seconds": source_seconds}), source_id),
    )
    analysis_result = analyze_video(
        video_uri="fake", video_duration_seconds=source_seconds, provider=FakeGemini()
    )
    analysis = create_analysis_version(
        biz,
        project_id=project_id,
        asset_id=source_id,
        asset_uri="fake",
        created_by_user_id=user_id,
        result=analysis_result,
    )
    shots = create_shot_card_version(
        biz,
        analysis_version=analysis,
        created_by_user_id=user_id,
        shots=analysis_result.analysis.shots,
    )
    if uploaded:
        # 分析和分镜已落库后，上游资产元数据缺失也不能改写冻结时间轴。
        biz.execute("UPDATE assets SET metadata_json = '{}' WHERE id = %s", (source_id,))
        biz.execute(
            "UPDATE replica_pipeline_tasks SET platform = 'upload', video_id = %s WHERE id = %s",
            (source_id, pipeline_id),
        )
        monkeypatch.setattr(stages, "_video_duration_ms", real_video_duration_ms)

    def version(kind: str, payload: dict[str, Any]) -> Any:
        return insert_version(
            biz,
            project_id=project_id,
            asset_id=frame_id,
            kind=kind,
            created_by_user_id=user_id,
            payload=payload,
        )

    source = version("source_frame_selection", {"timestamp_seconds": 0})
    candidates = version(
        "first_frame_candidates",
        {
            "source_frame_selection_version_id": source["id"],
            "review_mode": "HUMAN_CONFIRMATION",
            "candidates": [{"asset_id": frame_id}],
        },
    )
    version(
        "first_frame_selection",
        {
            "first_frame_candidates_version_id": candidates["id"],
            "first_frame_asset_id": frame_id,
            "review_mode": "HUMAN_CONFIRMATION",
            "reviewed_by_user_id": user_id,
        },
    )
    script = generation.create_script_version(
        biz,
        project_id=project_id,
        actor=actor,
        request=generation.ScriptRequest(
            source="custom", text="今天带你看庭院", shot_card_version_id=str(shots["id"])
        ),
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail = %s WHERE id = %s",
        (
            json.dumps(
                {
                    "shotCardVersionId": shots["id"],
                    "scriptVersionId": script["id"],
                    "firstFrame": {
                        "substage": "candidates",
                        "sourceFrameSelectionVersionId": source["id"],
                        "sourceFrameTimeSeconds": 0,
                    }
                    if uploaded
                    else {"firstFrameAssetId": frame_id},
                }
            ),
            pipeline_id,
        ),
    )
    monkeypatch.setattr(stages, "_version_payload", real_version_payload)
    # 目录时长即使被刷新为 8 秒，也不能覆盖本次拆解的不可变媒体时间轴。
    _stub_domains["duration_ms"] = 8000
    monkeypatch.setattr(stages, "compile_prompt_version", generation.compile_prompt_version)
    monkeypatch.setattr(confirm, "freeze_confirm_quote", real_freeze_confirm_quote)
    cipher = Fernet(Fernet.generate_key())
    monkeypatch.setattr("app.quote_contracts._cipher", lambda: cipher)
    for service in ("video_768p", "video_768p_long"):
        biz.execute(
            "INSERT INTO billing_tariffs (service, enabled, unit_credits, unit_rounding) "
            "VALUES (%s, true, 2, 'ceil') ON CONFLICT (service) DO UPDATE "
            "SET enabled = true, unit_credits = 2",
            (service,),
        )
    biz.execute(
        "INSERT INTO wallets (user_id, available_credits, reserved_credits) VALUES (%s, 1000, 0)",
        (user_id,),
    )
    if uploaded:
        assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "waiting"
        assert "first_frame_enqueue_kwargs" in _stub_domains
        _stub_domains["sub_status"] = {
            ("first_frame_tasks", "ff-1"): ("SUCCEEDED", {"result_version_id": candidates["id"]})
        }
        _release_for_next_round(biz, pipeline_id)
        assert stages.drive_pipeline_once(biz, _acquire(biz, slot=slot)) == "advanced"
    lease = _acquire(biz, slot=slot)
    assert stages.drive_pipeline_once(biz, lease) == "advanced"
    row = biz.execute(
        "SELECT * FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None and row["status"] == rp.STATUS_AWAIT_CONFIRM
    assert row["locked_by"] is None and row["locked_until"] is None
    prompt = biz.execute(
        "SELECT payload_json FROM versions WHERE id = %s", (row["prompt_version_id"],)
    ).fetchone()
    assert prompt is not None
    payload = json.loads(str(prompt["payload_json"]))
    assert payload["source_duration_seconds"] == source_seconds
    assert payload["output_duration_seconds"] == output_seconds
    assert payload["timeline_policy"] == "preserve" and payload["timeline_scale_factor"] >= 1
    snapshot = row["quote_snapshot"]
    assert snapshot["durationSeconds"] == output_seconds
    assert snapshot["maxCredits"] == output_seconds * 2

    # 仅绕过外部存储/凭据预检；不运行 worker，真实建批次、报价校验和账务预占照常执行。
    monkeypatch.setattr(generation, "metaso_h3_provider_from_settings", lambda conn: object())
    monkeypatch.setattr(generation, "require_cos_first_frame_storage", lambda *args, **kwargs: None)
    quote = generation.generation_price_quote(
        biz, resolution="768P", duration_seconds=output_seconds, quantity=1, user_id=user_id
    )
    submitted = confirm.confirm_pipeline(
        biz,
        pipeline_id=pipeline_id,
        owner_user_id=user_id,
        quote_token=quote.quote_token,
        max_credits=quote.max_credits,
        expected_fingerprint=snapshot["fingerprint"],
    )
    tasks = biz.execute(
        "SELECT billed_seconds, prompt_snapshot_json FROM generation_tasks WHERE batch_id = %s",
        (submitted["batchId"],),
    ).fetchall()
    assert len(tasks) == 1 and tasks[0]["billed_seconds"] == output_seconds
    assert (
        json.loads(str(tasks[0]["prompt_snapshot_json"]))["output_duration_seconds"]
        == output_seconds
    )
    wallet = biz.execute(
        "SELECT available_credits, reserved_credits FROM wallets WHERE user_id = %s", (user_id,)
    ).fetchone()
    assert wallet is not None
    assert wallet["available_credits"] == 1000 - output_seconds * 2
    assert wallet["reserved_credits"] == output_seconds * 2


@pytest.mark.parametrize(
    ("payload", "failure_code"),
    [
        (None, "SHOT_CARD_TIMELINE_INVALID"),
        ({}, "SHOT_CARD_TIMELINE_INVALID"),
        ({"duration_seconds": 3.999}, "SOURCE_TOO_SHORT_FOR_GENERATION"),
        ({"duration_seconds": 30.001}, "SOURCE_TOO_LONG_FOR_GENERATION"),
        ({"duration_seconds": float("inf")}, "SOURCE_TOO_SHORT_FOR_GENERATION"),
    ],
)
def test_actual_timeline_rejected_before_compile_and_quote(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    payload: dict[str, object] | None,
    failure_code: str,
) -> None:
    _seed_pipeline(
        biz,
        status=rp.STATUS_COMPOSING,
        slot="timeline-invalid",
        stage_detail={
            "shotCardVersionId": "shot-1",
            "scriptVersionId": "scr-1",
            "firstFrame": {"firstFrameAssetId": "ff-asset"},
        },
    )
    _stub_domains["version_payload"] = {"shot-1": payload}
    result = stages.run_pipeline_stage(biz, _acquire(biz, slot="timeline-invalid"))
    assert result.kind == "failed" and result.failure_code == failure_code
    assert "compile_request" not in _stub_domains


@pytest.mark.parametrize(
    ("payload", "failure_code"),
    [
        ({}, "SHOT_CARD_TIMELINE_INVALID"),
        ({"duration_seconds": 3.999}, "SOURCE_TOO_SHORT_FOR_GENERATION"),
        ({"duration_seconds": 30.001}, "SOURCE_TOO_LONG_FOR_GENERATION"),
        ({"shots": [{"end_time": 15.001}]}, "LONG_DURATION_TIER_DISABLED"),
    ],
)
def test_actual_timeline_and_long_tier_checked_before_paid_first_frame(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    payload: dict[str, object],
    failure_code: str,
) -> None:
    _seed_pipeline(
        biz,
        status=rp.STATUS_FIRST_FRAMING,
        slot="duration-preflight",
        stage_detail={
            "shotCardVersionId": "shot-1",
            "firstFrame": {"substage": "candidates", "sourceFrameSelectionVersionId": "sfs-1"},
        },
    )
    _stub_domains["version_payload"] = {"shot-1": payload}
    biz.execute("UPDATE billing_tariffs SET enabled = false WHERE service = 'video_768p_long'")
    result = stages.run_pipeline_stage(biz, _acquire(biz, slot="duration-preflight"))
    assert result.kind == "failed" and result.failure_code == failure_code
    assert "first_frame_enqueue_kwargs" not in _stub_domains


@pytest.mark.parametrize(
    ("error_key", "code"),
    [
        ("compile_error", "TIMELINE_CONFIRMATION_REQUIRED"),
        ("quote_error", "LONG_DURATION_TIER_DISABLED"),
    ],
)
def test_compose_conflict_fails_with_domain_code(
    biz: BusinessConnection, _stub_domains: dict[str, Any], error_key: str, code: str
) -> None:
    from fastapi import HTTPException

    _stub_domains["duration_ms"] = 30_000
    biz.execute("DELETE FROM replica_pipeline_tasks")
    _seed_pipeline(
        biz,
        status=rp.STATUS_COMPOSING,
        slot="cmpf",
        stage_detail={
            "shotCardVersionId": "shot-1",
            "scriptVersionId": "scr-1",
            "firstFrame": {"firstFrameAssetId": "ff-asset"},
        },
    )
    _stub_domains[error_key] = HTTPException(422, detail={"code": code, "message": "x"})
    lease = _acquire(biz, slot="cmpf")
    result = stages.run_pipeline_stage(biz, lease)
    assert result.kind == "failed"
    assert result.failure_code == code


@pytest.mark.parametrize("status", [rp.STATUS_GENERATING, rp.STATUS_NEEDS_REVIEW])
@pytest.mark.parametrize("batch_id", [None, "deleted-batch"])
def test_missing_generation_batch_freezes_and_backs_off(
    biz: BusinessConnection, status: str, batch_id: str | None
) -> None:
    pipeline_id = _seed_pipeline(biz, status=status, slot="obs")
    biz.execute(
        "UPDATE replica_pipeline_tasks SET batch_id = %s WHERE id = %s", (batch_id, pipeline_id)
    )
    lease = _acquire(biz, slot="obs")
    assert stages.drive_pipeline_once(biz, lease) == "waiting"
    row = biz.execute(
        "SELECT *, EXTRACT(EPOCH FROM (next_poll_at - clock_timestamp())) AS delay "
        "FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None and row["status"] == rp.STATUS_NEEDS_REVIEW
    assert row["stage_detail"]["generationReviewCode"] == "GENERATION_BATCH_MISSING"
    assert row["stage_detail"]["uncertain"] is True and row["batch_id"] == batch_id
    assert row["finished_at"] is None and row["locked_until"] is None
    assert rp.POLL_BACKOFF_CAP_SECONDS - 5 <= row["delay"] <= rp.POLL_BACKOFF_CAP_SECONDS
    assert not rp.issue_submit_intent(
        biz, pipeline_id=pipeline_id, domain="generation", sub_task_id="unverified", attempt=1
    )
    assert rp.acquire_replica_pipeline(biz, worker_id="w2") is None


def test_first_frame_retry_resets_json_breakpoint_in_real_pg(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """首帧失败重试的 jsonb 减键 SQL 必须是合法表达式（评审 A-r3#6）.

    真库执行 drive_pipeline_once 的重试分支：回退 firstFrame 的
    candidateTaskId/sourceFrameTaskId 断点并原子递增 retry_no——运算符优先级
    写错时该 UPDATE 会在 PG 上报 42725，此用例直接暴露。
    """
    pipeline_id = _seed_pipeline(
        biz,
        status=rp.STATUS_FIRST_FRAMING,
        slot="ffretry",
        stage_detail={
            "sourceAssetId": "asset-1",
            "shotCardVersionId": "shot-1",
            "analysisVersionId": "ana-ver-1",
            "firstFrame": {
                "substage": "candidates",
                "sourceFrameSelectionVersionId": "sfs-1",
                "candidateTaskId": "ff-1",
                "sourceFrameTaskId": "sf-1",
                "sourceFrameFallbackTaskId": "sf-9",
            },
        },
    )
    # 候选任务确定性失败（retryable）：handler 返回 failed → drive 进重试分支。
    _stub_domains["sub_status"] = {
        ("first_frame_tasks", "ff-1"): (
            "FAILED",
            {
                "error_code": "IMAGE_PROVIDER_TIMEOUT",
                "error_message_redacted": "超时",
                "retryable": 1,
            },
        )
    }
    lease = _acquire(biz, slot="ffretry")
    outcome = stages.drive_pipeline_once(biz, lease)
    assert outcome == "retrying"
    row = biz.execute(
        "SELECT stage_retry_no, stage_detail FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    assert int(row["stage_retry_no"]) == 1
    detail = row["stage_detail"] if isinstance(row["stage_detail"], dict) else {}
    first_frame = detail.get("firstFrame", {})
    assert "candidateTaskId" not in first_frame
    assert "sourceFrameTaskId" not in first_frame
    # 补抽任务号也要清掉，否则重试会跳过重新抽帧、直接拿旧补抽结果判失败。
    assert "sourceFrameFallbackTaskId" not in first_frame
    assert first_frame.get("substage") == "candidates"


def test_authorized_paid_first_frame_failure_never_starts_a_new_billable_round(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """总价授权后不走阶段级重试（那会再入队一批并重复收费）；首帧预算内的单张
    替换由阶段函数自己完成（见 transient_failure 用例），预算用尽即按原错误码失败。"""
    pipeline_id = "rplc-stg-ff-no-paid-retry"
    detail = {
        "sourceAssetId": "asset-1",
        "shotCardVersionId": "shot-1",
        "analysisVersionId": "ana-ver-1",
        "firstFrame": {
            "substage": "candidates",
            "sourceFrameSelectionVersionId": "sfs-1",
            "candidateTaskId": "ff-3",
            "sourceFrameTaskId": "sf-1",
            "sourceFrameTimeSeconds": 0.0,
            "paidCandidateTasks": 3,
        },
        "totalAuthorization": _total_authorization(pipeline_id, "u-ff-no-paid-retry", duration=8),
    }
    _seed_pipeline(
        biz,
        status=rp.STATUS_FIRST_FRAMING,
        slot="ff-no-paid-retry",
        stage_detail=detail,
    )
    _stub_domains["sub_status"] = {
        ("first_frame_tasks", "ff-3"): (
            "FAILED",
            {
                "error_code": "IMAGE_PROVIDER_TIMEOUT",
                "error_message_redacted": "超时",
                "retryable": 1,
            },
        )
    }
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot="ff-no-paid-retry")) == "failed"
    assert "first_frame_enqueue_kwargs" not in _stub_domains
    row = biz.execute(
        "SELECT status, stage_retry_no, first_frame_task_id, stage_detail "
        "FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    assert row["status"] == rp.STATUS_FAILED and int(row["stage_retry_no"]) == 0
    assert row["stage_detail"]["failureCode"] == "IMAGE_PROVIDER_TIMEOUT"


def test_authorized_free_source_frame_failure_keeps_existing_bounded_retry(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    pipeline_id = "rplc-stg-ff-free-retry"
    _seed_pipeline(
        biz,
        status=rp.STATUS_FIRST_FRAMING,
        slot="ff-free-retry",
        stage_detail={
            "sourceAssetId": "asset-1",
            "shotCardVersionId": "shot-1",
            "analysisVersionId": "ana-ver-1",
            "firstFrame": {
                "substage": "source_frames",
                "sourceFrameTaskId": "sf-transient",
            },
            "totalAuthorization": _total_authorization(pipeline_id, "u-ff-free-retry", duration=8),
        },
    )
    _stub_domains["sub_status"] = {
        ("source_frame_tasks", "sf-transient"): (
            "FAILED",
            {
                "error_code": "SOURCE_FRAME_STORAGE_UNAVAILABLE",
                "error_message_redacted": "素材库短暂不可用",
                "retryable": 1,
            },
        )
    }
    outcome = stages.drive_pipeline_once(biz, _acquire(biz, slot="ff-free-retry"))
    assert outcome == "retrying"
    row = biz.execute(
        "SELECT status, stage_retry_no, first_frame_task_id, stage_detail "
        "FROM replica_pipeline_tasks WHERE id=%s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None and row["status"] == rp.STATUS_FIRST_FRAMING
    assert int(row["stage_retry_no"]) == 1 and row["first_frame_task_id"] is None
    assert "sourceFrameTaskId" not in row["stage_detail"]["firstFrame"]


def test_character_selection_http_error_lands_failed(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """参考选择过期的域 HTTPException 不得穿透 driver（评审 A-r3#7）.

    候选入口应把它转成 failed 结果；drive_pipeline_once 随后落 FAILED
    终态（「转手动」必须真正落库）。
    """
    from fastapi import HTTPException

    def raising_binding(conn: object, **kwargs: Any) -> Any:
        raise HTTPException(409, detail={"code": "REFERENCE_SELECTION_STALE", "message": "x"})

    pipeline_id = _seed_pipeline(
        biz,
        status=rp.STATUS_FIRST_FRAMING,
        slot="ffhttp",
        stage_detail={
            "sourceAssetId": "asset-1",
            "shotCardVersionId": "shot-1",
            "analysisVersionId": "ana-ver-1",
            "firstFrame": {
                "substage": "candidates",
                "sourceFrameSelectionVersionId": "sfs-1",
                "sourceFrameTimeSeconds": 0,
            },
        },
    )
    _stub_domains["reference_selection"] = None
    # 直接替换 stages 模块属性为抛 HTTPException 的实现。
    import app.replica_pipeline_stages as stages_module

    original = stages_module.current_character_reference_selection_for_generation
    stages_module.current_character_reference_selection_for_generation = raising_binding
    try:
        lease = _acquire(biz, slot="ffhttp")
        outcome = stages.drive_pipeline_once(biz, lease)
    finally:
        stages_module.current_character_reference_selection_for_generation = original
    assert outcome == "failed"
    row = biz.execute(
        "SELECT status FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None and row["status"] == rp.STATUS_FAILED


def test_first_frame_retry_with_column_and_history(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """首帧重试的真实危险组合（评审 M8-r4#1）：first_frame_task_id 列非空
    （触发 history 追加）且 stage_detail 无 history 键（首次重试）——含参
    jsonb 表达式与断点表达式必须合并正确，参数绑定数量一致。"""
    pipeline_id = _seed_pipeline(
        biz,
        status=rp.STATUS_FIRST_FRAMING,
        slot="ffhist",
        stage_detail={
            "sourceAssetId": "asset-1",
            "shotCardVersionId": "shot-1",
            "analysisVersionId": "ana-ver-1",
            "firstFrame": {
                "substage": "candidates",
                "sourceFrameSelectionVersionId": "sfs-1",
                "candidateTaskId": "ff-1",
            },
        },
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET first_frame_task_id = 'ff-1' WHERE id = %s",
        (pipeline_id,),
    )
    _stub_domains["sub_status"] = {
        ("first_frame_tasks", "ff-1"): (
            "FAILED",
            {
                "error_code": "IMAGE_PROVIDER_TIMEOUT",
                "error_message_redacted": "超时",
                "retryable": 1,
            },
        )
    }
    lease = _acquire(biz, slot="ffhist")
    assert stages.drive_pipeline_once(biz, lease) == "retrying"
    row = biz.execute(
        "SELECT first_frame_task_id, stage_retry_no, stage_detail FROM replica_pipeline_tasks "
        "WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    assert row["first_frame_task_id"] is None
    assert int(row["stage_retry_no"]) == 1
    detail = row["stage_detail"] if isinstance(row["stage_detail"], dict) else {}
    assert detail.get("history") == ["ff-1"]
    assert detail.get("sourceAssetId") == "asset-1"  # 原字段不丢
    first_frame = detail.get("firstFrame", {})
    assert "candidateTaskId" not in first_frame
    assert first_frame.get("sourceFrameSelectionVersionId") == "sfs-1"


@pytest.mark.parametrize("status", [rp.STATUS_ENQUEUED, rp.STATUS_IMPORTING])
def test_import_rejection_settles_pipeline(
    biz: BusinessConnection, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    """确定性导入拒绝必须释放任务槽，恢复缺失导入引用时也走相同出口。"""
    from app.viral_import import ViralImportError

    pipeline_id = _seed_pipeline(biz, status=status, slot="import-rejected")

    def reject(*args: Any, **kwargs: Any) -> None:
        raise ViralImportError(
            422, "VIRAL_IMPORT_DURATION_OUT_OF_RANGE", "素材时长不支持。", retryable=False
        )

    monkeypatch.setattr(stages, "enqueue_viral_import_task", reject)
    lease = _acquire(biz, slot="import-rejected")
    assert stages.drive_pipeline_once(biz, lease) == "failed"
    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None and row["status"] == rp.STATUS_FAILED
    assert row["stage_detail"]["failureCode"] == "VIRAL_IMPORT_DURATION_OUT_OF_RANGE"


@pytest.mark.parametrize(
    "status", [rp.STATUS_ENQUEUED, rp.STATUS_ANALYZING, rp.STATUS_FIRST_FRAMING]
)
def test_expired_pipeline_does_not_start_another_stage(
    biz: BusinessConnection, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    """生产驱动须先检查期限，不能先进入可能创建付费子任务的阶段。"""
    pipeline_id = _seed_pipeline(biz, status=status, slot="expired-drive")
    biz.execute(
        "UPDATE replica_pipeline_tasks SET created_at = now() - interval '25 hours' WHERE id = %s",
        (pipeline_id,),
    )
    lease = _acquire(biz, slot="expired-drive")

    def forbidden(*args: Any, **kwargs: Any) -> stages.StageResult:
        pytest.fail("超期任务不应执行下一阶段")

    monkeypatch.setattr(stages, "run_pipeline_stage", forbidden)
    assert stages.drive_pipeline_once(biz, lease) == "failed"
    row = biz.execute(
        "SELECT status, stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None and row["status"] == rp.STATUS_FAILED
    assert row["stage_detail"]["failureCode"] == "REPLICA_PIPELINE_EXECUTION_EXPIRED"


@pytest.mark.parametrize(
    ("status", "suspended_seconds"),
    [(rp.STATUS_GENERATING, 0), (rp.STATUS_ENQUEUED, 7200)],
)
def test_deadline_preserves_post_confirm_and_suspended_time(
    biz: BusinessConnection, monkeypatch: pytest.MonkeyPatch, status: str, suspended_seconds: int
) -> None:
    pipeline_id = _seed_pipeline(biz, status=status, slot="deadline-exempt")
    biz.execute(
        "UPDATE replica_pipeline_tasks SET created_at = now() - interval '25 hours', "
        "suspended_seconds_total = %s WHERE id = %s",
        (suspended_seconds, pipeline_id),
    )
    lease = _acquire(biz, slot="deadline-exempt")
    monkeypatch.setattr(stages, "run_pipeline_stage", lambda *_: stages.WAITING)
    assert stages.drive_pipeline_once(biz, lease) == "waiting"
    row = biz.execute(
        "SELECT status FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None and row["status"] == status


@pytest.mark.parametrize("child_terminal", ["SUCCEEDED", "FAILED"])
def test_expired_pipeline_drains_without_new_work_or_losing_reason(
    biz: BusinessConnection, monkeypatch: pytest.MonkeyPatch, child_terminal: str
) -> None:
    biz.execute("DELETE FROM viral_import_tasks WHERE id='drain-import'")
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_IMPORTING, slot="drain-expired")
    biz.execute(
        "INSERT INTO viral_import_tasks (id,owner_user_id,project_id,platform,video_id,purpose,"
        "idempotency_key,request_hash,request_json,status) "
        "VALUES ('drain-import','u-drain-expired','p-drain-expired','douyin','v1',"
        "'replica','drain-import','h','{}','RUNNING')"
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET created_at=now()-interval '25 hours', "
        "import_task_id='drain-import' WHERE id=%s",
        (pipeline_id,),
    )

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("收口期间不得创建新子任务")

    for name in ("enqueue_viral_import_task", "enqueue_analysis_task", "enqueue_first_frame_task"):
        monkeypatch.setattr(stages, name, forbidden)
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot="drain-expired")) == "failed"
    row = biz.execute(
        "SELECT status,stage_detail FROM replica_pipeline_tasks WHERE id=%s", (pipeline_id,)
    ).fetchone()
    assert row is not None and row["status"] == rp.STATUS_DRAINING
    original_detail = row["stage_detail"]
    assert original_detail["failureCode"] == "REPLICA_PIPELINE_EXECUTION_EXPIRED"
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot="drain-expired")) == "waiting"
    biz.execute(
        "UPDATE viral_import_tasks SET status=%s WHERE id='drain-import'", (child_terminal,)
    )
    biz.execute("UPDATE replica_pipeline_tasks SET next_poll_at=now() WHERE id=%s", (pipeline_id,))
    assert stages.drive_pipeline_once(biz, _acquire(biz, slot="drain-expired")) == "advanced"
    row = biz.execute(
        "SELECT status,stage_detail,finished_at FROM replica_pipeline_tasks WHERE id=%s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None and row["status"] == rp.STATUS_FAILED
    assert row["stage_detail"] == original_detail and row["finished_at"] is not None
