"""一次确认短视频复刻总价。发起事务保存三项冻结价格，供后台按阶段使用。"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any, Literal, Self

from fastapi import HTTPException
from pydantic import BaseModel, Field, model_validator

from app.billing_catalog import generation_service_for, retail_snapshot
from app.db_portable import BusinessConnection
from app.generation import generation_price_quote
from app.quote_contracts import validate_quote
from app.replica_pipeline_stages import FIRST_FRAME_QUANTITY
from app.sub_account_permissions import enforce_sub_account_feature
from app.sub_account_quota import enforce_sub_account_quota
from app.usage_billing import resolve_wallet_owner


class ReplicaTotalQuoteRequest(BaseModel):
    platform: Literal["douyin", "xiaohongshu", "wechat_channels", "upload"]
    video_id: str = Field(min_length=1, max_length=200)
    character_version_id: str = Field(min_length=1, max_length=200)
    idempotency_key: str = Field(min_length=8, max_length=128)
    project_id: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def validate_project(self) -> Self:
        if (self.platform == "upload") != (self.project_id is not None):
            raise ValueError("上传来源必须且仅能使用所属项目。")
        return self


class ReplicaTotalQuoteResponse(BaseModel):
    durationSeconds: int
    analysisCredits: int
    firstFrameCredits: int
    firstFrameQuantity: int
    generationCredits: int
    totalCredits: int
    quoteToken: str
    quoteExpiresAt: int


class ReplicaConsent(BaseModel):
    preprocess_acknowledged: bool
    total_quote_token: str | None = Field(default=None, min_length=1, max_length=8192)
    max_total_credits: int | None = Field(default=None, ge=0, le=2_147_483_647, strict=True)

    @model_validator(mode="after")
    def validate_total_consent(self) -> Self:
        if (self.max_total_credits is None) != (self.total_quote_token is None):
            raise ValueError("总报价凭证和确认金额必须一起提交。")
        return self


def request_hash(source: ReplicaTotalQuoteRequest, consent: ReplicaConsent) -> str:
    if consent.max_total_credits is not None:
        payload = json.dumps(
            ["total_v1", source.model_dump(), consent.max_total_credits], sort_keys=True
        )
    else:
        # 存量客户端重试仍须命中原请求哈希。
        prefix = f"upload|{source.project_id}" if source.platform == "upload" else source.platform
        payload = f"{prefix}|{source.video_id}|{source.character_version_id}"
    return hashlib.sha256(payload.encode()).hexdigest()


def _specification(
    conn: BusinessConnection, actor_id: str, source: ReplicaTotalQuoteRequest
) -> dict[str, Any]:
    owner = resolve_wallet_owner(conn, actor_id)
    return {
        "purpose": "replica_total_v1",
        "sourceHash": hashlib.sha256(source.model_dump_json().encode()).hexdigest(),
        "walletOwnerId": owner,
        "analysisSnapshot": retail_snapshot(conn, "analysis", 1, user_id=owner),
        "firstFrameSnapshot": retail_snapshot(
            conn, "first_frame", FIRST_FRAME_QUANTITY, user_id=owner
        ),
    }


def issue_total(
    conn: BusinessConnection, actor_id: str, source: ReplicaTotalQuoteRequest, duration: int
) -> dict[str, Any]:
    spec = _specification(conn, actor_id, source)
    generation = generation_price_quote(
        conn,
        resolution="768P",
        duration_seconds=duration,
        quantity=1,
        user_id=actor_id,
        specification=spec,
    )
    analysis = spec["analysisSnapshot"]["credits"]
    first_frame = spec["firstFrameSnapshot"]["credits"]
    total = analysis + first_frame + generation.estimated_credits
    if total > 2_147_483_647:
        raise HTTPException(
            422, detail={"code": "CREDIT_AMOUNT_OUT_OF_RANGE", "message": "积分金额超出允许范围。"}
        )
    return dict(
        durationSeconds=duration,
        analysisCredits=analysis,
        firstFrameCredits=first_frame,
        firstFrameQuantity=FIRST_FRAME_QUANTITY,
        generationCredits=generation.estimated_credits,
        totalCredits=total,
        quoteToken=generation.quote_token,
        quoteExpiresAt=generation.quote_expires_at,
    )


def accept_total(
    conn: BusinessConnection,
    actor_id: str,
    source: ReplicaTotalQuoteRequest,
    duration: int,
    consent: ReplicaConsent,
    pipeline_id: str,
) -> None:
    maximum = consent.max_total_credits
    if maximum is None:
        if duration > 15:
            generation_price_quote(
                conn, resolution="768P", duration_seconds=duration, quantity=1, user_id=actor_id
            )
        return
    spec = _specification(conn, actor_id, source)
    analysis, first_frame = spec["analysisSnapshot"], spec["firstFrameSnapshot"]
    generation = validate_quote(
        conn,
        user_id=actor_id,
        service=generation_service_for("768P", duration),
        units=duration,
        max_credits=maximum - analysis["credits"] - first_frame["credits"],
        quote_token=consent.total_quote_token,
        specification=spec,
    )
    owner = spec["walletOwnerId"]
    if owner != generation["quote_wallet_owner_id"]:
        raise HTTPException(
            409, detail={"code": "QUOTE_MISMATCH", "message": "付费账号已变化，请重新确认报价。"}
        )
    if owner != actor_id:
        for service in ("analysis", "first_frame", generation["service"]):
            enforce_sub_account_feature(conn, actor_id=actor_id, service=service)
        if maximum:
            enforce_sub_account_quota(conn, actor_id=actor_id, additional_credits=maximum)
    if maximum:
        wallet = conn.execute(
            "SELECT available_credits FROM wallets WHERE user_id=%s", (owner,)
        ).fetchone()
        if wallet is None or int(wallet[0]) < maximum:
            raise HTTPException(
                402,
                detail={
                    "code": "INSUFFICIENT_CREDITS",
                    "message": f"积分不足，本次需要 {maximum} 积分。",
                },
            )
    for snapshot in (analysis, first_frame):
        snapshot.update(
            quote_wallet_owner_id=owner,
            quote_actor_user_id=actor_id,
            quote_quantity=1,
            quote_max_credits=snapshot["credits"],
        )
    authorization = dict(
        pipelineId=pipeline_id,
        authorizedAt=datetime.now(UTC).isoformat(),
        walletOwnerId=owner,
        durationSeconds=duration,
        totalCredits=maximum,
        analysisSnapshot=analysis,
        firstFrameSnapshot=first_frame,
        generationSnapshot=generation,
    )
    conn.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail=stage_detail || %s::jsonb WHERE id=%s",
        (json.dumps({"totalAuthorization": authorization}), pipeline_id),
    )
