"""全自动复刻编排器 M7：客户 API 路由与权限.

端点（方案 §7）：
- POST   /api/viral/replica-pipelines                    发起（人物预检+开关+预处理确认）
- GET    /api/viral/replica-pipelines/characters         可用场景形象（上传可传 project_id）
- GET    /api/viral/replica-pipelines/{pipeline_id}      状态/阶段/报价/产物断点
- POST   /api/viral/replica-pipelines/{pipeline_id}/confirm          确认并生成
- POST   /api/viral/replica-pipelines/{pipeline_id}/cancel           放弃
- POST   /api/viral/replica-pipelines/{pipeline_id}/regenerate       重新授权重生成
- POST   /api/viral/replica-pipelines/{pipeline_id}/accept-partial   接受部分成果

权限口径：发起/查询/操作一律 owner 本人（confirm 在锁内二次校验）；审计员
拒绝（require_not_auditor）；总开关关闭拒绝**新发起**（既有在途由 drive 挂起，
见 replica_pipeline_stages.drive_pipeline_once）。对外文案中性（无供应商名）。
"""

from __future__ import annotations

import base64
import binascii
import json
import math
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import PurePosixPath
from typing import Annotated, Literal, NotRequired, TypedDict
from urllib.parse import unquote, urlparse

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app import project_character_selection
from app import replica_pipeline as rp
from app import replica_pipeline_confirm as confirm
from app import replica_pipeline_generation as generation
from app.auth import CurrentUser, Database, ReadDatabase, ShortAuthUser
from app.character_contracts import ProjectCharacterVersionOption
from app.customer_fence import BusinessDbDep
from app.db_portable import BusinessConnection, BusinessRow
from app.generation import BatchDelivery, get_batch_delivery
from app.permissions import require_not_auditor
from app.replica_pipeline_total_quote import (
    ReplicaConsent,
    ReplicaTotalQuoteRequest,
    ReplicaTotalQuoteResponse,
    accept_total,
    issue_total,
    request_hash,
)
from app.versions import project_payloads
from app.viral_media import CoverEnricher
from app.viral_store import apply_customer_resolution, get_viral_video

router = APIRouter(prefix="/api/viral", tags=["viral"])


class ReplicaPipelineInitiateRequest(ReplicaConsent):
    """发起请求：预处理费用披露必须先经用户确认（方案 §4.3）。"""

    platform: Literal["douyin", "xiaohongshu", "wechat_channels"]
    video_id: str = Field(min_length=1, max_length=200)
    character_version_id: str = Field(min_length=1, max_length=200)
    idempotency_key: str = Field(min_length=8, max_length=128)


class ReplicaPipelineConfirmRequest(BaseModel):
    quote_token: str = Field(min_length=1, max_length=8192)
    max_credits: int = Field(ge=1, le=2_147_483_647)
    fingerprint: str = Field(min_length=8, max_length=128)


class UploadedReplicaPipelineRequest(ReplicaConsent):
    project_id: str = Field(min_length=1, max_length=200)
    source_asset_id: str = Field(min_length=1, max_length=200)
    character_version_id: str = Field(min_length=1, max_length=200)
    idempotency_key: str = Field(min_length=8, max_length=128)
    source_filename: str | None = Field(default=None, max_length=512)


class ReplicaPipelineRegenerateRequest(BaseModel):
    quote_token: str = Field(min_length=1, max_length=8192)
    max_credits: int = Field(ge=1, le=2_147_483_647)


class ReplicaPipelineAcceptPartialRequest(BaseModel):
    pass


class ReplicaGuideSeenRequest(BaseModel):
    previously_seen: bool = False


class ReplicaPipelineRenameRequest(BaseModel):
    title: str = Field(min_length=1, max_length=120)


_GENERIC_PROJECT_NAMES = {"全自动复刻", "爆款视频复刻", "视频复刻"}
_PROGRESS_STEPS = {
    rp.STATUS_ENQUEUED: (1, "排队中"),
    rp.STATUS_IMPORTING: (1, "导入参考素材"),
    rp.STATUS_ANALYZING: (2, "拆解分镜与文案"),
    rp.STATUS_SCRIPT_VERSIONING: (2, "保存文案"),
    rp.STATUS_FIRST_FRAMING: (3, "准备人物首帧"),
    rp.STATUS_COMPOSING: (3, "合成最终提示词"),
    rp.STATUS_AWAIT_CONFIRM: (3, "待确认费用"),
    rp.STATUS_GENERATING: (4, "生成视频中"),
    rp.STATUS_NEEDS_REVIEW: (4, "待核对"),
    rp.STATUS_NEEDS_REVIEW_SETTLED: (4, "待核对"),
    rp.STATUS_DRAINING: (4, "收尾中"),
    rp.STATUS_DELIVERED: (5, "已交付"),
    rp.STATUS_DELIVERED_PARTIAL: (5, "已交付部分成果"),
    rp.STATUS_FAILED: (5, "待处理"),
    rp.STATUS_CANCELLED: (5, "已放弃"),
    rp.STATUS_EXPIRED: (5, "已过期"),
}
_FAILED_STAGE_STEPS = {
    rp.STAGE_INITIATED: 1,
    rp.STAGE_IMPORT: 1,
    rp.STAGE_ANALYZE: 2,
    rp.STAGE_SCRIPT: 2,
    rp.STAGE_FIRST_FRAME: 3,
    rp.STAGE_COMPOSE: 3,
    rp.STAGE_CONFIRM: 3,
    rp.STAGE_GENERATE: 4,
    rp.STAGE_DELIVER: 5,
}
_FIRST_FRAME_ISSUE_MESSAGES = {
    "PERSON_COUNT_INVALID": "画面人数与原镜头不一致",
    "IDENTITY_MISMATCH": "目标人物身份特征不符",
    "IDENTITY_REVIEW": "目标人物相似度中等，需人工确认",
    "FULL_PERSON_RECONSTRUCTION_INCOMPLETE": "目标人物未完整重构",
    "OUTFIT_MISMATCH": "目标人物服装不符",
    "POSE_CHANGED": "目标人物姿态发生变化",
    "FRAMING_CHANGED": "画面构图发生变化",
    "SCENE_CHANGED": "原镜头场景未保留",
    "ANATOMY_INVALID": "人体结构异常",
    "HEAD_ONLY_REPLACEMENT": "只替换了局部头脸",
    "ORIGINAL_BODY_RETAINED": "仍保留原人物身体或服装",
    "TEXT_DETECTED": "候选首帧疑似有叠加字幕、标题或水印",
    "BYSTANDER_COUNT_CHANGED": "其他人物数量发生变化",
    "BYSTANDER_IDENTITY_CHANGED": "其他人物外观发生变化",
    "BYSTANDER_POSITION_CHANGED": "其他人物位置发生变化",
    "OTHER_PEOPLE_CHANGED": "其他人物的数量、外观或位置发生变化",
}


def _clean_title(value: object) -> str | None:
    title = str(value).strip() if isinstance(value, str) else ""
    return title[:120] or None


def _failed_progress(stage: object, failure_code: str | None) -> tuple[int, str]:
    if failure_code == "FIRST_FRAME_QUALITY_REJECTED":
        return 3, "待处理 · 首帧未通过"
    stage_name = str(stage).partition(":")[0] if isinstance(stage, str) else ""
    return _FAILED_STAGE_STEPS.get(stage_name, 0), "待处理"


def _request_source_title(filename: str | None) -> str | None:
    if filename is None:
        return None
    normalized = unicodedata.normalize("NFKC", filename).replace("\\", "/")
    basename = PurePosixPath(normalized).name
    stem = PurePosixPath(basename).stem
    return _clean_title(re.sub(r"\s+", " ", stem).strip())


def _filename_title(
    storage_uri: object, metadata: object, *, blocked_stems: set[str] | None = None
) -> str | None:
    parsed_metadata: object = metadata
    if isinstance(metadata, str):
        try:
            parsed_metadata = json.loads(metadata)
        except ValueError:
            parsed_metadata = None
    if isinstance(parsed_metadata, dict):
        original = _clean_title(parsed_metadata.get("original_filename"))
        if original:
            return PurePosixPath(original).stem[:120] or None
    if not isinstance(storage_uri, str):
        return None
    filename = unquote(PurePosixPath(urlparse(storage_uri).path).name)
    stem = _clean_title(PurePosixPath(filename).stem)
    if stem is None or stem in (blocked_stems or set()):
        return None
    compact = stem.replace("-", "").replace("_", "")
    if re.fullmatch(r"[0-9a-fA-F]{16,}", compact) or re.fullmatch(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F-]{27,}", stem
    ):
        return None
    return stem


def _uploaded_source_title(
    conn: BusinessConnection, *, owner_user_id: str, project_id: str, asset_id: str
) -> str | None:
    row = conn.execute(
        """
        SELECT p.name AS project_name, a.storage_uri, a.metadata_json
        FROM projects p
        JOIN assets a ON a.project_id = p.id AND a.id = %s
        WHERE p.id = %s AND p.owner_user_id = %s
        """,
        (asset_id, project_id, owner_user_id),
    ).fetchone()
    if row is None:
        return None
    filename = _filename_title(row["storage_uri"], row["metadata_json"], blocked_stems={asset_id})
    project_name = _clean_title(row["project_name"])
    return filename or (project_name if project_name not in _GENERIC_PROJECT_NAMES else None)


def _freeze_pipeline_title(
    conn: BusinessConnection,
    *,
    pipeline_id: str,
    source_title: str | None,
    rename_project: bool = False,
) -> None:
    title = _clean_title(source_title)
    if title is None:
        return
    row = conn.execute(
        "SELECT project_id, stage_detail FROM replica_pipeline_tasks WHERE id = %s FOR UPDATE",
        (pipeline_id,),
    ).fetchone()
    if row is None:
        return
    detail = dict(row["stage_detail"] or {})
    detail.setdefault("sourceTitle", title)
    conn.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail = %s, updated_at = now() WHERE id = %s",
        (json.dumps(detail, ensure_ascii=False), pipeline_id),
    )
    if rename_project:
        conn.execute(
            "UPDATE projects SET name = %s, updated_at = now() WHERE id = %s",
            (title, row["project_id"]),
        )


def _encode_pipeline_cursor(created_at: object, pipeline_id: object) -> str:
    raw = json.dumps([str(created_at), str(pipeline_id)], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_pipeline_cursor(cursor: str) -> tuple[str, str]:
    try:
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        value = json.loads(raw)
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise HTTPException(
            422,
            detail={"code": "REPLICA_PIPELINE_CURSOR_INVALID", "message": "任务列表游标无效。"},
        ) from exc
    if (
        not isinstance(value, list)
        or len(value) != 2
        or not all(isinstance(part, str) and part for part in value)
    ):
        raise HTTPException(
            422,
            detail={"code": "REPLICA_PIPELINE_CURSOR_INVALID", "message": "任务列表游标无效。"},
        )
    try:
        parsed_created_at = datetime.fromisoformat(value[0].replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(
            422,
            detail={"code": "REPLICA_PIPELINE_CURSOR_INVALID", "message": "任务列表游标无效。"},
        ) from exc
    if parsed_created_at.tzinfo is None:
        raise HTTPException(
            422,
            detail={"code": "REPLICA_PIPELINE_CURSOR_INVALID", "message": "任务列表游标无效。"},
        )
    return value[0], value[1]


class ReplicaCandidate(TypedDict):
    assetId: str
    state: Literal["unchecked", "passed", "rejected"]
    issueCodes: list[str]
    issues: list[str]


class ReplicaFirstFrame(TypedDict):
    substage: str
    generatedCount: int
    checkedCount: int
    passedCount: int
    candidatesVersionId: str | None
    candidates: list[ReplicaCandidate]
    reviewState: NotRequired[str]


class ReplicaProgress(TypedDict):
    step: int
    total: int
    label: str


class ReplicaFailure(TypedDict):
    code: str
    message: str
    retryable: bool


class ReplicaSummary(TypedDict):
    id: str
    projectId: str | None
    characterVersionId: str
    platform: str
    videoId: str | None
    title: str
    sourceTitle: str | None
    durationSeconds: int | None
    status: str
    stage: str
    createdAt: str
    updatedAt: str
    batchId: str | None
    progress: ReplicaProgress
    deliverableCount: NotRequired[int]
    quantity: NotRequired[int | None]
    canRegenerate: NotRequired[bool]
    reviewState: NotRequired[str]
    coverUrl: NotRequired[str]
    sourceFrameAssetId: NotRequired[str]
    failure: NotRequired[ReplicaFailure]
    firstFrame: NotRequired[ReplicaFirstFrame]
    shortRef: NotRequired[str]
    awaitingAction: NotRequired[
        Literal["storyboard_review", "first_frame_choice", "confirm_quote"] | None
    ]
    storyboardIssues: NotRequired[list[dict[str, object]]]


class ReplicaPage(TypedDict):
    items: list[ReplicaSummary]
    nextCursor: str | None
    total: int


class ReplicaAttempt(TypedDict):
    key: str
    characterVersionId: str


class ReplicaFees(TypedDict):
    settledCredits: int
    reservedCredits: int
    newCredits: int


class ReplicaDetail(ReplicaSummary):
    delivery: NotRequired[BatchDelivery]
    awaitingSince: str | None
    stageDetail: dict[str, object]
    totalQuoteConfirmed: bool
    quoteReady: bool
    feeSummary: ReplicaFees
    acceptedAttempt: NotRequired[ReplicaAttempt]
    promptVersionId: NotRequired[str]
    firstFrameAssetId: NotRequired[str]
    promptText: NotRequired[str]
    scriptText: NotRequired[str]
    resolution: NotRequired[str | None]
    priceTier: NotRequired[str | None]
    unitCredits: NotRequired[int | None]
    estimatedCredits: NotRequired[int | None]
    maxCredits: NotRequired[int | None]
    estimatedPriceFen: NotRequired[int | None]
    fingerprint: NotRequired[str | None]
    frozenAt: NotRequired[str | None]


def _first_frame_candidates(
    *,
    result_version_id: object,
    payload_json: object,
    first_frame: dict[str, object],
) -> ReplicaFirstFrame | None:
    version_id = str(result_version_id) if result_version_id else None
    review = first_frame.get("review")
    if version_id is None and isinstance(review, dict):
        candidate_version = review.get("candidatesVersionId")
        version_id = str(candidate_version) if candidate_version else None
    candidates: list[object] = []
    payload = payload_json
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = None
    if isinstance(payload, dict) and isinstance(payload.get("candidates"), list):
        candidates = payload["candidates"]
    if isinstance(review, dict) and isinstance(review.get("assetIds"), list):
        allowed = {value for value in review["assetIds"] if isinstance(value, str)}
        if candidates:
            candidates = [
                item
                for item in candidates
                if isinstance(item, dict)
                and isinstance(item.get("asset_id"), str)
                and item["asset_id"] in allowed
            ]
        else:
            candidates = [{"asset_id": value, "quality": None} for value in review["assetIds"]]
    rendered: list[ReplicaCandidate] = []
    for candidate in candidates:
        if not isinstance(candidate, dict) or not isinstance(candidate.get("asset_id"), str):
            continue
        quality = candidate.get("quality")
        passed: bool | None = None
        issue_codes: list[str] = []
        actual_count: object = None
        if isinstance(quality, dict):
            verdict = quality.get("passed")
            if isinstance(verdict, bool):
                passed = verdict
            inspection = quality.get("inspection")
            if isinstance(inspection, dict):
                actual_count = inspection.get("person_count")
            raw_codes = quality.get("issue_codes")
            if isinstance(raw_codes, list):
                issue_codes = [str(code) for code in raw_codes if isinstance(code, str)][:20]
        elif isinstance(quality, bool):
            passed = quality
        issues = [
            _FIRST_FRAME_ISSUE_MESSAGES.get(code, "候选首帧未通过质检") for code in issue_codes
        ]
        expected_count = first_frame.get("expectedPersonCount")
        if (
            "PERSON_COUNT_INVALID" in issue_codes
            and type(expected_count) is int
            and type(actual_count) is int
            and expected_count >= 0
            and actual_count >= 0
            and actual_count != expected_count
        ):
            index = issue_codes.index("PERSON_COUNT_INVALID")
            issues[index] += f"（原片 {expected_count} 人，候选 {actual_count} 人）"
        rendered.append(
            {
                "assetId": candidate["asset_id"],
                "state": "unchecked" if passed is None else ("passed" if passed else "rejected"),
                "issueCodes": issue_codes,
                "issues": issues,
            }
        )
    if not rendered and not first_frame:
        return None
    checked = [candidate for candidate in rendered if candidate["state"] != "unchecked"]
    return {
        "substage": str(first_frame.get("substage") or "source_frames"),
        "generatedCount": len(rendered),
        "checkedCount": len(checked),
        "passedCount": sum(candidate["state"] == "passed" for candidate in rendered),
        "candidatesVersionId": version_id,
        "candidates": rendered,
    }


def _pipeline_title(row: BusinessRow, detail: dict[str, object]) -> tuple[str, str | None]:
    source_title = _clean_title(detail.get("sourceTitle"))
    custom_title = _clean_title(detail.get("customTitle"))
    batch_title = _clean_title(row["batch_display_name"])
    if custom_title and batch_title and bool(row["batch_title_is_newer"]):
        custom_title = batch_title
    upload_title = _filename_title(
        row["source_storage_uri"],
        row["source_metadata_json"],
        blocked_stems={str(row["video_id"])},
    )
    project_title = _clean_title(row["project_name"])
    catalog_title = _clean_title(row["catalog_title"])
    fallback = f"复刻视频 · {str(row['created_at'])[:16]}"
    title = custom_title or batch_title or source_title
    if title is None and str(row["platform"]) == "upload":
        title = upload_title or (
            project_title if project_title not in _GENERIC_PROJECT_NAMES else None
        )
    title = (
        title
        or catalog_title
        or (project_title if project_title not in _GENERIC_PROJECT_NAMES else None)
    )
    return title or fallback, source_title or upload_title or catalog_title


def _pipeline_duration_seconds(row: BusinessRow, detail: dict[str, object]) -> int | None:
    candidates: list[object] = [detail.get("outputDurationSeconds")]
    authorization = detail.get("totalAuthorization")
    if isinstance(authorization, dict):
        candidates.append(authorization.get("durationSeconds"))
    snapshot = row["quote_snapshot"]
    if isinstance(snapshot, dict):
        candidates.append(snapshot.get("durationSeconds"))
    for value in candidates:
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    duration_ms = detail.get("sourceDurationMs")
    if (
        isinstance(duration_ms, int | float)
        and not isinstance(duration_ms, bool)
        and duration_ms > 0
    ):
        return math.ceil(duration_ms / 1000)
    return None


def _public_stage_detail(row: BusinessRow, detail: dict[str, object]) -> dict[str, object]:
    public = dict(detail)
    if row["authorized_project_id"] is None:
        for key in ("sourceAssetId", "promptVersionId", "scriptVersionId", "history"):
            public.pop(key, None)
        public.pop("firstFrame", None)
        return public
    for key, authorized_key in (
        ("promptVersionId", "authorized_prompt_version_id"),
        ("scriptVersionId", "authorized_script_version_id"),
    ):
        if row[authorized_key] is None or public.get(key) != str(row[authorized_key]):
            public.pop(key, None)
    if row["authorized_first_frame_task_id"] is None:
        first_frame = public.get("firstFrame")
        public.pop("firstFrame", None)
        if isinstance(first_frame, dict) and isinstance(first_frame.get("substage"), str):
            public["firstFrame"] = {"substage": first_frame["substage"]}
    return public


def pipeline_awaiting_action(
    status: str, detail: dict[str, object]
) -> Literal["storyboard_review", "first_frame_choice", "confirm_quote"] | None:
    if status == rp.STATUS_AWAIT_CONFIRM:
        return "confirm_quote"
    if status == rp.STATUS_ANALYZING and isinstance(detail.get("storyboardReview"), dict):
        return "storyboard_review"
    first_frame = detail.get("firstFrame")
    if (
        status == rp.STATUS_FIRST_FRAMING
        and isinstance(first_frame, dict)
        and isinstance(first_frame.get("review"), dict)
    ):
        return "first_frame_choice"
    return None


def _pipeline_summary(
    row: BusinessRow, review: generation.SettledReview | None = None
) -> ReplicaSummary:
    detail = dict(row["stage_detail"] or {})
    title, source_title = _pipeline_title(row, detail)
    status = str(row["status"])
    step, label = _PROGRESS_STEPS.get(status, (1, status))
    awaiting_action = pipeline_awaiting_action(status, detail)
    failure_code = _clean_title(detail.get("failureCode"))
    if status == rp.STATUS_FAILED:
        step, label = _failed_progress(row["stage"], failure_code)
    first_frame_status = _clean_title(row["first_frame_status"])
    first_frame = detail.get("firstFrame")
    authorized_first_frame = row["authorized_first_frame_task_id"] is not None
    rendered_first_frame = _first_frame_candidates(
        result_version_id=row["first_frame_result_version_id"],
        payload_json=row["first_frame_payload_json"],
        first_frame=(
            first_frame if authorized_first_frame and isinstance(first_frame, dict) else {}
        ),
    )
    checkpoint_generated = int(row["first_frame_checkpoint_generated_count"] or 0)
    checkpoint_checked = int(row["first_frame_checkpoint_checked_count"] or 0)
    checkpoint_passed = int(row["first_frame_checkpoint_passed_count"] or 0)
    uncertain = first_frame_status == "SUBMISSION_UNCERTAIN" and status in {
        rp.STATUS_FIRST_FRAMING,
        rp.STATUS_DRAINING,
    }
    if isinstance(first_frame, dict) and isinstance(first_frame.get("review"), dict):
        # 旧任务的生成进度不能覆盖当前复核池，尤其是换场景后池子已清空时。
        checkpoint_generated = 0
    if checkpoint_generated or uncertain:
        rendered_first_frame = rendered_first_frame or {
            "substage": "candidates",
            "generatedCount": 0,
            "checkedCount": 0,
            "passedCount": 0,
            "candidatesVersionId": None,
            "candidates": [],
        }
        if checkpoint_generated:
            rendered_first_frame["generatedCount"] = max(
                rendered_first_frame["generatedCount"], checkpoint_generated
            )
            rendered_first_frame["checkedCount"] = max(
                rendered_first_frame["checkedCount"], checkpoint_checked
            )
            rendered_first_frame["passedCount"] = max(
                rendered_first_frame["passedCount"], checkpoint_passed
            )
            if status == rp.STATUS_FIRST_FRAMING:
                label = f"首帧已检查 {checkpoint_checked}/{checkpoint_generated}"
        # 已归档的候选数量不能覆盖仍有请求待核对的事实。
        if uncertain:
            step, label = 3, "首帧结果待核对"
            rendered_first_frame["reviewState"] = "submission_uncertain"
    if awaiting_action == "storyboard_review":
        label = "请确认分镜"
    if awaiting_action == "first_frame_choice" and isinstance(first_frame, dict):
        review_marker = first_frame.get("review")
        if isinstance(review_marker, dict):
            # 轮到客户选首帧了：继续显示「准备人物首帧」客户不知道该自己操作，
            # 会以为卡住而去原项目重做，结果把刚选的首帧弄失效。
            label = (
                "等待重新选定首帧" if review_marker.get("inputsChanged") is True else "请选择首帧"
            )
    generation_uncertain = (
        status in {rp.STATUS_GENERATING, rp.STATUS_NEEDS_REVIEW} and detail.get("uncertain") is True
    )
    if generation_uncertain:
        step, label = 4, "成片结果待核对"
    if review and review.deliverable >= review.quantity:
        step, label = 4, "成片已恢复，正在同步"
    payload: ReplicaSummary = {
        "id": str(row["id"]),
        "projectId": (
            None if row["authorized_project_id"] is None else str(row["authorized_project_id"])
        ),
        # 受理时冻结的角色版本。一键要到首帧阶段才把它写到项目上，在拆解阶段失败的
        # 管线从没写过；任务详情靠这个字段让手动页沿用同一个角色。
        "characterVersionId": str(row["character_version_id"]),
        "platform": str(row["platform"]),
        "videoId": (
            None
            if str(row["platform"]) == "upload" and row["authorized_source_asset_id"] is None
            else str(row["video_id"])
        ),
        "title": title,
        "sourceTitle": source_title,
        "durationSeconds": _pipeline_duration_seconds(row, detail),
        "status": status,
        "stage": str(row["stage"]),
        "createdAt": str(row["created_at"]),
        "updatedAt": str(row["updated_at"]),
        "batchId": (
            None if row["authorized_batch_id"] is None else str(row["authorized_batch_id"])
        ),
        "progress": {"step": step, "total": 5, "label": label},
        "awaitingAction": awaiting_action,
    }
    short_ref = row["short_ref"]
    if isinstance(short_ref, str) and short_ref:
        payload["shortRef"] = short_ref
    if awaiting_action == "storyboard_review":
        sb_review = detail.get("storyboardReview")
        issues = sb_review.get("issues") if isinstance(sb_review, dict) else None
        if isinstance(issues, list):
            payload["storyboardIssues"] = [item for item in issues if isinstance(item, dict)]
    if review:
        payload["quantity"] = review.quantity
        payload["deliverableCount"] = review.deliverable
        payload["canRegenerate"] = review.can_regenerate
    if generation_uncertain:
        payload["reviewState"] = "submission_uncertain"
    if row["catalog_cover_key"]:
        payload["coverUrl"] = CoverEnricher.stable_url(str(row["platform"]), str(row["video_id"]))
    if (
        row["authorized_project_id"] is not None
        and isinstance(first_frame, dict)
        and first_frame.get("sourceFrameAssetId")
    ):
        payload["sourceFrameAssetId"] = first_frame["sourceFrameAssetId"]
    if failure_code:
        payload["failure"] = {
            "code": failure_code,
            "message": _clean_title(detail.get("failureMessage")) or "任务未完成。",
            "retryable": bool(detail.get("retryable")),
        }
    if rendered_first_frame is not None:
        payload["firstFrame"] = rendered_first_frame
    return payload


@router.post("/replica-guide/seen")
def mark_replica_guide_seen(request: ReplicaGuideSeenRequest, db: BusinessDbDep) -> dict[str, bool]:
    """同账号共用一次引导回执，兼容已在旧客户端看过的用户。"""
    with db.write() as (conn, actor):
        claimed = conn.execute(
            """
            INSERT INTO studio_notification_preferences (user_id, prefs_json)
            VALUES (%s, '{"replica_guide_seen": true}')
            ON CONFLICT (user_id) DO UPDATE
            SET prefs_json = (studio_notification_preferences.prefs_json::jsonb
                || excluded.prefs_json::jsonb)::text, updated_at = CURRENT_TIMESTAMP
            WHERE (studio_notification_preferences.prefs_json::jsonb
                -> 'replica_guide_seen') IS DISTINCT FROM 'true'::jsonb
            RETURNING user_id
            """,
            (actor.id,),
        ).fetchone()
    return {"show": claimed is not None and not request.previously_seen}


def _source_duration_ms(
    conn: BusinessConnection, actor: CurrentUser, source: ReplicaTotalQuoteRequest
) -> int | float | None:
    if source.project_id is None:
        video = get_viral_video(conn, platform=source.platform, video_id=source.video_id)
        if video is None:
            return None
        return apply_customer_resolution(conn, video, user_id=actor.id).duration_ms

    from app.analysis_routes import CreateAnalysisRequest, validate_analysis_enqueue

    _, measured = validate_analysis_enqueue(
        conn,
        actor=actor,
        project_id=source.project_id,
        request=CreateAnalysisRequest(asset_id=source.video_id),
    )
    if not math.isfinite(measured):
        raise rp.ReplicaPipelineError(
            422, "ANALYSIS_DURATION_UNAVAILABLE", "视频时长不可用，请重新上传。"
        )
    return measured * 1000


def _scene_name(option: ProjectCharacterVersionOption) -> str | None:
    # 已发布版本的快照决定外观，不能从可编辑的人物资料或源视频推断。
    persona = option.persona_snapshot_json
    constraints = persona.get("appearance_constraints_json")
    if not isinstance(constraints, dict) or constraints.get("appearance_type") != "scene":
        return None
    return str(persona.get("name") or "").strip()


def _require_replica_scene(
    conn: BusinessConnection, actor: CurrentUser, project_id: str, character_version_id: str
) -> None:
    # 复用项目选择器校验授权、发布快照及所有必需视图（含审核通过的 FRONT_FULL）。
    options = project_character_selection.list_available_project_character_versions(
        conn,
        actor=actor,
        project_id=project_id,
        character_version_id=character_version_id,
        owner_only=True,
    )
    if not options or not _scene_name(options[0]):
        raise rp.ReplicaPipelineError(
            422, "REPLICA_CHARACTER_NOT_FOUND", "请重新选择已发布且参考图完整的场景形象。"
        )


@router.post("/replica-total-quote", response_model=ReplicaTotalQuoteResponse)
def quote_replica_total(request: ReplicaTotalQuoteRequest, db: BusinessDbDep) -> dict[str, object]:
    """按服务端源片时长、人物、付费账户与本次发起键签发总报价，不创建任务或预占。"""
    with db.write() as (conn, actor):
        require_not_auditor(
            conn,
            actor=actor,
            action="replica_pipeline.quote",
            entity_type="viral_video",
            entity_id=request.video_id,
        )
        try:
            rp.require_pipeline_enabled(conn)
            if request.project_id is not None:
                if (
                    conn.execute(
                        "SELECT id FROM projects WHERE id=%s AND owner_user_id=%s",
                        (request.project_id, actor.id),
                    ).fetchone()
                    is None
                ):
                    raise rp.ReplicaPipelineError(404, "PROJECT_NOT_FOUND", "项目不存在或不可用。")
            duration = rp.require_output_duration(_source_duration_ms(conn, actor, request))
            _require_replica_scene(
                conn, actor, request.project_id or "", request.character_version_id
            )
            return issue_total(conn, actor.id, request, duration)
        except rp.ReplicaPipelineError as exc:
            raise HTTPException(
                exc.status_code, detail={"code": exc.code, "message": exc.message}
            ) from exc


@router.post("/replica-pipelines", status_code=202)
def initiate_replica_pipeline(
    request: ReplicaPipelineInitiateRequest,
    db: BusinessDbDep,
) -> dict[str, object]:
    """发起全自动复刻（幂等受理；人物预检在收费拆解前）."""
    return _initiate_pipeline(request, db)


@router.post("/replica-pipelines/upload", status_code=202)
def initiate_uploaded_replica_pipeline(
    request: UploadedReplicaPipelineRequest, db: BusinessDbDep
) -> dict[str, object]:
    """已上传来源直接接自动编排；不新建项目、不再次下载或上传原片。"""
    return _initiate_pipeline(request, db)


def _initiate_pipeline(
    request: ReplicaPipelineInitiateRequest | UploadedReplicaPipelineRequest, db: BusinessDbDep
) -> dict[str, object]:
    with db.write() as (conn, actor):
        platform: Literal["upload", "douyin", "xiaohongshu", "wechat_channels"]
        if isinstance(request, UploadedReplicaPipelineRequest):
            entity_type, entity_id = "project", request.project_id
            platform, project_id, video_id = "upload", request.project_id, request.source_asset_id
        else:
            entity_type, entity_id = "viral_video", f"{request.platform}:{request.video_id}"
            platform, project_id, video_id = request.platform, None, request.video_id
        require_not_auditor(
            conn,
            actor=actor,
            action="replica_pipeline.initiate",
            entity_type=entity_type,
            entity_id=entity_id,
        )
        if not request.preprocess_acknowledged:
            raise HTTPException(
                422,
                detail={
                    "code": "REPLICA_PREPROCESS_NOT_ACKNOWLEDGED",
                    "message": "请先确认预处理费用说明。",
                },
            )
        source = ReplicaTotalQuoteRequest(
            platform=platform,
            project_id=project_id,
            video_id=video_id,
            character_version_id=request.character_version_id,
            idempotency_key=request.idempotency_key,
        )
        try:
            result = rp.enqueue_replica_pipeline(
                conn,
                owner_user_id=actor.id,
                platform=source.platform,
                video_id=source.video_id,
                character_version_id=source.character_version_id,
                idempotency_key=source.idempotency_key,
                request_hash=request_hash(source, request),
                existing_project_id=source.project_id,
                source_asset_id=source.video_id if source.project_id is not None else None,
            )
            if result["replay"]:
                return result
            rp.require_pipeline_enabled(conn)
            measured_ms = _source_duration_ms(conn, actor, source)
            duration = rp.require_output_duration(measured_ms)
            pipeline_id = str(result["id"])
            accept_total(conn, actor.id, source, duration, request, pipeline_id)
            # 人物不可用时，同一事务内的授权、任务和新建项目一起回滚。
            _require_replica_scene(
                conn, actor, str(result["projectId"]), request.character_version_id
            )
            if isinstance(request, UploadedReplicaPipelineRequest):
                _freeze_pipeline_title(
                    conn,
                    pipeline_id=pipeline_id,
                    source_title=_request_source_title(request.source_filename)
                    or _uploaded_source_title(
                        conn,
                        owner_user_id=actor.id,
                        project_id=request.project_id,
                        asset_id=request.source_asset_id,
                    ),
                )
                conn.execute(
                    "UPDATE replica_pipeline_tasks SET stage_detail = stage_detail || %s::jsonb "
                    "WHERE id = %s",
                    (json.dumps({"sourceDurationMs": measured_ms}), result["id"]),
                )
            else:
                video = get_viral_video(conn, platform=request.platform, video_id=request.video_id)
                if video is not None:
                    video = apply_customer_resolution(conn, video, user_id=actor.id)
                _freeze_pipeline_title(
                    conn,
                    pipeline_id=pipeline_id,
                    source_title=None if video is None else video.title,
                    rename_project=True,
                )
        except rp.ReplicaPipelineError as exc:
            raise HTTPException(
                exc.status_code, detail={"code": exc.code, "message": exc.message}
            ) from exc
        return result


@router.get("/replica-pipelines/characters")
def list_pipeline_characters(
    conn: ReadDatabase,
    actor: ShortAuthUser,
    project_id: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
) -> dict[str, object]:
    """一键复刻只列出本人可用的场景。旧基础版默认值只映射到同人物唯一可用的场景。"""
    if (
        project_id is not None
        and conn.execute(
            "SELECT id FROM projects WHERE id=%s AND owner_user_id=%s", (project_id, actor.id)
        ).fetchone()
        is None
    ):
        raise HTTPException(
            404, detail={"code": "PROJECT_NOT_FOUND", "message": "项目不存在或不可用。"}
        )
    options = project_character_selection.list_available_project_character_versions(
        conn, actor=actor, project_id=project_id or "", owner_only=True
    )
    base_ids: dict[str, list[str]] = defaultdict(list)
    scenes: list[tuple[ProjectCharacterVersionOption, str]] = []
    for option in options:
        name = _scene_name(option)
        if name is None:
            base_ids[option.identity_id].append(option.character_version_id)
        elif name:
            scenes.append((option, name))
    counts = Counter(option.identity_id for option, _ in scenes)
    return {
        "characters": [
            {
                "characterVersionId": option.character_version_id,
                "name": f"{option.identity_name} · {name}",
                "versionNumber": option.version_number,
                "appearanceType": "scene",
                "baseCharacterVersionIds": (
                    base_ids[option.identity_id] if counts[option.identity_id] == 1 else []
                ),
            }
            for option, name in scenes
        ]
    }


@router.post("/replica-pipelines/{pipeline_id}/quote")
def quote_replica_pipeline(pipeline_id: str, db: BusinessDbDep) -> dict[str, object]:
    """确认卡报价（300s 凭证）：仅待确认、owner、未过 72h 窗口.

    方案 §4.1：确认必须携带**当前有效**报价凭证；确认卡过期重核价走本端点。
    """
    with db.write() as (conn, actor):
        row = conn.execute(
            "SELECT * FROM replica_pipeline_tasks WHERE id = %s AND owner_user_id = %s",
            (pipeline_id, actor.id),
        ).fetchone()
        if row is None:
            raise HTTPException(
                404, detail={"code": "REPLICA_PIPELINE_NOT_FOUND", "message": "编排任务不存在。"}
            )
        if str(row["status"]) != rp.STATUS_AWAIT_CONFIRM:
            raise HTTPException(
                409,
                detail={"code": "REPLICA_PIPELINE_NOT_AWAITING", "message": "当前不在待确认状态。"},
            )
        snapshot = row["quote_snapshot"]
        if not isinstance(snapshot, dict):
            raise HTTPException(
                409,
                detail={"code": "REPLICA_PIPELINE_QUOTE_MISSING", "message": "报价快照缺失。"},
            )
        # 先提交过期状态，退出事务后再返回 410。
        expired_now = confirm.expire_confirmation_if_due(conn, row)
        quote_response: dict[str, object] = {}
        if not expired_now:
            from app.generation import generation_price_quote

            resolution = str(snapshot.get("resolution") or "768P")
            if resolution not in ("768P", "2K"):
                resolution = "768P"
            quote = generation_price_quote(
                conn,
                resolution=resolution,  # type: ignore[arg-type]
                duration_seconds=int(snapshot.get("durationSeconds") or 0),
                quantity=int(snapshot.get("quantity") or 1),
                user_id=actor.id,
            )
            frozen_max = int(snapshot.get("maxCredits") or 0)
            if frozen_max > 0 and quote.estimated_credits > frozen_max:
                # 冻结上限是用户在确认页授权过的金额（评审 M8-r2#3）：现价上涨
                # 不能静默扩大授权——返回专用错误，用户可放弃后重新发起（新报价
                # 会重新冻结上限）。不提供「原地涨价确认」通道。
                raise HTTPException(
                    409,
                    detail={
                        "code": "REPLICA_PIPELINE_PRICE_CHANGED",
                        "message": "价格已变化，请放弃后重新发起以重新确认费用。",
                    },
                )
            quote_response = {
                "quoteToken": quote.quote_token,
                "maxCredits": min(quote.estimated_credits, frozen_max or quote.estimated_credits),
                "estimatedCredits": quote.estimated_credits,
                "priceTier": quote.price_tier,
                "durationSeconds": quote.duration_seconds,
                "fingerprint": str(snapshot.get("fingerprint") or ""),
            }
    if expired_now:
        raise HTTPException(
            410, detail={"code": "REPLICA_PIPELINE_EXPIRED", "message": "确认窗口已过期。"}
        )
    return quote_response


class ReplicaPreflightRequest(BaseModel):
    mode: Literal["video", "oral"]
    duration_ms: int = Field(ge=1, le=86_400_000)


@router.post("/replica-preflight")
def estimate_replica_preprocessing(
    request: ReplicaPreflightRequest, db: BusinessDbDep
) -> dict[str, object]:
    from app.billing_catalog import read_tariff, retail_snapshot
    from app.usage_billing import resolve_wallet_owner

    with db.write() as (conn, actor):
        wallet_owner = resolve_wallet_owner(conn, actor.id)
        if request.mode == "oral":
            return {
                "transcribeCredits": int(
                    str(
                        retail_snapshot(
                            conn, "asr", request.duration_ms / 1000, user_id=wallet_owner
                        )["credits"]
                    )
                ),
            }
        try:
            rp.require_pipeline_enabled(conn)
            duration = rp.require_output_duration(request.duration_ms)
        except rp.ReplicaPipelineError as exc:
            return {"unavailableReason": exc.message}
        if duration > 15:
            tariff = read_tariff(conn, "video_768p_long")
            if tariff is None or not tariff.enabled or not tariff.unit_credits:
                return {"unavailableReason": "16–30 秒生成档暂未开放，可改用手动复刻。"}
        from app.replica_pipeline_stages import FIRST_FRAME_QUANTITY

        return {
            "analysisCredits": int(
                str(retail_snapshot(conn, "analysis", 1, user_id=wallet_owner)["credits"])
            ),
            "firstFrameCredits": int(
                str(
                    retail_snapshot(
                        conn, "first_frame", FIRST_FRAME_QUANTITY, user_id=wallet_owner
                    )["credits"]
                )
            ),
            "firstFrameQuantity": FIRST_FRAME_QUANTITY,
        }


_PIPELINE_SUMMARY_FROM = """
    FROM replica_pipeline_tasks p
    LEFT JOIN projects pr ON pr.id = p.project_id AND pr.owner_user_id = p.owner_user_id
    LEFT JOIN assets src ON p.platform = 'upload' AND src.id = p.video_id
        AND src.project_id = pr.id
    LEFT JOIN viral_videos catalog ON catalog.platform = p.platform
        AND catalog.video_id = p.video_id AND catalog.deleted_at IS NULL
    LEFT JOIN generation_batches batch ON batch.id = p.batch_id
        AND batch.project_id = pr.id AND batch.created_by_user_id = p.owner_user_id
    LEFT JOIN analysis_tasks analysis ON analysis.id = p.analysis_task_id
        AND analysis.project_id = pr.id
    LEFT JOIN first_frame_tasks first_frame ON first_frame.id = p.first_frame_task_id
        AND first_frame.project_id = pr.id
    LEFT JOIN versions prompt_version ON prompt_version.id = p.prompt_version_id
        AND prompt_version.project_id = pr.id
    LEFT JOIN versions script_version ON script_version.id = p.script_version_id
        AND script_version.project_id = pr.id
    LEFT JOIN LATERAL (
        SELECT
            count(*)::int AS generated_count,
            count(*) FILTER (
                WHERE jsonb_typeof(candidate->'quality') = 'boolean'
                   OR jsonb_typeof(candidate#>'{quality,passed}') = 'boolean'
            )::int AS checked_count,
            count(*) FILTER (
                WHERE candidate->'quality' = 'true'::jsonb
                   OR candidate#>'{quality,passed}' = 'true'::jsonb
            )::int AS passed_count
        FROM jsonb_array_elements(
            CASE
                WHEN first_frame.result_json IS NOT JSON OBJECT THEN '[]'::jsonb
                WHEN jsonb_typeof(first_frame.result_json::jsonb#>'{checkpoint,candidates}')
                    = 'array'
                THEN first_frame.result_json::jsonb#>'{checkpoint,candidates}'
                ELSE '[]'::jsonb
            END
        ) AS candidate
    ) first_frame_checkpoint ON true
    LEFT JOIN versions first_frame_version ON first_frame_version.project_id = pr.id
        AND first_frame.id IS NOT NULL AND first_frame_version.kind = 'first_frame_candidates'
        AND first_frame_version.id = COALESCE(
            p.stage_detail#>>'{firstFrame,review,candidatesVersionId}',
            first_frame.result_version_id)
    LEFT JOIN task_diagnostic_refs diag_ref ON diag_ref.task_type = 'REPLICA_PIPELINE'
        AND diag_ref.task_id = p.id
"""


def _pipeline_summary_select(where: str) -> str:
    return (
        "SELECT p.*, pr.id AS authorized_project_id, pr.name AS project_name, "
        "src.id AS authorized_source_asset_id, src.storage_uri AS source_storage_uri, "
        "src.metadata_json AS source_metadata_json, catalog.title AS catalog_title, "
        "catalog.cover_key AS catalog_cover_key, "
        "batch.id AS authorized_batch_id, batch.display_name AS batch_display_name, "
        "COALESCE(batch.updated_at::timestamptz > p.updated_at, false) "
        "AS batch_title_is_newer, "
        "first_frame_version.id AS first_frame_result_version_id, "
        "prompt_version.id AS authorized_prompt_version_id, "
        "script_version.id AS authorized_script_version_id, "
        "analysis.id AS authorized_analysis_task_id, "
        "first_frame.id AS authorized_first_frame_task_id, "
        "first_frame.status AS first_frame_status, "
        "first_frame_checkpoint.generated_count AS first_frame_checkpoint_generated_count, "
        "first_frame_checkpoint.checked_count AS first_frame_checkpoint_checked_count, "
        "first_frame_checkpoint.passed_count AS first_frame_checkpoint_passed_count, "
        "first_frame_version.payload_json AS first_frame_payload_json, "
        "diag_ref.short_ref AS short_ref "
        f"{_PIPELINE_SUMMARY_FROM} WHERE {where}"
    )


def _hidden_replica_pipeline_ids(conn: BusinessConnection, user_id: str) -> list[str]:
    pref = conn.execute(
        "SELECT prefs_json FROM studio_notification_preferences WHERE user_id = %s",
        (user_id,),
    ).fetchone()
    if pref is None or not pref["prefs_json"]:
        return []
    try:
        parsed = json.loads(str(pref["prefs_json"]))
    except json.JSONDecodeError:
        return []
    raw = parsed.get("hidden_replica_pipelines") if isinstance(parsed, dict) else None
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, str) and item]


# 响应类型用于契约生成。保留原有字典序列化，避免过滤历史快照或改变缺省字段。
@router.get("/replica-pipelines", responses={200: {"model": ReplicaPage}})
def list_replica_pipelines(
    conn: ReadDatabase,
    actor: ShortAuthUser,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: str | None = None,
    project_id: Annotated[str | None, Query(max_length=200)] = None,
) -> dict[str, object]:
    """账号级复刻任务列表：从受理到交付始终只有一条主记录。

    ``project_id`` 供复刻页按项目取最近的一键记录：拆解阶段失败的管线还没把角色
    写到项目上，手动页靠这条记录沿用它的角色版本。
    """

    scope_clauses = ["p.owner_user_id = %s"]
    scope_parameters: list[object] = [actor.id]
    if project_id:
        scope_clauses.append("p.project_id = %s")
        scope_parameters.append(project_id)
    else:
        # Fold preference lookup into the query to avoid an extra round-trip on polling.
        scope_clauses.append(
            "NOT EXISTS ("
            "SELECT 1 FROM studio_notification_preferences pref "
            "WHERE pref.user_id = p.owner_user_id "
            "AND pref.prefs_json IS JSON OBJECT "
            "AND jsonb_typeof(pref.prefs_json::jsonb -> 'hidden_replica_pipelines') = 'array' "
            "AND (pref.prefs_json::jsonb -> 'hidden_replica_pipelines') ? p.id"
            ")"
        )
    clauses = list(scope_clauses)
    parameters = list(scope_parameters)
    if cursor:
        cursor_created_at, cursor_id = _decode_pipeline_cursor(cursor)
        clauses.append("(p.created_at, p.id) < (%s::timestamptz, %s)")
        parameters.extend([cursor_created_at, cursor_id])
    rows = conn.execute(
        _pipeline_summary_select(" AND ".join(clauses))
        + " ORDER BY p.created_at DESC, p.id DESC LIMIT %s",
        (*parameters, limit + 1),
    ).fetchall()
    total_row = conn.execute(
        "SELECT COUNT(*) AS total FROM replica_pipeline_tasks p WHERE "
        + " AND ".join(scope_clauses),
        scope_parameters,
    ).fetchone()
    page = rows[:limit]
    next_cursor = None
    if len(rows) > limit:
        last = page[-1]
        next_cursor = _encode_pipeline_cursor(last["created_at"], last["id"])
    reviews = generation.settled_reviews(conn, page)
    return {
        "items": [_pipeline_summary(row, reviews.get(str(row["id"]))) for row in page],
        "nextCursor": next_cursor,
        "total": int(total_row["total"] if total_row is not None else 0),
    }


@router.delete("/replica-pipelines/{pipeline_id}")
def hide_replica_pipeline(pipeline_id: str, db: BusinessDbDep) -> dict[str, bool]:
    """从客户任务列表中隐藏已结束的一键复刻任务（保留审计与计费记录）。"""
    with db.write() as (conn, actor):
        require_not_auditor(
            conn,
            actor=actor,
            action="replica_pipeline.hide",
            entity_type="replica_pipeline",
            entity_id=pipeline_id,
        )
        row = conn.execute(
            "SELECT id, status FROM replica_pipeline_tasks "
            "WHERE id = %s AND owner_user_id = %s FOR UPDATE",
            (pipeline_id, actor.id),
        ).fetchone()
        if row is None:
            raise HTTPException(
                404, detail={"code": "REPLICA_PIPELINE_NOT_FOUND", "message": "编排任务不存在。"}
            )
        if str(row["status"]) not in rp.TERMINAL_STATUSES:
            raise HTTPException(
                409,
                detail={
                    "code": "REPLICA_PIPELINE_NOT_TERMINAL",
                    "message": "仅支持移除已结束的复刻任务。",
                },
            )
        existing = _hidden_replica_pipeline_ids(conn, actor.id)
        if pipeline_id not in existing:
            updated = [*existing, pipeline_id][-500:]
            patch = json.dumps({"hidden_replica_pipelines": updated}, ensure_ascii=False)
            conn.execute(
                """
                INSERT INTO studio_notification_preferences (user_id, prefs_json)
                VALUES (%s, %s)
                ON CONFLICT (user_id) DO UPDATE
                SET prefs_json = (studio_notification_preferences.prefs_json::jsonb
                    || excluded.prefs_json::jsonb)::text, updated_at = CURRENT_TIMESTAMP
                """,
                (actor.id, patch),
            )
    return {"hidden": True}


@router.patch("/replica-pipelines/{pipeline_id}/title")
def rename_replica_pipeline(
    pipeline_id: str,
    request: ReplicaPipelineRenameRequest,
    db: BusinessDbDep,
) -> dict[str, str]:
    """改名仅影响这次复刻，同步已建立的成片批次。"""

    title = request.title.strip()
    if not title:
        raise HTTPException(
            422,
            detail={"code": "REPLICA_PIPELINE_TITLE_REQUIRED", "message": "请输入视频标题。"},
        )
    with db.write() as (conn, actor):
        row = conn.execute(
            "SELECT p.stage_detail, batch.id AS batch_id FROM replica_pipeline_tasks p "
            "LEFT JOIN projects pr ON pr.id = p.project_id "
            "AND pr.owner_user_id = p.owner_user_id "
            "LEFT JOIN generation_batches batch ON batch.id = p.batch_id "
            "AND batch.project_id = pr.id AND batch.created_by_user_id = p.owner_user_id "
            "WHERE p.id = %s AND p.owner_user_id = %s FOR UPDATE OF p",
            (pipeline_id, actor.id),
        ).fetchone()
        if row is None:
            raise HTTPException(
                404,
                detail={"code": "REPLICA_PIPELINE_NOT_FOUND", "message": "编排任务不存在。"},
            )
        detail = dict(row["stage_detail"] or {})
        detail["customTitle"] = title
        conn.execute(
            "UPDATE replica_pipeline_tasks SET stage_detail = %s, updated_at = now() WHERE id = %s",
            (json.dumps(detail, ensure_ascii=False), pipeline_id),
        )
        if row["batch_id"] is not None:
            conn.execute(
                "UPDATE generation_batches SET display_name = %s, updated_at = now() "
                "WHERE id = %s AND created_by_user_id = %s "
                "AND project_id IN (SELECT project_id FROM replica_pipeline_tasks "
                "WHERE id = %s AND owner_user_id = %s)",
                (title, row["batch_id"], actor.id, pipeline_id, actor.id),
            )
    return {"id": pipeline_id, "title": title}


@router.get("/replica-pipelines/active")
def find_active_replica_pipeline(
    platform: Literal["douyin", "xiaohongshu", "wechat_channels", "upload"],
    video_id: str,
    conn: ReadDatabase,
    actor: ShortAuthUser,
    attempt_key: Annotated[str | None, Query(min_length=8, max_length=128)] = None,
) -> dict[str, object]:
    """恢复当前视频的未完成任务或上一次可从原项目接手的首帧失败。"""
    if attempt_key is not None:
        # 提交已受理但响应丢失时，终态任务也应按同一幂等键找回。
        attempt = conn.execute(
            "SELECT id FROM replica_pipeline_tasks WHERE owner_user_id=%s AND platform=%s "
            "AND video_id=%s AND idempotency_key=%s",
            (actor.id, platform, video_id, f"{actor.id}:{attempt_key}"),
        ).fetchone()
        return {"pipelineId": str(attempt["id"]) if attempt else None}
    row = conn.execute(
        """WITH source_attempts AS (
               SELECT id, status, stage, created_at FROM replica_pipeline_tasks
               WHERE owner_user_id = %s AND platform = %s AND video_id = %s
           )
           SELECT id, status FROM source_attempts
           WHERE status = ANY(%s) OR (status = %s AND stage = %s AND id = (
               SELECT id FROM source_attempts ORDER BY created_at DESC, id DESC LIMIT 1
           ))
           ORDER BY (status = %s), created_at DESC, id DESC LIMIT 1""",
        (
            actor.id,
            platform,
            video_id,
            sorted(rp.ACTIVE_STATUSES | {rp.STATUS_NEEDS_REVIEW_SETTLED}),
            rp.STATUS_FAILED,
            f"{rp.STAGE_FIRST_FRAME}:failed",
            rp.STATUS_FAILED,
        ),
    ).fetchone()
    result: dict[str, object] = {"pipelineId": str(row["id"]) if row is not None else None}
    if row is not None and row["status"] in rp.ACTIVE_STATUSES:
        return result
    blocking = conn.execute(
        """SELECT id FROM replica_pipeline_tasks
           WHERE owner_user_id = %s AND status = ANY(%s) LIMIT 1""",
        (actor.id, sorted(rp.ACTIVE_STATUSES)),
    ).fetchone()
    if blocking is not None:
        result["blockingPipelineId"] = str(blocking["id"])
    return result


@router.get("/replica-pipelines/{pipeline_id}", responses={200: {"model": ReplicaDetail}})
def read_replica_pipeline(
    pipeline_id: str, conn: ReadDatabase, actor: ShortAuthUser, include_delivery: bool = False
) -> dict[str, object]:
    """状态查询（owner 本人）：阶段/报价/产物断点/失败原因."""
    row = conn.execute(
        _pipeline_summary_select("p.id = %s AND p.owner_user_id = %s"),
        (pipeline_id, actor.id),
    ).fetchone()
    if row is None:
        raise HTTPException(
            404, detail={"code": "REPLICA_PIPELINE_NOT_FOUND", "message": "编排任务不存在。"}
        )
    from app.replica_pipeline_stages import _stage_detail  # noqa: PLC0415

    detail = dict(_stage_detail(row))
    total_confirmed = detail.pop("totalAuthorization", None) is not None
    payload: dict[str, object] = dict(
        _pipeline_summary(row, generation.settled_reviews(conn, [row]).get(pipeline_id))
    )
    payload.update(
        {
            "awaitingSince": (
                None if row["awaiting_since"] is None else str(row["awaiting_since"])
            ),
            "stageDetail": _public_stage_detail(row, detail),
            "totalQuoteConfirmed": total_confirmed,
        }
    )
    if total_confirmed:
        payload["acceptedAttempt"] = {
            "key": str(row["idempotency_key"]).removeprefix(f"{actor.id}:"),
            "characterVersionId": str(row["character_version_id"]),
        }
    if row["authorized_prompt_version_id"]:
        payload["promptVersionId"] = str(row["authorized_prompt_version_id"])
    first_frame = detail.get("firstFrame")
    if (
        row["authorized_first_frame_task_id"]
        and isinstance(first_frame, dict)
        and first_frame.get("firstFrameAssetId")
    ):
        payload["firstFrameAssetId"] = first_frame.get("firstFrameAssetId")
    quote = confirm.confirm_quote_payload(row)
    if "quantity" in payload:
        # 老报价快照可能没有数量，不能覆盖已按交付规则归一化的名额。
        quote.pop("quantity", None)
    payload.update(quote)
    if row["authorized_batch_id"]:
        batch_id = str(row["authorized_batch_id"])
        payload["batchId"] = batch_id
        if include_delivery:
            # 保留批次二次鉴权和审计。按交付白名单序列化，绝不透传提示词、供应商或重试详情。
            payload["delivery"] = get_batch_delivery(
                conn, batch_id=batch_id, actor=actor
            ).model_dump()
    # 确认卡核对内容（评审 M8-r1#2）：提示词/文案正文 + 三栏费用。
    _attach_review_material(conn, row, detail, payload)
    return payload


def _attach_review_material(
    conn: Database,
    row: BusinessRow,
    detail: dict[str, object],
    payload: dict[str, object],
) -> None:
    """确认卡核对产物与费用三栏（方案 §7/§4.3）.

    三栏：已结算（charged_credits 汇总）/ 仍预占（reserved_credits 汇总，
    按尚未终态的计费操作）/ 本次新增（冻结报价 estimatedCredits）。
    计费按子任务、提交人及服务关联（billing_operations 无 project 维度）。
    """
    authorized_project_id = row["authorized_project_id"]
    prompt_id = detail.get("promptVersionId")
    script_id = detail.get("scriptVersionId")
    versions = project_payloads(
        conn,
        authorized_project_id,
        [key for key in (prompt_id, script_id) if isinstance(key, str) and key],
    )
    for key, body in versions.items():
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except ValueError:
                continue
        if not isinstance(body, dict):
            continue
        if key == prompt_id and isinstance(body.get("prompt_text"), str):
            payload["promptText"] = body["prompt_text"]
        if key == script_id:
            text = body.get("full_text") or body.get("text")
            if isinstance(text, str):
                payload["scriptText"] = text
    # 重试替换掉的旧尝试也计入（评审 M8-r2#4）：费用汇总必须覆盖全部已收费
    # 尝试，否则「旧尝试已结算、新尝试成功」时确认卡会丢失已结算金额。
    history = detail.get("history")
    history_ids = [str(value) for value in history if value] if isinstance(history, list) else []
    analysis_id = row["authorized_analysis_task_id"]
    first_frame_id = row["authorized_first_frame_task_id"]
    settled = 0
    reserved = 0
    if authorized_project_id is not None and (history_ids or analysis_id or first_frame_id):
        sums = conn.execute(
            """
            WITH tasks AS (
                SELECT id, created_by_user_id, 'analysis' AS service, id = %s AS linked
                FROM analysis_tasks
                WHERE project_id = %s AND (id = %s OR id = ANY(%s))
                UNION ALL
                SELECT id, created_by_user_id, 'first_frame', id = %s FROM first_frame_tasks
                WHERE project_id = %s AND (id = %s OR id = ANY(%s))
            ), candidates AS (
                SELECT *, COUNT(*) OVER (PARTITION BY id, created_by_user_id) AS matches
                FROM tasks
            )
            SELECT COALESCE(SUM(CASE WHEN state = 'SUCCEEDED' THEN charged_credits END), 0)
                       AS settled,
                   COALESCE(SUM(CASE WHEN state NOT IN ('SUCCEEDED','CANCELLED','FAILED')
                       THEN reserved_credits END), 0) AS reserved
            FROM candidates tasks JOIN billing_task_facts op ON op.source_id = tasks.id
                AND op.service = tasks.service AND op.user_id = tasks.created_by_user_id
            WHERE tasks.created_by_user_id = %s AND (tasks.linked OR tasks.matches = 1)
              AND op.task_kind = CASE tasks.service
                    WHEN 'analysis' THEN 'analysis_task' ELSE tasks.service END
            """,
            (
                analysis_id,
                authorized_project_id,
                analysis_id,
                history_ids,
                first_frame_id,
                authorized_project_id,
                first_frame_id,
                history_ids,
                row["owner_user_id"],
            ),
        ).fetchone()
        if sums is not None:
            settled = int(sums["settled"] or 0)
            reserved = int(sums["reserved"] or 0)
    payload["feeSummary"] = {
        "settledCredits": settled,
        "reservedCredits": reserved,
        "newCredits": int(
            (row["quote_snapshot"] or {}).get("estimatedCredits", 0)
            if isinstance(row["quote_snapshot"], dict)
            else 0
        ),
    }


@router.post("/replica-pipelines/{pipeline_id}/confirm")
def confirm_replica_pipeline(
    pipeline_id: str, request: ReplicaPipelineConfirmRequest, db: BusinessDbDep
) -> dict[str, object]:
    """确认并建批次（单一事务：锁序 projects→pipeline→校验→预占）."""
    with db.write() as (conn, actor):
        require_not_auditor(
            conn,
            actor=actor,
            action="replica_pipeline.confirm",
            entity_type="replica_pipeline",
            entity_id=pipeline_id,
        )
        try:
            rp.require_pipeline_enabled(conn)
        except rp.ReplicaPipelineError as exc:
            raise HTTPException(exc.status_code, detail={"code": exc.code, "message": exc.message})
        try:
            return confirm.confirm_pipeline(
                conn,
                pipeline_id=pipeline_id,
                owner_user_id=actor.id,
                quote_token=request.quote_token,
                max_credits=request.max_credits,
                expected_fingerprint=request.fingerprint,
            )
        except rp.ReplicaPipelineError as exc:
            raise HTTPException(exc.status_code, detail={"code": exc.code, "message": exc.message})


@router.post("/replica-pipelines/{pipeline_id}/cancel")
def cancel_replica_pipeline(pipeline_id: str, db: BusinessDbDep) -> dict[str, object]:
    with db.write() as (conn, actor):
        try:
            return confirm.cancel_pipeline(conn, pipeline_id=pipeline_id, owner_user_id=actor.id)
        except rp.ReplicaPipelineError as exc:
            raise HTTPException(exc.status_code, detail={"code": exc.code, "message": exc.message})


@router.post("/replica-pipelines/{pipeline_id}/regenerate")
def regenerate_replica_pipeline(
    pipeline_id: str, request: ReplicaPipelineRegenerateRequest, db: BusinessDbDep
) -> dict[str, object]:
    with db.write() as (conn, actor):
        require_not_auditor(
            conn,
            actor=actor,
            action="replica_pipeline.regenerate",
            entity_type="replica_pipeline",
            entity_id=pipeline_id,
        )
        try:
            rp.require_pipeline_enabled(conn)
        except rp.ReplicaPipelineError as exc:
            raise HTTPException(exc.status_code, detail={"code": exc.code, "message": exc.message})
        try:
            return generation.regenerate_pipeline(
                conn,
                pipeline_id=pipeline_id,
                owner_user_id=actor.id,
                quote_token=request.quote_token,
                max_credits=request.max_credits,
            )
        except rp.ReplicaPipelineError as exc:
            raise HTTPException(exc.status_code, detail={"code": exc.code, "message": exc.message})


@router.post("/replica-pipelines/{pipeline_id}/accept-partial")
def accept_partial_replica_pipeline(pipeline_id: str, db: BusinessDbDep) -> dict[str, object]:
    with db.write() as (conn, actor):
        try:
            return generation.accept_partial(conn, pipeline_id=pipeline_id, owner_user_id=actor.id)
        except rp.ReplicaPipelineError as exc:
            raise HTTPException(exc.status_code, detail={"code": exc.code, "message": exc.message})


__all__ = ["router", "ReplicaPipelineInitiateRequest"]
