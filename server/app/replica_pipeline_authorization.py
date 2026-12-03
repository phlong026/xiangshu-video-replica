"""一次总价授权的后台执行校验。

授权在用户接受时由服务端冻结在编排行的 ``stage_detail`` 中。
后台任务只能消费这份快照：不读现价重新计价，也不因报价端点的
300 秒 TTL 停掉已经授权的长任务。
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, cast

from app import replica_pipeline as rp
from app.billing_catalog import SERVICES, amount, credits_from_snapshot, generation_service_for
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
    authorization.update(
        analysisSnapshot=analysis,
        firstFrameSnapshot=first_frame,
        generationSnapshot=generation,
    )
    return authorization


def has_total_authorization(detail: dict[str, object]) -> bool:
    """区分新链路与保留二次确认的存量任务。"""
    return "totalAuthorization" in detail
