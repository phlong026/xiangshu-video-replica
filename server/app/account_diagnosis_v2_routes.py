"""账号诊断 V2 的任务及报告接口。"""

from __future__ import annotations

from typing import Annotated, Literal, cast

from fastapi import APIRouter, Header, HTTPException, Query, Response
from pydantic import AwareDatetime, Field, StringConstraints

from app.account_diagnosis_contract import (
    Count,
    DiagnosisEvidence,
    DiagnosisEvidenceId,
    DiagnosisId,
    DiagnosisModel,
    DiagnosisReportDocumentV2,
    DiagnosisStage,
)
from app.account_diagnosis_job import (
    DEFAULT_CONFIG_VERSION,
    DiagnosisTask,
    cancel_task,
    get_task,
    get_task_report,
    quote_task,
    submit_task,
)
from app.auth import AuthenticatedUser, Database
from app.db_portable import BusinessConnection

router = APIRouter(prefix="/api/account-diagnosis/v2", tags=["account-diagnosis"])

BusinessText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)
]
TaskStatus = Literal["QUEUED", "RUNNING", "SUCCEEDED", "PARTIAL", "FAILED", "CANCELED"]
TaskDisposition = Literal["created", "in_flight", "idempotent", "cached"]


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


class DiagnosisReportResponse(DiagnosisModel):
    taskId: str
    reportId: str
    snapshotVersion: Annotated[int, Field(ge=1, strict=True)]
    kind: Literal["basic", "final"]
    createdAt: AwareDatetime
    report: DiagnosisReportDocumentV2


class DiagnosisEvidenceResponse(DiagnosisModel):
    reportId: str
    snapshotVersion: Annotated[int, Field(ge=1, strict=True)]
    evidence: DiagnosisEvidence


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
    try:
        if snapshot.report.get("schemaVersion") != 2:
            raise ValueError("报告版本不可用")
        report = DiagnosisReportDocumentV2.model_validate(snapshot.report)
        if report.configVersion != snapshot.config_version:
            raise ValueError("报告配置版本与快照不一致")
        return DiagnosisReportResponse(
            taskId=snapshot.task_id,
            reportId=snapshot.report_id,
            snapshotVersion=snapshot.version,
            kind=snapshot.kind,
            createdAt=snapshot.created_at,
            report=report,
        )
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


@router.post("/tasks", status_code=202, responses={200: {"model": DiagnosisTaskSubmissionResponse}})
def submit_account_diagnosis_v2_task(
    payload: DiagnosisTaskRequest,
    user: AuthenticatedUser,
    conn: Database,
    response: Response,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
) -> DiagnosisTaskSubmissionResponse:
    profile = payload.profile.model_dump(exclude_none=True) if payload.profile is not None else None
    submission = submit_task(
        conn,
        actor_id=user.id,
        input_text=payload.input,
        platform=payload.platform,
        idempotency_key=idempotency_key,
        config_version=DEFAULT_CONFIG_VERSION,
        max_credits=payload.maxCredits,
        request_options={"profile": profile} if profile else None,
    )
    task = _task_response(submission.task)
    if submission.disposition == "cached" or (
        submission.disposition == "idempotent" and task.status not in ("QUEUED", "RUNNING")
    ):
        response.status_code = 200
    response.headers["Cache-Control"] = "no-store"
    return DiagnosisTaskSubmissionResponse(**task.model_dump(), disposition=submission.disposition)


@router.get("/tasks/{task_id}")
def get_account_diagnosis_v2_task(
    task_id: DiagnosisId, user: AuthenticatedUser, conn: Database, response: Response
) -> DiagnosisTaskResponse:
    response.headers["Cache-Control"] = "no-store"
    return _task_response(get_task(conn, actor_id=user.id, task_id=task_id))


@router.post("/tasks/{task_id}/cancel")
def cancel_account_diagnosis_v2_task(
    task_id: DiagnosisId, user: AuthenticatedUser, conn: Database, response: Response
) -> DiagnosisTaskResponse:
    response.headers["Cache-Control"] = "no-store"
    return _task_response(cancel_task(conn, actor_id=user.id, task_id=task_id))


@router.get("/reports/{report_id}")
def get_account_diagnosis_v2_report(
    report_id: DiagnosisId, user: AuthenticatedUser, conn: Database, response: Response
) -> DiagnosisReportResponse:
    response.headers["Cache-Control"] = "no-store"
    return _report_response(conn, actor_id=user.id, report_id=report_id)


@router.get("/reports/{report_id}/evidence/{evidence_id}")
def get_account_diagnosis_v2_evidence(
    report_id: DiagnosisId,
    evidence_id: DiagnosisEvidenceId,
    user: AuthenticatedUser,
    conn: Database,
    response: Response,
    snapshot_version: Annotated[int | None, Query(alias="snapshotVersion", ge=1)] = None,
) -> DiagnosisEvidenceResponse:
    # 授权基于服务返回的源快照；晚命中的公开链接也只能读取当前绑定版本。
    snapshot = _report_response(conn, actor_id=user.id, report_id=report_id)
    if snapshot_version is None or snapshot_version == snapshot.snapshotVersion:
        for evidence in snapshot.report.evidence:
            if evidence.evidenceId == evidence_id:
                response.headers["Cache-Control"] = "no-store"
                return DiagnosisEvidenceResponse(
                    reportId=snapshot.reportId,
                    snapshotVersion=snapshot.snapshotVersion,
                    evidence=evidence,
                )
    raise HTTPException(
        404,
        detail={"code": "ACCOUNT_DIAGNOSIS_EVIDENCE_NOT_FOUND", "message": "证据不存在。"},
    )
