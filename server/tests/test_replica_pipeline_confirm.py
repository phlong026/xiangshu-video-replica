"""M4 确认点资金闸门 + M5 生成域映射/接收入口：真库状态机与校验路径.

域原语（报价/建批次/锁提示词）桩化——测的是闸门自己的校验与状态迁移：
- 指纹三方一致（快照/用户所见/当前输入）不齐时拒绝并要求重新核价（r1#1）；
- 非待确认 / 已撤销 / uncertain 冻结一律拒绝；
- cancel 与 confirm 竞争同一把行锁（只有 AWAIT_CONFIRM 可迁）；
- 72h 过期扫描恒定计时；
- 观察映射：可交付覆盖 → DELIVERED；收口未覆盖 → SETTLED；未收口 → 等待；
- 接收部分成果要求已收口且可交付集合非空。
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from pg_test_kit import (
    create_test_database,
    drop_test_database,
    require_pg_or_explicit_skip,
    upgrade_test_database_to_head,
)

from app import replica_pipeline as rp
from app import replica_pipeline_confirm as confirm
from app import replica_pipeline_generation as generation
from app.db_portable import BusinessConnection
from app.replica_pipeline_routes import (
    ReplicaPipelineConfirmRequest,
    confirm_replica_pipeline,
    quote_replica_pipeline,
)

DATABASE = "rplc_pipeline_confirm_test"

_DETAIL = {
    "shotCardVersionId": "shot-1",
    "scriptVersionId": "scr-1",
    "promptVersionId": "pv-1",
    "firstFrame": {"firstFrameAssetId": "ff-1"},
}
_SNAPSHOT = {
    "schemaVersion": 1,
    "resolution": "768P",
    "durationSeconds": 8,
    "quantity": 1,
    "priceTier": "4-15s",
    "unitCredits": 2.0,
    "estimatedCredits": 16,
    "maxCredits": 16,
    "estimatedPriceFen": 800,
    "fingerprint": confirm.quote_fingerprint(
        prompt_version_id="pv-1",
        shot_card_version_id="shot-1",
        script_version_id="scr-1",
        first_frame_asset_id="ff-1",
        resolution="768P",
        duration_seconds=8,
        quantity=1,
    ),
    "frozenAt": "2026-11-12T00:00:00+00:00",
}


def _authorized_snapshot(
    service: str, *, unit: str, units: int, credits: int, owner: str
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
    return {
        "pipelineId": pipeline_id,
        "authorizedAt": "2026-12-03T07:00:00+00:00",
        "walletOwnerId": owner,
        "durationSeconds": duration,
        "totalCredits": 8 + 12 + duration * 2,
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
            credits=duration * 2,
            owner=owner,
        ),
    }


def _seed_user(conn: BusinessConnection, user_id: str) -> None:
    conn.execute(
        "INSERT INTO users (id, username, display_name, role) VALUES (%s, %s, %s, 'customer') "
        "ON CONFLICT (id) DO NOTHING",
        (user_id, user_id, user_id),
    )


def _seed_pipeline(
    conn: BusinessConnection,
    *,
    status: str,
    slot: str,
    detail: dict[str, object] | None = None,
    snapshot: dict[str, object] | None = None,
) -> str:
    import json

    _seed_user(conn, f"u-{slot}")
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
            idempotency_key, next_poll_at, stage_detail, quote_snapshot
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'char-1', 'fp', %s, now(), %s, %s)
        """,
        (
            f"rplc-cfm-{slot}",
            f"u-{slot}",
            f"p-{slot}",
            "douyin",
            "v1",
            "hash-1",
            status,
            rp.STAGE_CONFIRM,
            f"idem-{slot}",
            json.dumps(detail or _DETAIL),
            json.dumps(snapshot or _SNAPSHOT),
        ),
    )
    return f"rplc-cfm-{slot}"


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
def _clear(biz: BusinessConnection) -> None:
    biz.execute("DELETE FROM replica_pipeline_tasks")
    # 批次/任务 seed 用固定 id（batch-obs/gt-N）：不清理会让上一个测试的
    # 行靠 ON CONFLICT 存活并污染观察结果。
    biz.execute("DELETE FROM generation_tasks")
    biz.execute("DELETE FROM generation_batches")


@pytest.fixture(autouse=True)
def _stub_domains(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    registry: dict[str, Any] = {"calls": []}

    def fake_batch(conn: object, **kwargs: Any) -> Any:
        registry["calls"].append("batch")
        registry["batch_kwargs"] = kwargs
        if "batch_error" in registry:
            raise registry["batch_error"]
        from types import SimpleNamespace

        return SimpleNamespace(id="batch-new")

    def fake_lock(conn: object, **kwargs: Any) -> dict[str, Any]:
        registry["calls"].append("lock")
        registry["lock_kwargs"] = kwargs
        return {"id": "pv-locked"}

    def fake_quote(conn: object, **kwargs: Any) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(
            price_tier="4-15s",
            unit_credits=2.0,
            estimated_credits=16,
            estimated_price_fen=800,
        )

    monkeypatch.setattr("app.generation.create_generation_batch", fake_batch)
    monkeypatch.setattr("app.generation.lock_prompt_version", fake_lock)
    monkeypatch.setattr("app.generation.generation_price_quote", fake_quote)
    return registry


def test_quote_fingerprint_binds_all_render_inputs() -> None:
    kwargs = {
        "prompt_version_id": "pv-1",
        "shot_card_version_id": "shot-1",
        "script_version_id": "scr-1",
        "first_frame_asset_id": "ff-1",
        "resolution": "768P",
        "duration_seconds": 8,
        "quantity": 1,
    }
    baseline = confirm.quote_fingerprint(**kwargs)
    assert baseline == confirm.quote_fingerprint(**kwargs)
    for field, value in (
        ("prompt_version_id", "pv-2"),
        ("first_frame_asset_id", "ff-2"),
        ("duration_seconds", 9),
    ):
        changed = dict(kwargs)
        changed[field] = value
        assert confirm.quote_fingerprint(**changed) != baseline


def test_confirm_happy_path_moves_to_generating(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_AWAIT_CONFIRM, slot="ok")
    result = confirm.confirm_pipeline(
        biz,
        pipeline_id=pipeline_id,
        owner_user_id="u-ok",
        quote_token="qt-1",
        max_credits=16,
        expected_fingerprint=str(_SNAPSHOT["fingerprint"]),
    )
    assert result["batchId"] == "batch-new"
    assert _stub_domains["calls"] == ["lock", "batch"]
    batch = _stub_domains["batch_kwargs"]
    assert batch["actor"] == _stub_domains["lock_kwargs"]["actor"]
    assert batch["actor"].id == "u-ok" and batch["actor"].role == "customer"
    assert batch["project_id"] == _stub_domains["lock_kwargs"]["project_id"] == "p-ok"
    assert batch["provider_client"] is None and "authorized_pricing_snapshot" not in batch
    request = batch["request"]
    assert request.idempotency_key == f"pipeline:{pipeline_id}:confirm"
    assert (request.prompt_version_id, request.first_frame_asset_id) == ("pv-1", "ff-1")
    assert (request.quantity, request.resolution, request.ratio, request.provider) == (
        1,
        "768P",
        "adaptive",
        "metaso",
    )
    row = biz.execute(
        "SELECT status, batch_id, confirmed_at FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None
    assert row["status"] == rp.STATUS_GENERATING
    assert row["batch_id"] == "batch-new" and row["confirmed_at"] is not None


@pytest.mark.parametrize("expired", [False, True])
def test_authorized_pipeline_creates_generation_from_frozen_snapshot_without_quote_token(
    biz: BusinessConnection, _stub_domains: dict[str, Any], expired: bool
) -> None:
    slot = "auto"
    pipeline_id = f"rplc-cfm-{slot}"
    detail = {
        **{key: value for key, value in _DETAIL.items() if key != "scriptVersionId"},
        "totalAuthorization": _total_authorization(pipeline_id, f"u-{slot}", duration=8),
    }
    _seed_pipeline(biz, status=rp.STATUS_COMPOSING, slot=slot, detail=detail)
    biz.execute("INSERT INTO runtime_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING")
    biz.execute("UPDATE runtime_settings SET replica_pipeline_enabled=true WHERE id=1")
    biz.execute(
        "UPDATE replica_pipeline_tasks SET script_version_id='scr-1', attempt=1, "
        "locked_by='worker-1', "
        "locked_until=clock_timestamp()+interval '10 minutes' WHERE id=%s",
        (pipeline_id,),
    )
    lease = rp.ReplicaPipelineLease(
        id=pipeline_id,
        worker_id="worker-1",
        attempt=1,
        owner_user_id=f"u-{slot}",
        project_id=f"p-{slot}",
        platform="douyin",
        video_id="v1",
        request_hash="hash-1",
        character_version_id="char-1",
        status=rp.STATUS_COMPOSING,
        stage=rp.STAGE_COMPOSE,
        stage_retry_no=0,
    )
    if expired:
        biz.execute(
            "UPDATE replica_pipeline_tasks SET locked_until = now() - interval '1 minute' "
            "WHERE id=%s",
            (pipeline_id,),
        )
        with pytest.raises(rp.ReplicaPipelineError) as error:
            confirm.auto_confirm_authorized_pipeline(
                biz,
                lease=lease,
                detail={**detail, "scriptVersionId": "scr-1"},
                prompt_version_id="pv-1",
                duration_seconds=8,
            )
        assert error.value.code == "REPLICA_PIPELINE_LEASE_LOST"
        assert _stub_domains["calls"] == ["lock", "batch"]
        row = _row(biz, pipeline_id)
        assert row["status"] == rp.STATUS_COMPOSING and row["batch_id"] is None
        assert row["stage_detail"] == detail
        return
    result = confirm.auto_confirm_authorized_pipeline(
        biz,
        lease=lease,
        detail={**detail, "scriptVersionId": "scr-1"},
        prompt_version_id="pv-1",
        duration_seconds=8,
    )
    assert result == {
        "pipelineId": pipeline_id,
        "batchId": "batch-new",
        "status": rp.STATUS_GENERATING,
    }
    request = _stub_domains["batch_kwargs"]["request"]
    assert _stub_domains["calls"] == ["lock", "batch"]
    assert request.idempotency_key == f"pipeline:{pipeline_id}:authorized-generation"
    assert (request.prompt_version_id, request.first_frame_asset_id) == ("pv-1", "ff-1")
    assert (request.quantity, request.resolution, request.ratio, request.provider) == (
        1,
        "768P",
        "adaptive",
        "metaso",
    )
    assert request.quote_token is None and request.max_credits == 16
    pricing = _stub_domains["batch_kwargs"]["authorized_pricing_snapshot"]
    assert pricing["credits"] == 16 and pricing["quote_expires_at"] == 1
    row = biz.execute(
        "SELECT status, batch_id, prompt_version_id, stage_detail, quote_token "
        "FROM replica_pipeline_tasks WHERE id=%s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None and row["status"] == rp.STATUS_GENERATING
    assert row["batch_id"] == "batch-new" and row["prompt_version_id"] == "pv-1"
    assert row["quote_token"] is None
    assert row["stage_detail"]["totalAuthorization"]["pipelineId"] == pipeline_id
    assert row["stage_detail"]["authorizedGenerationBatchId"] == "batch-new"


def test_confirm_rejects_fingerprint_mismatch(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_AWAIT_CONFIRM, slot="fp")
    with pytest.raises(rp.ReplicaPipelineError) as excinfo:
        confirm.confirm_pipeline(
            biz,
            pipeline_id=pipeline_id,
            owner_user_id="u-fp",
            quote_token="qt-1",
            max_credits=16,
            expected_fingerprint="stale-fingerprint",
        )
    assert excinfo.value.code == "REPLICA_PIPELINE_QUOTE_STALE"


def test_confirm_rejects_over_cap(biz: BusinessConnection, _stub_domains: dict[str, Any]) -> None:
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_AWAIT_CONFIRM, slot="cap")
    with pytest.raises(rp.ReplicaPipelineError) as excinfo:
        confirm.confirm_pipeline(
            biz,
            pipeline_id=pipeline_id,
            owner_user_id="u-cap",
            quote_token="qt-1",
            max_credits=999,
            expected_fingerprint=str(_SNAPSHOT["fingerprint"]),
        )
    assert excinfo.value.code == "REPLICA_PIPELINE_QUOTE_STALE"


def test_confirm_rejects_non_awaiting_and_uncertain(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_COMPOSING, slot="noawait")
    with pytest.raises(rp.ReplicaPipelineError) as excinfo:
        confirm.confirm_pipeline(
            biz,
            pipeline_id=pipeline_id,
            owner_user_id="u-noawait",
            quote_token="qt-1",
            max_credits=16,
            expected_fingerprint=str(_SNAPSHOT["fingerprint"]),
        )
    assert excinfo.value.code == "REPLICA_PIPELINE_NOT_AWAITING"
    detail = dict(_DETAIL)
    detail["uncertain"] = True
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_AWAIT_CONFIRM, slot="unc", detail=detail)
    with pytest.raises(rp.ReplicaPipelineError) as excinfo:
        confirm.confirm_pipeline(
            biz,
            pipeline_id=pipeline_id,
            owner_user_id="u-unc",
            quote_token="qt-1",
            max_credits=16,
            expected_fingerprint=str(_SNAPSHOT["fingerprint"]),
        )
    assert excinfo.value.code == "REPLICA_PIPELINE_UNCERTAIN"


def test_cancel_only_from_await_confirm(biz: BusinessConnection) -> None:
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_AWAIT_CONFIRM, slot="cnl")
    result = confirm.cancel_pipeline(biz, pipeline_id=pipeline_id, owner_user_id="u-cnl")
    assert result["status"] == rp.STATUS_CANCELLED
    row = biz.execute(
        "SELECT status, finished_at FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert row is not None and row["finished_at"] is not None
    # 再取消（已非待确认）→ 拒绝（行锁与状态裁决竞争的唯一赢家语义）。
    with pytest.raises(rp.ReplicaPipelineError):
        confirm.cancel_pipeline(biz, pipeline_id=pipeline_id, owner_user_id="u-cnl")


def test_confirmation_uses_time_after_project_lock(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    _enable_pipeline(biz)
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_AWAIT_CONFIRM, slot="deadline")
    # 事务开始时恰好跨到第 72 小时，执行确认语句时期限已过。
    biz.execute(
        "UPDATE replica_pipeline_tasks SET awaiting_since=now()-interval '72 hours' WHERE id=%s",
        (pipeline_id,),
    )
    with pytest.raises(rp.ReplicaPipelineError) as error:
        confirm.confirm_pipeline(
            biz,
            pipeline_id=pipeline_id,
            owner_user_id="u-deadline",
            quote_token="qt-1",
            max_credits=16,
            expected_fingerprint=str(_SNAPSHOT["fingerprint"]),
        )
    assert error.value.status_code == 410
    assert error.value.code == "REPLICA_PIPELINE_EXPIRED"
    assert _stub_domains["calls"] == []
    assert _row(biz, pipeline_id)["batch_id"] is None


def test_expire_scan_hits_only_aged_awaiting(biz: BusinessConnection) -> None:
    _enable_pipeline(biz)
    aged = _seed_pipeline(biz, status=rp.STATUS_AWAIT_CONFIRM, slot="old")
    fresh = _seed_pipeline(biz, status=rp.STATUS_AWAIT_CONFIRM, slot="new")
    biz.execute(
        "UPDATE replica_pipeline_tasks SET updated_at = now() - interval '73 hours' WHERE id = %s",
        (aged,),
    )
    assert confirm.expire_pipelines(biz) == 1
    rows = {
        str(row["id"]): str(row["status"])
        for row in biz.execute(
            "SELECT id, status FROM replica_pipeline_tasks WHERE id = ANY(%s)",
            ([aged, fresh],),
        ).fetchall()
    }
    assert rows[aged] == rp.STATUS_EXPIRED
    assert rows[fresh] == rp.STATUS_AWAIT_CONFIRM


def test_expire_scan_is_frozen_while_pipeline_switch_is_off(biz: BusinessConnection) -> None:
    """总开关关闭期间客户无法确认，72 小时确认期一并冻结；恢复后按原起算时间过期。"""
    _enable_pipeline(biz)
    aged = _seed_pipeline(biz, status=rp.STATUS_AWAIT_CONFIRM, slot="off-frozen")
    biz.execute(
        "UPDATE replica_pipeline_tasks SET updated_at = now() - interval '73 hours' WHERE id = %s",
        (aged,),
    )
    biz.execute("UPDATE runtime_settings SET replica_pipeline_enabled = false WHERE id = 1")

    assert confirm.expire_pipelines(biz) == 0

    row = biz.execute("SELECT status FROM replica_pipeline_tasks WHERE id = %s", (aged,)).fetchone()
    assert row is not None and row["status"] == rp.STATUS_AWAIT_CONFIRM
    # 开关恢复后照常按原起算时间过期：冻结不重置计时。
    biz.execute("UPDATE runtime_settings SET replica_pipeline_enabled = true WHERE id = 1")
    assert confirm.expire_pipelines(biz) == 1


# ---------------------------------------------------------------- M5 观察


def _seed_batch_with_tasks(
    biz: BusinessConnection,
    pipeline_id: str,
    *,
    task_statuses: list[tuple[str, str | None]],
) -> None:
    """造批次与任务：[(status, archive_status)]；不依赖真实供应商字段."""
    batch_id = "batch-obs"
    biz.execute(
        "UPDATE replica_pipeline_tasks SET batch_id = %s WHERE id = %s",
        (batch_id, pipeline_id),
    )
    proj = biz.execute(
        "SELECT project_id, owner_user_id FROM replica_pipeline_tasks WHERE id = %s",
        (pipeline_id,),
    ).fetchone()
    assert proj is not None
    project_id = str(proj["project_id"])
    owner = str(proj["owner_user_id"])
    _seed_user(biz, owner)
    biz.execute(
        "INSERT INTO generation_batches (id, project_id, created_by_user_id, "
        "idempotency_key, request_hash, request_snapshot_json, status, "
        "created_at, updated_at) VALUES (%s, %s, %s, %s, 'h', '{}', 'RUNNING', now(), now()) "
        "ON CONFLICT (id) DO NOTHING",
        (batch_id, project_id, owner, f"batch-{batch_id}"),
    )
    for index, (status, archive) in enumerate(task_statuses):
        biz.execute(
            "INSERT INTO generation_tasks (id, batch_id, provider, model, status, "
            "archive_status, created_at, updated_at) "
            "VALUES (%s, %s, 'fake_h3', 'h3-stub', %s, %s, now(), now()) "
            "ON CONFLICT (id) DO NOTHING",
            (f"gt-{index}", batch_id, status, archive or "PENDING"),
        )


def test_observe_generation_delivers_when_direct_ready(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_GENERATING, slot="gen-ok")
    _seed_batch_with_tasks(biz, pipeline_id, task_statuses=[("SUCCEEDED", "DIRECT")])
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None
    result = generation.observe_generation(biz, lease, _row(biz, pipeline_id))
    assert result.kind == "advanced"
    row = biz.execute(
        "SELECT status, finished_at FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None and row["status"] == rp.STATUS_DELIVERED
    assert row["finished_at"] is not None


def test_observe_generation_partial_failure_settles(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_GENERATING, slot="gen-fail")
    _seed_batch_with_tasks(biz, pipeline_id, task_statuses=[("FAILED", None)])
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None
    result = generation.observe_generation(biz, lease, _row(biz, pipeline_id))
    assert result.kind == "advanced"
    row = biz.execute(
        "SELECT status, finished_at FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None and row["status"] == rp.STATUS_NEEDS_REVIEW_SETTLED
    assert row["finished_at"] is None


def test_observe_generation_waits_while_task_open(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_GENERATING, slot="gen-wait")
    _seed_batch_with_tasks(biz, pipeline_id, task_statuses=[("RUNNING", None)])
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None
    result = generation.observe_generation(biz, lease, _row(biz, pipeline_id))
    assert result.kind == "waiting"


@pytest.mark.parametrize(
    ("task_status", "error_code"),
    [
        ("SUBMISSION_UNCERTAIN", None),
        ("PENDING", "SUBMISSION_UNCERTAIN"),
        (None, None),
    ],
)
def test_generation_review_keeps_original_batch_until_reconciled(
    biz: BusinessConnection, task_status: str | None, error_code: str | None
) -> None:
    from app.replica_pipeline_stages import drive_pipeline_once

    biz.execute("INSERT INTO runtime_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING")
    biz.execute("UPDATE runtime_settings SET replica_pipeline_enabled = true WHERE id = 1")
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_GENERATING, slot="gen-review")
    _seed_batch_with_tasks(
        biz, pipeline_id, task_statuses=[(task_status, None)] if task_status else []
    )
    if task_status:
        biz.execute(
            "UPDATE generation_tasks SET error_code = %s, attempt = 1 WHERE id = 'gt-0'",
            (error_code,),
        )
        # 父任务尚未轮询时，同批次的提交也必须被实时拦住。
        assert not rp.issue_submit_intent(
            biz, pipeline_id=pipeline_id, domain="generation", sub_task_id="gt-0", attempt=2
        )
    for _ in range(2):
        lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
        assert lease is not None
        assert drive_pipeline_once(biz, lease) == "waiting"
        row = _row(biz, pipeline_id)
        assert row["status"] == rp.STATUS_NEEDS_REVIEW
        assert row["batch_id"] == "batch-obs" and row["finished_at"] is None
        assert row["stage_detail"]["uncertain"] is True
        expected_code = "SUBMISSION_UNCERTAIN" if task_status else "GENERATION_BATCH_MISSING"
        assert row["stage_detail"]["generationReviewCode"] == expected_code
        assert row["stage_detail"]["promptVersionId"] == "pv-1"
        biz.execute(
            "UPDATE replica_pipeline_tasks SET next_poll_at = now() WHERE id = %s", (pipeline_id,)
        )

    if task_status:
        biz.execute(
            "UPDATE generation_tasks SET status = 'SUCCEEDED', archive_status = 'DIRECT', "
            "error_code = NULL WHERE id = 'gt-0'"
        )
    else:
        _seed_batch_with_tasks(biz, pipeline_id, task_statuses=[("SUCCEEDED", "DIRECT")])
    lease = rp.acquire_replica_pipeline(biz, worker_id="w2")
    assert lease is not None and drive_pipeline_once(biz, lease) == "advanced"
    recovered = _row(biz, pipeline_id)
    assert recovered["status"] == rp.STATUS_DELIVERED
    assert recovered["finished_at"] is not None
    assert recovered["stage_detail"]["uncertain"] is False
    assert "generationReviewCode" not in recovered["stage_detail"]
    # 计时随待核对原因一起清掉，下一轮生成不会带着旧的起算点被判超时。
    assert "generationReviewSince" not in recovered["stage_detail"]
    assert recovered["batch_id"] == "batch-obs"
    assert biz.execute("SELECT id FROM replica_pipeline_submit_intents").fetchone() is None


@pytest.mark.parametrize("mismatch", ["project", "creator", "project_owner"])
def test_generation_review_rejects_unrelated_batch(biz: BusinessConnection, mismatch: str) -> None:
    from app.replica_pipeline_stages import drive_pipeline_once

    biz.execute("INSERT INTO runtime_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING")
    biz.execute("UPDATE runtime_settings SET replica_pipeline_enabled = true WHERE id = 1")
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_GENERATING, slot="scope")
    _seed_pipeline(biz, status=rp.STATUS_FAILED, slot="other")
    _seed_batch_with_tasks(biz, pipeline_id, task_statuses=[("SUCCEEDED", "DIRECT")])
    if mismatch == "project":
        biz.execute("UPDATE generation_batches SET project_id = 'p-other' WHERE id = 'batch-obs'")
    elif mismatch == "creator":
        biz.execute(
            "UPDATE generation_batches SET created_by_user_id = 'u-other' WHERE id = 'batch-obs'"
        )
    else:
        biz.execute("UPDATE projects SET owner_user_id = 'u-other' WHERE id = 'p-scope'")
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None
    assert drive_pipeline_once(biz, lease) == "waiting"
    row = _row(biz, pipeline_id)
    assert row["status"] == rp.STATUS_NEEDS_REVIEW
    assert row["stage_detail"]["generationReviewCode"] == "GENERATION_BATCH_MISSING"
    assert generation.deliverable_count(biz, row) == 0


def _enable_pipeline(biz: BusinessConnection) -> None:
    biz.execute("INSERT INTO runtime_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING")
    biz.execute("UPDATE runtime_settings SET replica_pipeline_enabled = true WHERE id = 1")


def _backdate_generation_review(biz: BusinessConnection, pipeline_id: str, minutes: int) -> None:
    biz.execute(
        "UPDATE replica_pipeline_tasks SET next_poll_at = now(), stage_detail = jsonb_set("
        "COALESCE(stage_detail, '{}'::jsonb), '{generationReviewSince}', "
        f"to_jsonb(clock_timestamp() - interval '{minutes} minutes')) WHERE id = %s",
        (pipeline_id,),
    )


def test_missing_generation_batch_fails_once_grace_runs_out(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    from app.replica_pipeline_stages import drive_pipeline_once

    _enable_pipeline(biz)
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_GENERATING, slot="grace-out")
    biz.execute(
        "UPDATE replica_pipeline_tasks SET batch_id = 'deleted-batch' WHERE id = %s",
        (pipeline_id,),
    )
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None and drive_pipeline_once(biz, lease) == "waiting"
    row = _row(biz, pipeline_id)
    assert row["status"] == rp.STATUS_NEEDS_REVIEW
    assert row["stage_detail"]["generationReviewCode"] == "GENERATION_BATCH_MISSING"
    assert isinstance(row["stage_detail"]["generationReviewSince"], str)
    # 宽限期内批次还没出现：继续等，不判失败，起算点也不重置。
    _backdate_generation_review(
        biz, pipeline_id, generation.GENERATION_BATCH_GRACE_SECONDS // 60 - 1
    )
    backdated = _row(biz, pipeline_id)["stage_detail"]["generationReviewSince"]
    lease = rp.acquire_replica_pipeline(biz, worker_id="w2")
    assert lease is not None and drive_pipeline_once(biz, lease) == "waiting"
    row = _row(biz, pipeline_id)
    assert row["status"] == rp.STATUS_NEEDS_REVIEW
    assert row["stage_detail"]["generationReviewSince"] == backdated
    # 批次不会自己回来：过了宽限期必须落到终态，不能永远「待核对」。
    _backdate_generation_review(
        biz, pipeline_id, generation.GENERATION_BATCH_GRACE_SECONDS // 60 + 1
    )
    lease = rp.acquire_replica_pipeline(biz, worker_id="w3")
    assert lease is not None and drive_pipeline_once(biz, lease) == "failed"
    row = _row(biz, pipeline_id)
    assert row["status"] == rp.STATUS_FAILED
    assert row["stage_detail"]["failureCode"] == "GENERATION_BATCH_MISSING"
    assert row["finished_at"] is not None and row["locked_until"] is None
    # 失败终态不再带着「待核对」的标记。
    for key in ("uncertain", "generationReviewCode", "generationReviewSince"):
        assert key not in row["stage_detail"]
    assert not rp.issue_submit_intent(
        biz, pipeline_id=pipeline_id, domain="generation", sub_task_id="unverified", attempt=1
    )


def test_generation_review_timer_restarts_when_reason_changes(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    from app.replica_pipeline_stages import drive_pipeline_once

    _enable_pipeline(biz)
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_GENERATING, slot="reason-switch")
    _seed_batch_with_tasks(biz, pipeline_id, task_statuses=[("SUBMISSION_UNCERTAIN", None)])
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None and drive_pipeline_once(biz, lease) == "waiting"
    row = _row(biz, pipeline_id)
    assert row["stage_detail"]["generationReviewCode"] == "SUBMISSION_UNCERTAIN"
    _backdate_generation_review(
        biz, pipeline_id, generation.GENERATION_BATCH_GRACE_SECONDS // 60 + 1
    )
    stale = _row(biz, pipeline_id)["stage_detail"]["generationReviewSince"]
    # 待核对期间批次又不见了：宽限期从换成「批次缺失」那一刻重新起算，不沿用旧计时。
    biz.execute(
        "UPDATE replica_pipeline_tasks SET batch_id = 'vanished-batch' WHERE id = %s",
        (pipeline_id,),
    )
    lease = rp.acquire_replica_pipeline(biz, worker_id="w2")
    assert lease is not None and drive_pipeline_once(biz, lease) == "waiting"
    row = _row(biz, pipeline_id)
    assert row["status"] == rp.STATUS_NEEDS_REVIEW
    assert row["stage_detail"]["generationReviewCode"] == "GENERATION_BATCH_MISSING"
    since = row["stage_detail"]["generationReviewSince"]
    assert isinstance(since, str) and since != stale
    # 旧计时（已超宽限期）没有带到新原因上：紧接着再驱动一轮仍是待核对，
    # 且同一原因连续待核对不重置起算点。
    biz.execute(
        "UPDATE replica_pipeline_tasks SET next_poll_at = now() WHERE id = %s", (pipeline_id,)
    )
    lease = rp.acquire_replica_pipeline(biz, worker_id="w3")
    assert lease is not None and drive_pipeline_once(biz, lease) == "waiting"
    row = _row(biz, pipeline_id)
    assert row["status"] == rp.STATUS_NEEDS_REVIEW
    assert row["stage_detail"]["generationReviewSince"] == since


def test_worker_sweep_upgrades_legacy_pending_uncertain_task(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """领取查询跳过旧写法（排队态 + 提交未知错误码），核对与管理端放弃又只认
    标准待核对态——不升级就永远没人处理。维护扫描把它升到标准态，且不看总开关。"""
    from app import generation_worker as worker_module

    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_GENERATING, slot="legacy")
    _seed_batch_with_tasks(biz, pipeline_id, task_statuses=[("PENDING", None), ("PENDING", None)])
    biz.execute(
        "UPDATE generation_tasks SET error_code = 'SUBMISSION_UNCERTAIN', "
        "locked_by = 'dead-worker', locked_until = now() + interval '1 hour' "
        "WHERE id = 'gt-0'"
    )
    worker_module._last_replica_pipeline_sweep_at = 0.0
    result = worker_module.sweep_replica_pipelines(storage=None, conn=biz)  # type: ignore[arg-type]
    assert result.get("upgraded") == 1
    row = biz.execute("SELECT * FROM generation_tasks WHERE id = 'gt-0'").fetchone()
    assert row is not None and row["status"] == "SUBMISSION_UNCERTAIN"
    assert row["error_code"] == "SUBMISSION_UNCERTAIN"
    assert row["locked_by"] is None and row["locked_until"] is None
    batch = biz.execute("SELECT status FROM generation_batches WHERE id = 'batch-obs'").fetchone()
    assert batch is not None and batch["status"] == "NEEDS_ATTENTION"
    # 普通排队任务不受影响。
    other = biz.execute(
        "SELECT status, error_code FROM generation_tasks WHERE id = 'gt-1'"
    ).fetchone()
    assert other is not None and other["status"] == "PENDING" and other["error_code"] is None
    # 幂等：再扫一次没有可升级的。
    worker_module._last_replica_pipeline_sweep_at = 0.0
    again = worker_module.sweep_replica_pipelines(storage=None, conn=biz)  # type: ignore[arg-type]
    assert again.get("upgraded") == 0


def test_worker_sweep_upgrade_failure_does_not_stall_other_steps(
    biz: BusinessConnection, _stub_domains: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """升级步骤抛异常不能连带停摆过期扫描与挂起恢复：保存点隔离，失败只记日志。"""
    from app import generation as generation_module
    from app import generation_worker as worker_module

    _enable_pipeline(biz)
    suspended_id = _seed_pipeline(biz, status=rp.STATUS_ENQUEUED, slot="iso-suspended")
    biz.execute(
        "UPDATE replica_pipeline_tasks SET suspended_at = now() WHERE id = %s", (suspended_id,)
    )
    legacy_id = _seed_pipeline(biz, status=rp.STATUS_GENERATING, slot="iso-legacy")
    _seed_batch_with_tasks(biz, legacy_id, task_statuses=[("PENDING", None)])
    biz.execute("UPDATE generation_tasks SET error_code = 'SUBMISSION_UNCERTAIN' WHERE id = 'gt-0'")

    def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("refresh failed")

    monkeypatch.setattr(generation_module, "_refresh_batch_status_in_transaction", boom)
    worker_module._last_replica_pipeline_sweep_at = 0.0
    result = worker_module.sweep_replica_pipelines(storage=None, conn=biz)  # type: ignore[arg-type]
    assert result["upgraded"] == 0 and result["resumed"] == 1
    row = biz.execute("SELECT status FROM generation_tasks WHERE id = 'gt-0'").fetchone()
    assert row is not None and row["status"] == "PENDING"


@pytest.mark.parametrize("broken", ["not-a-time", "2026-12-20T10:00:00"])
def test_broken_review_timer_is_rewritten_instead_of_waiting_forever(
    biz: BusinessConnection, _stub_domains: dict[str, Any], broken: str
) -> None:
    """起算点读不出来（乱码，或没有时区）不能一直按「刚开始」等——清掉重写，重新计时。"""
    from app.replica_pipeline_stages import drive_pipeline_once

    _enable_pipeline(biz)
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_GENERATING, slot="broken-since")
    biz.execute(
        "UPDATE replica_pipeline_tasks SET batch_id = 'deleted-batch' WHERE id = %s",
        (pipeline_id,),
    )
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None and drive_pipeline_once(biz, lease) == "waiting"
    biz.execute(
        "UPDATE replica_pipeline_tasks SET next_poll_at = now(), stage_detail = jsonb_set("
        "stage_detail, '{generationReviewSince}', to_jsonb(%s::text)) WHERE id = %s",
        (broken, pipeline_id),
    )
    lease = rp.acquire_replica_pipeline(biz, worker_id="w2")
    assert lease is not None and drive_pipeline_once(biz, lease) == "waiting"
    since = _row(biz, pipeline_id)["stage_detail"]["generationReviewSince"]
    assert isinstance(since, str) and since != broken
    # 重写之后从新起算点计时：过了宽限期照样判失败。
    _backdate_generation_review(
        biz, pipeline_id, generation.GENERATION_BATCH_GRACE_SECONDS // 60 + 1
    )
    lease = rp.acquire_replica_pipeline(biz, worker_id="w3")
    assert lease is not None and drive_pipeline_once(biz, lease) == "failed"
    assert _row(biz, pipeline_id)["status"] == rp.STATUS_FAILED


def test_missing_batch_with_open_tasks_drains_before_failing(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """批次还在但归属对不上、里面还有在途任务：先落收尾态等它们收口（排队任务由
    worker 按既有路径取消并释放预占），收口后才落失败——与其它阶段的失败出口一致。"""
    from app.replica_pipeline_stages import drive_pipeline_once

    _enable_pipeline(biz)
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_GENERATING, slot="drain-first")
    _seed_batch_with_tasks(biz, pipeline_id, task_statuses=[("PENDING", None)])
    _seed_user(biz, "u-drain-stranger")
    biz.execute(
        "UPDATE generation_batches SET created_by_user_id = 'u-drain-stranger' "
        "WHERE id = 'batch-obs'"
    )
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None and drive_pipeline_once(biz, lease) == "waiting"
    _backdate_generation_review(
        biz, pipeline_id, generation.GENERATION_BATCH_GRACE_SECONDS // 60 + 1
    )
    lease = rp.acquire_replica_pipeline(biz, worker_id="w2")
    assert lease is not None and drive_pipeline_once(biz, lease) == "failed"
    row = _row(biz, pipeline_id)
    assert row["status"] == rp.STATUS_DRAINING and row["finished_at"] is None
    assert row["stage_detail"]["failureCode"] == "GENERATION_BATCH_MISSING"
    assert "uncertain" not in row["stage_detail"]
    # 在途任务收口后（这里是 worker 取消了排队任务），编排落到失败终态。
    biz.execute("UPDATE generation_tasks SET status = 'CANCELLED' WHERE id = 'gt-0'")
    biz.execute(
        "UPDATE replica_pipeline_tasks SET next_poll_at = now() WHERE id = %s", (pipeline_id,)
    )
    lease = rp.acquire_replica_pipeline(biz, worker_id="w3")
    assert lease is not None and drive_pipeline_once(biz, lease) == "advanced"
    row = _row(biz, pipeline_id)
    assert row["status"] == rp.STATUS_FAILED and row["finished_at"] is not None
    assert row["stage"] == f"{rp.STAGE_GENERATE}:failed"
    assert row["stage_detail"]["failureCode"] == "GENERATION_BATCH_MISSING"


def test_empty_batch_is_treated_as_missing_and_fails_after_grace(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    """批次在但没有任务：编排按任务表找批次，看不到它，等同批次缺失——先待核对，
    超过宽限期直接落失败（没有在途任务，不经过收尾态）。"""
    from app.replica_pipeline_stages import drive_pipeline_once

    _enable_pipeline(biz)
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_GENERATING, slot="empty-batch")
    _seed_batch_with_tasks(biz, pipeline_id, task_statuses=[])
    lease = rp.acquire_replica_pipeline(biz, worker_id="w1")
    assert lease is not None and drive_pipeline_once(biz, lease) == "waiting"
    row = _row(biz, pipeline_id)
    assert row["status"] == rp.STATUS_NEEDS_REVIEW
    assert row["stage_detail"]["generationReviewCode"] == "GENERATION_BATCH_MISSING"
    _backdate_generation_review(
        biz, pipeline_id, generation.GENERATION_BATCH_GRACE_SECONDS // 60 + 1
    )
    lease = rp.acquire_replica_pipeline(biz, worker_id="w2")
    assert lease is not None and drive_pipeline_once(biz, lease) == "failed"
    assert _row(biz, pipeline_id)["status"] == rp.STATUS_FAILED


def test_generation_history_only_counts_own_project_and_subaccount(biz: BusinessConnection) -> None:
    _seed_user(biz, "billing-parent")
    pipeline_id = _seed_pipeline(
        biz,
        status=rp.STATUS_GENERATING,
        slot="child",
        detail={"generation": {"batchHistory": ["history-own", "history-parent"]}},
    )
    biz.execute(
        "UPDATE users SET account_type = 'SUB', parent_user_id = 'billing-parent' "
        "WHERE id = 'u-child'"
    )
    _seed_batch_with_tasks(biz, pipeline_id, task_statuses=[("FAILED", None)])
    for batch, actor in [("history-own", "u-child"), ("history-parent", "billing-parent")]:
        biz.execute(
            "INSERT INTO generation_batches (id, project_id, created_by_user_id, "
            "idempotency_key, request_hash, request_snapshot_json, status) "
            "VALUES (%s, 'p-child', %s, %s, 'h', '{}', 'SUCCEEDED')",
            (batch, actor, batch),
        )
        biz.execute(
            "INSERT INTO generation_tasks (id, batch_id, provider, model, status, archive_status) "
            "VALUES (%s, %s, 'fake_h3', 'h3-stub', 'SUCCEEDED', 'DIRECT')",
            (f"task-{batch}", batch),
        )
    assert generation.deliverable_count(biz, _row(biz, pipeline_id)) == 1


def test_generation_history_is_counted_once_and_uncertainty_blocks_delivery(
    biz: BusinessConnection,
) -> None:
    history = ["previous", "previous", "batch-obs"]
    pipeline_id = _seed_pipeline(
        biz,
        status=rp.STATUS_GENERATING,
        slot="history",
        detail={"generation": {"batchHistory": history, "regenNo": 2}},
        snapshot={"quantity": 2},
    )
    _seed_batch_with_tasks(biz, pipeline_id, task_statuses=[("SUCCEEDED", "DIRECT")])
    biz.execute(
        "INSERT INTO generation_batches (id,project_id,created_by_user_id,idempotency_key,"
        "request_hash,request_snapshot_json,status) VALUES "
        "('previous','p-history','u-history','old','h','{}','COMPLETED_WITH_FAILURES')"
    )
    biz.execute(
        "INSERT INTO generation_tasks (id,batch_id,provider,model,status,error_code) VALUES "
        "('pending','previous','fake_h3','stub','PENDING','SUBMISSION_UNCERTAIN')"
    )
    lease = rp.acquire_replica_pipeline(biz, worker_id="history")
    assert lease is not None
    result = generation.observe_generation(biz, lease, _row(biz, pipeline_id))
    assert (result.kind, result.failure_code) == ("review", "SUBMISSION_UNCERTAIN")
    biz.execute("UPDATE generation_tasks SET error_code = NULL WHERE id = 'pending'")
    assert generation.observe_generation(biz, lease, _row(biz, pipeline_id)).kind == "waiting"
    biz.execute("UPDATE generation_tasks SET status = 'FAILED' WHERE id = 'pending'")
    assert generation.observe_generation(biz, lease, _row(biz, pipeline_id)).kind == "advanced"
    row = _row(biz, pipeline_id)
    assert row["status"] == rp.STATUS_NEEDS_REVIEW_SETTLED
    assert row["stage_detail"]["generation"] == {
        "regenNo": 2,
        "batchHistory": history,
        "deliverable": 1,
        "expected": 2,
        "batchStatus": "RUNNING",
    }


def test_accept_partial_requires_settled_and_deliverable(
    biz: BusinessConnection, _stub_domains: dict[str, Any]
) -> None:
    pipeline_id = _seed_pipeline(
        biz, status=rp.STATUS_NEEDS_REVIEW_SETTLED, slot="acc", snapshot={"quantity": 2}
    )
    _seed_batch_with_tasks(
        biz, pipeline_id, task_statuses=[("SUCCEEDED", "DIRECT"), ("FAILED", None)]
    )
    result = generation.accept_partial(biz, pipeline_id=pipeline_id, owner_user_id="u-acc")
    assert result["status"] == rp.STATUS_DELIVERED_PARTIAL
    # 非 SETTLED 拒绝。
    fresh = _seed_pipeline(biz, status=rp.STATUS_COMPOSING, slot="acc2")
    with pytest.raises(rp.ReplicaPipelineError) as excinfo:
        generation.accept_partial(biz, pipeline_id=fresh, owner_user_id="u-acc2")
    assert excinfo.value.code == "REPLICA_PIPELINE_NOT_SETTLED"


def _row(biz: BusinessConnection, pipeline_id: str) -> Any:
    return biz.execute(
        "SELECT * FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()


@pytest.mark.parametrize("action", ["regenerate", "accept_partial"])
def test_auto_recovered_settled_task_rejects_stale_actions(
    biz: BusinessConnection, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    import app.generation as generation_module

    pipeline_id = _seed_pipeline(
        biz, status=rp.STATUS_NEEDS_REVIEW_SETTLED, slot="recovered", snapshot={"quantity": 1}
    )
    _seed_batch_with_tasks(biz, pipeline_id, task_statuses=[("SUCCEEDED", "ARCHIVED")])
    monkeypatch.setattr(
        generation_module, "regenerate_generation_batch", lambda *a, **kw: pytest.fail("重复付费")
    )
    with pytest.raises(rp.ReplicaPipelineError) as excinfo:
        if action == "accept_partial":
            generation.accept_partial(biz, pipeline_id=pipeline_id, owner_user_id="u-recovered")
        else:
            generation.regenerate_pipeline(
                biz,
                pipeline_id=pipeline_id,
                owner_user_id="u-recovered",
                quote_token="stale",
                max_credits=16,
            )
    assert excinfo.value.code == "REPLICA_PIPELINE_ALREADY_RECOVERED"
    assert _row(biz, pipeline_id)["status"] == rp.STATUS_NEEDS_REVIEW_SETTLED


def test_regenerate_uses_paid_regeneration_primitive(
    biz: BusinessConnection, _stub_domains: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """重生成走付费重生成原语（评审 A-r2#3）：参数断言 + 轮次幂等键 + 成本快照 None."""
    from types import SimpleNamespace

    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_NEEDS_REVIEW_SETTLED, slot="regen")
    _seed_batch_with_tasks(biz, pipeline_id, task_statuses=[("FAILED", None)])
    captured: dict[str, Any] = {}

    def fake_regenerate(conn: object, **kwargs: Any) -> Any:
        captured.update(kwargs)
        return SimpleNamespace(id="batch-regen")

    import app.generation as generation_module

    monkeypatch.setattr(generation_module, "regenerate_generation_batch", fake_regenerate)
    result = generation.regenerate_pipeline(
        biz,
        pipeline_id=pipeline_id,
        owner_user_id="u-regen",
        quote_token="qt-1",
        max_credits=16,
    )
    assert result["batchId"] == "batch-regen"
    request = captured["request"]
    # 成本快照不得把积分数写进人民币字段（评审 A-r3#3/A-r4）。
    assert request.estimated_cost_snapshot is None
    # 轮次幂等键：首个重生成轮次=1，同一授权重放命中同键。
    assert request.idempotency_key == f"pipeline:{pipeline_id}:regenerate:1"
    row = biz.execute(
        "SELECT status, batch_id FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None
    assert row["status"] == rp.STATUS_GENERATING and row["batch_id"] == "batch-regen"


@pytest.mark.parametrize("seconds", [4, 16, 17, 30])
def test_confirm_uses_exact_compiled_duration_quote(
    biz: BusinessConnection,
    _stub_domains: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    seconds: int,
) -> None:
    from types import SimpleNamespace

    def quote(conn: object, **kwargs: Any) -> SimpleNamespace:
        assert (kwargs["resolution"], kwargs["duration_seconds"], kwargs["quantity"]) == (
            "768P",
            seconds,
            1,
        )
        return SimpleNamespace(
            price_tier="16-30s" if seconds > 15 else "4-15s",
            unit_credits=2.0,
            estimated_credits=seconds * 2,
            estimated_price_fen=seconds * 100,
        )

    monkeypatch.setattr("app.generation.generation_price_quote", quote)
    pipeline_id = _seed_pipeline(biz, status=rp.STATUS_AWAIT_CONFIRM, slot="long")
    row = biz.execute(
        "SELECT * FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    assert row is not None
    snapshot = confirm.freeze_confirm_quote(
        biz, row=row, owner_user_id="u-long", duration_seconds=seconds
    )
    assert snapshot["durationSeconds"] == seconds and snapshot["maxCredits"] == seconds * 2
    import json

    biz.execute(
        "UPDATE replica_pipeline_tasks SET quote_snapshot = %s WHERE id = %s",
        (json.dumps(snapshot), pipeline_id),
    )
    result = confirm.confirm_pipeline(
        biz,
        pipeline_id=pipeline_id,
        owner_user_id="u-long",
        quote_token="qt-long",
        max_credits=seconds * 2,
        expected_fingerprint=str(snapshot["fingerprint"]),
    )
    assert result["batchId"] == "batch-new"
    request = _stub_domains["batch_kwargs"]["request"]
    assert (request.output_duration_seconds, request.resolution, request.quantity) == (
        seconds,
        "768P",
        1,
    )
    assert request.max_credits == seconds * 2 and request.quote_token == "qt-long"


@pytest.mark.parametrize("quote", [False, True])
def test_expired_window_transaction_boundary(dsn: str, quote: bool) -> None:
    from typing import cast

    from fastapi import HTTPException
    from test_replica_pipeline_single_confirmation_e2e import _RouteDb

    from app.auth import CurrentUser
    from app.customer_fence import BusinessDb

    slot = f"expired-{quote}"
    owner = f"u-{slot}"
    actor = CurrentUser(id=owner, username=owner, display_name="测试", role="customer")
    db = cast(BusinessDb, _RouteDb(dsn, actor))
    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        _enable_pipeline(conn)
        pipeline_id = _seed_pipeline(conn, status=rp.STATUS_AWAIT_CONFIRM, slot=slot)
        conn.execute(
            "UPDATE replica_pipeline_tasks SET awaiting_since=now()-interval '73 hours' "
            "WHERE id=%s",
            (pipeline_id,),
        )
    with pytest.raises(HTTPException) as expired:
        if quote:
            quote_replica_pipeline(pipeline_id, db)
        else:
            confirm_replica_pipeline(
                pipeline_id,
                ReplicaPipelineConfirmRequest(
                    quote_token="qt-1", max_credits=16, fingerprint=str(_SNAPSHOT["fingerprint"])
                ),
                db,
            )
    assert expired.value.status_code == 410
    assert expired.value.detail == {
        "code": "REPLICA_PIPELINE_EXPIRED",
        "message": "确认窗口已过期。" if quote else "确认窗口已过期，请重新发起。",
    }
    with psycopg.connect(dsn) as raw:
        row = _row(BusinessConnection.postgres(raw), pipeline_id)
        assert row["status"] == (rp.STATUS_EXPIRED if quote else rp.STATUS_AWAIT_CONFIRM)
        assert (row["finished_at"] is not None) is quote
        assert row["batch_id"] is None
