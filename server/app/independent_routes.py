"""独立视频创作路由（C2）：能力查询 + 幂等建批。

骨架对齐 oral_routes：读路由用只读 ``Database``，写路由走
``BusinessDbDep`` 的 fenced 写事务。批次创建后的一切（列表/详情/取消/
预览/下载/对账）复用既有 generation 端点，本文件不重复暴露。
"""

from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, ConfigDict

from app import account_diagnosis_creation, account_diagnosis_video_receipt
from app.account_diagnosis_contract import DiagnosisId
from app.account_diagnosis_video_receipt import VideoConfirmationReceipt, VideoReceiptRecovery
from app.auth import Database
from app.customer_fence import BusinessDbDep
from app.generation import BatchResult
from app.independent import (
    IndependentCapabilities,
    IndependentVideoRequest,
    create_independent_batch,
    read_independent_capabilities,
)

router = APIRouter(prefix="/api/independent")
_RECEIPT_PREFIX = "diagnosis-video:"


class VideoConfirmationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmation_draft_id: UUID
    prompt_version_id: DiagnosisId
    video: IndependentVideoRequest
    recoverable: bool = False


class VideoRecoveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmation_draft_id: UUID
    prompt_version_id: DiagnosisId
    receipt_id: UUID
    action: Literal["retry", "discard"]


@router.get("/capabilities", response_model=IndependentCapabilities)
def read_capabilities(conn: Database) -> IndependentCapabilities:
    """视频生成页的能力探测：扩展模式是否开放、单批数量上限。"""
    return read_independent_capabilities(conn)


@router.post(
    "/video-confirmation-receipts", response_model=VideoConfirmationReceipt, status_code=201
)
def confirm_diagnosis_video(
    request: VideoConfirmationRequest, db: BusinessDbDep
) -> VideoConfirmationReceipt:
    """登记本次显示并明确确认的诊断终稿与报价，不受理生成。"""
    with db.write() as (conn, actor):
        return account_diagnosis_video_receipt.mint_video_receipt(
            conn,
            actor=actor,
            confirmation_draft_id=request.confirmation_draft_id,
            prompt_version_id=request.prompt_version_id,
            request=request.video,
            read_binding=account_diagnosis_creation.get_creation_binding_reader(),
            read_video_use=account_diagnosis_video_receipt.get_video_use_reader(),
        )


@router.get("/video-confirmation-receipts/recovery", response_model=VideoReceiptRecovery)
def read_video_confirmation_recovery(
    confirmation_draft_id: UUID, prompt_version_id: DiagnosisId, db: BusinessDbDep
) -> VideoReceiptRecovery:
    """核对原回执及受理结果，保持已确认的报价。"""
    with db.write() as (conn, actor):
        state, _ = account_diagnosis_video_receipt.recover_video_receipt(
            conn,
            actor=actor,
            draft_id=confirmation_draft_id,
            prompt_version_id=prompt_version_id,
            read_binding=account_diagnosis_creation.get_creation_binding_reader(),
            read_video_use=account_diagnosis_video_receipt.get_video_use_reader(),
        )
        return state


@router.post("/video-confirmation-receipts/recovery", response_model=VideoReceiptRecovery)
def resolve_video_confirmation_recovery(
    request: VideoRecoveryRequest, db: BusinessDbDep
) -> VideoReceiptRecovery:
    """明确重试或放弃原确认，操作期间复用受理事务和原幂等键。"""
    with db.write() as (conn, actor):
        state, original = account_diagnosis_video_receipt.recover_video_receipt(
            conn,
            actor=actor,
            draft_id=request.confirmation_draft_id,
            prompt_version_id=request.prompt_version_id,
            read_binding=account_diagnosis_creation.get_creation_binding_reader(),
            read_video_use=account_diagnosis_video_receipt.get_video_use_reader(),
            expected_receipt_id=request.receipt_id,
            discard=request.action == "discard",
        )
        if original is None:
            return state
        batch = create_independent_batch(
            conn, actor=actor, request=original, receipt_id=state.receipt_id
        )
        return state.model_copy(update={"status": "accepted", "batch_id": batch.id})


@router.post("/video-tasks", response_model=BatchResult, status_code=201)
def create_video_task(
    request: IndependentVideoRequest,
    db: BusinessDbDep,
    idempotency_header: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key", description="诊断视频确认使用 diagnosis-video:<receipt_id>"
        ),
    ] = None,
) -> BatchResult:
    """幂等创建独立创作批次（含钱包按秒预留与公平队列入列）。"""
    receipt_id = None
    if idempotency_header and idempotency_header.startswith(_RECEIPT_PREFIX):
        try:
            receipt_id = UUID(idempotency_header.removeprefix(_RECEIPT_PREFIX))
        except ValueError as exc:
            raise HTTPException(
                422,
                detail={"code": "DIAGNOSIS_VIDEO_RECEIPT_INVALID", "message": "视频确认凭证无效。"},
            ) from exc
    with db.write() as (conn, actor):
        return create_independent_batch(conn, actor=actor, request=request, receipt_id=receipt_id)
