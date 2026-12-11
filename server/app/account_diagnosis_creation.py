"""诊断选题或参考作品的短时创作交接，复用当前账号范围及业务受理事务。"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import AwareDatetime, Field

from app.account_diagnosis_contract import DiagnosisId, DiagnosisModel, DiagnosisTopic
from app.account_diagnosis_entitlement import wallet_owner
from app.auth import CurrentUser
from app.customer_idempotency import (
    ENVELOPES_TABLE,
    IdempotencyKeyError,
    complete_envelope,
    customer_aead_key,
    envelope_aad,
    highest_customer_aead_key,
    insert_envelope,
    open_response,
    recovery_window_seconds,
    request_hash,
    seal_response,
)
from app.db_portable import BusinessConnection
from app.materials import resolve_materials
from app.permissions import require_not_auditor
from app.sub_account_permissions import enforce_sub_account_feature

_OPERATION = "account_diagnosis_creation"
_DRAFT_LIFETIME = timedelta(minutes=10)


class CreationSelection(DiagnosisModel):
    reportId: DiagnosisId
    snapshotVersion: int = Field(ge=1, strict=True)
    kind: Literal["topic", "reference"]
    itemId: DiagnosisId
    materialIds: tuple[DiagnosisId, ...] = Field(default=(), max_length=12)


class CreationReference(DiagnosisModel):
    evidenceId: DiagnosisId
    platform: Literal["douyin"]
    purpose: Literal["creative_breakdown"]
    accountId: DiagnosisId
    videoId: DiagnosisId
    originalId: DiagnosisId
    projectId: DiagnosisId
    assetId: DiagnosisId


class CreationBinding(DiagnosisModel):
    """同版报告与当前许可的服务端身份，由授权适配器重新读回。"""

    snapshotId: DiagnosisId
    taskId: DiagnosisId
    actorId: DiagnosisId
    accountId: DiagnosisId
    walletOwnerId: DiagnosisId
    authorizationVersion: DiagnosisId
    reference: CreationReference | None = None
    topic: DiagnosisTopic | None = None


class CreationDraft(DiagnosisModel):
    draftId: UUID
    selection: CreationSelection
    expiresAt: AwareDatetime


class CreationDraftRequest(CreationSelection):
    draftId: UUID


class CreationDraftReference(DiagnosisModel):
    projectId: DiagnosisId
    assetId: DiagnosisId
    canonicalVideoId: DiagnosisId


class CreationDraftResponse(CreationDraft):
    actorId: DiagnosisId
    reference: CreationDraftReference | None = None
    topic: DiagnosisTopic | None = None


class ConfirmedTopicBrief(DiagnosisTopic):
    actorId: DiagnosisId
    reportId: DiagnosisId
    snapshotVersion: int = Field(ge=1, strict=True)


class _Receipt(CreationDraft):
    binding: CreationBinding
    state: Literal["pending", "confirmed", "canceled"] = "pending"
    result_id: DiagnosisId | None = None


type ReadBinding = Callable[
    [BusinessConnection, CurrentUser, CreationSelection], CreationBinding | None
]
type AcceptCreation = Callable[
    [BusinessConnection, CurrentUser, CreationSelection, CreationBinding], str
]


def get_creation_binding_reader() -> ReadBinding:
    from app.account_diagnosis_creation_source import read_creation_binding

    return read_creation_binding


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, detail={"code": f"DIAGNOSIS_CREATION_{code}", "message": message})


def _now(conn: BusinessConnection) -> datetime:
    row = conn.execute("SELECT clock_timestamp()").fetchone()
    assert row is not None
    result: datetime = row[0]
    return result


def require_current_creation_binding(
    conn: BusinessConnection,
    *,
    actor: CurrentUser,
    selection: CreationSelection,
    read_binding: ReadBinding,
) -> CreationBinding:
    require_not_auditor(
        conn,
        actor=actor,
        action="studio.diagnosis_creation",
        entity_type="account_diagnosis_report",
        entity_id=selection.reportId,
    )
    enforce_sub_account_feature(conn, actor_id=actor.id, service="account_diagnosis")
    binding = read_binding(conn, actor, selection)
    if (
        binding is None
        or binding.actorId != actor.id
        or binding.walletOwnerId != wallet_owner(conn, actor.id)
        or (selection.kind == "reference") != (binding.reference is not None)
        or (selection.kind == "topic") != (binding.topic is not None)
        or (
            binding.topic is not None
            and (
                binding.topic.topicId != selection.itemId
                or not binding.topic.actionIds
                or not binding.topic.evidenceRefs
            )
        )
        or (
            selection.kind == "reference"
            and (binding.reference is None or binding.reference.evidenceId != selection.itemId)
        )
    ):
        raise _error(404, "UNAVAILABLE", "报告选题或参考作品已不可用，请返回诊断报告。")
    if selection.materialIds:
        try:
            materials = resolve_materials(
                conn, actor=actor, material_ids=list(selection.materialIds)
            )
        except HTTPException as exc:
            raise _error(404, "MATERIAL_UNAVAILABLE", "所选素材已不可用，请重新选择。") from exc
        if materials.unavailable_ids or any(
            item.owner_user_id != actor.id or item.status != "ready" for item in materials.items
        ):
            raise _error(404, "MATERIAL_UNAVAILABLE", "所选素材已不可用，请重新选择。")
    return binding


def _digest(draft_id: UUID) -> str:
    return hashlib.sha256(draft_id.bytes).hexdigest()


def _store(conn: BusinessConnection, *, actor_id: str, row_id: str, receipt: _Receipt) -> None:
    try:
        version, key = highest_customer_aead_key()
        sealed = seal_response(
            receipt.model_dump(mode="json"),
            key=key,
            aad=envelope_aad(_OPERATION, actor_id, _digest(receipt.draftId)),
        )
    except IdempotencyKeyError as exc:
        raise _error(503, "UNCONFIGURED", "创作确认暂不可用，请稍后重试。") from exc
    recovery_expires_at = receipt.expiresAt
    if receipt.state == "confirmed" and receipt.selection.kind == "reference":
        # 下游确认需要查回已确认的动作，但草稿自己的十分钟确认窗口保持原义。
        recovery_expires_at = max(
            recovery_expires_at, _now(conn) + timedelta(seconds=recovery_window_seconds())
        )
    complete_envelope(
        conn.raw,
        row_id,
        ciphertext=sealed,
        key_version=version,
        recovery_expires_at=recovery_expires_at.isoformat(),
    )


def _locked_receipt(
    conn: BusinessConnection, *, actor_id: str, draft_id: UUID, read_confirmed: bool = False
) -> tuple[str, _Receipt]:
    digest = _digest(draft_id)
    row = conn.execute(
        f"SELECT id, ciphertext, key_version, recovery_expires_at::timestamptz AS expires_at "
        f"FROM {ENVELOPES_TABLE} "
        "WHERE operation = %s AND scope = %s AND key_digest = %s FOR UPDATE",
        (_OPERATION, actor_id, digest),
    ).fetchone()
    if row is None:
        raise _error(404, "UNAVAILABLE", "创作草稿已不可用，请返回诊断报告。")
    if row["ciphertext"] is None or row["expires_at"] <= _now(conn):
        raise _error(409, "EXPIRED", "创作草稿已过期，请重新选择。")
    try:
        payload = open_response(
            row["ciphertext"],
            key=customer_aead_key(row["key_version"]),
            aad=envelope_aad(_OPERATION, actor_id, digest),
        )
        receipt = _Receipt.model_validate(payload)
    except (IdempotencyKeyError, ValueError) as exc:
        raise _error(503, "UNCONFIGURED", "创作确认暂不可用，请稍后重试。") from exc
    if not read_confirmed and receipt.expiresAt <= _now(conn):
        raise _error(409, "EXPIRED", "创作草稿已过期，请重新选择。")
    return str(row["id"]), receipt


def read_confirmed_reference_origin(
    conn: BusinessConnection, *, actor: CurrentUser, draft_id: UUID
) -> tuple[str, CreationBinding, CreationSelection]:
    _, receipt = _locked_receipt(conn, actor_id=actor.id, draft_id=draft_id, read_confirmed=True)
    if (
        receipt.state != "confirmed"
        or receipt.result_id is None
        or receipt.binding.reference is None
    ):
        raise _error(409, "REFERENCE_NOT_CONFIRMED", "请先确认参考作品及拆解。")
    return receipt.result_id, receipt.binding, receipt.selection


def prepare_creation(
    conn: BusinessConnection,
    *,
    actor: CurrentUser,
    selection: CreationSelection,
    draft_id: UUID,
    read_binding: ReadBinding,
) -> CreationDraftResponse:
    """仅保存短时确认回执。草稿编号由界面为当前确认请求生成并重用。"""
    binding = require_current_creation_binding(
        conn, actor=actor, selection=selection, read_binding=read_binding
    )
    expires_at = _now(conn) + _DRAFT_LIFETIME
    row_id = insert_envelope(
        conn.raw,
        operation=_OPERATION,
        scope=actor.id,
        key_digest=_digest(draft_id),
        request_hash=request_hash({"selection": selection.model_dump_json()}),
    )
    if row_id is None:
        _, previous = _locked_receipt(conn, actor_id=actor.id, draft_id=draft_id)
        if previous.state != "pending" or (previous.selection, previous.binding) != (
            selection,
            binding,
        ):
            raise _error(409, "DRAFT_CHANGED", "创作草稿已处理或发生变化，请重新选择。")
        expires_at = previous.expiresAt
    else:
        _store(
            conn,
            actor_id=actor.id,
            row_id=row_id,
            receipt=_Receipt(
                draftId=draft_id, selection=selection, binding=binding, expiresAt=expires_at
            ),
        )
    reference = binding.reference
    return CreationDraftResponse(
        draftId=draft_id,
        selection=selection,
        expiresAt=expires_at,
        actorId=actor.id,
        reference=CreationDraftReference(
            projectId=reference.projectId,
            assetId=reference.assetId,
            canonicalVideoId=reference.videoId,
        )
        if reference
        else None,
        topic=binding.topic,
    )


def cancel_creation(conn: BusinessConnection, *, actor: CurrentUser, draft_id: UUID) -> None:
    row_id, receipt = _locked_receipt(conn, actor_id=actor.id, draft_id=draft_id)
    if receipt.state == "confirmed":
        raise _error(409, "CONFIRMED", "已确认的创作请在工作台内管理。")
    if receipt.state == "pending":
        receipt.state = "canceled"
        _store(conn, actor_id=actor.id, row_id=row_id, receipt=receipt)


def confirm_creation(
    conn: BusinessConnection,
    *,
    actor: CurrentUser,
    draft_id: UUID,
    read_binding: ReadBinding,
    accept: AcceptCreation,
) -> tuple[str, CreationBinding, CreationSelection]:
    """复核权限后以同一事务承接既有写入，重放仍复核实时权限。

    授权读取复用当前连接，许可版本必须覆盖绑定的原件和用途。
    """
    row_id, receipt = _locked_receipt(conn, actor_id=actor.id, draft_id=draft_id)
    if receipt.state == "canceled":
        raise _error(409, "CANCELED", "创作草稿已取消，请重新选择。")
    binding = require_current_creation_binding(
        conn, actor=actor, selection=receipt.selection, read_binding=read_binding
    )
    if binding != receipt.binding:
        raise _error(409, "DRAFT_CHANGED", "报告版本或授权已变化，请重新选择。")
    if receipt.result_id is not None:
        return receipt.result_id, binding, receipt.selection
    # 回调使用同一事务，同步写入既有草稿或受理队列。由既有工作进程负责外呼。
    result = accept(conn, actor, receipt.selection, binding)
    confirmed = _Receipt.model_validate(
        {**receipt.model_dump(), "state": "confirmed", "result_id": result}
    )
    _store(conn, actor_id=actor.id, row_id=row_id, receipt=confirmed)
    if receipt.selection.kind == "reference":
        from app.account_diagnosis_video_receipt import track_new_reference_confirmation

        # 只在首次确认时登记。重放旧拆解确认不能把未知历史改写为新确认。
        track_new_reference_confirmation(conn, actor=actor, draft_id=draft_id)
    return result, binding, receipt.selection


def confirm_topic_creation(
    conn: BusinessConnection,
    *,
    actor: CurrentUser,
    draft_id: UUID,
    read_binding: ReadBinding,
) -> ConfirmedTopicBrief:
    """选题确认只交接同版简报，后续创作仍由工作台正常入口发起。"""

    def topic_binding(
        db_conn: BusinessConnection, requester: CurrentUser, selection: CreationSelection
    ) -> CreationBinding | None:
        return read_binding(db_conn, requester, selection) if selection.kind == "topic" else None

    _, binding, selection = confirm_creation(
        conn,
        actor=actor,
        draft_id=draft_id,
        read_binding=topic_binding,
        accept=lambda _conn, _actor, selection, _binding: selection.itemId,
    )
    assert binding.topic is not None
    return ConfirmedTopicBrief(
        **binding.topic.model_dump(),
        actorId=actor.id,
        reportId=selection.reportId,
        snapshotVersion=selection.snapshotVersion,
    )
