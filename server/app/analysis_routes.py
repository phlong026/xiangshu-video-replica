from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, cast
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.account_diagnosis_creation import (
    CreationBinding,
    CreationSelection,
    ReadBinding,
    confirm_creation,
    get_creation_binding_reader,
)
from app.analysis import (
    ANALYSIS_KIND,
    APILIO_ANALYSIS_MODEL,
    APILIO_DEFAULT_BASE_URL,
    APILIO_REPLICA_PROMPT_FALLBACK_MODELS,
    APILIO_REPLICA_PROMPT_MODEL,
    NETWORK_FAILURE_PHASE,
    SHOT_CARD_KIND,
    SOURCE_REVIEW_TIMEOUT_SECONDS,
    AnalysisProviderFailed,
    AnalysisResult,
    ApilioChatTransport,
    ApilioGemini,
    FakeGemini,
    VideoAnalysisProvider,
    VideoCallBudget,
    analysis_task_context,
    analyze_video,
    create_analysis_version,
    create_or_recover_analysis_version,
    create_shot_card_version,
    enqueue_analysis_task,
    find_analysis_version_for_asset,
    find_latest_analysis_task,
    get_version,
    parse_analysis_fallback_models,
    validate_shot_cards,
)
from app.async_compat import reject_legacy_sync_operation
from app.auth import CurrentUser, Database, ReadDatabase, Role, ShortAuthUser
from app.customer_fence import BusinessDbDep
from app.db_pg import is_customer_production
from app.db_portable import BusinessConnection, BusinessRow
from app.h3_prompts import GenerationContext
from app.media import (
    DURATION_ROUNDING_TOLERANCE_SECONDS,
    MAX_DURATION_SECONDS,
    MAX_UPLOAD_BYTES,
    is_reference_video_asset,
)
from app.media_routes import get_media_storage
from app.ops_metrics import get_or_create_request_id
from app.permissions import (
    remap_security_denial,
    require_asset_access,
    require_not_auditor,
    require_project_access,
    write_audit,
)
from app.prompt_context import attach_context_media
from app.settings import SettingsRepository, SettingsUnavailableError
from app.source_frames import (
    FFmpegSceneBoundaryDetector,
    SceneBoundaryDetectionFailed,
    SourceFrameExtractorUnavailable,
    current_project_reference_asset_id,
    latest_version,
    require_source_video_access,
)
from app.storage import (
    StorageAdapter,
    StorageBackendUnavailable,
    UploadedObjectSizeMismatch,
    read_uploaded_object,
    require_storage_match,
    storage_object_ref_from_uri,
)
from app.storyboard_consistency import StoryboardConsistencyError
from app.sub_account_permissions import enforce_sub_account_feature
from app.task_lease import recover_analysis_interrupted

router = APIRouter(prefix="/api", tags=["analysis"])
logger = logging.getLogger(__name__)
_DIAGNOSIS_CONFIRMATION_PREFIX = "diagnosis-creation:"

# Must track the upload precheck: a video that passed upload at 15.05s has to stay
# analysable instead of being rejected as an invalid request.
MAX_ANALYSIS_DURATION_SECONDS = MAX_DURATION_SECONDS + DURATION_ROUNDING_TOLERANCE_SECONDS
ANALYSIS_TASK_LEASE_MINUTES = 10
# 拆解任务调用预算（方案 T4/T6）：租约 10 分钟 − 预处理与落库缓冲。预算在
# 发起每个 provider 请求前校验，重试、换道、token 回退都被同一截止线约束；
# 初稿/格式修复须给独立源片复核保留时间和一次请求机会。
ANALYSIS_CALL_BUDGET_SECONDS = ANALYSIS_TASK_LEASE_MINUTES * 60 - 90


def analysis_call_budget() -> VideoCallBudget:
    """主拆解链路每次任务尝试的调用预算；由任务工厂在领取租约后注入。

    截止线在工厂构造时定格为绝对单调时钟（租约预算 − 缓冲）：构造到实际
    调用之间的预处理耗时（ffprobe/场景检测/签名）被自然计入预算。
    """
    return VideoCallBudget(
        attempt_deadline=time.monotonic() + ANALYSIS_CALL_BUDGET_SECONDS,
        source_review_timeout_seconds=SOURCE_REVIEW_TIMEOUT_SECONDS,
    )


def get_video_analysis_provider(
    conn: Database,
    *,
    transport: ApilioChatTransport | None = None,
    video_call_budget: VideoCallBudget | None = None,
    lane: str = "analysis",
) -> VideoAnalysisProvider:
    """构建视频分析 provider。

    ``transport`` 供长视频任务族注入更长的调用超时（180 秒源片单次调用可到
    十分钟以上）；拆解链路不传，维持 240 秒默认。``video_call_budget`` 启用
    截止预算与有界重试，仅视频任务工厂传入；提示词优化器等文本入口不传，
    保持一次请求、按既有语义换道的历史行为（方案 T14）。

    ``lane`` 决定模型路由（决策 D9 按链路分工，Phase 0 分段实测驱动）：
    ``analysis``（分镜主链路，默认）走 analysis_model 设置、出厂
    gemini-3.8-flash；``replica_prompt``（长视频一段式）走可选设置键
    replica_prompt_model / replica_prompt_model_fallbacks、出厂
    gemini-4-carbon——长视频无分段需求，4-carbon 的速度与零断连优势真实。
    """
    has_saved_apilio_config = (
        conn.execute(
            "SELECT 1 FROM provider_settings WHERE provider = %s",
            ("apilio",),
        ).fetchone()
        is not None
    )
    try:
        config = SettingsRepository(conn).load_provider_config("apilio")
    except SettingsUnavailableError as exc:
        if has_saved_apilio_config:
            raise HTTPException(
                status_code=503,
                detail={"code": "APILIO_SETTINGS_UNAVAILABLE"},
            ) from exc
        if is_customer_production():
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "ANALYSIS_PROVIDER_SETTINGS_REQUIRED",
                    "message": "客户生产环境必须配置可用的视频分析服务。",
                },
            ) from exc
        return FakeGemini()
    api_key = config.get("analysis_api_key") or config.get("api_key")
    if not api_key:
        if is_customer_production():
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "ANALYSIS_PROVIDER_SETTINGS_REQUIRED",
                    "message": "客户生产环境必须配置可用的视频分析服务。",
                },
            )
        return FakeGemini()
    if lane == "replica_prompt":
        model = (config.get("replica_prompt_model") or "").strip() or APILIO_REPLICA_PROMPT_MODEL
        raw_replica_fallbacks = (config.get("replica_prompt_model_fallbacks") or "").strip()
        fallback_models = (
            parse_analysis_fallback_models(raw_replica_fallbacks)
            if raw_replica_fallbacks
            else APILIO_REPLICA_PROMPT_FALLBACK_MODELS
        )
    else:
        model = (config.get("analysis_model") or "").strip() or APILIO_ANALYSIS_MODEL
        fallback_models = parse_analysis_fallback_models(config.get("analysis_model_fallbacks"))
    return ApilioGemini(
        api_key=api_key,
        # The desktop settings page does not expose a custom Apilio endpoint.
        # Keeping the origin fixed prevents an imported legacy base_url from
        # receiving the configured bearer token.
        base_url=APILIO_DEFAULT_BASE_URL,
        # The model name, unlike the endpoint, decides nothing about *who*
        # receives the token, so it is safe to configure.  It needs to be:
        # upstream retires preview models without notice and every analysis
        # then fails with HTTP 400 until a new build ships.
        model=model,
        # 主模型限流/下线时自动换道；出厂名单见各链路常量，设置项可整组覆盖。
        fallback_models=fallback_models,
        transport=transport,
        video_call_budget=video_call_budget,
    )


def signed_video_url_for_provider(
    storage: StorageAdapter,
    *,
    asset_uri: str,
    expires_in: timedelta = timedelta(minutes=15),
) -> str:
    try:
        reference = storage_object_ref_from_uri(asset_uri)
        require_storage_match(storage, reference)
        intent = storage.create_download_intent(
            reference.key,
            expires_in=expires_in,
            can_read=True,
        )
    except (StorageBackendUnavailable, ValueError) as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": "ANALYSIS_VIDEO_URL_UNAVAILABLE"},
        ) from exc
    if not intent.url.startswith("https://"):
        raise HTTPException(
            status_code=503,
            detail={
                "code": "ANALYSIS_VIDEO_URL_UNAVAILABLE",
                "message": (
                    "当前视频分析模型只能读取 HTTPS 视频；本地存储无法用于真实视频拆解。"
                    "请在设置中切换至腾讯云 COS 后重新上传。"
                ),
            },
        )
    return intent.url


class CreateAnalysisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asset_id: str = Field(min_length=1)
    # Reference videos are capped at 15s plus the upload rounding tolerance;
    # keep the analysis time axis bounded by the same contract.
    duration_seconds: float | None = Field(default=None, gt=0, le=MAX_ANALYSIS_DURATION_SECONDS)
    reuse_existing: bool = True
    generation_context: GenerationContext | None = None


class UpdateShotCardsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    shots: list[dict[str, Any]] = Field(min_length=1)


class VersionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    project_id: str
    asset_id: str | None
    kind: str
    version_number: int
    payload: dict[str, Any]
    created_by_user_id: str | None
    created_at: str


class AnalysisTaskResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    project_id: str
    asset_id: str
    status: str
    attempt: int
    result_version_id: str | None
    error_code: str | None
    error_message: str | None
    failure_phase: str | None
    retryable: bool
    # 入队时发起的 API 请求编号（P1-4）：失败卡片展示「任务编号 + 问题编号」，
    # 客服不必先反查日志。存量任务与未带请求头的调用为 null。
    request_id: str | None
    created_at: str
    updated_at: str
    started_at: str | None
    completed_at: str | None


@dataclass(frozen=True)
class AnalysisTaskLease:
    id: str
    project_id: str
    asset_id: str
    created_by_user_id: str
    duration_seconds: float
    worker_id: str
    attempt: int = 1
    request_id: str | None = None


@dataclass(frozen=True)
class AnalysisTaskWork:
    lease: AnalysisTaskLease
    provider: VideoAnalysisProvider
    video_uri: str
    asset_uri: str
    generation_context: dict[str, Any] | None = None
    generation_media: list[dict[str, Any]] | None = None
    storage: StorageAdapter | None = None
    source_size_bytes: int | None = None


def require_async_analysis_route(project_id: str) -> None:
    reject_legacy_sync_operation(
        replacement=f"/api/projects/{project_id}/analysis-tasks",
    )


@router.post(
    "/projects/{project_id}/analysis",
    response_model=VersionResponse,
    dependencies=[Depends(require_async_analysis_route)],
)
def create_project_analysis(
    project_id: str,
    request: CreateAnalysisRequest,
    db: BusinessDbDep,
) -> VersionResponse:
    with db.write() as (conn, actor):
        require_not_auditor(
            conn,
            actor=actor,
            action="analysis.create",
            entity_type="project",
            entity_id=project_id,
        )
        require_project_access(conn, actor=actor, project_id=project_id, action="analysis.create")
        asset = require_asset_access(
            conn,
            actor=actor,
            asset_id=request.asset_id,
            action="analysis.create",
        )
        if str(asset["project_id"]) != project_id:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "ASSET_PROJECT_MISMATCH",
                    "message": "Asset does not belong to the requested project.",
                },
            )
        if not is_reference_video_asset(asset):
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "ANALYSIS_ASSET_NOT_REFERENCE_VIDEO",
                    "message": "Analysis requires a reference video asset.",
                },
            )
        if not str(asset["sha256"]) or int(asset["size_bytes"]) <= 0:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "REFERENCE_VIDEO_NOT_READY",
                    "message": "Reference video upload is not ready for analysis.",
                },
            )

        should_reuse = request.duration_seconds is None or request.reuse_existing
        if should_reuse:
            existing = find_analysis_version_for_asset(
                conn,
                project_id=project_id,
                asset_id=request.asset_id,
            )
            if existing is not None:
                write_audit(
                    conn,
                    actor=actor,
                    action="analysis.recover_existing",
                    entity_type="version",
                    entity_id=str(existing["id"]),
                    metadata={"project_id": project_id, "asset_id": request.asset_id},
                )
                return version_response(existing)

        provider = get_video_analysis_provider(conn)
        video_uri = str(asset["storage_uri"])
        if provider.requires_https_video_url:
            video_uri = signed_video_url_for_provider(
                get_media_storage(conn),
                asset_uri=video_uri,
            )
        metadata_row = conn.execute(
            "SELECT metadata_json FROM assets WHERE id = %s", (request.asset_id,)
        ).fetchone()
        measured_duration: float | None = None
        if metadata_row is not None:
            metadata = json.loads(str(metadata_row["metadata_json"]))
            stored_duration = metadata.get("duration_seconds")
            if isinstance(stored_duration, int | float):
                measured_duration = float(stored_duration)
        if measured_duration is None:
            measured_duration = request.duration_seconds
        if measured_duration is None:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "ANALYSIS_DURATION_UNAVAILABLE",
                    "message": "Reference video duration is unavailable; upload it again.",
                },
            )
        if (
            request.duration_seconds is not None
            and abs(measured_duration - request.duration_seconds) > 1.0
        ):
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "ANALYSIS_DURATION_MISMATCH",
                    "message": "Requested duration does not match the reference video.",
                },
            )
        try:
            result = analyze_video(
                video_uri=video_uri,
                video_duration_seconds=measured_duration,
                provider=provider,
            )
        except AnalysisProviderFailed as exc:
            raise analysis_provider_error(exc) from exc
        if should_reuse:
            row, created = create_or_recover_analysis_version(
                conn,
                project_id=project_id,
                asset_id=request.asset_id,
                asset_uri=str(asset["storage_uri"]),
                created_by_user_id=actor.id,
                result=result,
            )
        else:
            row = create_analysis_version(
                conn,
                project_id=project_id,
                asset_id=request.asset_id,
                asset_uri=str(asset["storage_uri"]),
                created_by_user_id=actor.id,
                result=result,
            )
            created = True
        write_audit(
            conn,
            actor=actor,
            action="analysis.create" if created else "analysis.recover_existing",
            entity_type="version",
            entity_id=str(row["id"]),
            metadata={"project_id": project_id, "asset_id": request.asset_id},
        )
        return version_response(row)


@router.post(
    "/projects/{project_id}/analysis-tasks",
    response_model=AnalysisTaskResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def create_project_analysis_task(
    project_id: str,
    request: CreateAnalysisRequest,
    db: BusinessDbDep,
    http_request: Request,
    read_creation_binding: Annotated[
        ReadBinding, Depends(get_creation_binding_reader)
    ] = get_creation_binding_reader(),
) -> AnalysisTaskResponse:
    """Validate quickly and persist work for the generation worker.

    No provider or storage-network call is allowed in this request.  Customer
    session fencing therefore protects only the enqueue commit and can never
    block the heartbeat for the lifetime of a model request.

    The request id (P0-1 correlation key) is stamped onto the task row so the
    desktop failure card can show both numbers without a log lookup (P1-4).
    """
    request_id = get_or_create_request_id(http_request)
    confirmation_key = http_request.headers.get("Idempotency-Key", "")
    with db.write() as (conn, actor):
        if not confirmation_key.startswith(_DIAGNOSIS_CONFIRMATION_PREFIX):
            return _accept_project_analysis(conn, actor, project_id, request, request_id)
        try:
            draft_id = UUID(confirmation_key.removeprefix(_DIAGNOSIS_CONFIRMATION_PREFIX))
        except ValueError as exc:
            raise HTTPException(
                422,
                detail={
                    "code": "DIAGNOSIS_CREATION_INVALID_DRAFT",
                    "message": "创作草稿编号无效，请返回诊断报告。",
                },
            ) from exc

        def read_reference(
            db_conn: BusinessConnection, requester: CurrentUser, selection: CreationSelection
        ) -> CreationBinding | None:
            binding = read_creation_binding(db_conn, requester, selection)
            if binding is None or selection.kind != "reference" or binding.reference is None:
                return None
            ref = binding.reference
            if (ref.projectId, ref.assetId) != (project_id, request.asset_id):
                return None
            asset = require_asset_access(
                db_conn, actor=requester, asset_id=ref.assetId, action="analysis.task.create"
            )
            if str(asset["project_id"]) != project_id:
                return None
            # 重放也要检查当前拆解权限；回执不能延续已撤销的授权。
            enforce_sub_account_feature(db_conn, actor_id=requester.id, service="analysis")
            return binding

        def accept(
            db_conn: BusinessConnection,
            requester: CurrentUser,
            _selection: CreationSelection,
            _binding: CreationBinding,
        ) -> str:
            return _accept_project_analysis(
                db_conn, requester, project_id, request, request_id, diagnosis_creation=True
            ).id

        task_id, _, _ = confirm_creation(
            conn,
            actor=actor,
            draft_id=draft_id,
            read_binding=read_reference,
            accept=accept,
        )
        return analysis_task_response(load_analysis_task(conn, task_id))


def _accept_project_analysis(
    conn: BusinessConnection,
    actor: CurrentUser,
    project_id: str,
    request: CreateAnalysisRequest,
    request_id: str,
    *,
    diagnosis_creation: bool = False,
) -> AnalysisTaskResponse:
    asset, measured_duration = validate_analysis_enqueue(
        conn,
        actor=actor,
        project_id=project_id,
        request=request,
    )
    if request.reuse_existing:
        existing = find_latest_analysis_task(
            conn, project_id=project_id, asset_id=request.asset_id, for_update=diagnosis_creation
        )
        if existing is not None and (
            not diagnosis_creation or _diagnosis_analysis_usable(existing)
        ):
            return analysis_task_response(existing)
    provider = get_video_analysis_provider(conn)
    if provider.requires_https_video_url and str(asset["storage_uri"]).startswith("local://"):
        raise HTTPException(
            503,
            detail={
                "code": "ANALYSIS_VIDEO_URL_UNAVAILABLE",
                "message": "当前视频位于本地，云端分析无法读取。请配置云端素材存储后重新上传。",
            },
        )
    row, created = enqueue_analysis_task(
        conn,
        project_id=project_id,
        asset_id=request.asset_id,
        created_by_user_id=actor.id,
        duration_seconds=measured_duration,
        request_id=request_id,
    )
    if diagnosis_creation and not created:
        # 另一份草稿并发受理时，也要等该任务的终态更新事务结束再保存回执。
        row = load_analysis_task(conn, str(row["id"]), for_update=True)
        if not _diagnosis_analysis_usable(row):
            raise HTTPException(
                409,
                detail={
                    "code": "DIAGNOSIS_ANALYSIS_RETRY",
                    "message": "拆解任务状态已变化，请重新确认。",
                },
            )
    if created:
        write_audit(
            conn,
            actor=actor,
            action="analysis.task_enqueued",
            entity_type="analysis_task",
            entity_id=str(row["id"]),
            metadata={
                "project_id": project_id,
                "asset_id": request.asset_id,
                "asset_sha256": str(asset["sha256"]),
                "request_id": request_id,
            },
            commit=False,
        )
    return analysis_task_response(row)


def _diagnosis_analysis_usable(row: BusinessRow) -> bool:
    return row["status"] in ("PENDING", "RUNNING") or (
        row["status"] == "SUCCEEDED" and row["result_version_id"] is not None
    )


@router.get("/analysis-tasks/{task_id}", response_model=AnalysisTaskResponse)
def read_analysis_task(
    task_id: str,
    conn: ReadDatabase,
    actor: ShortAuthUser,
) -> AnalysisTaskResponse:
    row = load_analysis_task(conn, task_id)
    try:
        require_project_access(
            conn,
            actor=actor,
            project_id=str(row["project_id"]),
            action="analysis.task.read",
        )
    except HTTPException as exc:
        if exc.status_code == 404:
            raise remap_security_denial(
                exc,
                status_code=404,
                detail={"code": "ANALYSIS_TASK_NOT_FOUND"},
            ) from exc
        raise
    return analysis_task_response(row)


@router.post("/analysis-tasks/{task_id}/cancel", response_model=AnalysisTaskResponse)
def cancel_project_analysis_task(
    task_id: str,
    db: BusinessDbDep,
) -> AnalysisTaskResponse:
    with db.write() as (conn, actor):
        row = cancel_analysis_task(conn, task_id=task_id, actor=actor)
        return analysis_task_response(row)


@router.get("/analysis/{analysis_id}", response_model=VersionResponse)
def read_analysis(
    analysis_id: str,
    conn: ReadDatabase,
    actor: ShortAuthUser,
) -> VersionResponse:
    row = load_analysis_version(conn, analysis_id)
    try:
        require_project_access(
            conn,
            actor=actor,
            project_id=str(row["project_id"]),
            action="analysis.read",
        )
    except HTTPException as exc:
        if exc.status_code == 404:
            raise remap_security_denial(
                exc,
                status_code=404,
                detail={
                    "code": "ANALYSIS_NOT_FOUND",
                    "message": "Analysis version does not exist.",
                },
            ) from exc
        raise
    return version_response(row)


@router.get("/projects/{project_id}/analysis/latest", response_model=VersionResponse)
def read_latest_project_analysis(
    project_id: str,
    conn: ReadDatabase,
    actor: ShortAuthUser,
) -> VersionResponse:
    require_project_access(conn, actor=actor, project_id=project_id, action="analysis.read")
    asset_id = current_project_reference_asset_id(conn, project_id)
    if asset_id is not None:
        require_source_video_access(conn, actor, project_id, asset_id)
    row = latest_version(conn, project_id, ANALYSIS_KIND, asset_id=asset_id)
    if row is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "ANALYSIS_NOT_FOUND", "message": "Project has no analysis version."},
        )
    return version_response(row)


@router.get("/projects/{project_id}/analysis/versions")
def list_project_analysis_versions(
    project_id: str,
    conn: ReadDatabase,
    actor: ShortAuthUser,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> dict[str, object]:
    """拆解历史：本项目全部拆解版本（新→旧），供复刻页「拆解历史」弹窗。

    只回轻量元数据（版本号/时间/来源资产），不回 payload_json——单个拆解
    结果可能数百 KB，列表用不到；逐条载入走既有 GET /analysis/{id}。
    """
    require_project_access(conn, actor=actor, project_id=project_id, action="analysis.read")
    rows = conn.execute(
        """
        SELECT id, version_number, asset_id, created_at
        FROM versions
        WHERE project_id = %s AND kind = %s
        ORDER BY version_number DESC
        LIMIT %s
        """,
        (project_id, ANALYSIS_KIND, limit),
    ).fetchall()
    items = [
        {
            "id": str(row["id"]),
            "version_number": int(row["version_number"]),
            "asset_id": str(row["asset_id"]),
            "created_at": row["created_at"].isoformat()
            if hasattr(row["created_at"], "isoformat")
            else str(row["created_at"]),
        }
        for row in rows
    ]
    return {"items": items, "total": len(items)}


@router.get("/projects/{project_id}/shot-cards/latest", response_model=VersionResponse | None)
def read_latest_project_shot_card(
    project_id: str,
    conn: ReadDatabase,
    actor: ShortAuthUser,
    analysis_id: Annotated[str | None, Query(min_length=1)] = None,
) -> VersionResponse | None:
    require_project_access(conn, actor=actor, project_id=project_id, action="shot_card.read")
    if analysis_id is None:
        from app.generation import latest_ordinary_shot_card

        asset_id = current_project_reference_asset_id(conn, project_id)
        if asset_id is not None:
            require_source_video_access(conn, actor, project_id, asset_id)
        row = latest_ordinary_shot_card(conn, project_id, asset_id)
        return version_response(row) if row is not None else None

    analysis = load_analysis_version(conn, analysis_id)
    if analysis["project_id"] != project_id or analysis["asset_id"] is None:
        raise HTTPException(status_code=404, detail={"code": "ANALYSIS_NOT_FOUND"})
    asset_id = str(analysis["asset_id"])
    asset = require_asset_access(conn, actor=actor, asset_id=asset_id, action="shot_card.read")
    if asset["project_id"] != project_id:
        raise HTTPException(status_code=404, detail={"code": "ANALYSIS_NOT_FOUND"})
    row = conn.execute(
        """
        SELECT id, project_id, asset_id, kind, version_number, payload_json, created_by_user_id,
               created_at
        FROM versions
        WHERE project_id = %s AND kind = %s
            AND asset_id = %s
            AND (payload_json::jsonb ->> 'source_analysis_version_id') = %s
            AND EXISTS (
                SELECT 1 FROM analysis_tasks task
                WHERE task.project_id = versions.project_id AND task.asset_id = versions.asset_id
                  AND task.status = 'SUCCEEDED' AND task.result_version_id = %s
            )
        ORDER BY version_number DESC
        LIMIT 1
        """,
        (project_id, SHOT_CARD_KIND, asset_id, analysis_id, analysis_id),
    ).fetchone()
    if row is None:
        return None
    return version_response(row)


@router.put("/analysis/{analysis_id}/shots", response_model=VersionResponse)
def update_analysis_shots(
    analysis_id: str,
    request: UpdateShotCardsRequest,
    db: BusinessDbDep,
) -> VersionResponse:
    with db.write() as (conn, actor):
        require_not_auditor(
            conn,
            actor=actor,
            action="shot_card.update",
            entity_type="analysis",
            entity_id=analysis_id,
        )
        row = load_analysis_version(conn, analysis_id)
        require_project_access(
            conn,
            actor=actor,
            project_id=str(row["project_id"]),
            action="shot_card.update",
        )
        payload = json.loads(str(row["payload_json"]))
        try:
            shots = validate_shot_cards(
                request.shots,
                duration_seconds=float(payload["analysis"]["duration_seconds"]),
            )
        except ValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail={"code": "SHOT_CARD_INVALID", "message": str(exc)},
            ) from exc
        except StoryboardConsistencyError as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "STORYBOARD_CONSISTENCY_REQUIRED",
                    "message": str(exc),
                    "issues": exc.issues,
                },
            ) from exc

        shot_card = create_shot_card_version(
            conn,
            analysis_version=row,
            created_by_user_id=actor.id,
            shots=shots,
            manually_reviewed=True,
        )
        # 用户已完成确认，不必等待最长五分钟的子任务轮询退避；仍由 worker 重算门禁。
        conn.execute(
            "UPDATE replica_pipeline_tasks SET next_poll_at = now() "
            "WHERE project_id = %s AND status = 'ANALYZING' "
            "AND stage_detail #>> '{storyboardReview,analysisVersionId}' = %s",
            (str(row["project_id"]), analysis_id),
        )
        write_audit(
            conn,
            actor=actor,
            action="shot_card.update",
            entity_type="version",
            entity_id=str(shot_card["id"]),
            metadata={"source_analysis_version_id": analysis_id},
        )
        return version_response(shot_card)


def validate_analysis_enqueue(
    conn: BusinessConnection,
    *,
    actor: CurrentUser,
    project_id: str,
    request: CreateAnalysisRequest,
) -> tuple[BusinessRow, float]:
    require_not_auditor(
        conn,
        actor=actor,
        action="analysis.task.create",
        entity_type="project",
        entity_id=project_id,
    )
    require_project_access(
        conn,
        actor=actor,
        project_id=project_id,
        action="analysis.task.create",
    )
    asset = require_asset_access(
        conn,
        actor=actor,
        asset_id=request.asset_id,
        action="analysis.task.create",
    )
    if str(asset["project_id"]) != project_id:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "ASSET_PROJECT_MISMATCH",
                "message": "Asset does not belong to the requested project.",
            },
        )
    if not is_reference_video_asset(asset):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "ANALYSIS_ASSET_NOT_REFERENCE_VIDEO",
                "message": "Analysis requires a reference video asset.",
            },
        )
    if not str(asset["sha256"]) or int(asset["size_bytes"]) <= 0:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "REFERENCE_VIDEO_NOT_READY",
                "message": "Reference video upload is not ready for analysis.",
            },
        )
    return asset, analysis_duration_for_asset(
        conn,
        asset_id=request.asset_id,
        requested_duration=request.duration_seconds,
    )


def analysis_duration_for_asset(
    conn: BusinessConnection,
    *,
    asset_id: str,
    requested_duration: float | None,
) -> float:
    metadata_row = conn.execute(
        "SELECT metadata_json FROM assets WHERE id = %s", (asset_id,)
    ).fetchone()
    measured_duration: float | None = None
    if metadata_row is not None:
        metadata = json.loads(str(metadata_row["metadata_json"]))
        stored_duration = metadata.get("duration_seconds")
        if isinstance(stored_duration, int | float):
            measured_duration = float(stored_duration)
    if measured_duration is None:
        measured_duration = requested_duration
    if measured_duration is None:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "ANALYSIS_DURATION_UNAVAILABLE",
                "message": "Reference video duration is unavailable; upload it again.",
            },
        )
    if measured_duration > MAX_ANALYSIS_DURATION_SECONDS:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "ANALYSIS_DURATION_EXCEEDED",
                "message": (
                    f"参考视频时长 {round(measured_duration)} 秒，超过 30 秒上限，"
                    "无法拆解；请上传 30 秒以内的视频。"
                ),
            },
        )
    if requested_duration is not None and abs(measured_duration - requested_duration) > 1.0:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "ANALYSIS_DURATION_MISMATCH",
                "message": "Requested duration does not match the reference video.",
            },
        )
    return measured_duration


def record_analysis_task_attempt(
    conn: BusinessConnection,
    *,
    task_id: str,
    attempt: int,
    attempt_status: str,
    error_code: str | None,
    error_message: str | None,
    failure_phase: str | None,
    retryable: bool,
    diagnostic: dict[str, Any] | None,
    request_id: str | None,
    completed_at: str,
) -> None:
    """P1-6：把一次尝试的结论写进 ``analysis_task_attempts``。

    任务行只有一组 error_* 字段，回答的是「最后一次怎么样了」；这里按
    ``(task_id, attempt)`` 逐次归档，重试多次后第一次的失败原因仍在。重复写入
    （重放、迟到失败）不覆盖已归档的行：先到者是对该次尝试的系统裁决。
    ``INSERT ... SELECT FROM analysis_tasks`` 让任务行已被删除时静默跳过。
    """
    conn.execute(
        """
        INSERT INTO analysis_task_attempts (
            id, task_id, attempt, status, error_code, error_message_redacted,
            failure_phase, retryable, upstream_diagnostic_json, request_id,
            completed_at, created_at
        )
        SELECT %s, task.id, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
        FROM analysis_tasks AS task
        WHERE task.id = %s
        ON CONFLICT (task_id, attempt) DO NOTHING
        """,
        (
            f"ata-{uuid4().hex}",
            attempt,
            attempt_status,
            error_code,
            error_message,
            failure_phase,
            1 if retryable else 0,
            json.dumps(diagnostic, ensure_ascii=False) if diagnostic else None,
            request_id,
            completed_at,
            completed_at,
            task_id,
        ),
    )


def acquire_analysis_task(
    conn: BusinessConnection,
    *,
    worker_id: str,
) -> AnalysisTaskLease | None:
    now = datetime.now(UTC)
    now_text = now.strftime("%Y-%m-%d %H:%M:%S")
    # One provider request; the lease also covers transfer and persistence.
    locked_until = (now + timedelta(minutes=ANALYSIS_TASK_LEASE_MINUTES)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    try:
        interrupted = recover_analysis_interrupted(conn)
        # P1-6：被接管的中断尝试也要留痕，否则失败历史只剩用户重试后的记录。
        for interrupted_row in interrupted:
            record_analysis_task_attempt(
                conn,
                task_id=str(interrupted_row["id"]),
                attempt=int(interrupted_row["attempt"]),
                attempt_status="INTERRUPTED",
                error_code="ANALYSIS_WORKER_INTERRUPTED",
                error_message="拆解任务执行中断，请重新拆解。",
                failure_phase=None,
                retryable=True,
                diagnostic=None,
                request_id=(
                    None
                    if interrupted_row["request_id"] is None
                    else str(interrupted_row["request_id"])
                ),
                completed_at=now_text,
            )
        # P1-6：认领不再静默清空——先把该行残留的旧失败字段归档成历史，再归零，
        # 新尝试从干净状态开始。SELECT ... FOR UPDATE 与下面的认领同事务，
        # 归档的必然是将被认领的那一行。
        stale = conn.execute(
            """
            SELECT id, attempt, error_code, error_message_redacted, failure_phase,
                   retryable, upstream_diagnostic_json, request_id
            FROM analysis_tasks
            WHERE status = 'PENDING'
              AND (error_code IS NOT NULL OR failure_phase IS NOT NULL)
              -- M6b：fencing hold 标记不是失败残留，不归档不清除（挂起期间保持）。
              AND (error_code IS DISTINCT FROM 'REPLICA_PIPELINE_SUSPENDED')
            ORDER BY created_at, id
            LIMIT 1
            FOR UPDATE
            """,
        ).fetchone()
        if stale is not None:
            stale_diagnostic = stale["upstream_diagnostic_json"]
            record_analysis_task_attempt(
                conn,
                task_id=str(stale["id"]),
                attempt=int(stale["attempt"]),
                attempt_status="SUPERSEDED",
                error_code=None if stale["error_code"] is None else str(stale["error_code"]),
                error_message=(
                    None
                    if stale["error_message_redacted"] is None
                    else str(stale["error_message_redacted"])
                ),
                failure_phase=(
                    None if stale["failure_phase"] is None else str(stale["failure_phase"])
                ),
                retryable=bool(stale["retryable"]),
                diagnostic=stale_diagnostic if isinstance(stale_diagnostic, dict) else None,
                request_id=None if stale["request_id"] is None else str(stale["request_id"]),
                completed_at=now_text,
            )
        row = conn.execute(
            """
            UPDATE analysis_tasks
            SET status = 'RUNNING',
                attempt = attempt + 1,
                locked_by = %s,
                locked_until = %s,
                started_at = COALESCE(started_at, %s),
                updated_at = %s,
                error_code = NULL,
                error_message_redacted = NULL,
                failure_phase = NULL,
                retryable = 0
            WHERE id = (
                SELECT id FROM analysis_tasks
                WHERE status = 'PENDING'
                  -- M6b/Codex r-P1：fencing hold 的任务被父编排挂起，排除领取
                  -- 防热循环烧 attempt；开关恢复由 resume_from_suspension 清标记。
                  AND (error_code IS DISTINCT FROM 'REPLICA_PIPELINE_SUSPENDED')
                ORDER BY created_at, id
                LIMIT 1
            ) AND status = 'PENDING'
            RETURNING *
            """,
            (worker_id, locked_until, now_text, now_text),
        ).fetchone()
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    if row is None:
        return None
    return AnalysisTaskLease(
        id=str(row["id"]),
        project_id=str(row["project_id"]),
        asset_id=str(row["asset_id"]),
        created_by_user_id=str(row["created_by_user_id"]),
        duration_seconds=float(row["duration_seconds"]),
        worker_id=worker_id,
        attempt=int(row["attempt"]),
        request_id=None if row["request_id"] is None else str(row["request_id"]),
    )


def prepare_analysis_task(
    conn: BusinessConnection,
    *,
    lease: AnalysisTaskLease,
    storage: StorageAdapter,
    provider: VideoAnalysisProvider | None = None,
) -> AnalysisTaskWork:
    row = conn.execute(
        """
        SELECT task.status, task.locked_by, task.generation_context_json, asset.project_id,
               asset.storage_uri, asset.sha256, asset.size_bytes
        FROM analysis_tasks AS task
        JOIN assets AS asset ON asset.id = task.asset_id
        WHERE task.id = %s
        """,
        (lease.id,),
    ).fetchone()
    if (
        row is None
        or str(row["status"]) != "RUNNING"
        or str(row["locked_by"]) != lease.worker_id
        or str(row["project_id"]) != lease.project_id
        or not str(row["sha256"])
        or int(row["size_bytes"]) <= 0
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "ANALYSIS_TASK_INPUT_UNAVAILABLE",
                "message": "参考视频状态已变化，请重新上传或重新拆解。",
                "retryable": True,
            },
        )
    resolved_provider = provider or get_video_analysis_provider(
        conn, video_call_budget=analysis_call_budget()
    )
    asset_uri = str(row["storage_uri"])
    video_uri = asset_uri
    if resolved_provider.requires_https_video_url:
        video_uri = signed_video_url_for_provider(storage, asset_uri=asset_uri)
    context = (
        json.loads(str(row["generation_context_json"])) if row["generation_context_json"] else None
    )
    media: list[dict[str, Any]] = []
    if (
        context is not None
        and context["generation_assets"]
        and isinstance(resolved_provider, ApilioGemini)
    ):
        user = conn.execute(
            "SELECT id, username, display_name, role FROM users WHERE id=%s",
            (lease.created_by_user_id,),
        ).fetchone()
        if user is None:
            raise HTTPException(404, detail={"code": "USER_NOT_FOUND"})
        from app.auth import CurrentUser

        actor = CurrentUser(
            id=str(user["id"]),
            username=str(user["username"]),
            display_name=str(user["display_name"]),
            role=cast(Role, str(user["role"])),
        )
        try:
            media = attach_context_media(conn, actor=actor, context=context, storage=storage)
        except HTTPException:
            context["issues"].append(
                {
                    "code": "GENERATION_MEDIA_UNAVAILABLE",
                    "message": "生成素材暂不可读；已保留源视频拆解，请重新选择素材。",
                }
            )
            context["generation_assets"] = []
    conn.commit()
    return AnalysisTaskWork(
        lease=lease,
        provider=resolved_provider,
        video_uri=video_uri,
        asset_uri=asset_uri,
        generation_context=context,
        generation_media=media,
        storage=storage,
        source_size_bytes=int(row["size_bytes"]),
    )


def perform_analysis_task(
    work: AnalysisTaskWork, *, on_provider_result: Callable[[], None] | None = None
) -> AnalysisResult:
    """Run the paid provider analysis with the task reference bound for logs."""
    with analysis_task_context(
        task_id=work.lease.id,
        project_id=work.lease.project_id,
        asset_id=work.lease.asset_id,
        attempt=work.lease.attempt,
    ):
        return _perform_analysis_task(work, on_provider_result=on_provider_result)


def _perform_analysis_task(
    work: AnalysisTaskWork, *, on_provider_result: Callable[[], None] | None = None
) -> AnalysisResult:
    duration = work.lease.duration_seconds
    context = work.generation_context
    if context is not None and isinstance(work.provider, ApilioGemini):
        # Imported historical videos may only carry a provider-estimated duration.
        # Probe the authorized signed source outside the DB transaction, before paying.
        if len(context.get("media_info", {})) != 3:
            from math import gcd

            from app.media import FFprobeVideoProbe, VideoProbeFailed, VideoProbeUnavailable

            try:
                metadata = FFprobeVideoProbe().probe_file(work.video_uri)
                if not metadata.width or not metadata.height or not metadata.fps:
                    raise VideoProbeFailed("missing video stream metadata")
            except (VideoProbeFailed, VideoProbeUnavailable) as exc:
                logger.warning(
                    "Reference video metadata probe failed before analysis: %s",
                    type(exc).__name__,
                )
                raise AnalysisProviderFailed("视频元数据无法读取，请重新上传后拆解。") from exc
            duration = metadata.duration_seconds
            divisor = gcd(metadata.width, metadata.height)
            context["media_info"] = {
                "fps": metadata.fps,
                "resolution": f"{metadata.width}x{metadata.height}",
                "aspect_ratio": f"{metadata.width // divisor}:{metadata.height // divisor}",
            }
            context["issues"] = [
                item for item in context["issues"] if item["code"] != "MEDIA_METADATA_REQUIRED"
            ]
    analysis_guidance = detect_scene_boundary_guidance(work, duration_seconds=duration)
    return analyze_video(
        video_uri=work.video_uri,
        video_duration_seconds=duration,
        provider=work.provider,
        on_provider_result=on_provider_result,
        generation_context=work.generation_context,
        generation_media=work.generation_media,
        analysis_guidance=analysis_guidance,
    )


def detect_scene_boundary_guidance(
    work: AnalysisTaskWork,
    *,
    duration_seconds: float,
) -> dict[str, Any] | None:
    """Provide bounded local cut candidates without turning them into facts."""

    if not isinstance(work.provider, ApilioGemini) or work.storage is None:
        return None
    try:
        reference = storage_object_ref_from_uri(work.asset_uri)
        require_storage_match(work.storage, reference)
        if work.source_size_bytes is None:
            raise UploadedObjectSizeMismatch("source size is unavailable")
        content = read_uploaded_object(
            work.storage,
            reference.key,
            expected_size=work.source_size_bytes,
            max_bytes=MAX_UPLOAD_BYTES,
        )
        candidates = FFmpegSceneBoundaryDetector().detect(
            content,
            filename=reference.key,
            duration_seconds=duration_seconds,
        )
    except (
        SceneBoundaryDetectionFailed,
        SourceFrameExtractorUnavailable,
        StorageBackendUnavailable,
        UploadedObjectSizeMismatch,
        ValueError,
        OSError,
    ) as exc:
        logger.warning(
            "Analysis scene-boundary guidance unavailable: project=%s asset=%s reason=%s",
            work.lease.project_id,
            work.lease.asset_id,
            type(exc).__name__,
        )
        return {
            "status": "UNAVAILABLE",
            "candidate_cut_times_seconds": [],
            "message": "本地切镜候选检测失败；请直接核对完整视频。",
        }
    return {
        "status": "AVAILABLE",
        "candidate_cut_times_seconds": list(candidates),
        "message": ("这些时间只是 FFmpeg 候选线索，需核对完整视频后再判断是否真实切镜。"),
    }


def complete_analysis_task(
    conn: BusinessConnection,
    *,
    work: AnalysisTaskWork,
    result: AnalysisResult,
) -> None:
    task = conn.execute(
        "SELECT status, locked_by, attempt FROM analysis_tasks WHERE id = %s FOR UPDATE",
        (work.lease.id,),
    ).fetchone()
    if (
        task is None
        or str(task["status"]) != "RUNNING"
        or str(task["locked_by"]) != work.lease.worker_id
        or int(task["attempt"]) != work.lease.attempt
    ):
        conn.rollback()
        return
    # The durable task row is already the idempotency/concurrency boundary.
    # Reusing an older version by asset id here made an explicit re-analysis
    # pay the provider and then discard the fresh result. Every successfully
    # completed new task therefore publishes the next immutable version.
    row = create_analysis_version(
        conn,
        project_id=work.lease.project_id,
        asset_id=work.lease.asset_id,
        asset_uri=work.asset_uri,
        created_by_user_id=work.lease.created_by_user_id,
        result=result,
        commit=False,
    )
    # Publish facts, initial editable shots and the task receipt atomically.
    # The task lease lock serializes completion; an abandoned tab is irrelevant.
    create_shot_card_version(
        conn,
        analysis_version=row,
        created_by_user_id=work.lease.created_by_user_id,
        shots=result.analysis.shots,
        commit=False,
    )
    now_text = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        """
        UPDATE analysis_tasks
        SET status = 'SUCCEEDED', result_version_id = %s,
            error_code = NULL, error_message_redacted = NULL,
            failure_phase = NULL, retryable = 0,
            locked_by = NULL, locked_until = NULL,
            completed_at = %s, updated_at = %s
        WHERE id = %s AND status = 'RUNNING' AND locked_by = %s
        """,
        (str(row["id"]), now_text, now_text, work.lease.id, work.lease.worker_id),
    )
    write_audit(
        conn,
        actor=load_task_actor(conn, work.lease.created_by_user_id),
        action="analysis.task_succeeded",
        entity_type="analysis_task",
        entity_id=work.lease.id,
        metadata={
            "project_id": work.lease.project_id,
            "asset_id": work.lease.asset_id,
            "version_id": str(row["id"]),
            "request_id": work.lease.request_id,
        },
        commit=False,
    )
    from app.usage_billing import finish_source

    finish_source(conn, work.lease.id, units=1, succeeded=True)
    conn.commit()


def hold_analysis_task_submission(conn: BusinessConnection, *, lease: AnalysisTaskLease) -> None:
    """父编排挂起/止付：无发送意图的拆解提交退回 PENDING（方案 §6 三态表）.

    不计费、不耗重试预算；开关恢复后下一次领取会重新签发意图。
    仅管线驱动的拆解任务走本出口（手工任务无编排归属，直接放行）。
    """
    now_text = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    updated = conn.execute(
        """
        UPDATE analysis_tasks
        SET status = 'PENDING',
            error_code = 'REPLICA_PIPELINE_SUSPENDED',
            error_message_redacted = '全自动复刻已暂停，任务等待恢复。',
            failure_phase = NULL,
            retryable = 1,
            locked_by = NULL, locked_until = NULL,
            completed_at = NULL, updated_at = %s
        WHERE id = %s AND status = 'RUNNING' AND locked_by = %s AND attempt = %s
        """,
        (now_text, lease.id, lease.worker_id, lease.attempt),
    ).rowcount
    if updated != 1:
        conn.rollback()
        raise RuntimeError("analysis task lease was lost")
    conn.commit()


def cancel_analysis_task_on_drain(conn: BusinessConnection, *, lease: AnalysisTaskLease) -> None:
    """父编排进入 DRAINING/终态：无意图的确定未发送任务直接终态并释放预占.

    方案 §6 r6#3（Codex r-P1）：hold 语义只服务可恢复的挂起；DRAINING 的
    排队任务若仍回 PENDING，观察收口会把它当未收口，在途资格与预占永久
    占用。终态 + 零单位结算（预占释放）让观察轮询可以落终态。
    """
    now_text = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    updated = conn.execute(
        """
        UPDATE analysis_tasks
        SET status = 'FAILED',
            error_code = 'REPLICA_PIPELINE_DRAIN_CANCELLED',
            error_message_redacted = '全自动复刻任务已取消，本次不再执行；可重新发起。',
            failure_phase = NULL,
            retryable = 0,
            locked_by = NULL, locked_until = NULL,
            completed_at = %s, updated_at = %s
        WHERE id = %s AND status = 'RUNNING' AND locked_by = %s AND attempt = %s
        """,
        (now_text, now_text, lease.id, lease.worker_id, lease.attempt),
    ).rowcount
    if updated != 1:
        conn.rollback()
        raise RuntimeError("analysis task lease was lost")
    from app.usage_billing import finish_source

    finish_source(conn, lease.id, units=0, succeeded=False)
    conn.commit()


def fail_analysis_task(
    conn: BusinessConnection,
    *,
    lease: AnalysisTaskLease,
    cause: Exception,
) -> None:
    code = "ANALYSIS_WORKER_FAILED"
    message = "视频拆解失败，请稍后重新拆解。"
    retryable = True
    failure_phase: str | None = None
    diagnostic: dict[str, Any] | None = None
    if isinstance(cause, AnalysisProviderFailed):
        mapped = analysis_provider_error(cause)
        detail: dict[str, Any] = mapped.detail if isinstance(mapped.detail, dict) else {}
        code = str(detail.get("code") or code)
        message = str(detail.get("message") or message)
        retryable = bool(detail.get("retryable", cause.retryable))
        failure_phase = cause.failure_phase
        diagnostic = cause.upstream_diagnostic
    elif isinstance(cause, HTTPException) and isinstance(cause.detail, dict):
        code = str(cause.detail.get("code") or code)
        message = str(cause.detail.get("message") or message)
        retryable = bool(cause.detail.get("retryable", True))
        failure_phase = cause.detail.get("failure_phase")
    # 2026-09-20 事故：失败终态只写了状态码，日志一行不留，UI/DB/日志三处同时
    # 丢失根因。每次失败都必须留一条带 task/project/asset 关联键的日志；预期内
    # 的供应商/HTTP 失败不附堆栈，非预期异常附 exc_info——那通常是代码缺陷。
    # exc_info 用 cause 实例而非 True：worker 在 except 块内调用本函数，但
    # True 会重新读 sys.exc_info()，在本函数的调用栈里已是空值。
    unexpected_failure = not isinstance(cause, (AnalysisProviderFailed, HTTPException))
    logger.warning(
        "analysis task failed: task=%s project=%s asset=%s attempt=%s request=%s code=%s "
        "phase=%s retryable=%s",
        lease.id,
        lease.project_id,
        lease.asset_id,
        lease.attempt,
        lease.request_id or "-",
        code,
        failure_phase or "-",
        retryable,
        exc_info=cause if unexpected_failure else None,
    )
    now_text = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    updated = conn.execute(
        """
        UPDATE analysis_tasks
        SET status = 'FAILED', error_code = %s,
            error_message_redacted = %s, failure_phase = %s,
            retryable = %s, upstream_diagnostic_json = %s,
            locked_by = NULL, locked_until = NULL,
            completed_at = %s, updated_at = %s
        WHERE id = %s AND status = 'RUNNING' AND locked_by = %s AND attempt = %s
        """,
        (
            code,
            message,
            failure_phase,
            1 if retryable else 0,
            json.dumps(diagnostic, ensure_ascii=False) if diagnostic else None,
            now_text,
            now_text,
            lease.id,
            lease.worker_id,
            lease.attempt,
        ),
    )
    # P1-6：无论终态写入是否被丢弃，这次失败都要在 attempt 历史留一行。
    record_analysis_task_attempt(
        conn,
        task_id=lease.id,
        attempt=lease.attempt,
        attempt_status="FAILED",
        error_code=code,
        error_message=message,
        failure_phase=failure_phase,
        retryable=retryable,
        diagnostic=diagnostic,
        request_id=lease.request_id,
        completed_at=now_text,
    )
    if updated.rowcount != 1:
        # 租约被取代（重试/接管）时终态写入按设计丢弃，但失败尝试本身仍要留痕
        # （P1-6：下面的历史写入不受终态丢弃影响）。
        logger.warning(
            "analysis task failure write was discarded: task=%s attempt=%s",
            lease.id,
            lease.attempt,
        )
        conn.rollback()
        return
    write_audit(
        conn,
        actor=load_task_actor(conn, lease.created_by_user_id),
        action="analysis.task_failed",
        entity_type="analysis_task",
        entity_id=lease.id,
        metadata={
            "project_id": lease.project_id,
            "asset_id": lease.asset_id,
            "error_code": code,
            "retryable": retryable,
            "request_id": lease.request_id,
            "failure_phase": failure_phase,
            "attempt": lease.attempt,
            "error_message": message,
        },
    )
    from app.usage_billing import finish_source

    finish_source(conn, lease.id, units=0, succeeded=False)
    conn.commit()


def cancel_analysis_task(
    conn: BusinessConnection,
    *,
    task_id: str,
    actor: CurrentUser,
) -> BusinessRow:
    """Cancel a queued or running analysis task and release the reservation.

    Switching the source video used to leave the old task running (and paying)
    on the server with its result unreachable from the UI (S11). Ownership and
    role checks mirror the source-frame cancel; unlike it, a ``RUNNING`` task
    is cancellable too — the whole point is to stop a multi-minute analysis
    the user no longer wants.

    ``ck_analysis_tasks_status`` accepts only PENDING/RUNNING/SUCCEEDED/FAILED,
    so — exactly like ``cancel_source_frame_task`` — a cancelled task is
    recorded as FAILED with ``error_code='ANALYSIS_TASK_CANCELLED'`` (the
    desktop maps that code to「已取消」instead of a generic failure). The late
    worker result is intercepted by ``complete_analysis_task``'s
    ``status='RUNNING' AND locked_by`` CAS, so nothing is published or settled
    twice. The reservation is released here, in the same transaction: the
    operation leaves PENDING with a cancelled settlement, so
    ``reconcile_operations`` never re-settles it and the user is never charged.
    """
    row = load_analysis_task(conn, task_id)
    project_id = str(row["project_id"])
    require_not_auditor(
        conn,
        actor=actor,
        action="analysis.task.cancel",
        entity_type="analysis_task",
        entity_id=task_id,
    )
    require_project_access(
        conn,
        actor=actor,
        project_id=project_id,
        action="analysis.task.cancel",
    )
    if str(row["status"]) not in {"PENDING", "RUNNING"}:
        # Terminal tasks answer with the current fact: a delivered result is
        # never voided by a late cancel, and a replayed cancel stays idempotent.
        return row
    now_text = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    updated = conn.execute(
        """
        UPDATE analysis_tasks
        SET status = 'FAILED', error_code = 'ANALYSIS_TASK_CANCELLED',
            error_message_redacted = '拆解任务已取消，可以重新开始。',
            failure_phase = NULL, retryable = 1,
            locked_by = NULL, locked_until = NULL,
            completed_at = %s, updated_at = %s
        WHERE id = %s AND status IN ('PENDING', 'RUNNING')
        RETURNING *
        """,
        (now_text, now_text, task_id),
    ).fetchone()
    if updated is None:
        # A concurrent completion/failure won the race: report its durable fact.
        return load_analysis_task(conn, task_id)
    write_audit(
        conn,
        actor=actor,
        action="analysis.task_cancelled",
        entity_type="analysis_task",
        entity_id=task_id,
        metadata={"project_id": project_id, "asset_id": str(row["asset_id"])},
    )
    from app.usage_billing import finish_source

    finish_source(conn, task_id, units=0, succeeded=False, cancelled=True)
    return cast(BusinessRow, updated)


def load_task_actor(conn: BusinessConnection, user_id: str) -> CurrentUser:
    row = conn.execute(
        "SELECT id, username, display_name, role FROM users WHERE id = %s",
        (user_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError("analysis task actor is unavailable")
    return CurrentUser(
        id=str(row["id"]),
        username=str(row["username"]),
        display_name=str(row["display_name"]),
        role=cast(Role, str(row["role"])),
    )


def load_analysis_task(
    conn: BusinessConnection, task_id: str, *, for_update: bool = False
) -> BusinessRow:
    row = conn.execute(
        "SELECT * FROM analysis_tasks WHERE id = %s" + (" FOR UPDATE" if for_update else ""),
        (task_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail={"code": "ANALYSIS_TASK_NOT_FOUND"})
    return cast(BusinessRow, row)


def analysis_task_response(row: BusinessRow) -> AnalysisTaskResponse:
    return AnalysisTaskResponse(
        id=str(row["id"]),
        project_id=str(row["project_id"]),
        asset_id=str(row["asset_id"]),
        status=str(row["status"]),
        attempt=int(row["attempt"]),
        result_version_id=(
            None if row["result_version_id"] is None else str(row["result_version_id"])
        ),
        error_code=None if row["error_code"] is None else str(row["error_code"]),
        error_message=(
            None if row["error_message_redacted"] is None else str(row["error_message_redacted"])
        ),
        failure_phase=None if row["failure_phase"] is None else str(row["failure_phase"]),
        retryable=bool(row["retryable"]),
        request_id=None if row["request_id"] is None else str(row["request_id"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        started_at=None if row["started_at"] is None else str(row["started_at"]),
        completed_at=None if row["completed_at"] is None else str(row["completed_at"]),
    )


def analysis_provider_error(failure: AnalysisProviderFailed) -> HTTPException:
    """Translate a provider failure into an actionable, secret-free desktop error."""
    if failure.http_status == 429:
        status_code = 429
        code = "ANALYSIS_PROVIDER_RATE_LIMITED"
        message = "视频拆解服务当前限流，请稍后重试。"
    elif failure.failure_phase == NETWORK_FAILURE_PHASE:
        status_code = 503
        code = "ANALYSIS_PROVIDER_UNREACHABLE"
        message = "无法连接视频拆解服务，请检查网络后重试。"
    else:
        status_code = 502
        code = "ANALYSIS_PROVIDER_FAILED"
        # Five unrelated call sites reach this branch — a refused HTTPS URL, an
        # unreadable completion, an empty completion, a schema-invalid analysis
        # and an unprobeable upload.  Each writes its own secret-free Chinese
        # reason; collapsing them into one sentence hid the real cause from the
        # UI, from ``error_message_redacted`` and from support alike.
        message = str(failure).strip() or "视频拆解失败，请稍后重新拆解。"
    # 429/网络分支的固定话术会覆盖原始 message，重试/换道的摘录在这里以追加
    # 方式保留（方案 T7）；其余分支的 message 已含摘录，去重避免重复。
    if failure.failover_note and failure.failover_note not in message:
        message = f"{message}（{failure.failover_note}）"
    return HTTPException(
        status_code=status_code,
        detail={
            "code": code,
            "message": message,
            "failure_phase": failure.failure_phase,
            "retryable": failure.retryable,
        },
    )


def load_analysis_version(conn: BusinessConnection, analysis_id: str) -> BusinessRow:
    try:
        row = get_version(conn, analysis_id)
    except LookupError as exc:
        raise HTTPException(
            status_code=404,
            detail={"code": "ANALYSIS_NOT_FOUND", "message": "Analysis version does not exist."},
        ) from exc

    if str(row["kind"]) != ANALYSIS_KIND:
        raise HTTPException(
            status_code=404,
            detail={"code": "ANALYSIS_NOT_FOUND", "message": "Analysis version does not exist."},
        )
    return row


def external_version_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """对外输出前的供应商名中性化（方案 T7b / 决策 D7）。

    供应商名只允许存在于内部存储与内部日志；``provider_response_ref`` 会随
    版本 payload 原样返回 API 且客户端可读，序列化时把 provider 值映射为中性
    标识。字段名与结构保持不变，客户端读取面不受影响；内部存储值不动。
    """
    ref = payload.get("provider_response_ref")
    if not isinstance(ref, dict):
        return payload
    raw = ref.get("raw")
    if not isinstance(raw, dict):
        return payload
    external_raw = dict(raw)
    if isinstance(raw.get("provider"), str):
        external_raw["provider"] = "analysis_gateway"
    # 标准源片复核保留限长观察和白名单引用；嵌套引用沿用对外中性化约定。
    for stage in ("initial", "source_review"):
        observation = raw.get(stage)
        if not isinstance(observation, dict):
            continue
        observation_ref = observation.get("ref")
        if isinstance(observation_ref, dict) and isinstance(observation_ref.get("provider"), str):
            external_raw[stage] = {
                **observation,
                "ref": {**observation_ref, "provider": "analysis_gateway"},
            }
    return {
        **payload,
        "provider_response_ref": {
            **ref,
            "raw": external_raw,
        },
    }


def version_response(row: BusinessRow) -> VersionResponse:
    return VersionResponse(
        id=str(row["id"]),
        project_id=str(row["project_id"]),
        asset_id=None if row["asset_id"] is None else str(row["asset_id"]),
        kind=str(row["kind"]),
        version_number=int(row["version_number"]),
        payload=external_version_payload(json.loads(str(row["payload_json"]))),
        created_by_user_id=None
        if row["created_by_user_id"] is None
        else str(row["created_by_user_id"]),
        created_at=str(row["created_at"]),
    )
