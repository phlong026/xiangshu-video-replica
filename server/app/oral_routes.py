"""Oral digital-human routes (/api/oral/*, C1).

The dependency ``get_oral_vendor`` is the single seam tests override; routes
never surface vendor identifiers — row serialization strips ``vendor_*``
fields so the customer UI cannot leak the upstream provider name.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field

from app.auth import AuthenticatedUser, Database, ReadDatabase, ShortAuthUser
from app.customer_fence import BusinessDbDep
from app.hifly import (
    HiflyClient,
    HiflyError,
    HiflySubmissionUncertain,
    hifly_client_from_settings,
)
from app.internal_billing import (
    BillingInvariantError,
    InsufficientCreditsError,
    reconcile_oral_billing_by_evidence,
)
from app.media_routes import MediaStorage
from app.oral import (
    MAX_CLONE_TITLE_CHARS,
    ORAL_CONSENT_TEXT_VERSION,
    VOICE_SETTING_RANGES,
    OralConflictError,
    OralDomainError,
    OralResourceInUseError,
    OralResourceNotFoundError,
    OralTaskNotFoundError,
    VoiceLanguage,
    VoiceSettings,
    apply_voice_settings_to_vendor,
    begin_voice_settings_update,
    cancel_oral_task,
    complete_avatar_video_compatibility,
    confirm_voice_clone,
    create_oral_consent,
    create_oral_task,
    delete_avatar_clone,
    delete_voice_clone,
    finish_voice_settings_update,
    hide_oral_task,
    list_avatars,
    list_oral_consents,
    list_oral_tasks,
    list_voices,
    mark_avatar_video_compatibility_failed,
    oral_price_quote,
    oral_task_available_actions,
    oral_terminal_billing_states,
    prepare_avatar_video_compatibility,
    read_avatar_clone,
    read_oral_task,
    read_voice_clone,
    reconcile_avatar_video_compatibility_after_write_error,
    rename_avatar_clone,
    rename_voice_clone,
    resolve_uncertain_oral_submission,
    start_avatar_clone,
    start_voice_clone,
    transcode_avatar_video_compatibility,
)
from app.oral_delivery import has_direct_result
from app.oral_worker import request_oral_archive_retry
from app.permissions import require_not_auditor, require_role, write_audit

router = APIRouter(prefix="/api/oral")


def get_oral_vendor(conn: Database) -> HiflyClient:
    return hifly_client_from_settings(conn)


OralVendor = Annotated[HiflyClient, Depends(get_oral_vendor)]


class OralResultLinkResponse(BaseModel):
    url: str


class OralTaskResponse(BaseModel):
    id: str
    status: Literal[
        "QUEUED",
        "SUBMITTING",
        "RUNNING",
        "ARCHIVING",
        "SUBMISSION_UNCERTAIN",
        "ARCHIVE_FAILED",
        "SUCCEEDED",
        "FAILED",
        "CANCELLED",
    ]
    title: str
    mode: Literal["TTS", "AUDIO"]
    identity_id: str
    avatar_id: str
    voice_id: str | None
    script_text: str | None
    audio_asset_id: str | None
    status_message: str | None = None
    error_message: str | None = None
    result_asset_id: str | None
    duration_sec: float | None
    estimated_cost_fen: int
    billing_status: str | None = None
    available_actions: list[str] = Field(default_factory=list)
    created_at: str
    updated_at: str


class OralTaskPageResponse(BaseModel):
    items: list[OralTaskResponse]
    total: int
    limit: int
    offset: int


class OralError(HTTPException):
    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(status_code=status_code, detail={"code": code, "message": message})


def _domain_guard(exc: OralDomainError) -> HTTPException:
    if isinstance(exc, OralTaskNotFoundError):
        return OralError("ORAL_TASK_NOT_FOUND", str(exc), status_code=404)
    if isinstance(exc, OralResourceNotFoundError):
        return OralError("ORAL_RESOURCE_NOT_FOUND", str(exc), status_code=404)
    if isinstance(exc, OralResourceInUseError):
        return OralError("ORAL_RESOURCE_IN_USE", str(exc), status_code=409)
    if isinstance(exc, OralConflictError):
        return OralError("ORAL_IDEMPOTENCY_CONFLICT", str(exc), status_code=409)
    return OralError("ORAL_REQUEST_INVALID", str(exc))


def _vendor_guard(exc: HiflyError) -> HTTPException:
    if isinstance(exc, HiflySubmissionUncertain):
        return OralError("ORAL_SUBMISSION_UNCERTAIN", str(exc), status_code=503)
    return OralError("ORAL_VENDOR_UNAVAILABLE", str(exc), status_code=503)


def _serialize(row: dict[str, Any]) -> dict[str, Any]:
    """Customer-facing projection: opaque task ids only, never vendor fields."""
    data = {
        key: value
        for key, value in row.items()
        if not key.startswith("vendor_")
        and key not in {"idempotency_key", "request_hash", "subtitle_json", "provider_result_url"}
    }
    # 音色参数在库里是 NUMERIC（Decimal），默认会被序列化成字符串；按数值下发给界面。
    for field in VOICE_SETTING_RANGES:
        if isinstance(data.get(field), Decimal):
            data[field] = float(data[field])
    return data


_TERMINAL_BILLING_LABELS = {"SETTLE": "SETTLED", "RELEASE": "RELEASED", "FREE": "FREE"}


def _serialize_task(row: dict[str, Any], terminals: dict[str, str]) -> dict[str, Any]:
    """Task projection with retry hints and the wallet truth of the current round.

    A task whose billing round has no terminal transaction still holds its
    reservation (open while active, frozen while submission-uncertain), so it
    reports ``RESERVED``.
    """
    data = _serialize(row)
    data["available_actions"] = oral_task_available_actions(row)
    if row.get("billing_round") is not None:
        data["billing_status"] = _TERMINAL_BILLING_LABELS.get(
            terminals.get(str(row["id"]), ""), "RESERVED"
        )
    return data


def _serialize_tasks_for_owner(conn: Database, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not rows:
        return []
    terminals = oral_terminal_billing_states(conn, owner_user_id=str(rows[0]["owner_user_id"]))
    return [_serialize_task(row, terminals) for row in rows]


@router.get("/price")
def read_oral_price(conn: ReadDatabase, actor: ShortAuthUser) -> dict[str, int | float]:
    return oral_price_quote(conn, user_id=actor.id)


# ---------------------------------------------------------------------------
# Clone consent
# ---------------------------------------------------------------------------


class OralConsentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    identity_id: str = Field(min_length=1, max_length=128)
    source_asset_id: str = Field(min_length=1, max_length=128)
    purpose: Literal["AVATAR", "VOICE", "AVATAR_CLONE", "VOICE_CLONE"]


class OralBudgetRequest(BaseModel):
    script_text: str | None = Field(default=None, max_length=10000)
    audio_asset_id: str | None = Field(default=None, max_length=128)


@router.post("/quote")
def read_oral_budget(
    payload: OralBudgetRequest, conn: Database, actor: AuthenticatedUser
) -> dict[str, Any]:
    from app.billing_catalog import oral_budget_units
    from app.quote_contracts import issue_quote, oral_quote_specification

    if payload.audio_asset_id:
        asset = conn.execute(
            "SELECT 1 FROM assets WHERE id=%s AND created_by_user_id=%s",
            (payload.audio_asset_id, actor.id),
        ).fetchone()
        if asset is None:
            raise OralError("ORAL_AUDIO_NOT_FOUND", "口播音频不存在", 404)
    units = oral_budget_units(
        conn, script_text=payload.script_text, audio_asset_id=payload.audio_asset_id
    )
    contract = issue_quote(
        conn,
        user_id=actor.id,
        service="oral",
        units=units,
        specification=oral_quote_specification(
            script_text=payload.script_text, audio_asset_id=payload.audio_asset_id
        ),
    )
    quote = contract.pop("pricing_snapshot")
    if payload.audio_asset_id and units == 0 and quote["enabled"]:
        raise OralError("BILLABLE_DURATION_REQUIRED", "缺少有效音频时长，请重新上传。")
    return {
        **oral_price_quote(conn, snapshot=quote),
        **contract,
        "budget_seconds": float(units),
        "estimated_credits": int(str(quote["credits"])),
    }


@router.post("/consents", status_code=status.HTTP_201_CREATED)
def create_clone_consent(
    request: OralConsentRequest,
    db: BusinessDbDep,
) -> dict[str, Any]:
    with db.write() as (conn, actor):
        try:
            return create_oral_consent(
                conn,
                actor=actor,
                identity_id=request.identity_id,
                source_asset_id=request.source_asset_id,
                purpose=request.purpose,
                consent_text_version=ORAL_CONSENT_TEXT_VERSION,
            )
        except OralDomainError as exc:
            raise _domain_guard(exc) from exc


@router.get("/consents")
def read_clone_consents(
    identity_id: Annotated[str, Query(min_length=1, max_length=128)],
    conn: ReadDatabase,
    actor: ShortAuthUser,
) -> list[dict[str, Any]]:
    try:
        return list_oral_consents(conn, actor=actor, identity_id=identity_id)
    except OralDomainError as exc:
        raise _domain_guard(exc) from exc


# ---------------------------------------------------------------------------
# Avatars
# ---------------------------------------------------------------------------


@router.get("/avatars")
def list_oral_avatars(
    identity_id: Annotated[str, Query(min_length=1, max_length=128)],
    conn: ReadDatabase,
    actor: ShortAuthUser,
    q: Annotated[str | None, Query(max_length=MAX_CLONE_TITLE_CHARS)] = None,
) -> list[dict[str, Any]]:
    return [
        _serialize(row) for row in list_avatars(conn, actor=actor, identity_id=identity_id, query=q)
    ]


class CloneRenameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=MAX_CLONE_TITLE_CHARS)


@router.patch("/avatars/{avatar_id}")
def rename_avatar(
    avatar_id: str,
    request: CloneRenameRequest,
    db: BusinessDbDep,
) -> dict[str, Any]:
    with db.write() as (conn, actor):
        try:
            return _serialize(
                rename_avatar_clone(conn, actor=actor, avatar_id=avatar_id, title=request.title)
            )
        except OralDomainError as exc:
            raise _domain_guard(exc) from exc


class AvatarCloneRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    identity_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=60)
    source_asset_id: str = Field(min_length=1, max_length=128)
    source_kind: Literal["VIDEO"]
    consent_id: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=8, max_length=128)


@router.post("/avatars", status_code=status.HTTP_202_ACCEPTED)
def create_avatar_clone(
    request: AvatarCloneRequest,
    db: BusinessDbDep,
) -> dict[str, Any]:
    domain_error: OralDomainError | None = None
    result = None
    with db.write() as (conn, actor):
        try:
            result = start_avatar_clone(
                conn,
                actor=actor,
                identity_id=request.identity_id,
                title=request.title,
                source_asset_id=request.source_asset_id,
                source_kind=request.source_kind,
                consent_id=request.consent_id,
                idempotency_key=request.idempotency_key,
            )
        except OralDomainError as exc:
            domain_error = exc
    if domain_error is not None:
        raise _domain_guard(domain_error) from domain_error
    assert result is not None
    return {
        "id": result.task_id,
        "status": result.status,
        "submission_state": result.submission_state,
        "replayed": result.replayed,
    }


@router.post("/avatars/{avatar_id}/compatibility")
def repair_avatar_compatibility(
    avatar_id: str, db: BusinessDbDep, storage: MediaStorage
) -> dict[str, Any]:
    # 三段式：事务内校验 → 事务外转码 → 事务内落库。转码是最长的一段，
    # 期间不得持有任何数据库连接（2026-12-04：事务内转码被 idle-in-transaction
    # 护栏断连后拖垮连接池）。存储依赖同样只在短事务里读配置，不横跨转码。
    try:
        with db.write() as (conn, actor):
            prepared = prepare_avatar_video_compatibility(
                conn, actor=actor, avatar_id=avatar_id, storage=storage
            )
    except OralDomainError as exc:
        raise _domain_guard(exc) from exc
    if prepared.reused_avatar is not None:
        return _serialize(prepared.reused_avatar)
    try:
        transcoded = transcode_avatar_video_compatibility(prepared, storage=storage)
    except OralDomainError as exc:
        with db.write() as (conn, failure_actor):
            mark_avatar_video_compatibility_failed(
                conn,
                actor=failure_actor,
                avatar_id=avatar_id,
                original_asset_id=prepared.original_asset_id,
            )
        raise _domain_guard(exc) from exc
    try:
        with db.write() as (conn, actor):
            result = complete_avatar_video_compatibility(
                conn, actor=actor, prepared=prepared, transcoded=transcoded, storage=storage
            )
    except Exception as write_error:
        # The final body succeeded, but the writer's __exit__ may have failed
        # after PostgreSQL committed.  Reconcile exactly once with a new writer:
        # a READY relation wins; otherwise record a retryable failure and clean
        # the orphan object.
        reconciled: dict[str, Any] | None = None
        reconciliation_error: Exception | None = None
        try:
            with db.write() as (conn, actor):
                reconciled = reconcile_avatar_video_compatibility_after_write_error(
                    conn,
                    actor=actor,
                    avatar_id=avatar_id,
                    original_asset_id=prepared.original_asset_id,
                    compatible_object_key=transcoded.object_key,
                    storage=storage,
                )
        except Exception as exc:
            reconciliation_error = exc
        if reconciled is not None:
            return _serialize(reconciled)
        if reconciliation_error is not None:
            raise write_error from reconciliation_error
        # 落库出口异常不是业务失败：如实冒泡（对账已记下可重试的 FAILED）。
        raise write_error
    return _serialize(result)


@router.post("/avatars/{avatar_id}/refresh")
def refresh_avatar(
    avatar_id: str,
    conn: Database,
    actor: AuthenticatedUser,
) -> dict[str, Any]:
    try:
        row = read_avatar_clone(conn, avatar_id=avatar_id, actor=actor)
    except OralDomainError as exc:
        raise _domain_guard(exc) from exc
    return _serialize(row)


# ---------------------------------------------------------------------------
# Voices
# ---------------------------------------------------------------------------


@router.get("/voices")
def list_oral_voices(
    identity_id: Annotated[str, Query(min_length=1, max_length=128)],
    conn: ReadDatabase,
    actor: ShortAuthUser,
    q: Annotated[str | None, Query(max_length=MAX_CLONE_TITLE_CHARS)] = None,
) -> list[dict[str, Any]]:
    return [
        _serialize(row) for row in list_voices(conn, actor=actor, identity_id=identity_id, query=q)
    ]


@router.patch("/voices/{voice_id}")
def rename_voice(
    voice_id: str,
    request: CloneRenameRequest,
    db: BusinessDbDep,
) -> dict[str, Any]:
    with db.write() as (conn, actor):
        try:
            return _serialize(
                rename_voice_clone(conn, actor=actor, voice_id=voice_id, title=request.title)
            )
        except OralDomainError as exc:
            raise _domain_guard(exc) from exc


class VoiceCloneRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    identity_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=60)
    source_asset_id: str = Field(min_length=1, max_length=128)
    consent_id: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=8, max_length=128)
    language: VoiceLanguage = "zh"


@router.post("/voices", status_code=status.HTTP_202_ACCEPTED)
def create_voice_clone(
    request: VoiceCloneRequest,
    db: BusinessDbDep,
) -> dict[str, Any]:
    domain_error: OralDomainError | None = None
    result = None
    with db.write() as (conn, actor):
        try:
            result = start_voice_clone(
                conn,
                actor=actor,
                identity_id=request.identity_id,
                title=request.title,
                source_asset_id=request.source_asset_id,
                consent_id=request.consent_id,
                idempotency_key=request.idempotency_key,
                language=request.language,
            )
        except OralDomainError as exc:
            domain_error = exc
    if domain_error is not None:
        raise _domain_guard(domain_error) from domain_error
    assert result is not None
    return {
        "id": result.task_id,
        "status": result.status,
        "submission_state": result.submission_state,
        "replayed": result.replayed,
    }


@router.post("/voices/{voice_id}/refresh")
def refresh_voice(
    voice_id: str,
    conn: Database,
    actor: AuthenticatedUser,
) -> dict[str, Any]:
    try:
        row = read_voice_clone(conn, voice_id=voice_id, actor=actor)
    except OralDomainError as exc:
        raise _domain_guard(exc) from exc
    return _serialize(row)


@router.post("/voices/{voice_id}/confirm")
def confirm_voice(
    voice_id: str,
    db: BusinessDbDep,
) -> dict[str, Any]:
    with db.write() as (conn, actor):
        try:
            return _serialize(confirm_voice_clone(conn, voice_id=voice_id, actor=actor))
        except OralDomainError as exc:
            raise _domain_guard(exc) from exc


class VoiceSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    speech_rate: Decimal = Field(ge=Decimal("0.5"), le=Decimal("2.0"), decimal_places=1)
    volume: Decimal = Field(ge=Decimal("0.1"), le=Decimal("2.0"), decimal_places=1)
    pitch: Decimal = Field(ge=Decimal("0.1"), le=Decimal("2.0"), decimal_places=1)


@router.put("/voices/{voice_id}/settings")
def update_voice_settings(
    voice_id: str,
    request: VoiceSettingsRequest,
    db: BusinessDbDep,
    vendor: OralVendor,
) -> dict[str, Any]:
    """整体覆盖声音的语速/音量/音调；PUT 语义，重复提交同一组值是幂等的。"""
    settings = VoiceSettings(
        speech_rate=request.speech_rate, volume=request.volume, pitch=request.pitch
    )
    with db.write() as (conn, actor):
        try:
            vendor_voice_id = begin_voice_settings_update(conn, actor=actor, voice_id=voice_id)
        except OralDomainError as exc:
            raise _domain_guard(exc) from exc
    try:
        apply_voice_settings_to_vendor(vendor, vendor_voice_id=vendor_voice_id, settings=settings)
    except HiflyError as exc:
        raise _vendor_guard(exc) from exc
    with db.write() as (conn, actor):
        try:
            return _serialize(
                finish_voice_settings_update(
                    conn,
                    actor=actor,
                    voice_id=voice_id,
                    vendor_voice_id=vendor_voice_id,
                    settings=settings,
                )
            )
        except OralDomainError as exc:
            raise _domain_guard(exc) from exc


@router.delete("/avatars/{avatar_id}")
def delete_avatar(
    avatar_id: str,
    db: BusinessDbDep,
) -> dict[str, Any]:
    with db.write() as (conn, actor):
        try:
            return delete_avatar_clone(conn, avatar_id=avatar_id, actor=actor)
        except OralDomainError as exc:
            raise _domain_guard(exc) from exc


@router.delete("/voices/{voice_id}")
def delete_voice(
    voice_id: str,
    db: BusinessDbDep,
) -> dict[str, Any]:
    with db.write() as (conn, actor):
        try:
            return delete_voice_clone(conn, voice_id=voice_id, actor=actor)
        except OralDomainError as exc:
            raise _domain_guard(exc) from exc


# ---------------------------------------------------------------------------
# Oral tasks
# ---------------------------------------------------------------------------


class OralTaskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    quote_token: str | None = Field(default=None, min_length=1, max_length=8192)
    max_credits: int | None = Field(default=None, ge=0, le=2_147_483_647)

    identity_id: str = Field(min_length=1, max_length=128)
    avatar_id: str = Field(min_length=1, max_length=128)
    voice_id: str | None = Field(default=None, min_length=1, max_length=128)
    mode: Literal["TTS", "AUDIO"]
    title: str = Field(min_length=1, max_length=120)
    script_text: str | None = Field(default=None, max_length=10_000)
    audio_asset_id: str | None = Field(default=None, min_length=1, max_length=128)
    subtitle: dict[str, Any] | None = None
    idempotency_key: str = Field(min_length=8, max_length=128)


class OralBillingReconcileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reconciliation_operation_id: str = Field(min_length=8, max_length=128)
    provider_outcome: Literal["SUCCEEDED", "FAILED", "CANCELLED", "NOT_FOUND"]
    provider_charge_state: Literal["CHARGED", "NOT_CHARGED"]
    resolution: Literal["SETTLE", "RELEASE"]
    evidence_asset_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=4, max_length=500)


@router.post("/tasks", status_code=status.HTTP_202_ACCEPTED)
def create_oral_generation_task(
    request: OralTaskRequest,
    db: BusinessDbDep,
) -> dict[str, Any]:
    try:
        with db.write() as (conn, actor):
            result = create_oral_task(
                conn,
                actor=actor,
                identity_id=request.identity_id,
                avatar_id=request.avatar_id,
                voice_id=request.voice_id,
                mode=request.mode,
                title=request.title,
                script_text=request.script_text,
                audio_asset_id=request.audio_asset_id,
                subtitle=request.subtitle,
                idempotency_key=request.idempotency_key,
                quote_token=request.quote_token,
                max_credits=request.max_credits,
            )
    except OralDomainError as exc:
        raise _domain_guard(exc) from exc
    except InsufficientCreditsError as exc:
        raise OralError(
            "INSUFFICIENT_CREDITS",
            "可用次数不足，请先充值。",
            status_code=402,
        ) from exc
    return {
        "id": result.task_id,
        "status": result.status,
        "estimated_cost_fen": result.estimated_cost_fen,
        "replayed": result.replayed,
        "submission_state": result.submission_state,
    }


class OralSubmissionResolutionRequest(BaseModel):
    idempotency_key: str = Field(min_length=8, max_length=128)


@router.post("/tasks/resolve-submission")
def resolve_oral_submission(
    request: OralSubmissionResolutionRequest, db: BusinessDbDep
) -> dict[str, dict[str, str] | None]:
    with db.write() as (conn, actor):
        task = resolve_uncertain_oral_submission(
            conn, actor=actor, idempotency_key=request.idempotency_key
        )
    return {"task": task}


@router.get("/tasks", response_model=OralTaskPageResponse)
def list_oral_generation_tasks(
    conn: ReadDatabase,
    actor: ShortAuthUser,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    rows, total = list_oral_tasks(
        conn,
        actor=actor,
        limit=limit,
        offset=offset,
    )
    return {
        "items": _serialize_tasks_for_owner(conn, rows),
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get(
    "/tasks/{task_id}",
    response_model=OralTaskResponse,
    responses={404: {"description": "口播任务不存在或不属于当前账号"}},
)
def read_oral_generation_task(
    task_id: str,
    conn: ReadDatabase,
    actor: ShortAuthUser,
) -> dict[str, Any]:
    try:
        row = read_oral_task(conn, task_id=task_id, actor=actor)
    except OralDomainError as exc:
        raise _domain_guard(exc) from exc
    return _serialize_tasks_for_owner(conn, [row])[0]


@router.post("/tasks/{task_id}/refresh")
def refresh_oral_generation_task(
    task_id: str,
    conn: Database,
    actor: AuthenticatedUser,
) -> dict[str, Any]:
    try:
        row = read_oral_task(conn, task_id=task_id, actor=actor)
    except OralDomainError as exc:
        raise _domain_guard(exc) from exc
    return _serialize_tasks_for_owner(conn, [row])[0]


@router.post("/tasks/{task_id}/result-link", response_model=OralResultLinkResponse)
def oral_result_link(
    task_id: str,
    db: BusinessDbDep,
    response: Response,
) -> OralResultLinkResponse:
    # 只领取完成时核验过的原片，不依赖飞影再次查单，也不重新结算。
    with db.write() as (conn, actor):
        require_not_auditor(
            conn,
            actor=actor,
            action="oral.task.result_link",
            entity_type="oral_task",
            entity_id=task_id,
        )
        try:
            row = read_oral_task(conn, task_id=task_id, actor=actor)
        except OralDomainError as exc:
            raise _domain_guard(exc) from exc
        if not has_direct_result(row):
            raise OralError(
                "ORAL_RESULT_NOT_READY", "此任务没有可领取的成片链接。", status_code=409
            )
        write_audit(
            conn,
            actor=actor,
            action="oral.task.result_link",
            entity_type="oral_task",
            entity_id=task_id,
            metadata={},
            commit=False,
        )
    response.headers["Cache-Control"] = "private, no-store"
    return OralResultLinkResponse(url=row["provider_result_url"])


@router.post("/tasks/{task_id}/archive-retry")
def retry_oral_archive(
    task_id: str,
    db: BusinessDbDep,
) -> dict[str, Any]:
    with db.write() as (conn, actor):
        require_not_auditor(
            conn,
            actor=actor,
            action="oral.task.archive_retry",
            entity_type="oral_task",
            entity_id=task_id,
        )
        try:
            row = request_oral_archive_retry(conn, task_id=task_id, owner_user_id=actor.id)
        except ValueError as exc:
            raise OralError(
                "ORAL_ARCHIVE_RETRY_NOT_ALLOWED",
                "只有已提交且交付失败的原任务可重新获取成片。",
                status_code=409,
            ) from exc
        return _serialize_tasks_for_owner(conn, [row])[0]


@router.post("/tasks/{task_id}/cancel")
def cancel_oral_generation_task(
    task_id: str,
    db: BusinessDbDep,
) -> dict[str, Any]:
    with db.write() as (conn, actor):
        try:
            row = cancel_oral_task(conn, task_id=task_id, actor=actor)
        except OralDomainError as exc:
            raise _domain_guard(exc) from exc
        return _serialize_tasks_for_owner(conn, [row])[0]


@router.delete("/tasks/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_oral_task_record(
    task_id: str,
    db: BusinessDbDep,
) -> Response:
    # 与普通批次的删除语义一致：只把任务从本账号列表隐藏，
    # 不取消在制任务、不删成片、不动钱包与审计。
    with db.write() as (conn, actor):
        try:
            hide_oral_task(conn, task_id=task_id, actor=actor)
        except OralDomainError as exc:
            raise _domain_guard(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/tasks/{task_id}/billing-reconcile")
def reconcile_oral_generation_billing(
    task_id: str,
    request: OralBillingReconcileRequest,
    db: BusinessDbDep,
) -> dict[str, Any]:
    with db.write() as (conn, actor):
        require_role(
            conn,
            actor=actor,
            allowed_roles={"admin"},
            action="oral.billing_reconcile",
            entity_type="oral_task",
            entity_id=task_id,
        )
        evidence = conn.execute(
            """
            SELECT id, sha256 FROM assets
            WHERE id = %s AND created_by_user_id = %s
            """,
            (request.evidence_asset_id, actor.id),
        ).fetchone()
        if evidence is None:
            raise OralError(
                "ORAL_BILLING_RECONCILE_CONFLICT",
                "口播账务状态与本次人工对账不一致。",
                status_code=409,
            )
        try:
            result = reconcile_oral_billing_by_evidence(
                conn,
                oral_task_id=task_id,
                reconciliation_operation_id=request.reconciliation_operation_id,
                provider_outcome=request.provider_outcome,
                provider_charge_state=request.provider_charge_state,
                resolution=request.resolution,
                reason=request.reason,
                evidence_asset_id=str(evidence["id"]),
                evidence_sha256=str(evidence["sha256"]),
            )
        except BillingInvariantError as exc:
            raise OralError(
                "ORAL_BILLING_RECONCILE_CONFLICT",
                "口播账务状态与本次人工对账不一致。",
                status_code=409,
            ) from exc
        write_audit(
            conn,
            actor=actor,
            action="oral.billing.reconcile",
            entity_type="oral_task",
            entity_id=task_id,
            metadata={
                "reconciliation_operation_id": request.reconciliation_operation_id,
                "provider_outcome": request.provider_outcome,
                "provider_charge_state": request.provider_charge_state,
                "resolution": request.resolution,
                "evidence_asset_id": str(evidence["id"]),
                "evidence_sha256": str(evidence["sha256"]),
                "reason": request.reason,
            },
            commit=False,
        )
    return {
        "task_id": result.task_id,
        "billing_round": result.billing_round,
        "transaction_type": result.transaction_type,
    }
