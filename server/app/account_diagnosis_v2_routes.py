"""账号诊断 V2 的任务及报告接口。"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from contextlib import contextmanager
from typing import Annotated, Any, Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from app.account_diagnosis import SERVICE
from app.account_diagnosis_contract import (
    Count,
    DiagnosisEvidence,
    DiagnosisEvidenceId,
    DiagnosisId,
    DiagnosisModel,
    DiagnosisReportDocumentV2,
    DiagnosisStage,
    own_metric_evidence_refs,
    validate_report_document,
)
from app.account_diagnosis_creation import (
    ConfirmedTopicBrief,
    CreationDraftRequest,
    CreationDraftResponse,
    CreationSelection,
    ReadBinding,
    cancel_creation,
    confirm_topic_creation,
    get_creation_binding_reader,
    prepare_creation,
)
from app.account_diagnosis_creation_source import current_plan, current_topics
from app.account_diagnosis_entitlement import wallet_owner
from app.account_diagnosis_job import (
    DEFAULT_CONFIG_VERSION,
    PHASES,
    DiagnosisReportSnapshot,
    DiagnosisTask,
    cancel_task,
    get_task,
    get_task_report,
    prepare_authorized_peer_png,
    quote_task,
    submit_task,
)
from app.account_diagnosis_r10 import R10ActionPlan
from app.auth import (
    AuthenticatedUser,
    Database,
    ReadDatabase,
    ShortAuthUser,
    get_current_user,
    get_database,
)
from app.customer_fence import BusinessDbDep
from app.db_portable import BusinessConnection
from app.sub_account_permissions import enforce_sub_account_feature

BusinessText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)
]
TaskStatus = Literal["QUEUED", "RUNNING", "SUCCEEDED", "PARTIAL", "FAILED", "CANCELED"]
TaskDisposition = Literal["created", "in_flight", "idempotent", "cached"]


class DiagnosisErrorDetail(DiagnosisModel):
    code: str
    message: str


class DiagnosisBusinessErrorResponse(DiagnosisModel):
    detail: DiagnosisErrorDetail


class DiagnosisValidationIssue(BaseModel):
    # FastAPI 会按错误类型附带 input、ctx 等信息。
    model_config = ConfigDict(extra="allow")

    loc: list[str | int]
    msg: str
    type: str


class DiagnosisValidationErrorResponse(DiagnosisModel):
    detail: list[DiagnosisValidationIssue]


_INTERNAL_ERROR = {
    "description": "服务内部错误。",
    "content": {"text/plain": {"schema": {"type": "string"}}},
}
_INVALID_ARGUMENTS = {
    "model": DiagnosisValidationErrorResponse,
    "description": "请求参数校验失败。",
}
_TASK_NOT_FOUND = {
    "model": DiagnosisBusinessErrorResponse,
    "description": "任务不存在或不在访问范围（ACCOUNT_DIAGNOSIS_TASK_NOT_FOUND）。",
}
_REPORT_ERRORS: dict[int | str, dict[str, Any]] = {
    404: {
        "model": DiagnosisBusinessErrorResponse,
        "description": "报告不存在、未就绪或不在访问范围（ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND）。",
    },
    500: {
        **_INTERNAL_ERROR,
        "model": DiagnosisBusinessErrorResponse,
        "description": "报告版本或数据无效（ACCOUNT_DIAGNOSIS_INVALID_REPORT），或服务内部错误。",
    },
}
_EVIDENCE_ERRORS = {
    **_REPORT_ERRORS,
    404: {
        "model": DiagnosisBusinessErrorResponse,
        "description": "报告、证据或请求的快照版本不可读。",
    },
}
router = APIRouter(
    prefix="/api/account-diagnosis/v2",
    tags=["account-diagnosis"],
    responses={
        401: {
            "model": DiagnosisBusinessErrorResponse,
            "description": "会话缺失、无效或已失效。",
        },
        403: {
            "model": DiagnosisBusinessErrorResponse | DiagnosisErrorDetail,
            "description": "业务权限不足或请求未通过服务入口限制。",
        },
        422: _INVALID_ARGUMENTS,
        500: _INTERNAL_ERROR,
        503: {
            "model": DiagnosisBusinessErrorResponse | DiagnosisErrorDetail,
            "description": "数据库、会话服务或服务入口暂不可用。",
        },
    },
)


class DiagnosisBusinessProfile(DiagnosisModel):
    business: BusinessText | None = None
    serviceArea: BusinessText | None = None
    role: Literal["owner", "designer", "site_manager", "official"] | None = None
    contentGoal: Literal["consultation", "brand", "case_showcase"] | None = None


class DiagnosisTaskRequest(DiagnosisModel):
    input: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    platform: str = "douyin"
    profile: DiagnosisBusinessProfile | None = None
    maxCredits: Count


class DiagnosisQuoteResponse(DiagnosisModel):
    enabled: bool
    freeQuota: bool
    member: bool
    priceCredits: Count | None


class DiagnosisTaskStageResponse(DiagnosisModel):
    name: DiagnosisStage
    status: Literal["pending", "running", "succeeded", "skipped", "failed"]
    processed: Count
    target: Count | None
    startedAt: AwareDatetime | None
    completedAt: AwareDatetime | None
    errorCode: str | None
    retryable: bool


class DiagnosisTaskResponse(DiagnosisModel):
    taskId: str
    reportId: str
    reportAvailable: bool
    status: TaskStatus
    stages: list[DiagnosisTaskStageResponse]
    missingReasons: list[str]
    errorCode: str | None
    retryable: bool
    quotedCredits: Count
    billedCredits: Count
    isFree: bool
    configVersion: str
    createdAt: AwareDatetime
    completedAt: AwareDatetime | None


class DiagnosisTaskSubmissionResponse(DiagnosisTaskResponse):
    disposition: TaskDisposition


class DiagnosisTaskLookupResponse(DiagnosisModel):
    taskId: str
    reportId: str
    reportAvailable: bool
    status: TaskStatus


class _NoStoreLookupRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def no_store(request: Request) -> Response:
            try:
                response = await original(request)
            except HTTPException as exc:
                exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
                raise
            except RequestValidationError as exc:
                response = await request_validation_exception_handler(request, exc)
            response.headers["Cache-Control"] = "no-store"
            return response

        return no_store


_lookup_router = APIRouter(route_class=_NoStoreLookupRoute)


class DiagnosisReportResponse(DiagnosisModel):
    taskId: str
    reportId: str
    snapshotVersion: Annotated[int, Field(ge=1, strict=True)]
    kind: Literal["basic", "final"]
    createdAt: AwareDatetime
    report: DiagnosisReportDocumentV2
    actionPlan: R10ActionPlan | None = None


class DiagnosisEvidenceResponse(DiagnosisModel):
    reportId: str
    snapshotVersion: Annotated[int, Field(ge=1, strict=True)]
    evidence: DiagnosisEvidence
    ownPerformanceProvenanceVersion: Literal[1] | None = Field(
        default=None, description="该条证据参与的自身指标重算契约版本。"
    )


def _task_response(task: DiagnosisTask) -> DiagnosisTaskResponse:
    return DiagnosisTaskResponse(
        taskId=task.id,
        reportId=task.report_id,
        reportAvailable=task.report_available,
        status=task.status,
        stages=[
            DiagnosisTaskStageResponse(
                name=cast(DiagnosisStage, phase.name),
                status=phase.status,
                processed=phase.processed,
                target=phase.target,
                startedAt=phase.started_at,
                completedAt=phase.completed_at,
                errorCode=phase.error_code,
                retryable=phase.retryable,
            )
            for phase in task.phases
        ],
        missingReasons=list(task.missing_reasons),
        errorCode=task.error_code,
        retryable=task.retryable,
        quotedCredits=task.quoted_credits,
        billedCredits=task.billed_credits,
        isFree=task.is_free,
        configVersion=task.config_version,
        createdAt=task.created_at,
        completedAt=task.completed_at,
    )


def _report_response(
    conn: BusinessConnection, *, actor_id: str, report_id: str
) -> DiagnosisReportResponse:
    snapshot = get_task_report(conn, actor_id=actor_id, report_id=report_id)
    report = _snapshot_document(snapshot)

    plan = current_plan(conn, actor_id, snapshot)
    if plan is not None:
        from app.account_diagnosis_r10_publication import _module

        document = report.model_dump(mode="json")
        document["modules"]["actionCards"] = _module(plan).model_dump(mode="json")
        document["modules"]["topics"] = current_topics(conn, snapshot, report, plan).model_dump(
            mode="json"
        )
        if plan.status != "available" and report.completeness == "complete":
            document["completeness"] = "partial"
            document["missingReasons"] = plan.missingReasons
        report = validate_report_document(document)
    elif snapshot.kind == "final":
        # 无法恢复同版私有计划时不把旧的行动参考当成当前授权。
        row = conn.execute(
            "SELECT checkpoint->'r10' FROM account_diagnosis_job_phases "
            "WHERE task_id=%s AND position=%s",
            (snapshot.source_task_id, PHASES.index("action_plan")),
        ).fetchone()
        if row and row[0] is not None:
            document = report.model_dump(mode="json")
            section = document["modules"]["actionCards"]
            for card in section["data"] or []:
                card["referenceEvidenceRefs"] = []
            if section["data"]:
                section["status"] = "partial"
                section["missingReasons"] = list(
                    dict.fromkeys(
                        (*section["missingReasons"], "R10_REFERENCE_AUTHORIZATION_UNVERIFIED")
                    )
                )
                if report.completeness == "complete":
                    document["completeness"] = "partial"
                    document["missingReasons"] = section["missingReasons"]
            report = validate_report_document(document)
    return DiagnosisReportResponse(
        taskId=snapshot.task_id,
        reportId=snapshot.report_id,
        snapshotVersion=snapshot.version,
        kind=snapshot.kind,
        createdAt=snapshot.created_at,
        report=report,
        actionPlan=plan,
    )


def _snapshot_document(snapshot: DiagnosisReportSnapshot) -> DiagnosisReportDocumentV2:
    try:
        report = validate_report_document(snapshot.report)
        if report.configVersion != snapshot.config_version:
            raise ValueError("报告配置版本与快照不一致")
        return report
    except ValueError as exc:
        raise HTTPException(
            500,
            detail={
                "code": "ACCOUNT_DIAGNOSIS_INVALID_REPORT",
                "message": "诊断报告暂不可用。",
            },
        ) from exc


@router.get("/quote")
def get_account_diagnosis_v2_quote(
    user: AuthenticatedUser, conn: Database, response: Response
) -> DiagnosisQuoteResponse:
    quote = quote_task(conn, actor_id=user.id)
    response.headers["Cache-Control"] = "no-store"
    return DiagnosisQuoteResponse(
        enabled=quote.enabled,
        freeQuota=quote.free_quota,
        member=quote.member,
        priceCredits=quote.price_credits,
    )


@router.post(
    "/tasks",
    status_code=202,
    responses={
        200: {"model": DiagnosisTaskSubmissionResponse},
        402: {"model": DiagnosisBusinessErrorResponse, "description": "付费资格或可用积分不足。"},
        404: _TASK_NOT_FOUND,
        409: {
            "model": DiagnosisBusinessErrorResponse,
            "description": "已有任务进行中、幂等键已用于其他诊断或报价变动。",
        },
        422: {
            "model": DiagnosisValidationErrorResponse | DiagnosisBusinessErrorResponse,
            "description": "请求参数校验失败，或账号链接、平台、报价或幂等键不满足业务规则。",
        },
        429: {
            "model": DiagnosisBusinessErrorResponse,
            "description": "达到同一目标账号的当日诊断上限（ACCOUNT_DIAGNOSIS_DAILY_LIMIT）。",
        },
        503: {
            "model": DiagnosisBusinessErrorResponse | DiagnosisErrorDetail,
            "description": "V2 已关闭、报价未配置、会话服务或服务入口暂不可用。",
        },
    },
)
def submit_account_diagnosis_v2_task(
    payload: DiagnosisTaskRequest,
    user: AuthenticatedUser,
    conn: Database,
    response: Response,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
) -> DiagnosisTaskSubmissionResponse:
    profile = (
        payload.profile.model_dump(exclude_unset=True) if payload.profile is not None else None
    )
    legacy_profile = payload.profile.model_dump(exclude_none=True) if payload.profile else None
    submission = submit_task(
        conn,
        actor_id=user.id,
        input_text=payload.input,
        platform=payload.platform,
        idempotency_key=idempotency_key,
        config_version=DEFAULT_CONFIG_VERSION,
        max_credits=payload.maxCredits,
        request_options={"profile": profile} if profile else None,
        legacy_request_options={"profile": legacy_profile} if legacy_profile else {},
    )
    task = _task_response(submission.task)
    if submission.disposition == "cached" or (
        submission.disposition == "idempotent" and task.status not in ("QUEUED", "RUNNING")
    ):
        response.status_code = 200
    response.headers["Cache-Control"] = "no-store"
    return DiagnosisTaskSubmissionResponse(**task.model_dump(), disposition=submission.disposition)


@_lookup_router.get(
    "/task-lookup",
    responses={
        404: _TASK_NOT_FOUND,
        422: {
            "model": DiagnosisValidationErrorResponse | DiagnosisBusinessErrorResponse,
            "description": "请求头缺失、格式无效或请求标识为空。",
        },
    },
)
def lookup_account_diagnosis_v2_task(
    user: AuthenticatedUser,
    conn: Database,
    response: Response,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
) -> DiagnosisTaskLookupResponse:
    response.headers["Cache-Control"] = "no-store"
    key = idempotency_key.strip()
    if not key:
        raise HTTPException(
            422,
            detail={
                "code": "ACCOUNT_DIAGNOSIS_INVALID_IDEMPOTENCY_KEY",
                "message": "请求标识不有效。",
            },
        )
    enforce_sub_account_feature(conn, actor_id=user.id, service=SERVICE)
    owner = wallet_owner(conn, user.id)
    row = conn.execute(
        "SELECT task_id FROM account_diagnosis_job_requests "
        "WHERE wallet_owner_id=%s AND actor_id=%s AND request_key=%s",
        (owner, user.id, key),
    ).fetchone()
    if row is None:
        raise HTTPException(
            404,
            detail={"code": "ACCOUNT_DIAGNOSIS_TASK_NOT_FOUND", "message": "任务不存在。"},
        )
    task = get_task(conn, actor_id=user.id, task_id=str(row[0]))
    return DiagnosisTaskLookupResponse(
        taskId=task.id,
        reportId=task.report_id,
        reportAvailable=task.report_available,
        status=task.status,
    )


router.include_router(_lookup_router)


@router.get("/tasks/{task_id}", responses={404: _TASK_NOT_FOUND})
def get_account_diagnosis_v2_task(
    task_id: DiagnosisId, user: AuthenticatedUser, conn: Database, response: Response
) -> DiagnosisTaskResponse:
    response.headers["Cache-Control"] = "no-store"
    return _task_response(get_task(conn, actor_id=user.id, task_id=task_id))


@router.post("/tasks/{task_id}/cancel", responses={404: _TASK_NOT_FOUND})
def cancel_account_diagnosis_v2_task(
    task_id: DiagnosisId, user: AuthenticatedUser, conn: Database, response: Response
) -> DiagnosisTaskResponse:
    response.headers["Cache-Control"] = "no-store"
    return _task_response(cancel_task(conn, actor_id=user.id, task_id=task_id))


@router.get("/reports/{report_id}", responses=_REPORT_ERRORS)
def get_account_diagnosis_v2_report(
    report_id: DiagnosisId, user: ShortAuthUser, conn: ReadDatabase, response: Response
) -> DiagnosisReportResponse:
    response.headers["Cache-Control"] = "no-store"
    return _report_response(conn, actor_id=user.id, report_id=report_id)


_CREATION_ERRORS: dict[int | str, dict[str, Any]] = {
    404: {"model": DiagnosisBusinessErrorResponse, "description": "同版来源或确认回执不可用。"},
    409: {"model": DiagnosisBusinessErrorResponse, "description": "确认状态或授权版本已变化。"},
}
CreationReader = Annotated[ReadBinding, Depends(get_creation_binding_reader)]


@router.post("/creation-drafts", responses=_CREATION_ERRORS)
def prepare_diagnosis_creation(
    payload: CreationDraftRequest,
    db: BusinessDbDep,
    response: Response,
    read_binding: CreationReader,
) -> CreationDraftResponse:
    response.headers["Cache-Control"] = "no-store"
    selection = CreationSelection.model_validate(payload.model_dump(exclude={"draftId"}))
    with db.write() as (conn, actor):
        return prepare_creation(
            conn,
            actor=actor,
            selection=selection,
            draft_id=payload.draftId,
            read_binding=read_binding,
        )


@router.delete("/creation-drafts/{draft_id}", responses=_CREATION_ERRORS)
def cancel_diagnosis_creation(
    draft_id: UUID,
    db: BusinessDbDep,
    response: Response,
) -> dict[str, Literal[True]]:
    with db.write() as (conn, actor):
        cancel_creation(conn, actor=actor, draft_id=draft_id)
    response.headers["Cache-Control"] = "no-store"
    return {"canceled": True}


@router.post("/creation-drafts/{draft_id}/confirm-topic", responses=_CREATION_ERRORS)
def confirm_diagnosis_topic(
    draft_id: UUID,
    db: BusinessDbDep,
    response: Response,
    read_binding: CreationReader,
) -> ConfirmedTopicBrief:
    response.headers["Cache-Control"] = "no-store"
    with db.write() as (conn, actor):
        return confirm_topic_creation(
            conn, actor=actor, draft_id=draft_id, read_binding=read_binding
        )


def _evidence_not_found() -> HTTPException:
    return HTTPException(
        404,
        detail={"code": "ACCOUNT_DIAGNOSIS_EVIDENCE_NOT_FOUND", "message": "证据不存在。"},
    )


def _authorized_evidence(
    conn: BusinessConnection,
    *,
    actor_id: str,
    report_id: str,
    evidence_id: str,
    snapshot_version: int | None,
) -> tuple[DiagnosisReportSnapshot, DiagnosisReportDocumentV2, DiagnosisEvidence]:
    snapshot = get_task_report(conn, actor_id=actor_id, report_id=report_id)
    if snapshot_version is not None and snapshot_version != snapshot.version:
        raise _evidence_not_found()
    report = _snapshot_document(snapshot)
    for evidence in report.evidence:
        if evidence.evidenceId == evidence_id:
            return snapshot, report, evidence
    raise _evidence_not_found()


@router.get("/reports/{report_id}/evidence/{evidence_id}", responses=_EVIDENCE_ERRORS)
def get_account_diagnosis_v2_evidence(
    report_id: DiagnosisId,
    evidence_id: DiagnosisEvidenceId,
    user: AuthenticatedUser,
    conn: Database,
    response: Response,
    snapshot_version: Annotated[int | None, Query(alias="snapshotVersion", ge=1)] = None,
) -> DiagnosisEvidenceResponse:
    snapshot, report, evidence = _authorized_evidence(
        conn,
        actor_id=user.id,
        report_id=report_id,
        evidence_id=evidence_id,
        snapshot_version=snapshot_version,
    )
    proof = report.ownPerformanceProvenance
    response.headers["Cache-Control"] = "no-store"
    return DiagnosisEvidenceResponse(
        reportId=snapshot.report_id,
        snapshotVersion=snapshot.version,
        evidence=evidence,
        ownPerformanceProvenanceVersion=(
            proof.version
            if proof is not None and evidence_id in own_metric_evidence_refs(proof)
            else None
        ),
    )


@router.get(
    "/reports/{report_id}/evidence/{evidence_id}/png",
    response_class=Response,
    responses={
        **_EVIDENCE_ERRORS,
        200: {"content": {"image/png": {"schema": {"type": "string", "format": "binary"}}}},
    },
)
def get_account_diagnosis_v2_evidence_png(
    report_id: DiagnosisId,
    evidence_id: DiagnosisEvidenceId,
    request: Request,
    snapshot_version: Annotated[int | None, Query(alias="snapshotVersion", ge=1)] = None,
    dev_user_id: Annotated[str | None, Header(alias="X-Dev-User-Id")] = None,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
) -> Response:
    # 先提交鉴权和会话续期，磁盘读取及解码期间不占会话行锁。
    with contextmanager(get_database)() as conn:
        user = get_current_user(request, conn, dev_user_id, authorization)
        snapshot, _, evidence = _authorized_evidence(
            conn,
            actor_id=user.id,
            report_id=report_id,
            evidence_id=evidence_id,
            snapshot_version=snapshot_version,
        )
        if evidence.peerProvenance is None or not evidence.peerProvenance.hasSnapshotPng:
            raise _evidence_not_found()
        read_png = prepare_authorized_peer_png(
            conn, actor_id=user.id, snapshot=snapshot, evidence_id=evidence.evidenceId
        )
        if read_png is None:
            raise _evidence_not_found()

    png = read_png()
    if png is None:
        raise _evidence_not_found()
    return Response(png, media_type="image/png", headers={"Cache-Control": "no-store"})
