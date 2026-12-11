"""诊断复刻进入独立 I2V 的服务端确认与用前复核。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import AwareDatetime, Field

from app import account_diagnosis_creation as creation
from app.account_diagnosis_contract import DiagnosisId, DiagnosisModel
from app.account_diagnosis_job import get_task_report
from app.auth import CurrentUser, authenticate_user
from app.billing_catalog import generation_service_for
from app.customer_idempotency import (
    ENVELOPES_TABLE,
    IdempotencyKeyError,
    complete_envelope,
    customer_aead_key,
    envelope_aad,
    highest_customer_aead_key,
    insert_envelope,
    open_response,
    seal_response,
)
from app.db_portable import BusinessConnection, BusinessRow
from app.permissions import require_asset_access, require_project_access
from app.quote_contracts import validate_quote

if TYPE_CHECKING:
    from app.independent import IndependentVideoRequest

SNAPSHOT_FIELD = "diagnosis_video_receipt"
_OPERATION = "account_diagnosis_video_receipt"
_RECOVERY_OPERATION = "account_diagnosis_video_recovery"
_NEW_SCOPE_HASH = hashlib.sha256(b"diagnosis-video-tracked-from-confirmation.v1").hexdigest()

type ReadVideoUse = Callable[
    [BusinessConnection, CurrentUser, creation.CreationReference], str | None
]


def _unavailable_video_use(
    conn: BusinessConnection, actor: CurrentUser, reference: creation.CreationReference
) -> None:
    return None


def get_video_use_reader() -> ReadVideoUse:
    """接收实际发起者和原件，查回当前视频生成用途许可的固定版本。"""
    return _unavailable_video_use


class VideoConfirmationReceipt(DiagnosisModel):
    receipt_id: UUID
    expires_at: AwareDatetime


class _VideoRecoverySpec(DiagnosisModel):
    output_duration_seconds: int
    resolution: str
    ratio: str
    quantity: int


class VideoReceiptRecovery(DiagnosisModel):
    status: Literal["empty", "pending", "accepted"]
    receipt_id: UUID | None = None
    batch_id: DiagnosisId | None = None
    display_name: str | None = None
    max_credits: int | None = None
    spec: _VideoRecoverySpec | None = None


class _VideoSpec(_VideoRecoverySpec):
    prompt_digest: str
    first_frame_asset_id: DiagnosisId
    provider: str


class _VideoBinding(DiagnosisModel):
    schema_version: Literal[1] = 1
    confirmation_draft_id: UUID
    selection: creation.CreationSelection
    origin: creation.CreationBinding
    use_grant_version: DiagnosisId
    analysis_task_id: DiagnosisId
    analysis_version_id: DiagnosisId
    shot_card_version_id: DiagnosisId
    source_frame_selection_id: DiagnosisId
    first_frame_selection_id: DiagnosisId
    first_frame_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    prompt_version_id: DiagnosisId
    spec: _VideoSpec


class _Replay(DiagnosisModel):
    idempotency_key: str
    quote_token: str
    display_name: str | None


class _Receipt(VideoConfirmationReceipt):
    binding: _VideoBinding
    request_fingerprint: str
    quote_digest: str
    max_credits: int = Field(ge=0)
    replay: _Replay | None = None


@dataclass(frozen=True)
class _ConfirmedScope:
    draft_id: UUID
    prompt_version_id: str
    task_id: str
    origin: creation.CreationBinding
    selection: creation.CreationSelection
    reference: creation.CreationReference


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, detail={"code": f"DIAGNOSIS_VIDEO_{code}", "message": message})


def _binding_changed() -> HTTPException:
    return _error(409, "BINDING_CHANGED", "本次诊断素材或规格已改变，请核对后重新确认。")


def _check_origin(
    conn: BusinessConnection,
    actor: CurrentUser,
    selection: creation.CreationSelection,
    origin: creation.CreationBinding,
    read_binding: creation.ReadBinding,
) -> creation.CreationReference:
    current = creation.require_current_creation_binding(
        conn, actor=actor, selection=selection, read_binding=read_binding
    )
    report = get_task_report(conn, actor_id=actor.id, report_id=selection.reportId)
    if (
        current != origin
        or origin.reference is None
        or origin.reference.purpose != "creative_breakdown"
        or (report.snapshot_id, report.version, report.task_id)
        != (origin.snapshotId, selection.snapshotVersion, origin.taskId)
    ):
        raise _binding_changed()
    require_project_access(
        conn, actor=actor, project_id=origin.reference.projectId, action="diagnosis.video"
    )
    return origin.reference


def _analysis_version(
    conn: BusinessConnection, reference: creation.CreationReference, task_id: str
) -> str:
    from app.analysis_routes import load_analysis_task

    task = load_analysis_task(conn, task_id)
    if (
        task["project_id"] != reference.projectId
        or task["asset_id"] != reference.assetId
        or task["status"] != "SUCCEEDED"
        or not task["result_version_id"]
    ):
        raise _binding_changed()
    return str(task["result_version_id"])


def _video_use(
    conn: BusinessConnection,
    actor: CurrentUser,
    reference: creation.CreationReference,
    read_video_use: ReadVideoUse,
) -> str:
    version = read_video_use(conn, actor, reference)
    if not isinstance(version, str) or not version:
        raise _error(404, "USE_UNAVAILABLE", "参考作品的视频创作用途许可已不可用。")
    return version


def _check_chain(
    conn: BusinessConnection,
    actor: CurrentUser,
    binding: _VideoBinding,
    reference: creation.CreationReference,
) -> str:
    from app.generation import read_scoped_replica_prompt

    if _analysis_version(conn, reference, binding.analysis_task_id) != binding.analysis_version_id:
        raise _binding_changed()
    state = read_scoped_replica_prompt(
        conn,
        actor=actor,
        project_id=reference.projectId,
        analysis_id=binding.analysis_version_id,
        shot_card_id=binding.shot_card_version_id,
        first_frame_selection_id=binding.first_frame_selection_id,
    )
    version = state.version
    if version is None or state.stale or version.id != binding.prompt_version_id:
        raise _binding_changed()
    payload = version.payload
    spec = binding.spec
    if (
        payload.get("source_frame_selection_version_id") != binding.source_frame_selection_id
        or payload.get("first_frame_asset_id") != spec.first_frame_asset_id
        or _digest(str(payload.get("prompt_text", ""))) != spec.prompt_digest
        or payload.get("output_duration_seconds") != spec.output_duration_seconds
        or payload.get("resolution") != spec.resolution
        or payload.get("ratio") != spec.ratio
    ):
        raise _binding_changed()
    frame = require_asset_access(
        conn, actor=actor, asset_id=spec.first_frame_asset_id, action="diagnosis.video"
    )
    if (
        frame["project_id"] != reference.projectId
        or frame["sha256"] != binding.first_frame_sha256
        or frame["storage_uri"] != payload.get("first_frame_uri")
    ):
        raise _binding_changed()
    return str(frame["storage_uri"])


def submission_fingerprint(receipt_id: UUID, request: IndependentVideoRequest) -> str:
    # 对外接口和服务端批次只交换摘要，报价凭证不落库。
    return _digest(f"{receipt_id}:{_video_request_json(request)}")


def _video_request_json(request: IndependentVideoRequest) -> str:
    return json.dumps(request.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))


def require_receipt_for_confirmed_key(
    conn: BusinessConnection, *, actor: CurrentUser, idempotency_key: str
) -> None:
    row = conn.execute(
        f"SELECT 1 FROM {ENVELOPES_TABLE} WHERE operation=%s AND scope=%s AND key_digest=%s",
        (_OPERATION, actor.id, _digest(idempotency_key)),
    ).fetchone()
    if row is not None:
        raise _error(409, "RECEIPT_REQUIRED", "请提交本次视频确认凭证。")


def _load(
    conn: BusinessConnection, actor_id: str, key: str, *, by_id: bool, lock: bool = True
) -> BusinessRow | None:
    predicate = "id" if by_id else "key_digest"
    suffix = " FOR UPDATE" if lock else ""
    row: BusinessRow | None = conn.execute(
        f"SELECT id, key_digest, request_hash, result_ref, ciphertext, key_version, "
        f"recovery_expires_at::timestamptz > clock_timestamp() AS active "
        f"FROM {ENVELOPES_TABLE} WHERE operation=%s AND scope=%s AND {predicate}=%s{suffix}",
        (_OPERATION, actor_id, key),
    ).fetchone()
    return row


def _decode(row: BusinessRow | None, actor_id: str) -> _Receipt:
    if row is None:
        raise _error(404, "RECEIPT_UNAVAILABLE", "视频确认已不可用，请重新确认。")
    if row["ciphertext"] is None or not row["active"]:
        raise _error(409, "RECEIPT_EXPIRED", "视频确认已过期，请重新查看报价并确认。")
    try:
        return _Receipt.model_validate(
            open_response(
                row["ciphertext"],
                key=customer_aead_key(row["key_version"]),
                aad=envelope_aad(_OPERATION, actor_id, row["key_digest"]),
            )
        )
    except (IdempotencyKeyError, ValueError) as exc:
        raise _error(503, "RECEIPT_UNAVAILABLE", "视频确认暂不可用，请稍后重试。") from exc


def _available_pricing(
    conn: BusinessConnection, actor: CurrentUser, request: IndependentVideoRequest
) -> dict[str, Any]:
    if request.quote_token is None or request.max_credits is None:
        raise _error(409, "QUOTE_REQUIRED", "请先核对并确认本次视频报价。")
    return validate_quote(
        conn,
        user_id=actor.id,
        service=generation_service_for(request.resolution, request.output_duration_seconds),
        units=request.output_duration_seconds,
        quantity=request.quantity,
        quote_token=request.quote_token,
        max_credits=request.max_credits,
    )


def mint_video_receipt(
    conn: BusinessConnection,
    *,
    actor: CurrentUser,
    confirmation_draft_id: UUID,
    prompt_version_id: str,
    request: IndependentVideoRequest,
    read_binding: creation.ReadBinding,
    read_video_use: ReadVideoUse,
) -> VideoConfirmationReceipt:
    from app.generation import H3_PROMPT_KIND, require_version

    if (
        request.mode != "i2v"
        or not request.first_frame_asset_id
        or request.last_frame_asset_id
        or request.reference_asset_ids
    ):
        raise _binding_changed()
    scope = _confirmed_scope(conn, actor, confirmation_draft_id, prompt_version_id, read_binding)
    key = _digest(request.idempotency_key)
    slot = _recovery_slot(conn, actor, confirmation_draft_id)
    tracked = slot is not None and slot["request_hash"] == _NEW_SCOPE_HASH
    if not tracked:
        _, original = _authorized_legacy_batch(conn, actor, scope, read_video_use)
        row = _load(conn, actor.id, key, by_id=False)
        if row is None or row["id"] != str(original.receipt_id):
            raise _recovery_conflict()
    elif slot is not None and slot["result_ref"] is not None:
        current = _load(conn, actor.id, str(slot["result_ref"]), by_id=True)
        if current is None:
            raise _recovery_conflict()
        if (current["active"] or current["result_ref"] is not None) and current[
            "key_digest"
        ] != key:
            raise _recovery_conflict()
    mint_hash = _digest(
        f"{confirmation_draft_id}:{prompt_version_id}:{_video_request_json(request)}"
    )
    # 旧回执可原键读回。只有从首次确认起就纳入追踪的草稿可以登记新提交。
    row_id = (
        insert_envelope(
            conn.raw, operation=_OPERATION, scope=actor.id, key_digest=key, request_hash=mint_hash
        )
        if tracked
        else None
    )
    if row_id is None:
        row = _load(conn, actor.id, key, by_id=False)
        if row is None or row["request_hash"] != mint_hash:
            raise _binding_changed()
        previous = _decode(row, actor.id)
        _check_scope_binding(
            conn,
            actor,
            previous.binding,
            scope,
            _video_use(conn, actor, scope.reference, read_video_use),
        )
        _available_pricing(conn, actor, request)
        return VideoConfirmationReceipt(
            receipt_id=previous.receipt_id, expires_at=previous.expires_at
        )

    reference = scope.reference
    use_grant_version = _video_use(conn, actor, reference, read_video_use)
    prompt = require_version(
        conn, version_id=prompt_version_id, project_id=reference.projectId, kind=H3_PROMPT_KIND
    )
    payload = json.loads(str(prompt["payload_json"]))
    versions = (
        payload.get("shot_card_version_id"),
        payload.get("source_frame_selection_version_id"),
        payload.get("first_frame_selection_version_id"),
    )
    if not all(isinstance(value, str) and value for value in versions):
        raise _binding_changed()
    frame = require_asset_access(
        conn, actor=actor, asset_id=request.first_frame_asset_id, action="diagnosis.video"
    )
    binding = _VideoBinding(
        confirmation_draft_id=confirmation_draft_id,
        selection=scope.selection,
        origin=scope.origin,
        use_grant_version=use_grant_version,
        analysis_task_id=scope.task_id,
        analysis_version_id=_analysis_version(conn, reference, scope.task_id),
        shot_card_version_id=versions[0],
        source_frame_selection_id=versions[1],
        first_frame_selection_id=versions[2],
        first_frame_sha256=str(frame["sha256"]),
        prompt_version_id=prompt_version_id,
        spec=_VideoSpec(
            prompt_digest=_digest(request.prompt_text),
            first_frame_asset_id=request.first_frame_asset_id,
            output_duration_seconds=request.output_duration_seconds,
            resolution=request.resolution,
            ratio=request.ratio,
            quantity=request.quantity,
            provider=request.provider,
        ),
    )
    _check_chain(conn, actor, binding, reference)
    pricing = _available_pricing(conn, actor, request)
    assert request.quote_token is not None and request.max_credits is not None
    receipt_id = UUID(row_id)
    expires_at = datetime.fromtimestamp(pricing["quote_expires_at"], UTC)
    receipt = _Receipt(
        receipt_id=receipt_id,
        expires_at=expires_at,
        binding=binding,
        request_fingerprint=submission_fingerprint(receipt_id, request),
        quote_digest=_digest(request.quote_token),
        max_credits=request.max_credits,
        replay=_Replay(
            idempotency_key=request.idempotency_key,
            quote_token=request.quote_token,
            display_name=request.display_name,
        ),
    )
    try:
        version, secret = highest_customer_aead_key()
        ciphertext = seal_response(
            receipt.model_dump(mode="json"), key=secret, aad=envelope_aad(_OPERATION, actor.id, key)
        )
    except IdempotencyKeyError as exc:
        raise _error(503, "RECEIPT_UNAVAILABLE", "视频确认暂不可用，请稍后重试。") from exc
    complete_envelope(
        conn.raw,
        row_id,
        ciphertext=ciphertext,
        key_version=version,
        recovery_expires_at=expires_at.isoformat(),
    )
    assert slot is not None
    _set_result_ref(conn, str(slot["id"]), row_id)
    return VideoConfirmationReceipt(receipt_id=receipt_id, expires_at=expires_at)


def _recovery_conflict() -> HTTPException:
    return _error(409, "RECOVERY_REQUIRED", "请先核对原视频提交，再确认新费用。")


def _history_uncertain() -> HTTPException:
    return _error(
        409,
        "HISTORY_UNCERTAIN",
        "无法从此旧草稿确定原提交结果。请到任务中心和积分流水核对，再返回诊断报告重新确认。",
    )


def track_new_reference_confirmation(
    conn: BusinessConnection, *, actor: CurrentUser, draft_id: UUID
) -> None:
    key = _digest(str(draft_id))
    insert_envelope(
        conn.raw,
        operation=_RECOVERY_OPERATION,
        scope=actor.id,
        key_digest=key,
        request_hash=_NEW_SCOPE_HASH,
    )


def _recovery_slot(
    conn: BusinessConnection, actor: CurrentUser, draft_id: UUID
) -> BusinessRow | None:
    key = _digest(str(draft_id))
    row: BusinessRow | None = conn.execute(
        f"SELECT id, request_hash, result_ref FROM {ENVELOPES_TABLE} "
        "WHERE operation=%s AND scope=%s AND key_digest=%s FOR UPDATE",
        (_RECOVERY_OPERATION, actor.id, key),
    ).fetchone()
    # 旧版重放登记可能留下无结果的占位行，这不是首次确认的证明。
    if row is not None and row["result_ref"] is None and row["request_hash"] != _NEW_SCOPE_HASH:
        return None
    return row


def _set_result_ref(conn: BusinessConnection, envelope_id: str, result_ref: str) -> None:
    conn.execute(
        f"UPDATE {ENVELOPES_TABLE} SET result_ref=%s WHERE id=%s",
        (result_ref, envelope_id),
    )


def record_recoverable_batch(conn: BusinessConnection, receipt: _Receipt, batch_id: str) -> None:
    if receipt.replay is not None:
        _set_result_ref(conn, str(receipt.receipt_id), batch_id)


def _legacy_batch(conn: BusinessConnection, actor: CurrentUser, draft_id: UUID) -> BusinessRow:
    # 旧回执的密文会过期。仅认已受理批次上保留的同一诊断确认绑定。
    matches: list[BusinessRow] = conn.execute(
        """
        SELECT id, request_snapshot_json, request_hash, display_name,
               EXISTS (SELECT 1 FROM generation_tasks WHERE batch_id=batch.id) AS has_tasks
        FROM generation_batches AS batch
        WHERE created_by_user_id=%s AND project_id IS NULL AND creation_kind='independent'
          AND CASE WHEN request_snapshot_json IS JSON OBJECT
            THEN request_snapshot_json::jsonb #>> %s::text[] END = %s
        LIMIT 2
        """,
        (actor.id, [SNAPSHOT_FIELD, "binding", "confirmation_draft_id"], str(draft_id)),
    ).fetchall()
    if len(matches) != 1 or not matches[0]["has_tasks"]:
        raise _history_uncertain()
    return matches[0]


def _batch_receipt(batch: BusinessRow) -> _Receipt:
    try:
        receipt = _Receipt.model_validate(
            json.loads(str(batch["request_snapshot_json"]))[SNAPSHOT_FIELD]
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise _history_uncertain() from exc
    if batch["request_hash"] != receipt.request_fingerprint:
        raise _history_uncertain()
    return receipt


def _confirmed_scope(
    conn: BusinessConnection,
    actor: CurrentUser,
    draft_id: UUID,
    prompt_version_id: str,
    read_binding: creation.ReadBinding,
) -> _ConfirmedScope:
    task_id, origin, selection = creation.read_confirmed_reference_origin(
        conn, actor=actor, draft_id=draft_id
    )
    reference = _check_origin(conn, actor, selection, origin, read_binding)
    return _ConfirmedScope(draft_id, prompt_version_id, task_id, origin, selection, reference)


def _check_scope_binding(
    conn: BusinessConnection,
    actor: CurrentUser,
    binding: _VideoBinding,
    scope: _ConfirmedScope,
    grant: str,
) -> None:
    if (
        binding.confirmation_draft_id != scope.draft_id
        or binding.prompt_version_id != scope.prompt_version_id
        or binding.analysis_task_id != scope.task_id
        or binding.origin != scope.origin
        or binding.selection != scope.selection
        or binding.use_grant_version != grant
    ):
        raise _binding_changed()
    _check_chain(conn, actor, binding, scope.reference)


def _authorized_legacy_batch(
    conn: BusinessConnection,
    actor: CurrentUser,
    scope: _ConfirmedScope,
    read_video_use: ReadVideoUse,
) -> tuple[BusinessRow, _Receipt]:
    grant = _video_use(conn, actor, scope.reference, read_video_use)
    batch = _legacy_batch(conn, actor, scope.draft_id)
    receipt = _batch_receipt(batch)
    _check_scope_binding(conn, actor, receipt.binding, scope, grant)
    return batch, receipt


def _recovery_result(
    receipt: _Receipt, *, batch_id: str | None, name: str | None
) -> VideoReceiptRecovery:
    spec = receipt.binding.spec
    return VideoReceiptRecovery(
        status="accepted" if batch_id else "pending",
        receipt_id=receipt.receipt_id,
        batch_id=batch_id,
        display_name=name,
        max_credits=receipt.max_credits,
        spec=_VideoRecoverySpec(
            output_duration_seconds=spec.output_duration_seconds,
            resolution=spec.resolution,
            ratio=spec.ratio,
            quantity=spec.quantity,
        ),
    )


def recover_video_receipt(
    conn: BusinessConnection,
    *,
    actor: CurrentUser,
    draft_id: UUID,
    prompt_version_id: str,
    read_binding: creation.ReadBinding,
    read_video_use: ReadVideoUse,
    expected_receipt_id: UUID | None = None,
    discard: bool = False,
) -> tuple[VideoReceiptRecovery, IndependentVideoRequest | None]:
    from app.generation import H3_PROMPT_KIND, require_version
    from app.independent import IndependentVideoRequest

    scope = _confirmed_scope(conn, actor, draft_id, prompt_version_id, read_binding)
    slot = _recovery_slot(conn, actor, draft_id)
    if slot is None or slot["request_hash"] != _NEW_SCOPE_HASH:
        # 旧索引只能定位一笔登记。该登记之前已经成立的批次仍是原提交。
        batch, receipt = _authorized_legacy_batch(conn, actor, scope, read_video_use)
        later_id = slot["result_ref"] if slot is not None else None
        if expected_receipt_id is not None and (
            expected_receipt_id != receipt.receipt_id and str(expected_receipt_id) != later_id
        ):
            raise _recovery_conflict()
        return _recovery_result(
            receipt, batch_id=str(batch["id"]), name=str(batch["display_name"])
        ), None

    prompt = require_version(
        conn,
        version_id=prompt_version_id,
        project_id=scope.reference.projectId,
        kind=H3_PROMPT_KIND,
    )
    if slot["result_ref"] is None:
        return VideoReceiptRecovery(status="empty"), None
    row = _load(conn, actor.id, str(slot["result_ref"]), by_id=True)
    if row is None:
        raise _recovery_conflict()
    if expected_receipt_id is not None and row["id"] != str(expected_receipt_id):
        raise _recovery_conflict()
    batch_id = row["result_ref"]
    name: str | None
    if batch_id is not None:
        batch = conn.execute(
            "SELECT request_snapshot_json, request_hash, display_name FROM generation_batches "
            "WHERE id=%s AND created_by_user_id=%s AND creation_kind='independent'",
            (batch_id, actor.id),
        ).fetchone()
        if batch is None:
            raise _recovery_conflict()
        receipt = _batch_receipt(batch)
        name = str(batch["display_name"])
        request = None
    elif row["active"]:
        receipt = _decode(row, actor.id)
        if receipt.replay is None:
            raise _recovery_conflict()
        replay = receipt.replay
        name = replay.display_name
        spec = receipt.binding.spec
        request = IndependentVideoRequest.model_validate(
            {
                "display_name": name,
                "idempotency_key": replay.idempotency_key,
                "quote_token": replay.quote_token,
                "max_credits": receipt.max_credits,
                "first_frame_asset_id": spec.first_frame_asset_id,
                "prompt_text": json.loads(str(prompt["payload_json"]))["prompt_text"],
                "mode": "i2v",
                "resolution": spec.resolution,
                "ratio": spec.ratio,
                "quantity": spec.quantity,
                "provider": spec.provider,
                "output_duration_seconds": spec.output_duration_seconds,
            }
        )
    else:
        # 在原回执锁内确认没有受理结果，过期回执此后也无法预留。
        return VideoReceiptRecovery(status="empty"), None

    if str(receipt.receipt_id) != row["id"]:
        raise _binding_changed()
    _check_scope_binding(
        conn,
        actor,
        receipt.binding,
        scope,
        _video_use(conn, actor, scope.reference, read_video_use),
    )
    if discard and batch_id is None:
        # 同一回执锁覆盖普通受理和恢复，保证放弃以后迟到的原请求也无法受理。
        conn.execute(
            f"UPDATE {ENVELOPES_TABLE} SET ciphertext=NULL, key_version=NULL, "
            "recovery_expires_at=NULL, purged_at=clock_timestamp()::text WHERE id=%s",
            (row["id"],),
        )
        return VideoReceiptRecovery(status="empty"), None
    return _recovery_result(receipt, batch_id=batch_id, name=name), request


def check_video_receipt(
    conn: BusinessConnection,
    *,
    actor: CurrentUser,
    receipt_id: UUID,
    request: IndependentVideoRequest,
    read_binding: creation.ReadBinding,
    read_video_use: ReadVideoUse,
) -> tuple[_Receipt, str | None]:
    # 先读回执定位确认，再按恢复/登记的顺序锁确认、索引、回执。
    receipt = _decode(_load(conn, actor.id, str(receipt_id), by_id=True, lock=False), actor.id)
    if receipt.receipt_id != receipt_id or receipt.request_fingerprint != submission_fingerprint(
        receipt_id, request
    ):
        raise _binding_changed()
    scope = _confirmed_scope(
        conn,
        actor,
        receipt.binding.confirmation_draft_id,
        receipt.binding.prompt_version_id,
        read_binding,
    )
    slot = _recovery_slot(conn, actor, scope.draft_id)
    if slot is None or slot["request_hash"] != _NEW_SCOPE_HASH:
        _authorized_legacy_batch(conn, actor, scope, read_video_use)
        raise _recovery_conflict()
    if slot["result_ref"] != str(receipt_id):
        raise _recovery_conflict()
    locked = _load(conn, actor.id, str(receipt_id), by_id=True)
    if locked is None or _decode(locked, actor.id) != receipt:
        raise _binding_changed()
    _check_scope_binding(
        conn,
        actor,
        receipt.binding,
        scope,
        _video_use(conn, actor, scope.reference, read_video_use),
    )
    return receipt, locked["result_ref"]


def check_worker_video_receipt(conn: BusinessConnection, lease: dict[str, Any]) -> None:
    snapshot = json.loads(str(lease.get("request_snapshot_json") or "{}"))
    if SNAPSHOT_FIELD not in snapshot:
        return
    # 工作者只读已持久化的实际发起者及绑定；报价有效期仅决定受理，不限制排队。
    from app.generation import ProviderRequestContractError

    try:
        receipt = _Receipt.model_validate(snapshot[SNAPSHOT_FIELD])
        if lease["request_hash"] != receipt.request_fingerprint:
            raise _binding_changed()
        binding = receipt.binding
        actor = authenticate_user(conn, str(lease["created_by_user_id"]))
        reference = _check_origin(
            conn, actor, binding.selection, binding.origin, creation.get_creation_binding_reader()
        )
        if _video_use(conn, actor, reference, get_video_use_reader()) != binding.use_grant_version:
            raise _binding_changed()
        frame_uri = _check_chain(conn, actor, binding, reference)
        spec = binding.spec
        if (
            lease["generation_mode"] != "I2V"
            or lease.get("last_frame_uri")
            or any(
                lease.get(role)
                for role in ("reference_images", "reference_videos", "reference_audios")
            )
            or lease.get("first_frame_uri") != frame_uri
            or snapshot.get("first_frame_asset_id") != spec.first_frame_asset_id
            or _digest(str(lease["prompt_text"])) != spec.prompt_digest
            or lease["output_duration_seconds"] != spec.output_duration_seconds
            or lease["resolution"] != spec.resolution
            or lease["ratio"] != spec.ratio
            or snapshot.get("quantity") != spec.quantity
            or lease["provider"] != spec.provider
        ):
            raise _binding_changed()
    except (HTTPException, KeyError, ValueError) as exc:
        # 复用确定未发送的失败处理；它以租约 CAS 和既有账务完成一次释放。
        raise ProviderRequestContractError("诊断视频确认已失效。") from exc
