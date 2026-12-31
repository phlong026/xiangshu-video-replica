"""一次总价授权的后台执行校验。

授权在用户接受时由服务端冻结在编排行的 ``stage_detail`` 中。
后台任务只能消费这份快照：不读现价重新计价，也不因报价端点的
300 秒 TTL 停掉已经授权的长任务。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, cast

from fastapi import HTTPException

from app import replica_pipeline as rp
from app.billing_catalog import (
    SERVICES,
    VIDEO_SERVICES,
    amount,
    credits_from_snapshot,
    generation_service_for,
)
from app.db_portable import BusinessConnection
from app.usage_billing import resolve_wallet_owner


def _authorization_error(code: str, message: str) -> rp.ReplicaPipelineError:
    return rp.ReplicaPipelineError(409, code, message)


def _positive_int(value: object) -> int:
    if isinstance(value, bool):
        raise ValueError
    parsed = int(str(value))
    if parsed < 0:
        raise ValueError
    return parsed


def validate_authorized_pricing_snapshot(
    conn: BusinessConnection,
    *,
    snapshot: object,
    actor_user_id: str,
    service: str,
    units: Decimal | str | int | float,
) -> dict[str, Any]:
    """验证一项已授权零售快照，不读取当前价目。

    ``quote_quantity`` 在总价授权中固定为 1；首帧的三张数量体现在
    ``units=3`` 和快照 ``credits`` 中，不能再乘一次。
    """
    if not isinstance(snapshot, dict):
        raise _authorization_error("REPLICA_AUTHORIZATION_INVALID", "费用授权快照缺失。")
    frozen = cast(dict[str, Any], dict(snapshot))
    wallet_owner_id = resolve_wallet_owner(conn, actor_user_id)
    try:
        expected_units = amount(units)
        frozen_units = amount(frozen["units"])
        frozen_credits = _positive_int(frozen["credits"])
        cap = _positive_int(frozen["quote_max_credits"])
        quantity = _positive_int(frozen["quote_quantity"])
        recalculated = credits_from_snapshot(frozen, expected_units)
        expected_unit = SERVICES[service].unit
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise _authorization_error("REPLICA_AUTHORIZATION_INVALID", "费用授权快照不完整。") from exc
    if (
        frozen.get("service") != service
        or frozen.get("unit") != expected_unit
        or frozen_units != expected_units
        or frozen.get("quote_wallet_owner_id") != wallet_owner_id
        or frozen.get("quote_actor_user_id") != actor_user_id
    ):
        raise _authorization_error("REPLICA_AUTHORIZATION_MISMATCH", "账号、科目或授权用量已改变。")
    if quantity != 1 or frozen_credits != recalculated or cap != frozen_credits:
        raise _authorization_error(
            "REPLICA_AUTHORIZATION_INVALID", "费用授权上限与冻结价格不一致。"
        )
    # quote_expires_at 只是报价端点的交互 TTL；已持久化授权不再校验它。
    return frozen


def load_total_authorization(
    conn: BusinessConnection,
    *,
    detail: dict[str, object],
    pipeline_id: str,
    actor_user_id: str,
    expected_duration_seconds: int | None = None,
) -> dict[str, Any] | None:
    """读取并完整校验编排行的一次总价授权。"""
    if "totalAuthorization" not in detail:
        return None
    raw = detail["totalAuthorization"]
    if not isinstance(raw, dict):
        raise _authorization_error("REPLICA_AUTHORIZATION_INVALID", "费用授权记录无效。")
    authorization = cast(dict[str, Any], dict(raw))
    wallet_owner_id = resolve_wallet_owner(conn, actor_user_id)
    try:
        duration = _positive_int(authorization["durationSeconds"])
        total = _positive_int(authorization["totalCredits"])
        authorized_at = authorization["authorizedAt"]
    except (KeyError, TypeError, ValueError) as exc:
        raise _authorization_error("REPLICA_AUTHORIZATION_INVALID", "费用授权记录不完整。") from exc
    if (
        authorization.get("pipelineId") != pipeline_id
        or authorization.get("walletOwnerId") != wallet_owner_id
        or (expected_duration_seconds is not None and duration != expected_duration_seconds)
    ):
        raise _authorization_error(
            "REPLICA_AUTHORIZATION_MISMATCH", "复刻任务、付费账号或成片时长已改变。"
        )
    if (
        not isinstance(authorized_at, str)
        or not authorized_at.strip()
        or duration not in range(4, 31)
    ):
        raise _authorization_error("REPLICA_AUTHORIZATION_INVALID", "费用授权记录不完整。")

    analysis = validate_authorized_pricing_snapshot(
        conn,
        snapshot=authorization.get("analysisSnapshot"),
        actor_user_id=actor_user_id,
        service="analysis",
        units=1,
    )
    first_frame = validate_authorized_pricing_snapshot(
        conn,
        snapshot=authorization.get("firstFrameSnapshot"),
        actor_user_id=actor_user_id,
        service="first_frame",
        units=3,
    )
    generation = validate_authorized_pricing_snapshot(
        conn,
        snapshot=authorization.get("generationSnapshot"),
        actor_user_id=actor_user_id,
        service=generation_service_for("768P", duration),
        units=duration,
    )
    expected_total = sum(
        int(snapshot["credits"]) for snapshot in (analysis, first_frame, generation)
    )
    if total != expected_total:
        raise _authorization_error(
            "REPLICA_AUTHORIZATION_INVALID", "总价授权与各阶段冻结上限不一致。"
        )
    # 仅在校验后为执行副本附加归属，存量授权无需改写，外部传入的报价不能指定任务。
    for snapshot in (analysis, first_frame, generation):
        snapshot["replica_pipeline_id"] = pipeline_id
    authorization.update(
        analysisSnapshot=analysis,
        firstFrameSnapshot=first_frame,
        generationSnapshot=generation,
    )
    return authorization


def has_total_authorization(detail: dict[str, object]) -> bool:
    """区分新链路与保留二次确认的存量任务。"""
    return "totalAuthorization" in detail


@dataclass(frozen=True)
class StageUsage:
    settled: int = 0
    reserved: int = 0
    units: Decimal = Decimal(0)
    pending: bool = False

    @property
    def used(self) -> int:
        return self.settled + self.reserved


def pipeline_usage(
    conn: BusinessConnection, *, pipeline_id: str, actor_id: str
) -> dict[str, StageUsage]:
    """只读原计费单。新单有授权归属，旧单从原任务、历史候选及首个授权批次找回。"""
    rows = conn.execute(
        """
        WITH parent AS (
            SELECT project_id,owner_user_id,analysis_task_id,first_frame_task_id,
                   stage_detail->>'authorizedGenerationBatchId' AS batch_id,
                   ARRAY(SELECT jsonb_array_elements_text(
                       CASE WHEN jsonb_typeof(stage_detail->'history')='array'
                            THEN stage_detail->'history' ELSE '[]'::jsonb END)) AS history
            FROM replica_pipeline_tasks WHERE id=%s AND owner_user_id=%s
        ), tasks AS (
            SELECT t.id, 'analysis' AS service, t.id=p.analysis_task_id AS linked
            FROM parent p JOIN analysis_tasks t
                ON t.project_id=p.project_id AND t.created_by_user_id=p.owner_user_id
                AND (t.id=p.analysis_task_id OR t.id=ANY(p.history))
            UNION ALL
            SELECT t.id, 'first_frame', t.id=p.first_frame_task_id
            FROM parent p JOIN first_frame_tasks t
                ON t.project_id=p.project_id AND t.created_by_user_id=p.owner_user_id
                AND (t.id=p.first_frame_task_id OR t.id=ANY(p.history))
        ), candidates AS (
            SELECT *, COUNT(*) OVER (PARTITION BY id) AS matches FROM tasks
        ), legacy AS (
            SELECT op.id FROM candidates t JOIN billing_task_facts op
                ON op.source_id=t.id AND op.service=t.service AND op.user_id=%s
            WHERE (t.linked OR t.matches=1)
                AND op.task_kind=CASE t.service WHEN 'analysis' THEN 'analysis_task'
                                               ELSE t.service END
            UNION ALL
            SELECT op.id FROM parent p JOIN generation_batches b
                ON b.id=p.batch_id AND b.project_id=p.project_id
                AND b.created_by_user_id=p.owner_user_id
                JOIN generation_tasks t ON t.batch_id=b.id
                JOIN billing_operations op ON op.source_id=t.id AND op.user_id=p.owner_user_id
                    AND op.service=ANY(%s)
        )
        SELECT service,
            SUM(charged_credits) FILTER (WHERE state='SUCCEEDED') AS settled,
            SUM(reserved_credits) FILTER (WHERE state='PENDING') AS reserved,
            BOOL_OR(state='PENDING') AS pending,
            SUM(CASE WHEN state='PENDING' THEN budget_units
                     ELSE LEAST(actual_units, budget_units) END) AS units
        FROM billing_operations
        WHERE user_id=%s AND state IN ('SUCCEEDED','PENDING')
            AND (submission_id=%s OR (submission_id IS NULL AND id IN (SELECT id FROM legacy)))
        GROUP BY service
        """,
        (pipeline_id, actor_id, actor_id, list(VIDEO_SERVICES), actor_id, f"replica:{pipeline_id}"),
    ).fetchall()
    return {
        row["service"]: StageUsage(
            int(row["settled"] or 0), int(row["reserved"] or 0), row["units"], row["pending"]
        )
        for row in rows
    }


def authorized_operation_credits(
    conn: BusinessConnection, *, actor_id: str, snapshot: dict[str, Any], units: Decimal
) -> int:
    """在操作人计费锁内、幂等重放之后核对整个授权。不得依赖可重置的候选计数。"""
    pipeline_id = snapshot["replica_pipeline_id"]
    parent = conn.execute(
        "SELECT p.stage_detail FROM replica_pipeline_tasks p "
        "JOIN users u ON u.id=p.owner_user_id AND u.is_active=1 "
        "JOIN users payer ON payer.id=%s AND payer.is_active=1 "
        "WHERE p.id=%s AND p.owner_user_id=%s AND p.status=ANY(%s) "
        "AND NOT (p.stage_detail ? 'revokedReason')",
        (snapshot["quote_wallet_owner_id"], pipeline_id, actor_id, sorted(rp.PROGRESS_STATUSES)),
    ).fetchone()
    if parent is None:
        raise HTTPException(
            409, detail={"code": "REPLICA_AUTHORIZATION_INVALID", "message": "费用授权已失效。"}
        )
    auth = parent["stage_detail"]["totalAuthorization"]
    stages = {
        auth[key]["service"]: auth[key]
        for key in ("analysisSnapshot", "firstFrameSnapshot", "generationSnapshot")
    }
    service = snapshot["service"]
    stage = stages.get(service)
    usage = pipeline_usage(conn, pipeline_id=pipeline_id, actor_id=actor_id)
    prior = usage.get(service, StageUsage())
    # 每张补齐累计账单的差额。零差额也是已用的一张；失败和取消不会占用量。
    next_units = prior.units + units
    if (
        # 前一张尚可释放时不能提前给后一张分摊差额。同一笔的重放已在受理入口返回。
        prior.pending
        or stage is None
        or snapshot != {**stage, "replica_pipeline_id": pipeline_id}
        or units != (1 if service == "first_frame" else amount(stage["units"]))
        or next_units > amount(stage["units"])
    ):
        raise HTTPException(
            409, detail={"code": "QUOTE_LIMIT_EXCEEDED", "message": "本次用量超出已授权范围。"}
        )
    credits = max(0, credits_from_snapshot(stage, next_units) - prior.used)
    if (
        any(
            key not in stages or item.used > int(stages[key]["credits"])
            for key, item in usage.items()
        )
        or prior.used + credits > int(stage["credits"])
        or sum(item.used for item in usage.values()) + credits > int(auth["totalCredits"])
    ):
        raise HTTPException(
            409, detail={"code": "QUOTE_LIMIT_EXCEEDED", "message": "本次费用超出已授权范围。"}
        )
    return credits
