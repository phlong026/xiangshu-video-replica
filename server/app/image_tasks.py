"""Durable worker state for first-frame and simple-character image jobs.

These helpers deliberately keep provider calls outside database transactions.
The synchronous routes remain available for older desktop releases; new
clients enqueue here and poll the durable task row instead.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal, cast
from uuid import uuid4

from fastapi import HTTPException

from app import content_store
from app.auth import CurrentUser, Role
from app.character_asset_review import cleanup_publication_objects
from app.character_identity import read_identity_row, require_identity_active
from app.character_prompt_contract import h3_scene_contact_sheet_prompt
from app.db_portable import BusinessConnection, BusinessRow
from app.first_frame_guards import require_stable_first_frame_inputs
from app.first_frames import (
    FIRST_FRAME_IMAGE_CONTENT_TYPES,
    FIRST_FRAME_MODELS,
    MAX_FIRST_FRAME_QUALITY_ATTEMPTS,
    ApilioImageProvider,
    FakeFirstFrameQualityInspector,
    FirstFrameGenerationPlan,
    FirstFrameGenerationWork,
    FirstFrameModel,
    FirstFrameQualityInspector,
    FirstFrameQualityInspectorFailed,
    FirstFrameQualityResult,
    FirstFrameQualityUnavailable,
    GeneratedImage,
    ImageInput,
    ImageProvider,
    ImageProviderFailed,
    ImageProviderResultUnusable,
    RetryableImageProviderFailed,
    StoredFirstFrameCandidates,
    complete_first_frame_generation,
    evaluate_scene_contact_sheet_quality,
    load_first_frame_generation_work,
    perform_first_frame_generation,
    prepare_first_frame_generation,
    store_first_frame_generation,
)
from app.permissions import require_not_auditor, require_project_access, write_audit
from app.simple_character import (
    SIMPLE_CONTACT_SHEET_MODEL,
    PreparedSimpleCharacterGeneration,
    SimpleCharacterCreationResult,
    SimpleCharacterRegenerationResult,
    SimpleSceneLookResult,
    create_simple_character,
    create_simple_scene_look,
    prepare_simple_character_generation,
    regenerate_simple_character_contact_sheet,
    scene_contact_sheet_prompt,
    store_simple_character_publication,
)
from app.storage import (
    StorageAdapter,
    StorageBackendUnavailable,
    StorageObjectNotFound,
    require_storage_match,
    storage_object_ref_from_uri,
)

# Each external image/QC request has a 240-second timeout and may retry once.
# Keep a moderate crash-detection window and renew it between every long I/O
# phase instead of relying on one fixed lease for the whole multi-round job.
IMAGE_TASK_LEASE_MINUTES = 30
# 人物五视图上游是同步接口、无任务号可回查：落 UNCERTAIN 后不可能自愈，
# 只会把创建入口拖死在「待核对」。给一个短窗口（覆盖上游延迟返回的可能）
# 后由领任务扫描自动转失败；额度在落 UNCERTAIN 时已解冻，转失败不动钱包。
IMAGE_TASK_UNCERTAIN_EXPIRE_MINUTES = 5
ACTIVE_IMAGE_TASK_STATUSES = ("PENDING", "RUNNING")
LEGACY_CHARACTER_SHEET_MODEL: FirstFrameModel = "gpt-image-2"
# 429 限流错峰重试上限：与到期回收的 attempt>=3 终止线对齐，每次领取
# attempt+1，最多 3 次供应商调用后落为忙碌失败，交用户自助重新生成。
IMAGE_TASK_RATE_LIMIT_MAX_ATTEMPTS = 3
IMAGE_TASK_RATE_LIMIT_BACKOFF_BASE_SECONDS = 5.0
IMAGE_TASK_RATE_LIMIT_BACKOFF_CAP_SECONDS = 45.0
# 出图「结果不可用」的自动重试上限：上游已报成功，但返回的结果没法用（缺图、
# 空图、张数不符、图片校验不过）。这类失败有重新发起后成功的例子（生产上手动
# 任务 2 起，样本很少），2026-12-19 用户拍板允许自动重试；每次领取 attempt+1，上限 2 即只
# 自动重试一次，仍不可用再落失败。attempt 与 429 错峰重排队共用同一个计数：先后
# 遇到 429 和结果不可用的任务可能等不到这次重试——宁可不重试，也不多花一次。
IMAGE_TASK_UNUSABLE_RESULT_MAX_ATTEMPTS = 2
IMAGE_TASK_RESULT_UNUSABLE = "IMAGE_TASK_RESULT_UNUSABLE"
# 出图已归档、只差质检结论时的自动重试。质检是一次视觉模型调用，生产上会超时、
# 会撞网关 5xx/401，故障通常持续数十秒到数分钟。旧策略「立即重排一次、再失败判
# 待核对」两次之间没有间隔，必然撞同一个故障窗口——2026-12-21 至 12-24 流水线上
# 停进人工核对台的首帧任务全部源于此，而图其实早已生成。重试只重发质检请求：
# 不重新出图、不产生第二笔出图费用；间隔期任务回队列且未到期不领取，不占 worker。
# 重试额度记在检查点里而不是数 attempt：attempt 是「可能付费的提交」的计数。
IMAGE_TASK_QUALITY_MAX_RETRIES = 5
# 一条任务靠质检重试最多能走到第几次 attempt（首次出图 + 全部质检重试）。
IMAGE_TASK_QUALITY_MAX_ATTEMPTS = IMAGE_TASK_QUALITY_MAX_RETRIES + 1
IMAGE_TASK_QUALITY_RETRY_BACKOFF_BASE_SECONDS = 15.0
IMAGE_TASK_QUALITY_RETRY_BACKOFF_CAP_SECONDS = 120.0
IMAGE_TASK_QUALITY_RETRY = "FIRST_FRAME_QUALITY_RETRY"
IMAGE_TASK_QUALITY_UNAVAILABLE = "FIRST_FRAME_QUALITY_UNAVAILABLE"

logger = logging.getLogger(__name__)


def _is_rate_limited_cause(cause: BaseException) -> bool:
    """429=上游明确拒绝且未受理本次请求，重试不会重复计费。

    两个来源：传输层原始异常（``rate_limited`` 标记）与人物五视图包装层
    （detail 里的 ``failure_kind``）。超时/连接中断/5xx 一律不算——它们
    的结果未知，绝不允许自动重试。
    """
    if isinstance(cause, RetryableImageProviderFailed):
        return cause.rate_limited
    if isinstance(cause, HTTPException) and isinstance(cause.detail, dict):
        return str(cause.detail.get("failure_kind") or "") == "rate_limited"
    return False


def rate_limit_backoff_seconds(cause: BaseException, *, attempt: int) -> float:
    """限流错峰退避秒数：full jitter 指数退避并封顶，worker 在事务外 sleep。

    非 429 类失败返回 0。退避同时起到背压作用——占用中的 worker 槽位天然
    压住同进程后续任务的提交节奏，避免高并发下集体撞限流窗口。
    """
    if not _is_rate_limited_cause(cause):
        return 0.0
    window = IMAGE_TASK_RATE_LIMIT_BACKOFF_BASE_SECONDS * (2 ** max(0, attempt - 1))
    return random.uniform(0.0, min(IMAGE_TASK_RATE_LIMIT_BACKOFF_CAP_SECONDS, window))


def quality_retry_backoff_seconds(*, retry: int) -> float:
    """质检重试的退避秒数：半固定 + 半抖动的指数退避并封顶。

    固定的一半保证相邻两次质检至少隔开一个台阶——贴着上一次失败立刻重试，
    在同一个故障窗口里只会再失败一次；抖动的一半打散同时失败的任务，免得
    网关刚恢复就被同一批重试打满。
    """
    window: float = min(
        IMAGE_TASK_QUALITY_RETRY_BACKOFF_CAP_SECONDS,
        IMAGE_TASK_QUALITY_RETRY_BACKOFF_BASE_SECONDS * (2 ** max(0, retry - 1)),
    )
    return window / 2 + random.uniform(0.0, window / 2)


@dataclass(frozen=True)
class ImageTaskLease:
    id: str
    created_by_user_id: str
    worker_id: str
    attempt: int
    # 上一次尝试在产出任何可续查的东西之前就结束了（429 被拒、结果不可用）：
    # 本次必须重新提交，任务记录里只剩来源绑定。
    fresh_submission: bool = False


@dataclass(frozen=True)
class FirstFrameTaskPrepared:
    lease: ImageTaskLease
    plan: FirstFrameGenerationPlan
    provider: ImageProvider
    quality_inspector: FirstFrameQualityInspector
    auto_inspect: bool
    checkpoint_candidates: list[dict[str, object]]
    provider_submission: dict[str, object] | None = None


@dataclass(frozen=True)
class CharacterSheetTaskPrepared:
    lease: ImageTaskLease
    actor: CurrentUser
    operation: Literal["CREATE", "REGENERATE", "SCENE"]
    project_id: str | None
    identity_id: str | None
    display_name: str
    persona_name: str
    scene_description: str | None
    costume_description: str | None
    source_content: bytes
    source_content_type: str
    source_storage_key: str
    provider: ImageProvider
    quality_inspector: FirstFrameQualityInspector
    model: FirstFrameModel = SIMPLE_CONTACT_SHEET_MODEL
    source_asset_id: str | None = None


def canonical_request_hash(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _first_frame_checkpoint_candidates(
    row: BusinessRow, *, fresh_submission: bool = False
) -> list[dict[str, object]]:
    raw = row["result_json"]
    if raw is None:
        return []
    candidates = _parse_first_frame_checkpoint(raw)
    if candidates is None and _parse_first_frame_submission(raw) is not None:
        return []
    if candidates is None and fresh_submission:
        # 明确拒绝的提交只留下来源绑定。保留原记录，付费前仍须核验服务与模型。
        try:
            payload = json.loads(str(raw))
        except json.JSONDecodeError:
            payload = None
        if (
            isinstance(payload, dict)
            and set(payload) == {"execution"}
            and isinstance(payload["execution"], dict)
        ):
            return []
    if candidates is None:
        raise _task_error(
            409,
            "FIRST_FRAME_CHECKPOINT_INVALID",
            "已保存的首帧生成结果无效，请联系管理员核对。",
        )
    return candidates


def _parse_first_frame_checkpoint(raw: object) -> list[dict[str, object]] | None:
    try:
        payload = json.loads(str(raw))
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    checkpoint = payload.get("checkpoint")
    if not isinstance(checkpoint, dict) or checkpoint.get("schema_version") != 1:
        return None
    candidates = checkpoint.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return None
    if not all(isinstance(candidate, dict) for candidate in candidates):
        return None
    return cast(list[dict[str, object]], candidates)


def _carried_first_frame_checkpoint(raw: object) -> str | None:
    """新任务沿用旧任务已归档候选图时的初始 result_json；没有可沿用的返回 None。"""
    if (
        not _has_recoverable_first_frame_checkpoint(raw)
        or _parse_first_frame_checkpoint(raw) is None
    ):
        return None
    payload = json.loads(str(raw))
    # A new customer operation may reuse archived images, never another
    # operation's in-flight supplier receipt or cost record.
    payload.pop("provider_submission", None)
    # 质检重试额度按任务计：沿用旧图的新任务重新拥有完整的重试预算。
    if isinstance(payload.get("checkpoint"), dict):
        payload["checkpoint"].pop("qualityRetries", None)
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _first_frame_quality_retries(raw: object) -> int:
    """检查点里已用掉的质检重试次数；缺失或损坏一律按 0（宁可不重试）。"""
    try:
        payload = json.loads(str(raw))
    except json.JSONDecodeError:
        return 0
    if not isinstance(payload, dict):
        return 0
    checkpoint = payload.get("checkpoint")
    if not isinstance(checkpoint, dict):
        return 0
    retries = checkpoint.get("qualityRetries")
    if isinstance(retries, bool) or not isinstance(retries, int) or retries < 0:
        return 0
    return retries


def _with_first_frame_quality_retry(raw: object, retries: int) -> str | None:
    """把质检重试次数写回检查点；载荷不是预期结构时返回 None。"""
    try:
        payload = json.loads(str(raw))
    except json.JSONDecodeError:
        return None
    checkpoint = payload.get("checkpoint") if isinstance(payload, dict) else None
    if not isinstance(checkpoint, dict):
        return None
    checkpoint["qualityRetries"] = retries
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _parse_first_frame_submission(raw: object) -> dict[str, object] | None:
    try:
        payload = json.loads(str(raw))
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    receipt = payload.get("provider_submission")
    execution = payload.get("execution")
    if not isinstance(receipt, dict) or not isinstance(execution, dict):
        return None
    if (
        receipt.get("schema_version") != 1
        or execution.get("provider") != "apilio"
        or receipt.get("model") != execution.get("model")
        or not isinstance(receipt.get("output_count"), int)
        or receipt["output_count"] not in {1, 2, 3, 4}
        or not isinstance(receipt.get("cost_record_id"), str)
    ):
        return None
    for key in ("account_fingerprint", "request_hash"):
        value = receipt.get(key)
        if (
            not isinstance(value, str)
            or len(value) != 64
            or any(c not in "0123456789abcdef" for c in value)
        ):
            return None
    try:
        ApilioImageProvider._task_id(receipt.get("task_id"))
    except Exception:
        return None
    return receipt


def _has_recoverable_first_frame_checkpoint(raw: object) -> bool:
    try:
        payload = json.loads(str(raw))
    except json.JSONDecodeError:
        return False
    if not isinstance(payload, dict):
        return False
    execution = payload.get("execution")
    if not isinstance(execution, dict):
        return False
    if not str(execution.get("provider") or "") or not str(execution.get("model") or ""):
        return False
    if _parse_first_frame_submission(raw) is not None:
        return True
    candidates = _parse_first_frame_checkpoint(raw)
    if candidates is None:
        return False
    for candidate in candidates:
        quality = candidate.get("quality")
        if quality is None or (isinstance(quality, dict) and quality.get("passed") is True):
            return True
    return False


def _checkpoint_candidate_payload(candidate: GeneratedImage) -> dict[str, object]:
    if candidate.stored_candidate is None or candidate.quality_attempt is None:
        raise ValueError("first-frame checkpoint candidate is not archived")
    return {
        **candidate.stored_candidate,
        "quality_attempt": candidate.quality_attempt,
        "quality": (
            candidate.quality.model_dump(mode="json") if candidate.quality is not None else None
        ),
    }


def _load_first_frame_checkpoint_candidates(
    candidates: list[dict[str, object]],
    *,
    storage: StorageAdapter,
) -> list[GeneratedImage]:
    loaded: list[GeneratedImage] = []
    try:
        for candidate in candidates:
            content_type = str(candidate["content_type"])
            if content_type not in FIRST_FRAME_IMAGE_CONTENT_TYPES:
                raise ValueError("unsupported checkpoint image type")
            if not str(candidate["storage_key"]):
                raise ValueError("checkpoint storage key is missing")
            reference = storage_object_ref_from_uri(str(candidate["storage_uri"]))
            require_storage_match(storage, reference)
            content = storage.get_object(reference.key)
            if len(content) != int(str(candidate["size_bytes"])):
                raise ValueError("checkpoint image size mismatch")
            if hashlib.sha256(content).hexdigest() != str(candidate["sha256"]):
                raise ValueError("checkpoint image checksum mismatch")
            quality_payload = candidate.get("quality")
            quality = (
                None
                if quality_payload is None
                else FirstFrameQualityResult.model_validate(quality_payload)
            )
            quality_attempt = int(str(candidate["quality_attempt"]))
            if not 1 <= quality_attempt <= MAX_FIRST_FRAME_QUALITY_ATTEMPTS:
                raise ValueError("checkpoint quality attempt is invalid")
            loaded.append(
                GeneratedImage(
                    content=content,
                    content_type=content_type,
                    quality=quality,
                    stored_candidate={
                        key: value
                        for key, value in candidate.items()
                        if key not in {"quality", "quality_attempt"}
                    },
                    quality_attempt=quality_attempt,
                )
            )
    except (KeyError, TypeError, ValueError) as exc:
        raise _task_error(
            409,
            "FIRST_FRAME_CHECKPOINT_INVALID",
            "已保存的首帧生成结果校验失败，请联系管理员核对。",
        ) from exc
    except (OSError, StorageBackendUnavailable) as exc:
        raise _task_error(
            503,
            "FIRST_FRAME_CHECKPOINT_UNAVAILABLE",
            "已生成的首帧暂时无法从素材库读取，将稍后重试。",
        ) from exc
    return loaded


def enqueue_first_frame_task(
    conn: BusinessConnection,
    *,
    actor: CurrentUser,
    project_id: str,
    model: str,
    prompt: str | None,
    quantity: int,
    character_version_id: str | None,
    character_reference_selection_id: str | None,
    idempotency_key: str,
    aspect_ratio: str | None = None,
    replace_scene: bool = False,
    shot_card_version_id: str | None = None,
    pricing_snapshot: dict[str, Any] | None = None,
    pipeline_id: str | None = None,
    compensated: bool = False,
) -> BusinessRow:
    # Authorization must precede the idempotent replay lookup. Otherwise an
    # unrelated user who guesses a project/key pair can observe another
    # account's durable task without entering the normal preparation path.
    require_not_auditor(
        conn,
        actor=actor,
        action="first_frame_task.create",
        entity_type="project",
        entity_id=project_id,
    )
    require_project_access(
        conn,
        actor=actor,
        project_id=project_id,
        action="first_frame_task.create",
    )
    if compensated and pipeline_id is None:
        # 平台承担的候选只属于总价授权的复刻任务，不对独立的手动生成开放。
        raise _task_error(
            409, "FIRST_FRAME_COMPENSATED_REQUIRES_PIPELINE", "免费候选必须归属复刻任务。"
        )
    request_parameters = {
        "model": model,
        "prompt": prompt,
        "quantity": quantity,
        "character_version_id": character_version_id,
        "character_reference_selection_id": character_reference_selection_id,
    }
    if replace_scene:
        request_parameters["replace_scene"] = True
    if aspect_ratio is not None:
        request_parameters["aspect_ratio"] = aspect_ratio
    if shot_card_version_id is not None:
        request_parameters["shot_card_version_id"] = shot_card_version_id
    if pipeline_id is not None:
        request_parameters["pipeline_id"] = pipeline_id
    if compensated:
        request_parameters["compensated"] = True
    replay = conn.execute(
        "SELECT * FROM first_frame_tasks WHERE project_id = %s AND idempotency_key = %s",
        (project_id, idempotency_key),
    ).fetchone()
    if replay is not None:
        stored_payload = json.loads(str(replay["request_json"]))
        stored_parameters = {key: stored_payload.get(key) for key in request_parameters}
        if bool(stored_payload.get("replace_scene", False)) != replace_scene:
            raise _task_error(
                409, "FIRST_FRAME_TASK_IDEMPOTENCY_CONFLICT", "场景设置已变化，请重新提交。"
            )
        if stored_payload.get("aspect_ratio") != aspect_ratio:
            raise _task_error(
                409, "FIRST_FRAME_TASK_IDEMPOTENCY_CONFLICT", "图片画幅已变化，请重新提交。"
            )
        if stored_payload.get("shot_card_version_id") != shot_card_version_id:
            raise _task_error(
                409, "FIRST_FRAME_TASK_IDEMPOTENCY_CONFLICT", "分镜版本已变化，请重新提交。"
            )
        if canonical_request_hash(stored_parameters) != canonical_request_hash(request_parameters):
            raise _task_error(
                409,
                "FIRST_FRAME_TASK_IDEMPOTENCY_CONFLICT",
                "生成参数已经变化，请重新提交。",
            )
        return cast(BusinessRow, replay)

    require_stable_first_frame_inputs(conn, project_id)
    # Preparation is read-only and gives the request hash the exact upstream
    # versions/assets the provider will consume.
    plan = prepare_first_frame_generation(
        conn,
        project_id=project_id,
        actor=actor,
        model=cast(Any, model),
        prompt=prompt,
        quantity=quantity,
        character_version_id=character_version_id,
        character_reference_selection_id=character_reference_selection_id,
        aspect_ratio=aspect_ratio,
        replace_scene=replace_scene,
        shot_card_version_id=shot_card_version_id,
    )
    request_payload = {
        **request_parameters,
        "source_frame_selection_version_id": plan.source_frame_selection_version_id,
        "source_frame_asset_id": plan.source_frame_asset_id,
        "reference_asset_ids": plan.character_inputs.reference_asset_ids,
        "project_appearance_fingerprint": plan.project_appearance.fingerprint,
        "source_analysis_version_id": plan.project_appearance.source_analysis_version_id,
    }
    request_hash = canonical_request_hash(request_payload)
    active = conn.execute(
        """
        SELECT * FROM first_frame_tasks
        WHERE project_id = %s AND request_hash = %s
          AND status IN ('PENDING','RUNNING')
        ORDER BY created_at DESC, id DESC LIMIT 1
        """,
        (project_id, request_hash),
    ).fetchone()
    if active is not None:
        return cast(BusinessRow, active)
    checkpoint_json: str | None = None
    previous = conn.execute(
        """
        SELECT id, result_json, error_code, status FROM first_frame_tasks
        WHERE project_id = %s AND request_hash = %s
          AND status IN ('FAILED','SUBMISSION_UNCERTAIN')
          AND result_json IS NOT NULL
        ORDER BY created_at DESC, id DESC LIMIT 1
        """,
        (project_id, request_hash),
    ).fetchone()
    checkpoint_blocked = previous is not None and previous["error_code"] in {
        "IMAGE_TASK_PROVIDER_CHANGED",
        "IMAGE_TASK_EXECUTION_UNKNOWN",
    }
    if (
        previous is not None
        and previous["status"] == "SUBMISSION_UNCERTAIN"
        and _parse_first_frame_submission(previous["result_json"]) is not None
        and _parse_first_frame_checkpoint(previous["result_json"]) is None
    ):
        raise _task_error(
            409,
            "FIRST_FRAME_PROVIDER_TASK_UNRESOLVED",
            "已有图像任务等待供应商结果核对，请勿重复提交。",
        )
    if previous is not None:
        from app.usage_billing import finish_source

        finish_source(conn, str(previous["id"]), units=0, succeeded=False)
    if previous is not None and not checkpoint_blocked:
        checkpoint_json = _carried_first_frame_checkpoint(previous["result_json"])
    task_id = str(uuid4())
    conn.execute(
        """
        INSERT INTO first_frame_tasks (
            id, project_id, created_by_user_id, idempotency_key,
            request_hash, request_json, result_json, status
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'PENDING')
        ON CONFLICT DO NOTHING
        """,
        (
            task_id,
            project_id,
            actor.id,
            idempotency_key,
            request_hash,
            json.dumps(request_payload, ensure_ascii=False, sort_keys=True),
            checkpoint_json,
        ),
    )
    row = conn.execute("SELECT * FROM first_frame_tasks WHERE id = %s", (task_id,)).fetchone()
    if row is None:
        row = conn.execute(
            """
            SELECT * FROM first_frame_tasks
            WHERE project_id = %s AND request_hash = %s
              AND status IN ('PENDING','RUNNING')
            ORDER BY created_at DESC, id DESC LIMIT 1
            """,
            (project_id, request_hash),
        ).fetchone()
    if row is None:
        raise _task_error(409, "FIRST_FRAME_TASK_ENQUEUE_CONFLICT", "任务状态已变化，请重试。")
    if not compensated:
        from app.usage_billing import accept_operation

        accept_operation(
            conn,
            user_id=actor.id,
            service="first_frame",
            source_id=str(row["id"]),
            units=quantity,
            pricing_snapshot=pricing_snapshot,
        )
    conn.commit()
    return cast(BusinessRow, row)


def _bind_character_sheet_request(
    conn: BusinessConnection,
    *,
    owner_id: str,
    idempotency_key: str,
    request_hash: str,
    task_id: str,
) -> None:
    # 合并受理的其他窗口也必须留下持久 key；否则原任务完成后丢响应重试会新收费。
    conn.execute(
        """
        INSERT INTO character_sheet_task_requests
            (created_by_user_id, idempotency_key, request_hash, task_id)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (created_by_user_id, idempotency_key) DO NOTHING
        """,
        (owner_id, idempotency_key, request_hash, task_id),
    )
    bound = conn.execute(
        """
        SELECT request_hash, task_id FROM character_sheet_task_requests
        WHERE created_by_user_id = %s AND idempotency_key = %s
        """,
        (owner_id, idempotency_key),
    ).fetchone()
    if bound is None or bound["request_hash"] != request_hash or bound["task_id"] != task_id:
        raise _task_error(
            409, "CHARACTER_SHEET_TASK_IDEMPOTENCY_CONFLICT", "人物生成参数已经变化，请重新提交。"
        )


def enqueue_character_sheet_task(
    conn: BusinessConnection,
    *,
    actor: CurrentUser,
    operation: Literal["CREATE", "REGENERATE", "SCENE"],
    project_id: str | None,
    identity_id: str | None,
    display_name: str,
    persona_name: str,
    source_storage_uri: str,
    source_content_type: str,
    source_sha256: str,
    source_size_bytes: int,
    idempotency_key: str,
    scene_description: str | None = None,
    costume_description: str | None = None,
    image_consent_version: str | None = None,
    model: FirstFrameModel = SIMPLE_CONTACT_SHEET_MODEL,
    source_asset_id: str | None = None,
) -> BusinessRow:
    request_payload: dict[str, object] = {
        "operation": operation,
        "project_id": project_id,
        "identity_id": identity_id,
        "display_name": display_name.strip(),
        "persona_name": persona_name.strip(),
        "scene_description": None if scene_description is None else scene_description.strip(),
        "costume_description": (
            None if costume_description is None else costume_description.strip()
        ),
        "source_sha256": source_sha256,
        "source_content_type": source_content_type,
        "source_size_bytes": source_size_bytes,
    }
    # 旧任务的指纹没有模型字段。显式选择历史模型仍应恢复同一笔受理。
    if model != LEGACY_CHARACTER_SHEET_MODEL:
        request_payload["model"] = model
    if image_consent_version is not None:
        request_payload["image_authorization"] = {
            "accepted": True,
            "version": image_consent_version,
            "scope": "character_multiview",
        }
    request_hash = canonical_request_hash(request_payload)
    # 新任务保存受理时选择的模型，以后调整产品默认值也不会影响已排队的任务。
    request_payload["model"] = model
    # 受理那一刻的原照资产 ID 随任务保存但不参与指纹：它决定 Worker 发布时
    # 把哪张原照冻结进新版本，不应让升级前受理的同一请求被误判为参数变更。
    if source_asset_id is not None:
        request_payload["source_asset_id"] = source_asset_id
    # 同一用户的同语义请求必须在一个事务内完成核对和预算预留。
    # 双窗口即使带不同 key，也不能绕过结果未知的旧任务。
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))",
        (f"character-sheet:{actor.id}:{request_hash}",),
    )
    replay = conn.execute(
        """
        SELECT t.* FROM character_sheet_task_requests k
        JOIN character_sheet_tasks t ON t.id = k.task_id
        WHERE k.created_by_user_id = %s AND k.idempotency_key = %s
        """,
        (actor.id, idempotency_key),
    ).fetchone()
    if replay is None:
        # 升级前的主 key 仍可恢复；不要求重写旧任务或其成本证据。
        replay = conn.execute(
            """
            SELECT * FROM character_sheet_tasks
            WHERE created_by_user_id = %s AND idempotency_key = %s
            """,
            (actor.id, idempotency_key),
        ).fetchone()
    if replay is not None:
        if str(replay["request_hash"]) != request_hash:
            raise _task_error(
                409,
                "CHARACTER_SHEET_TASK_IDEMPOTENCY_CONFLICT",
                "人物生成参数已经变化，请重新提交。",
            )
        conn.commit()
        return cast(BusinessRow, replay)
    active = conn.execute(
        """
        SELECT * FROM character_sheet_tasks
        WHERE created_by_user_id = %s AND request_hash = %s
          AND status IN ('PENDING','RUNNING','SUBMISSION_UNCERTAIN')
        ORDER BY created_at DESC, id DESC LIMIT 1
        """,
        (actor.id, request_hash),
    ).fetchone()
    if active is not None:
        _bind_character_sheet_request(
            conn,
            owner_id=actor.id,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            task_id=str(active["id"]),
        )
        conn.commit()
        return cast(BusinessRow, active)
    task_id = str(uuid4())
    conn.execute(
        """
        INSERT INTO character_sheet_tasks (
            id, project_id, identity_id, created_by_user_id, operation,
            source_storage_uri, source_content_type, source_sha256,
            source_size_bytes, idempotency_key, request_hash, request_json, status
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'PENDING')
        ON CONFLICT DO NOTHING
        """,
        (
            task_id,
            project_id,
            identity_id,
            actor.id,
            operation,
            source_storage_uri,
            source_content_type,
            source_sha256,
            source_size_bytes,
            idempotency_key,
            request_hash,
            json.dumps(request_payload, ensure_ascii=False, sort_keys=True),
        ),
    )
    row = conn.execute("SELECT * FROM character_sheet_tasks WHERE id = %s", (task_id,)).fetchone()
    if row is None:
        row = conn.execute(
            """
            SELECT * FROM character_sheet_tasks
            WHERE created_by_user_id = %s AND request_hash = %s
              AND status IN ('PENDING','RUNNING','SUBMISSION_UNCERTAIN')
            ORDER BY created_at DESC, id DESC LIMIT 1
            """,
            (actor.id, request_hash),
        ).fetchone()
    if row is None:
        raise _task_error(409, "CHARACTER_SHEET_TASK_ENQUEUE_CONFLICT", "任务状态已变化，请重试。")
    _bind_character_sheet_request(
        conn,
        owner_id=actor.id,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        task_id=str(row["id"]),
    )
    from app.usage_billing import accept_operation

    if image_consent_version is not None and str(row["id"]) == task_id:
        write_audit(
            conn,
            actor=actor,
            action="simple_character.image_authorization.accept",
            entity_type="character_sheet_task",
            entity_id=task_id,
            metadata={
                "accepted": True,
                "version": image_consent_version,
                "scope": "character_multiview",
                "source_sha256": source_sha256,
            },
            commit=False,
        )
    accept_operation(conn, user_id=actor.id, service="character", source_id=str(row["id"]), units=1)
    conn.commit()
    return cast(BusinessRow, row)


def acquire_first_frame_task(conn: BusinessConnection, *, worker_id: str) -> ImageTaskLease | None:
    return _acquire_image_task(conn, table="first_frame_tasks", worker_id=worker_id)


def acquire_character_sheet_task(
    conn: BusinessConnection, *, worker_id: str
) -> ImageTaskLease | None:
    return _acquire_image_task(conn, table="character_sheet_tasks", worker_id=worker_id)


def _acquire_image_task(
    conn: BusinessConnection,
    *,
    table: Literal["first_frame_tasks", "character_sheet_tasks"],
    worker_id: str,
) -> ImageTaskLease | None:
    # 只回收本次锁定的过期租约，避免另一 worker 刚续租或重领的任务再被改写。
    expired = conn.execute(
        f"""
        SELECT id, result_json, attempt FROM {table}
        WHERE status = 'RUNNING'
          AND locked_until IS NOT NULL
          AND locked_until::timestamptz <= now()
        FOR UPDATE SKIP LOCKED
        """
    ).fetchall()
    uncertain_ids = []
    for task in expired:
        # 质检重试途中的任务（检查点带重试计数）图已归档，租约过期只是 worker
        # 中断：在质检预算内照常续查。「attempt>=3 即待核对」防的是反复崩溃下
        # 重复付费提交，而质检重试不会重新出图，不受这条约束。
        in_quality_retry = table == "first_frame_tasks" and (
            _first_frame_quality_retries(task["result_json"]) > 0
        )
        attempt_limit = IMAGE_TASK_QUALITY_MAX_ATTEMPTS if in_quality_retry else 3
        if (
            table != "first_frame_tasks"
            or int(task["attempt"]) >= attempt_limit
            or not _has_recoverable_first_frame_checkpoint(task["result_json"])
        ):
            uncertain_ids.append(str(task["id"]))
            continue
        conn.execute(
            """
            UPDATE first_frame_tasks
            SET status = 'PENDING',
                error_code = 'FIRST_FRAME_CHECKPOINT_RESUME',
                error_message_redacted = '生成图片已保存，正在恢复后续处理。',
                retryable = 1, locked_by = NULL, locked_until = NULL,
                completed_at = NULL, updated_at = CURRENT_TIMESTAMP
            WHERE id = %s AND status = 'RUNNING' AND attempt = %s
              AND locked_until::timestamptz <= now()
            """,
            (str(task["id"]), int(task["attempt"])),
        )
        logger.warning(
            "resuming expired first-frame task from archived checkpoint",
            extra={"task_id": str(task["id"]), "attempt": int(task["attempt"])},
        )
    if uncertain_ids:
        conn.execute(
            f"""
            UPDATE {table}
            SET status = 'SUBMISSION_UNCERTAIN',
                error_code = 'IMAGE_TASK_LEASE_EXPIRED',
                error_message_redacted = '任务执行中断，已停止自动重试，请联系管理员核对。',
                retryable = 0, locked_by = NULL, locked_until = NULL,
                completed_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
            WHERE id = ANY(%s) AND status = 'RUNNING' AND locked_until::timestamptz <= now()
            """,
            (uncertain_ids,),
        )
    if table == "character_sheet_tasks":
        # 首帧不适用：上游有任务号，回执续查/人工核对仍可能拯救已付费产出。
        conn.execute(
            f"""
            UPDATE {table}
            SET status = 'FAILED',
                error_code = 'IMAGE_TASK_SUBMISSION_EXPIRED',
                error_message_redacted = '生成结果未按时返回，额度已释放，请重新生成。',
                retryable = 1, updated_at = CURRENT_TIMESTAMP
            WHERE status = 'SUBMISSION_UNCERTAIN'
              AND completed_at IS NOT NULL
              AND completed_at::timestamptz
                  <= now() - interval '{IMAGE_TASK_UNCERTAIN_EXPIRE_MINUTES} minutes'
            """
        )
    row = conn.execute(
        f"""
        WITH candidate AS (
            SELECT id, error_code FROM {table}
            WHERE status = 'PENDING'
              -- M6b/Codex r-P1：fencing hold 的任务被父编排挂起，排除领取防
              -- 热循环烧 attempt（首帧 checkpoint/429 重试预算按 attempt 判定）；
              -- 开关恢复由 resume_from_suspension 清标记重新开放。
              AND (error_code IS DISTINCT FROM 'REPLICA_PIPELINE_SUSPENDED')
              -- 质检重试的退避：locked_until 在这里是「最早可领取时间」，到期前不领。
              AND (locked_until IS NULL OR locked_until::timestamptz <= now())
            ORDER BY created_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
        )
        UPDATE {table} AS task
        SET status = 'RUNNING', attempt = attempt + 1,
            locked_by = %s,
            locked_until = now() + interval '{IMAGE_TASK_LEASE_MINUTES} minutes',
            started_at = COALESCE(started_at::timestamptz, CURRENT_TIMESTAMP),
            updated_at = CURRENT_TIMESTAMP,
            error_code = NULL, error_message_redacted = NULL, retryable = 0
        FROM candidate
        WHERE task.id = candidate.id AND task.status = 'PENDING'
        RETURNING task.*, candidate.error_code AS previous_error_code
        """,
        (worker_id,),
    ).fetchone()
    conn.commit()
    if row is None:
        return None
    return ImageTaskLease(
        id=str(row["id"]),
        created_by_user_id=str(row["created_by_user_id"]),
        worker_id=worker_id,
        attempt=int(row["attempt"]),
        fresh_submission=row["previous_error_code"]
        in {"IMAGE_TASK_PROVIDER_BUSY", IMAGE_TASK_RESULT_UNUSABLE},
    )


def renew_image_task_lease(
    conn: BusinessConnection,
    *,
    table: Literal["first_frame_tasks", "character_sheet_tasks"],
    lease: ImageTaskLease,
    lease_minutes: int = IMAGE_TASK_LEASE_MINUTES,
) -> None:
    """Extend an owned lease before the next bounded external-I/O phase."""

    if not 1 <= lease_minutes <= IMAGE_TASK_LEASE_MINUTES:
        raise ValueError("invalid image task lease duration")
    updated = conn.execute(
        f"""
        UPDATE {table}
        SET locked_until = now() + interval '{lease_minutes} minutes',
            updated_at = CURRENT_TIMESTAMP
        WHERE id = %s AND status = 'RUNNING' AND locked_by = %s AND attempt = %s
        """,
        (lease.id, lease.worker_id, lease.attempt),
    )
    conn.commit()
    if updated.rowcount != 1:
        raise RuntimeError("image task lease was lost")


def hold_first_frame_task_submission(conn: BusinessConnection, *, lease: ImageTaskLease) -> None:
    """父编排挂起/止付：无发送意图的首帧提交退回 PENDING（方案 §6 三态表）.

    不计费、不耗重试预算；开关恢复后下一次领取会重新签发意图。
    仅管线驱动的首帧任务走本出口（手工任务无编排归属，直接放行）。
    """
    updated = conn.execute(
        """
        UPDATE first_frame_tasks
        SET status = 'PENDING',
            error_code = 'REPLICA_PIPELINE_SUSPENDED',
            error_message_redacted = '全自动复刻已暂停，任务等待恢复。',
            retryable = 1,
            locked_by = NULL, locked_until = NULL,
            completed_at = NULL, updated_at = %s
        WHERE id = %s AND status = 'RUNNING' AND locked_by = %s AND attempt = %s
        """,
        (_now_text(), lease.id, lease.worker_id, lease.attempt),
    ).rowcount
    if updated != 1:
        conn.rollback()
        raise RuntimeError("first-frame task lease was lost")
    conn.commit()


def cancel_first_frame_task_on_drain(conn: BusinessConnection, *, lease: ImageTaskLease) -> None:
    """父编排进入 DRAINING/终态：无意图的确定未发送任务直接终态并释放预占.

    方案 §6 r6#3（Codex r-P1）：hold 语义只服务可恢复的挂起；DRAINING 的
    排队任务若仍回 PENDING，观察收口会把它当未收口，在途资格与预占永久
    占用。终态 + 零单位结算（预占释放）让观察轮询可以落终态。
    """
    updated = conn.execute(
        """
        UPDATE first_frame_tasks
        SET status = 'FAILED',
            error_code = 'REPLICA_PIPELINE_DRAIN_CANCELLED',
            error_message_redacted = '全自动复刻任务已取消，本次不再执行；可重新发起。',
            retryable = 0,
            locked_by = NULL, locked_until = NULL,
            completed_at = %s, updated_at = %s
        WHERE id = %s AND status = 'RUNNING' AND locked_by = %s AND attempt = %s
        """,
        (_now_text(), _now_text(), lease.id, lease.worker_id, lease.attempt),
    ).rowcount
    if updated != 1:
        conn.rollback()
        raise RuntimeError("first-frame task lease was lost")
    from app.usage_billing import finish_source

    finish_source(conn, lease.id, units=0, succeeded=False)
    conn.commit()


def record_image_task_provider(
    conn: BusinessConnection,
    *,
    table: Literal["first_frame_tasks", "character_sheet_tasks"],
    lease: ImageTaskLease,
    provider: str,
    model: str,
) -> None:
    """Persist the selected provider before any paid image call can begin."""
    current = conn.execute(
        f"SELECT result_json FROM {table} WHERE id = %s AND status = 'RUNNING' AND "
        "locked_by = %s AND attempt = %s",
        (lease.id, lease.worker_id, lease.attempt),
    ).fetchone()
    if current is None:
        raise RuntimeError("image task lease was lost")
    payload: dict[str, object] = {}
    if current["result_json"] is not None:
        try:
            stored_payload = json.loads(str(current["result_json"]))
        except json.JSONDecodeError as exc:
            raise _task_error(
                409,
                "IMAGE_TASK_RESULT_INVALID",
                "已保存的图像任务记录无效，请联系管理员核对。",
            ) from exc
        if not isinstance(stored_payload, dict):
            raise _task_error(
                409,
                "IMAGE_TASK_RESULT_INVALID",
                "已保存的图像任务记录无效，请联系管理员核对。",
            )
        payload.update(stored_payload)
    existing_execution = payload.get("execution")
    if existing_execution is not None:
        if not isinstance(existing_execution, dict):
            raise _task_error(
                409,
                "IMAGE_TASK_RESULT_INVALID",
                "已保存的图像任务记录无效，请联系管理员核对。",
            )
        if (
            existing_execution.get("provider") != provider
            or existing_execution.get("model") != model
        ):
            raise _task_error(
                409,
                "IMAGE_TASK_PROVIDER_CHANGED",
                "图像服务配置已变化，不能复用旧生成结果，请重新提交任务。",
            )
    else:
        if "checkpoint" in payload:
            raise _task_error(
                409,
                "IMAGE_TASK_EXECUTION_UNKNOWN",
                "旧版图像生成结果缺少服务来源，不能自动复用，请重新提交任务。",
            )
        payload["execution"] = {
            "provider": provider,
            "model": model,
        }
    updated = conn.execute(
        f"""
        UPDATE {table}
        SET result_json = %s, updated_at = CURRENT_TIMESTAMP
        WHERE id = %s AND status = 'RUNNING' AND locked_by = %s AND attempt = %s
        """,
        (
            json.dumps(payload, ensure_ascii=False, sort_keys=True),
            lease.id,
            lease.worker_id,
            lease.attempt,
        ),
    )
    conn.commit()
    if updated.rowcount != 1:
        raise RuntimeError("image task lease was lost")


def prepare_first_frame_task(
    conn: BusinessConnection,
    *,
    lease: ImageTaskLease,
    provider: ImageProvider,
    quality_inspector: FirstFrameQualityInspector | None = None,
    quality_inspector_factory: Callable[[], FirstFrameQualityInspector] | None = None,
) -> FirstFrameTaskPrepared:
    row = _require_owned_task(conn, "first_frame_tasks", lease)
    # 已受理的外部回执和已归档候选应继续恢复，不能因另一任务排队而丢弃。
    if not _has_recoverable_first_frame_checkpoint(row["result_json"]):
        require_stable_first_frame_inputs(conn, str(row["project_id"]))
    payload = json.loads(str(row["request_json"]))
    actor = load_image_task_actor(conn, lease.created_by_user_id)
    try:
        plan = prepare_first_frame_generation(
            conn,
            project_id=str(row["project_id"]),
            actor=actor,
            model=cast(Any, payload["model"]),
            prompt=cast(str | None, payload.get("prompt")),
            quantity=int(payload["quantity"]),
            aspect_ratio=cast(str | None, payload.get("aspect_ratio")),
            replace_scene=payload.get("replace_scene") is True,
            character_version_id=cast(str | None, payload.get("character_version_id")),
            character_reference_selection_id=cast(
                str | None, payload.get("character_reference_selection_id")
            ),
            shot_card_version_id=cast(str | None, payload.get("shot_card_version_id")),
        )
    except HTTPException as exc:
        if exc.status_code == 409:
            raise _task_error(
                409,
                "FIRST_FRAME_TASK_INPUTS_CHANGED",
                "源画面或人物参考已变化，请重新提交首帧生成。",
            ) from exc
        raise
    current_payload = {
        "model": payload["model"],
        "prompt": payload.get("prompt"),
        "quantity": int(payload["quantity"]),
        "character_version_id": payload.get("character_version_id"),
        "character_reference_selection_id": payload.get("character_reference_selection_id"),
        "source_frame_selection_version_id": plan.source_frame_selection_version_id,
        "source_frame_asset_id": plan.source_frame_asset_id,
        "reference_asset_ids": plan.character_inputs.reference_asset_ids,
        "project_appearance_fingerprint": plan.project_appearance.fingerprint,
        "source_analysis_version_id": plan.project_appearance.source_analysis_version_id,
    }
    if payload.get("replace_scene") is True:
        current_payload["replace_scene"] = True
    if payload.get("aspect_ratio") is not None:
        current_payload["aspect_ratio"] = payload["aspect_ratio"]
    if payload.get("shot_card_version_id") is not None:
        current_payload["shot_card_version_id"] = payload["shot_card_version_id"]
    if payload.get("pipeline_id") is not None:
        current_payload["pipeline_id"] = payload["pipeline_id"]
    if payload.get("compensated") is True:
        current_payload["compensated"] = True
    if canonical_request_hash(current_payload) != str(row["request_hash"]):
        raise _task_error(
            409,
            "FIRST_FRAME_TASK_INPUTS_CHANGED",
            "源画面或人物参考已变化，请重新提交首帧生成。",
        )
    submission = _parse_first_frame_submission(row["result_json"])
    if submission is not None and (
        submission["request_hash"] != str(row["request_hash"])
        or not isinstance(provider, ApilioImageProvider)
        or submission["account_fingerprint"] != provider.account_fingerprint
        or submission["output_count"] != plan.quantity
    ):
        raise _task_error(
            409, "FIRST_FRAME_RECEIPT_CHANGED", "原图像任务的服务或输入已变化，请联系管理员核对。"
        )
    pipeline_id = payload.get("pipeline_id")
    auto_inspect = False
    if pipeline_id is not None:
        if not isinstance(pipeline_id, str) or not pipeline_id:
            raise _task_error(
                409,
                "FIRST_FRAME_AUTO_INSPECTION_NOT_AUTHORIZED",
                "自动首帧质检绑定无效，请返回复刻任务重试。",
            )
        authorized = conn.execute(
            """
            SELECT id FROM replica_pipeline_tasks
            WHERE id = %s AND project_id = %s AND owner_user_id = %s
              AND first_frame_task_id = %s AND status = 'FIRST_FRAMING'
              AND stage_detail -> 'totalAuthorization' ->> 'pipelineId' = %s
            LIMIT 1
            """,
            (
                pipeline_id,
                str(row["project_id"]),
                lease.created_by_user_id,
                lease.id,
                pipeline_id,
            ),
        ).fetchone()
        if authorized is None:
            raise _task_error(
                409,
                "FIRST_FRAME_AUTO_INSPECTION_NOT_AUTHORIZED",
                "自动首帧质检与当前复刻任务不匹配，已停止提交。",
            )
        auto_inspect = True
    # 手工任务继续免质检；仅经上述父编排行锁绑定的一次授权任务启用真实质检。
    inspector = quality_inspector
    if auto_inspect and inspector is None and quality_inspector_factory is not None:
        inspector = quality_inspector_factory()
    if auto_inspect and inspector is None:
        raise _task_error(
            503,
            "FIRST_FRAME_QUALITY_INSPECTOR_UNAVAILABLE",
            "自动首帧质检服务暂不可用，任务已停止提交。",
        )
    conn.commit()
    return FirstFrameTaskPrepared(
        lease=lease,
        plan=plan,
        provider=provider,
        quality_inspector=inspector or FakeFirstFrameQualityInspector(),
        auto_inspect=auto_inspect,
        checkpoint_candidates=_first_frame_checkpoint_candidates(
            row, fresh_submission=lease.fresh_submission
        ),
        provider_submission=submission,
    )


def save_first_frame_provider_submission(
    conn: BusinessConnection,
    *,
    lease: ImageTaskLease,
    submission: dict[str, object],
    cost_record_id: str = "",
) -> None:
    row = _require_owned_task(conn, "first_frame_tasks", lease)
    payload = json.loads(str(row["result_json"]))
    receipt = {
        **submission,
        "request_hash": str(row["request_hash"]),
        "cost_record_id": cost_record_id,
    }
    if "provider_submission" in payload and payload["provider_submission"] != receipt:
        raise RuntimeError("first-frame provider receipt cannot be replaced")
    payload["provider_submission"] = receipt
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    if _parse_first_frame_submission(encoded) is None:
        raise RuntimeError("invalid first-frame provider receipt")
    updated = conn.execute(
        "UPDATE first_frame_tasks SET result_json=%s, updated_at=CURRENT_TIMESTAMP "
        "WHERE id=%s AND status='RUNNING' AND locked_by=%s AND attempt=%s",
        (encoded, lease.id, lease.worker_id, lease.attempt),
    )
    if updated.rowcount != 1:
        raise RuntimeError("first-frame task lease was lost")
    conn.commit()


def save_first_frame_task_checkpoint(
    conn: BusinessConnection,
    *,
    lease: ImageTaskLease,
    candidates: list[GeneratedImage],
) -> None:
    current = conn.execute(
        "SELECT result_json FROM first_frame_tasks WHERE id = %s AND status='RUNNING' "
        "AND locked_by=%s AND attempt=%s",
        (lease.id, lease.worker_id, lease.attempt),
    ).fetchone()
    if current is None:
        raise RuntimeError("first-frame task lease was lost")
    execution: object = None
    submission = _parse_first_frame_submission(current["result_json"])
    if current is not None and current["result_json"] is not None:
        try:
            current_payload = json.loads(str(current["result_json"]))
            if isinstance(current_payload, dict):
                execution = current_payload.get("execution")
        except json.JSONDecodeError:
            execution = None
    checkpoint: dict[str, object] = {
        "schema_version": 1,
        "candidates": [_checkpoint_candidate_payload(candidate) for candidate in candidates],
    }
    quality_retries = _first_frame_quality_retries(current["result_json"])
    if quality_retries > 0:
        # 质检重试额度随检查点走：重建载荷不能把已用掉的重试次数清零，否则
        # 「失败→续查→再落检查点」会绕过重试上限。
        checkpoint["qualityRetries"] = quality_retries
    payload: dict[str, object] = {"checkpoint": checkpoint}
    if isinstance(execution, dict):
        payload["execution"] = execution
    if submission is not None:
        payload["provider_submission"] = submission
    updated = conn.execute(
        """
        UPDATE first_frame_tasks
        SET result_json = %s, updated_at = CURRENT_TIMESTAMP
        WHERE id = %s AND status = 'RUNNING' AND locked_by = %s AND attempt = %s
        """,
        (
            json.dumps(payload, ensure_ascii=False, sort_keys=True),
            lease.id,
            lease.worker_id,
            lease.attempt,
        ),
    )
    conn.commit()
    if updated.rowcount != 1:
        raise RuntimeError("first-frame task lease was lost")
    logger.info(
        "saved first-frame provider output checkpoint",
        extra={"task_id": lease.id, "candidate_count": len(candidates)},
    )


def run_first_frame_task_outside_transaction(
    prepared: FirstFrameTaskPrepared,
    *,
    storage: StorageAdapter,
    before_provider_call: Callable[[], None] | None = None,
    after_provider_call: Callable[[], None] | None = None,
    heartbeat: Callable[[], None] | None = None,
    quality_heartbeat: Callable[[], None] | None = None,
    checkpoint_candidates: Callable[[list[GeneratedImage]], None] | None = None,
    on_generated_images: Callable[[int], None] | None = None,
    save_provider_submission: Callable[[dict[str, object]], None] | None = None,
) -> tuple[FirstFrameGenerationWork, StoredFirstFrameCandidates]:
    if heartbeat is not None:
        heartbeat()
    work = load_first_frame_generation_work(prepared.plan, storage=storage)
    resumed_candidates = _load_first_frame_checkpoint_candidates(
        prepared.checkpoint_candidates,
        storage=storage,
    )
    uncheckpointed_assets: list[tuple[str, str]] = []

    def archive_generated(
        generated: list[GeneratedImage],
        quality_attempt: int,
    ) -> list[GeneratedImage]:
        stored = store_first_frame_generation(work, storage=storage, generated=generated)
        uncheckpointed_assets.extend(stored.created_assets)
        return [
            replace(
                image,
                stored_candidate={
                    key: value for key, value in candidate.items() if key != "quality"
                },
                quality_attempt=quality_attempt,
            )
            for image, candidate in zip(generated, stored.candidates, strict=True)
        ]

    def persist_checkpoint(candidates: list[GeneratedImage]) -> None:
        if checkpoint_candidates is None:
            return
        checkpoint_candidates(candidates)
        uncheckpointed_assets.clear()

    try:
        generated = perform_first_frame_generation(
            work,
            provider=prepared.provider,
            quality_inspector=prepared.quality_inspector,
            auto_inspect=prepared.auto_inspect,
            before_provider_call=before_provider_call,
            after_provider_call=after_provider_call,
            heartbeat=heartbeat,
            quality_heartbeat=quality_heartbeat,
            resumed_candidates=resumed_candidates,
            archive_generated=archive_generated if checkpoint_candidates is not None else None,
            checkpoint_candidates=persist_checkpoint if checkpoint_candidates is not None else None,
            on_generated_images=on_generated_images,
            provider_submission=prepared.provider_submission,
            save_provider_submission=save_provider_submission,
        )
    except BaseException:
        if uncheckpointed_assets:
            from app.first_frames import delete_created_first_frames

            delete_created_first_frames(
                storage,
                uncheckpointed_assets,
                actor_id=work.actor.id,
            )
        raise
    if heartbeat is not None:
        heartbeat()
    stored = store_first_frame_generation(work, storage=storage, generated=generated)
    return work, stored


def complete_first_frame_task(
    conn: BusinessConnection,
    *,
    prepared: FirstFrameTaskPrepared,
    work: FirstFrameGenerationWork,
    stored: StoredFirstFrameCandidates,
) -> None:
    _require_owned_task(conn, "first_frame_tasks", prepared.lease)

    def mark_task_succeeded(version: BusinessRow) -> None:
        now = _now_text()
        current = _require_owned_task(conn, "first_frame_tasks", prepared.lease)
        result: dict[str, object] = {"version_id": str(version["id"])}
        receipt = _parse_first_frame_submission(current["result_json"])
        if receipt is not None:
            result["provider_submission"] = receipt
            result["execution"] = {"provider": prepared.provider.provider_name, "model": work.model}
        updated = conn.execute(
            """
            UPDATE first_frame_tasks
            SET status = 'SUCCEEDED', result_version_id = %s,
                result_json = %s, error_code = NULL,
                error_message_redacted = NULL, retryable = 0,
                locked_by = NULL, locked_until = NULL,
                completed_at = %s, updated_at = %s
            WHERE id = %s AND status = 'RUNNING' AND locked_by = %s AND attempt = %s
            """,
            (
                str(version["id"]),
                json.dumps(result, sort_keys=True),
                now,
                now,
                prepared.lease.id,
                prepared.lease.worker_id,
                prepared.lease.attempt,
            ),
        )
        if updated.rowcount != 1:
            raise RuntimeError("first-frame task lease was lost")
        from app.usage_billing import finish_source

        finish_source(conn, prepared.lease.id, units=len(stored.candidates), succeeded=True)

    complete_first_frame_generation(
        conn,
        work=work,
        provider=prepared.provider,
        stored=stored,
        before_commit=mark_task_succeeded,
    )


def prepare_character_sheet_task(
    conn: BusinessConnection,
    *,
    lease: ImageTaskLease,
    storage: StorageAdapter,
    provider: ImageProvider,
    quality_inspector: FirstFrameQualityInspector,
) -> CharacterSheetTaskPrepared:
    row = _require_owned_task(conn, "character_sheet_tasks", lease)
    payload = json.loads(str(row["request_json"]))
    actor = load_image_task_actor(conn, lease.created_by_user_id)
    reference = storage_object_ref_from_uri(str(row["source_storage_uri"]))
    require_storage_match(storage, reference)
    # 排队期间授权可能自然到期、被撤销或人物被归档。付费出图前在同一读事务里
    # 复核：这里拦下时 submission_started=False，预留额度会原样释放。
    if row["operation"] in {"REGENERATE", "SCENE"} and row["identity_id"] is not None:
        try:
            require_identity_active(read_identity_row(conn, str(row["identity_id"])))
        except HTTPException as exc:
            raise _task_error(
                409,
                "CHARACTER_SHEET_IDENTITY_NOT_ACTIVE",
                "人物授权已失效或已归档，本次未扣除积分，请更新授权后重新生成。",
            ) from exc
        # 旧任务没有原照 ID 时按冻结哈希反查，对不上就在付费前停止。
        source_asset_id = _resolve_task_source_asset_id(conn, row, payload)
    else:
        source_asset_id = None
    conn.commit()
    source_content = storage.get_object(reference.key)
    if hashlib.sha256(source_content).hexdigest() != str(row["source_sha256"]):
        raise _task_error(
            409, "CHARACTER_SHEET_SOURCE_CHANGED", "人物授权图片校验失败，请重新上传。"
        )
    model = payload.get("model", LEGACY_CHARACTER_SHEET_MODEL)
    if model not in FIRST_FRAME_MODELS:
        raise _task_error(422, "CHARACTER_SHEET_MODEL_UNSUPPORTED", "当前绘图模型不可用。")
    return CharacterSheetTaskPrepared(
        lease=lease,
        actor=actor,
        operation=cast(Literal["CREATE", "REGENERATE", "SCENE"], str(row["operation"])),
        project_id=None if row["project_id"] is None else str(row["project_id"]),
        identity_id=None if row["identity_id"] is None else str(row["identity_id"]),
        display_name=str(payload["display_name"]),
        persona_name=str(payload["persona_name"]),
        scene_description=(
            None if payload.get("scene_description") is None else str(payload["scene_description"])
        ),
        costume_description=(
            None
            if payload.get("costume_description") is None
            else str(payload["costume_description"])
        ),
        source_content=source_content,
        source_content_type=str(row["source_content_type"]),
        source_storage_key=reference.key,
        model=cast(FirstFrameModel, model),
        provider=provider,
        quality_inspector=quality_inspector,
        source_asset_id=source_asset_id,
    )


def _resolve_task_source_asset_id(
    conn: BusinessConnection, row: BusinessRow, payload: dict[str, Any]
) -> str | None:
    """解析本次任务实际出图所用的原照资产，供发布时冻结进新版本。

    升级前受理的任务 payload 没有 ``source_asset_id``。此时不能静默取身份当前
    原照——排队期间可能已补传新照 B，而图片是用 A 生成的。按任务行冻结的
    哈希反查资产：唯一命中则用它；对不上就在付费出图前明确失败。
    """
    recorded = payload.get("source_asset_id")
    if recorded is not None:
        return str(recorded)
    if row["operation"] not in {"REGENERATE", "SCENE"} or row["identity_id"] is None:
        return None
    matches = conn.execute(
        """
        SELECT asset.id
        FROM assets AS asset
        WHERE asset.sha256 = %s
          AND asset.content_type = %s
          AND (
              asset.id IN (
                  SELECT version.source_asset_id
                  FROM character_versions AS version
                  JOIN character_personas AS persona ON persona.id = version.persona_id
                  WHERE persona.identity_id = %s AND version.source_asset_id IS NOT NULL
              )
              OR asset.id = (SELECT source_asset_id FROM person_identities WHERE id = %s)
          )
        """,
        (
            str(row["source_sha256"]),
            str(row["source_content_type"]),
            str(row["identity_id"]),
            str(row["identity_id"]),
        ),
    ).fetchall()
    if len(matches) == 1:
        return str(matches[0]["id"])
    raise _task_error(
        409,
        "CHARACTER_SHEET_SOURCE_UNRESOLVED",
        "本次生成所用原照已无法核实，为避免版本溯源失真已停止出图，请重新提交。",
    )


def perform_character_sheet_task(
    prepared: CharacterSheetTaskPrepared,
) -> PreparedSimpleCharacterGeneration:
    if prepared.operation != "SCENE":
        return prepare_simple_character_generation(
            source_content=prepared.source_content,
            source_content_type=prepared.source_content_type,
            display_name=prepared.display_name,
            image_provider=prepared.provider,
            model=prepared.model,
            scene_description=prepared.scene_description,
            costume_description=prepared.costume_description,
        )
    if prepared.scene_description is None or prepared.costume_description is None:
        raise _task_error(409, "SCENE_LOOK_INPUTS_MISSING", "场景造型参数不完整。")
    # H3-Image 主路径 prompt 上限 2000 字符：按 provider 选择精简版场景提示词。
    using_h3_provider = getattr(prepared.provider, "provider_name", "") == "metaso_h3_image"
    return prepare_simple_character_generation(
        source_content=prepared.source_content,
        source_content_type=prepared.source_content_type,
        display_name=prepared.display_name,
        image_provider=prepared.provider,
        scene_description=prepared.scene_description,
        costume_description=prepared.costume_description,
        model=prepared.model,
        prompt_override=(
            h3_scene_contact_sheet_prompt(
                scene_description=prepared.scene_description,
                costume_description=prepared.costume_description,
            )
            if using_h3_provider
            else scene_contact_sheet_prompt(
                scene_description=prepared.scene_description,
                costume_description=prepared.costume_description,
            )
        ),
    )


def inspect_character_sheet_task(
    prepared: CharacterSheetTaskPrepared,
    generation: PreparedSimpleCharacterGeneration,
) -> PreparedSimpleCharacterGeneration:
    """用原始授权照片拦截身份漂移与明显的 AI 美颜后再发布。

    出图与质检分成两个阶段，worker 可在质检前记录已经发生的付费出图，且质检
    失败不会再次调用生图模型。基础人物沿用中性棚拍契约，场景人物使用用户提交
    的场景与服装要求。
    """
    scene_description = prepared.scene_description or "中性浅灰摄影背景，光线自然均匀"
    costume_description = prepared.costume_description or (
        "保持原始授权照片可见的服装、配饰和妆容；未显示区域只做朴素保守补全"
    )
    try:
        inspection = prepared.quality_inspector.inspect_scene_contact_sheet(
            source_image=ImageInput(
                content=prepared.source_content,
                content_type=prepared.source_content_type,
                filename="authorized-person.png",
            ),
            contact_sheet=GeneratedImage(
                content=generation.contact_content,
                content_type=generation.contact_content_type,
            ),
            scene_description=scene_description,
            costume_description=costume_description,
        )
    except (FirstFrameQualityInspectorFailed, ImageProviderFailed) as exc:
        # 生图已经成功返回。质检通道的超时、429、尺寸限制或非法 JSON 都是
        # 独立的确定性失败，绝不能伪装成生图提交未知后自动重发付费请求。
        raise HTTPException(
            status_code=502,
            detail={
                "code": "CHARACTER_SHEET_QUALITY_UNAVAILABLE",
                "message": "人物五视图质检服务暂不可用，本次结果未发布，请重新生成。",
                "failure_kind": "definitive",
            },
        ) from exc
    quality = evaluate_scene_contact_sheet_quality(inspection, attempt=1)
    if not quality.passed:
        identity_issues = {"IDENTITY_INCONSISTENT"}
        appearance_issues = {
            "HUMAN_APPEARANCE_UNNATURAL",
            "PLASTIC_SKIN_DETECTED",
            "BEAUTIFICATION_DETECTED",
        }
        layout_issues = {
            "VIEW_COUNT_INVALID",
            "VIEW_LAYOUT_INVALID",
            "FRONT_CLOSEUP_VIEW_INVALID",
            "THREE_QUARTER_CLOSEUP_VIEW_INVALID",
        }
        issues = set(quality.issue_codes)
        if issues & identity_issues:
            reason = "人物长相与原始照片不一致"
        elif issues & appearance_issues:
            reason = "人物肤质过度美化或缺少真人感"
        elif issues & layout_issues:
            reason = "五视图版式或人物角度不符合要求"
        else:
            reason = "人物五视图存在肢体、服装或场景问题"
        raise HTTPException(
            status_code=422,
            detail={
                "code": "CHARACTER_SHEET_QUALITY_REJECTED",
                "message": f"{reason}，本次结果未发布，请重新生成。",
                "issue_codes": quality.issue_codes,
            },
        )
    return replace(generation, scene_quality=quality)


def latest_scene_look_task(
    conn: BusinessConnection,
    *,
    actor: CurrentUser,
    identity_id: str,
) -> BusinessRow | None:
    owner_filter = "" if actor.role == "admin" else "AND created_by_user_id = %s"
    params: tuple[object, ...] = (
        (identity_id,) if actor.role == "admin" else (identity_id, actor.id)
    )
    return cast(
        BusinessRow | None,
        conn.execute(
            f"""
            SELECT * FROM character_sheet_tasks
            WHERE identity_id = %s AND operation = 'SCENE' {owner_filter}
            ORDER BY CASE WHEN status IN ('PENDING','RUNNING') THEN 0 ELSE 1 END,
                     created_at DESC, id DESC LIMIT 1
            """,
            params,
        ).fetchone(),
    )


def complete_character_sheet_task(
    conn: BusinessConnection,
    *,
    prepared: CharacterSheetTaskPrepared,
    generation: PreparedSimpleCharacterGeneration,
    storage: StorageAdapter,
) -> None:
    _require_owned_task(conn, "character_sheet_tasks", prepared.lease)

    def mark_task_succeeded(
        result: (
            SimpleCharacterCreationResult
            | SimpleCharacterRegenerationResult
            | SimpleSceneLookResult
        ),
    ) -> None:
        result_payload = asdict(result)
        result_payload["provider"] = prepared.provider.provider_name
        result_payload["model"] = prepared.model
        now = _now_text()
        updated = conn.execute(
            """
            UPDATE character_sheet_tasks
            SET status = 'SUCCEEDED', result_identity_id = %s,
                result_version_id = %s, result_json = %s,
                error_code = NULL, error_message_redacted = NULL,
                retryable = 0, locked_by = NULL, locked_until = NULL,
                completed_at = %s, updated_at = %s
            WHERE id = %s AND status = 'RUNNING' AND locked_by = %s AND attempt = %s
            """,
            (
                result.identity_id,
                result.character_version_id,
                json.dumps(result_payload, ensure_ascii=False, sort_keys=True),
                now,
                now,
                prepared.lease.id,
                prepared.lease.worker_id,
                prepared.lease.attempt,
            ),
        )
        if updated.rowcount != 1:
            raise RuntimeError("character-sheet task lease was lost")
        from app.usage_billing import finish_source

        finish_source(conn, prepared.lease.id, units=1, succeeded=True)

    if prepared.operation == "CREATE":
        publication = store_simple_character_publication(
            actor=prepared.actor,
            storage=storage,
            source_content=prepared.source_content,
            source_content_type=prepared.source_content_type,
            display_name=prepared.display_name,
            generation=generation,
        )
        try:
            create_simple_character(
                conn,
                actor=prepared.actor,
                project_id=prepared.project_id,
                storage=storage,
                source_content=prepared.source_content,
                source_content_type=prepared.source_content_type,
                display_name=prepared.display_name,
                persona_name=prepared.persona_name,
                prepared_publication=publication,
                before_commit=mark_task_succeeded,
            )
        except Exception:
            cleanup_publication_objects(storage, list(publication.object_keys))
            raise
    elif prepared.operation == "REGENERATE":
        if prepared.identity_id is None:
            raise _task_error(409, "CHARACTER_SHEET_IDENTITY_MISSING", "人物身份不存在。")
        regenerate_simple_character_contact_sheet(
            conn,
            actor=prepared.actor,
            identity_id=prepared.identity_id,
            storage=storage,
            prepared_generation=generation,
            source_content_override=prepared.source_content,
            source_asset_id_override=prepared.source_asset_id,
            before_commit=mark_task_succeeded,
        )
    else:
        if (
            prepared.identity_id is None
            or prepared.scene_description is None
            or prepared.costume_description is None
        ):
            raise _task_error(409, "SCENE_LOOK_INPUTS_MISSING", "场景造型参数不完整。")
        create_simple_scene_look(
            conn,
            actor=prepared.actor,
            identity_id=prepared.identity_id,
            scene_name=prepared.persona_name,
            scene_description=prepared.scene_description,
            costume_description=prepared.costume_description,
            storage=storage,
            prepared_generation=generation,
            source_asset_id_override=prepared.source_asset_id,
            before_commit=mark_task_succeeded,
        )
    if prepared.operation == "CREATE":
        try:
            content_store.delete_object_if_unreferenced(
                conn,
                storage,
                prepared.source_storage_key,
                actor_id=prepared.actor.id,
            )
        except (OSError, StorageBackendUnavailable):
            pass


def _is_unusable_result_cause(cause: BaseException) -> bool:
    """上游已报成功、但返回的结果不可用（``ImageProviderResultUnusable``）。

    只有这种失败能断定回执已经用完、重新提交才有意义。轮询状态读不出、提交
    应答读不出任务号仍是普通 ``ImageProviderFailed``——上游结果未知，回执照旧
    保留（留档），不清掉也不重发；传输层的超时与 5xx 是
    ``RetryableImageProviderFailed``，同样不在此列。
    """
    return isinstance(cause, ImageProviderResultUnusable)


def image_provider_failure_is_definitive(cause: Exception) -> bool:
    """任务和成本必须对同一回执作出相同判断，避免任务结束后成本仍在等待。"""
    if isinstance(cause, HTTPException):
        detail: dict[str, Any] = cause.detail if isinstance(cause.detail, dict) else {}
        return (
            cause.status_code < 500
            or detail.get("code") == "FIRST_FRAME_PROVIDER_RESPONSE_INVALID"
            or str(detail.get("failure_kind")) in {"definitive", "rate_limited"}
        )
    return isinstance(cause, ImageProviderFailed) and not isinstance(
        cause, RetryableImageProviderFailed
    )


def _requeue_first_frame_quality_retry(
    conn: BusinessConnection,
    *,
    lease: ImageTaskLease,
    result_json: object,
) -> bool:
    """质检没做成：图已归档的任务退回队列，到期再领；重试额度用尽返回 False。

    这条路径不碰出图回执与预占——图还在、账单还开着，下次领取从检查点续查
    并只重发质检请求。
    """
    retries = _first_frame_quality_retries(result_json)
    if retries >= IMAGE_TASK_QUALITY_MAX_RETRIES:
        return False
    encoded = _with_first_frame_quality_retry(result_json, retries + 1)
    if encoded is None:
        return False
    backoff = quality_retry_backoff_seconds(retry=retries + 1)
    updated = conn.execute(
        """
        UPDATE first_frame_tasks
        SET status = 'PENDING', error_code = %s,
            error_message_redacted = '生成图片已保存，质检服务暂时繁忙，正在自动重试。',
            retryable = 1, locked_by = NULL,
            locked_until = now() + (%s * interval '1 second'),
            completed_at = NULL, result_json = %s, updated_at = %s
        WHERE id = %s AND status = 'RUNNING' AND locked_by = %s AND attempt = %s
        """,
        (
            IMAGE_TASK_QUALITY_RETRY,
            backoff,
            encoded,
            _now_text(),
            lease.id,
            lease.worker_id,
            lease.attempt,
        ),
    )
    if updated.rowcount != 1:
        # 租约在长调用期间被到期回收，状态已易手：不得再重排队。
        conn.rollback()
        raise _task_error(409, "IMAGE_TASK_STATE_CHANGED", "任务状态已变化，请刷新后重试。")
    conn.commit()
    logger.warning(
        "requeued first-frame task for quality retry",
        extra={
            "task_id": lease.id,
            "attempt": lease.attempt,
            "quality_retry": retries + 1,
            "backoff_seconds": round(backoff, 1),
        },
    )
    return True


def fail_image_task(
    conn: BusinessConnection,
    *,
    table: Literal["first_frame_tasks", "character_sheet_tasks"],
    lease: ImageTaskLease,
    cause: Exception,
    submission_started: bool,
) -> None:
    code = "IMAGE_TASK_FAILED"
    message = "图像生成失败，请稍后重试。"
    retryable = True
    known_failure = image_provider_failure_is_definitive(cause)
    if isinstance(cause, HTTPException):
        detail: dict[str, Any] = cause.detail if isinstance(cause.detail, dict) else {}
        code = str(detail.get("code") or code)
        message = str(detail.get("message") or message)
        retryable = cause.status_code in {429, 502, 503, 504}
        # A validation/business rejection is a known outcome. A 5xx after a
        # paid provider call is not: the upstream may have accepted or even
        # completed the request before the transport/quality/storage failure.
        if str(detail.get("code")) == "FIRST_FRAME_PROVIDER_RESPONSE_INVALID":
            # 上游已应答成功但返回的内容不可用（如张数不符）：结果没有未知可言，
            # 归为已知失败、由用户重新生成，不进核对台。这条路径不在自动重试
            # 范围内（见本函数后面的重排队分支）。
            retryable = True
        # 人物五视图包装层（simple_character）把供应商异常包成 502，同时在
        # detail 里携带真实失败类别。上游明确回答的失败没有"未知"可言；
        # 429 限流未受理，可安全重试——只有 transport_uncertain 保持未知。
        failure_kind = str(detail.get("failure_kind") or "")
        if failure_kind in {"definitive", "rate_limited"}:
            retryable = True
    elif isinstance(cause, (StorageBackendUnavailable, OSError, ValueError)):
        code = "IMAGE_TASK_STORAGE_UNAVAILABLE"
        message = "素材库暂不可用，请稍后重试。"
        known_failure = not submission_started
        if isinstance(cause, StorageObjectNotFound) and not submission_started:
            # The object read before any paid call is gone, not the storage:
            # retrying cannot succeed, and 「请稍后重试」 sent one customer in
            # circles for two months over a deleted source photo.
            code = "IMAGE_TASK_SOURCE_MISSING"
            message = (
                "人物原照文件已丢失，本次未扣除积分。请重新创建该人物，或联系客服恢复原照。"
                if table == "character_sheet_tasks"
                else "参考素材文件已丢失，本次未扣除积分，请重新上传后再生成。"
            )
            retryable = False
    elif isinstance(cause, RetryableImageProviderFailed):
        # Transport timeouts/429/5xx stay "unknown": the provider receipt may
        # still complete, and a receipt resume keeps polling the same task.
        pass
    elif isinstance(cause, ImageProviderFailed):
        # 上游明确应答但结果不可用（张数不符、状态读不出、下载被拒），结果没有
        # 未知可言：归为已知失败，而不是把任务停进 SUBMISSION_UNCERTAIN
        # （2026-09-17 事故的那一类）。能自动重试的手动首帧任务已在前面的重排队
        # 分支重新提交过一次，到这里的是仍不可用、或本就不满足重试条件的那部分。
        code = "IMAGE_TASK_PROVIDER_FAILED"
        message = "图像服务返回了不可用的结果，请重新生成。"
        retryable = True
    current = conn.execute(
        f"SELECT result_json FROM {table} WHERE id = %s AND status = 'RUNNING' AND "
        "locked_by = %s AND attempt = %s",
        (lease.id, lease.worker_id, lease.attempt),
    ).fetchone()
    resumable_checkpoint = (
        table == "first_frame_tasks"
        and current is not None
        and _has_recoverable_first_frame_checkpoint(current["result_json"])
    )
    if resumable_checkpoint and isinstance(cause, FirstFrameQualityUnavailable):
        # 质检请求没做成，而图已经归档：出图结果没有「未知」可言，不该进核对台。
        # 退避重试只重发质检请求；额度用尽就明确失败并释放预占——流水线会按
        # 既有预算沿用这张图再试，或给出「质检服务不可用」的明确结论。
        if _requeue_first_frame_quality_retry(
            conn,
            lease=lease,
            result_json=current["result_json"] if current is not None else None,
        ):
            return
        known_failure = True
        code = IMAGE_TASK_QUALITY_UNAVAILABLE
        message = "首帧已生成，但质检服务持续不可用，本次未扣除积分，请稍后重新生成。"
        retryable = True
    if resumable_checkpoint and not known_failure and lease.attempt < 2:
        conn.execute(
            """
            UPDATE first_frame_tasks
            SET status = 'PENDING', error_code = %s, error_message_redacted = %s,
                retryable = 1, locked_by = NULL, locked_until = NULL,
                completed_at = NULL, updated_at = %s
            WHERE id = %s AND status = 'RUNNING' AND locked_by = %s AND attempt = %s
            """,
            (
                code,
                "生成图片已保存，将自动继续后续处理。",
                _now_text(),
                lease.id,
                lease.worker_id,
                lease.attempt,
            ),
        )
        conn.commit()
        logger.warning(
            "requeued first-frame task from archived checkpoint",
            extra={"task_id": lease.id, "attempt": lease.attempt, "error_code": code},
        )
        return
    if (
        _is_rate_limited_cause(cause)
        and submission_started
        and lease.attempt < IMAGE_TASK_RATE_LIMIT_MAX_ATTEMPTS
    ):
        # 429 放回队列错峰重试：上游未受理本次请求，重试不会重复计费；
        # attempt 上限耗尽后走忙碌失败，交用户自助重新生成。
        updated = conn.execute(
            f"""
            UPDATE {table}
            SET status = 'PENDING', error_code = 'IMAGE_TASK_PROVIDER_BUSY',
                error_message_redacted = '生成服务繁忙，正在自动错峰重试。',
                retryable = 1, locked_by = NULL, locked_until = NULL,
                completed_at = NULL, updated_at = %s
            WHERE id = %s AND status = 'RUNNING' AND locked_by = %s AND attempt = %s
            """,
            (_now_text(), lease.id, lease.worker_id, lease.attempt),
        )
        if updated.rowcount != 1:
            # 租约在长调用期间被到期回收，状态已易手：不得再重排队。
            conn.rollback()
            raise _task_error(409, "IMAGE_TASK_STATE_CHANGED", "任务状态已变化，请刷新后重试。")
        conn.commit()
        logger.warning(
            "requeued rate-limited image task for staggered retry",
            extra={"task_id": lease.id, "attempt": lease.attempt},
        )
        return
    has_archived_candidates = current is not None and (
        _parse_first_frame_checkpoint(current["result_json"]) is not None
    )
    if (
        _is_unusable_result_cause(cause)
        and submission_started
        and table == "first_frame_tasks"
        and current is not None
        and not has_archived_candidates
        and lease.attempt < IMAGE_TASK_UNUSABLE_RESULT_MAX_ATTEMPTS
        and conn.execute(
            "SELECT 1 FROM replica_pipeline_tasks WHERE first_frame_task_id = %s", (lease.id,)
        ).fetchone()
        is None
    ):
        # 出图「结果不可用」：手动任务自动重新提交一次。旧回执对应的上下游任务
        # 已经结束，续查只会拿到同一份结果，所以清掉回执、只留来源绑定。预占原样
        # 保留到重试出结果再结算，失败那一次的上游成本由平台承担。一键复刻的单张
        # 任务不走这里——管线会在付费预算内换下一张，两边都重试会让最坏情况下
        # 的上游调用翻倍。已经有归档候选图的任务也不走这里，免得把已生成的图
        # 连同检查点一起丢掉。
        try:
            payload = json.loads(str(current["result_json"]))
        except json.JSONDecodeError:
            payload = None
        execution = payload.get("execution") if isinstance(payload, dict) else None
        updated = conn.execute(
            """
            UPDATE first_frame_tasks
            SET status = 'PENDING', error_code = %s,
                error_message_redacted = '图像服务返回了不可用的结果，正在自动重试。',
                retryable = 1, locked_by = NULL, locked_until = NULL,
                completed_at = NULL, result_json = %s, updated_at = %s
            WHERE id = %s AND status = 'RUNNING' AND locked_by = %s AND attempt = %s
            """,
            (
                IMAGE_TASK_RESULT_UNUSABLE,
                json.dumps({"execution": execution}) if isinstance(execution, dict) else None,
                _now_text(),
                lease.id,
                lease.worker_id,
                lease.attempt,
            ),
        )
        if updated.rowcount != 1:
            conn.rollback()
            raise _task_error(409, "IMAGE_TASK_STATE_CHANGED", "任务状态已变化，请刷新后重试。")
        conn.commit()
        logger.warning(
            "requeued first-frame task after an unusable provider result",
            extra={"task_id": lease.id, "attempt": lease.attempt},
        )
        return
    if _is_rate_limited_cause(cause) and not resumable_checkpoint:
        # 重排队耗尽后的 429 终态：落忙碌失败而不是"待核对"（上游从未受理，
        # 没有可核对的东西）。有可恢复检查点/回执时保持"未知"，给回执续查
        # 一个拯救已付费产出的机会。
        known_failure = True
        code = "IMAGE_TASK_PROVIDER_BUSY"
        message = "生成服务繁忙，本次未扣除积分，请稍后重新生成。"
        retryable = True
    status = "FAILED" if known_failure or not submission_started else "SUBMISSION_UNCERTAIN"
    if status == "SUBMISSION_UNCERTAIN":
        code = "IMAGE_TASK_SUBMISSION_UNCERTAIN"
        message = "任务执行结果需要核对，已停止自动重试，请联系管理员。"
        retryable = False
    now = _now_text()
    updated = conn.execute(
        f"""
        UPDATE {table}
        SET status = %s, error_code = %s, error_message_redacted = %s,
            retryable = %s, locked_by = NULL, locked_until = NULL,
            completed_at = %s, updated_at = %s
        WHERE id = %s AND status = 'RUNNING' AND locked_by = %s AND attempt = %s
        """,
        (
            status,
            code,
            message,
            1 if retryable else 0,
            now,
            now,
            lease.id,
            lease.worker_id,
            lease.attempt,
        ),
    )
    if updated.rowcount != 1:
        conn.rollback()
        return
    from app.usage_billing import finish_source

    # 自动复刻结果未知时，保留原预占，直到回执核对成功或明确失败。
    # 提前释放会让恢复后的同一批候选尝试二次结算已关闭的账单。
    keep_reservation = (
        status == "SUBMISSION_UNCERTAIN"
        and table == "first_frame_tasks"
        and conn.execute(
            "SELECT 1 FROM replica_pipeline_tasks WHERE first_frame_task_id = %s "
            "AND stage_detail ? 'totalAuthorization'",
            (lease.id,),
        ).fetchone()
        is not None
    )
    if not keep_reservation:
        finish_source(conn, lease.id, units=0, succeeded=False)
    conn.commit()


def load_image_task(
    conn: BusinessConnection,
    *,
    table: Literal["first_frame_tasks", "character_sheet_tasks"],
    task_id: str,
) -> BusinessRow:
    row = conn.execute(f"SELECT * FROM {table} WHERE id = %s", (task_id,)).fetchone()
    if row is None:
        raise _task_error(404, "IMAGE_TASK_NOT_FOUND", "生成任务不存在。")
    return cast(BusinessRow, row)


def latest_image_task(
    conn: BusinessConnection,
    *,
    table: Literal["first_frame_tasks", "character_sheet_tasks"],
    owner_column: Literal["project_id", "created_by_user_id"],
    owner_id: str,
) -> BusinessRow | None:
    return cast(
        BusinessRow | None,
        conn.execute(
            f"""
            SELECT * FROM {table} WHERE {owner_column} = %s
            ORDER BY CASE WHEN status IN ('PENDING','RUNNING') THEN 0 ELSE 1 END,
                     created_at DESC, id DESC LIMIT 1
            """,
            (owner_id,),
        ).fetchone(),
    )


def latest_base_character_sheet_task(
    conn: BusinessConnection,
    *,
    owner_id: str,
) -> BusinessRow | None:
    return cast(
        BusinessRow | None,
        conn.execute(
            """
            SELECT * FROM character_sheet_tasks
            WHERE created_by_user_id = %s AND operation IN ('CREATE','REGENERATE')
            ORDER BY CASE WHEN status IN ('PENDING','RUNNING','SUBMISSION_UNCERTAIN')
                          THEN 0 ELSE 1 END,
                     created_at DESC, id DESC LIMIT 1
            """,
            (owner_id,),
        ).fetchone(),
    )


def load_image_task_actor(conn: BusinessConnection, user_id: str) -> CurrentUser:
    row = conn.execute(
        "SELECT id, username, display_name, role FROM users WHERE id = %s", (user_id,)
    ).fetchone()
    if row is None:
        raise RuntimeError("image task actor is unavailable")
    return CurrentUser(
        id=str(row["id"]),
        username=str(row["username"]),
        display_name=str(row["display_name"]),
        role=cast(Role, str(row["role"])),
    )


def require_first_frame_task_access(
    conn: BusinessConnection, *, actor: CurrentUser, row: BusinessRow
) -> None:
    require_project_access(
        conn,
        actor=actor,
        project_id=str(row["project_id"]),
        action="first_frame.task.read",
    )


def require_character_sheet_task_access(*, actor: CurrentUser, row: BusinessRow) -> None:
    if actor.role != "admin" and str(row["created_by_user_id"]) != actor.id:
        raise _task_error(404, "IMAGE_TASK_NOT_FOUND", "生成任务不存在。")


def _require_owned_task(
    conn: BusinessConnection,
    table: Literal["first_frame_tasks", "character_sheet_tasks"],
    lease: ImageTaskLease,
) -> BusinessRow:
    row = load_image_task(conn, table=table, task_id=lease.id)
    if (
        str(row["status"]) != "RUNNING"
        or str(row["locked_by"]) != lease.worker_id
        or int(row["attempt"]) != lease.attempt
    ):
        raise RuntimeError("image task lease was lost")
    return row


def _now_text() -> str:
    return _time_text(datetime.now(UTC))


def _time_text(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _task_error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


def log_image_task_failure(
    table: Literal["first_frame_tasks", "character_sheet_tasks"],
    lease: ImageTaskLease,
    cause: Exception,
) -> None:
    """Task-scoped error log for the worker's per-task except path.

    The generic per-iteration handler cannot attribute a failure to a task,
    which made the 2026-09-17 first-frame incident triage read code instead
    of logs. Exception messages here are vendor-neutral; no secrets, prompts
    or user content are logged.
    """
    logger.error(
        "image task failed: table=%s task=%s attempt=%s cause=%s",
        table,
        lease.id,
        lease.attempt,
        type(cause).__name__,
        exc_info=cause,
    )


@dataclass(frozen=True)
class FirstFrameReconcilePlan:
    task_id: str
    receipt: dict[str, object] | None
    billing_closed: bool


def _first_frame_billing_closed(
    conn: BusinessConnection, task_id: str, *, lock: bool = False
) -> bool:
    row = conn.execute(
        "SELECT state FROM billing_operations WHERE service='first_frame' AND source_id=%s "
        "ORDER BY billing_round DESC LIMIT 1" + (" FOR UPDATE" if lock else ""),
        (task_id,),
    ).fetchone()
    if row is not None:
        return str(row["state"]) != "PENDING"
    # 历史手工任务可没有计费项，已授权自动复刻必须绑定原账单。
    return (
        conn.execute(
            "SELECT 1 FROM replica_pipeline_tasks WHERE first_frame_task_id=%s "
            "AND stage_detail ? 'totalAuthorization'",
            (task_id,),
        ).fetchone()
        is not None
    )


def prepare_first_frame_reconcile(
    conn: BusinessConnection, *, task_id: str
) -> FirstFrameReconcilePlan:
    """Admin reconcile phase 1 (read-only): validate state, parse receipt."""

    row = conn.execute(
        "SELECT status, result_json FROM first_frame_tasks WHERE id = %s", (task_id,)
    ).fetchone()
    if row is None:
        raise _task_error(404, "IMAGE_TASK_NOT_FOUND", "生成任务不存在。")
    if str(row["status"]) != "SUBMISSION_UNCERTAIN":
        raise _task_error(
            409, "IMAGE_TASK_NOT_UNCERTAIN", "Only SUBMISSION_UNCERTAIN tasks can be reconciled."
        )
    return FirstFrameReconcilePlan(
        task_id=task_id,
        receipt=_parse_first_frame_submission(row["result_json"]),
        billing_closed=_first_frame_billing_closed(conn, task_id),
    )


def first_frame_reconcile_decision(
    plan: FirstFrameReconcilePlan, provider: ApilioImageProvider
) -> tuple[Literal["RESUME", "FAIL", "RETRY"], str | None]:
    """Ask the provider what really happened to the submitted task.

    Network I/O: callers must run this OUTSIDE any database transaction.
    RESUME requeues the task so the worker resumes polling the same provider
    task from its receipt (never a second paid submission). FAIL is a
    definitive terminal answer. RETRY means we cannot judge yet and the task
    stays in SUBMISSION_UNCERTAIN.
    """
    if plan.billing_closed:
        return "FAIL", "FIRST_FRAME_BILLING_CLOSED"
    receipt = plan.receipt
    if receipt is None:
        # Submission never produced a receipt: nothing is owed to the user
        # and nothing can be polled — fail closed.
        return "FAIL", "IMAGE_TASK_RECONCILE_NO_RECEIPT"
    if receipt.get("account_fingerprint") != provider.account_fingerprint:
        # The provider account changed after submission; the receipt is no
        # longer pollable from this configuration.
        return "FAIL", "IMAGE_TASK_PROVIDER_CHANGED"
    try:
        outcome = provider.poll_edit(
            str(receipt["task_id"]), output_count=int(str(receipt.get("output_count")))
        )
    except HTTPException as exc:
        detail: dict[str, Any] = exc.detail if isinstance(exc.detail, dict) else {}
        if exc.status_code < 500:
            return "FAIL", str(detail.get("code") or "FIRST_FRAME_PROVIDER_REJECTED")
        return "RETRY", "IMAGE_TASK_RECONCILE_PROVIDER_INCONCLUSIVE"
    except RetryableImageProviderFailed:
        return "RETRY", "IMAGE_TASK_RECONCILE_PROVIDER_UNAVAILABLE"
    except (OSError, TimeoutError):
        return "RETRY", "IMAGE_TASK_RECONCILE_PROVIDER_UNAVAILABLE"
    except ImageProviderFailed:
        # The provider answered but the status cannot be interpreted; leave
        # the task for a later attempt or deeper investigation.
        return "RETRY", "IMAGE_TASK_RECONCILE_PROVIDER_INCONCLUSIVE"
    if outcome is None or isinstance(outcome, list):
        return "RESUME", None
    return "RETRY", "IMAGE_TASK_RECONCILE_PROVIDER_INCONCLUSIVE"


def apply_first_frame_reconcile(
    conn: BusinessConnection,
    *,
    task_id: str,
    decision: Literal["RESUME", "FAIL"],
    detail_code: str | None,
    actor: CurrentUser,
) -> Literal["RESUMED", "FAILED"]:
    """Admin reconcile phase 2: fenced state transition plus audit trail."""

    now = _now_text()
    if decision == "RESUME":
        updated = conn.execute(
            """
            UPDATE first_frame_tasks
            SET status = 'PENDING', error_code = 'IMAGE_TASK_RECONCILE_RESUMED',
                error_message_redacted = '管理员已核对供应商任务，将继续生成处理。',
                retryable = 1, locked_by = NULL, locked_until = NULL,
                completed_at = NULL, updated_at = %s
            WHERE id = %s AND status = 'SUBMISSION_UNCERTAIN'
            """,
            (now, task_id),
        )
        result: Literal["RESUMED", "FAILED"] = "RESUMED"
    else:
        updated = conn.execute(
            """
            UPDATE first_frame_tasks
            SET status = 'FAILED', error_code = %s,
                error_message_redacted = %s,
                retryable = 1, locked_by = NULL, locked_until = NULL,
                completed_at = %s, updated_at = %s
            WHERE id = %s AND status = 'SUBMISSION_UNCERTAIN'
            """,
            (
                detail_code or "IMAGE_TASK_RECONCILE_FAILED",
                "原任务账单不可用于继续处理，请在原项目查看已有结果。"
                if detail_code == "FIRST_FRAME_BILLING_CLOSED"
                else "管理员已核对：生成服务未产出结果，请重新生成。",
                now,
                now,
                task_id,
            ),
        )
        result = "FAILED"
    if updated.rowcount != 1:
        conn.rollback()
        raise _task_error(409, "IMAGE_TASK_STATE_CHANGED", "任务状态已变化，请刷新后重试。")
    billing_closed = _first_frame_billing_closed(conn, task_id, lock=True)
    if decision == "RESUME" and billing_closed:
        # 核对远端回执期间原账单已关闭；回滚并重新读取，不打开新的预占。
        conn.rollback()
        raise _task_error(409, "FIRST_FRAME_BILLING_CLOSED", "原任务账单已变化，请刷新后核对。")
    if decision == "FAIL" and not billing_closed:
        # Mirror fail_image_task: settle the reserved pre-charge with no
        # delivered units so the user's wallet is released.
        from app.usage_billing import finish_source

        finish_source(conn, task_id, units=0, succeeded=False)
    write_audit(
        conn,
        actor=actor,
        action="first_frame_task.reconcile",
        entity_type="first_frame_task",
        entity_id=task_id,
        metadata={"decision": decision, "detail_code": detail_code},
        commit=False,
    )
    conn.commit()
    return result
