"""全自动复刻编排器 M3：五阶段执行器（方案 §3.4 固定策略）.

编排不重写环节：本模块只驱动既有域的原语（导入/拆解/源帧/首帧/编译），
所有子任务入队都用操作键 ``stage_operation_key`` 派生幂等键——崩溃恢复
按键找回在途任务，确定性失败才递增业务重试序号（方案 §3.3）。

每次被领取执行一个 handler：
- ``StageResult(kind="advanced")``：已按转换表迁移到下一状态（含子任务引用回填）；
- ``StageResult(kind="waiting")``：子任务未完成/需下轮再观察（调用方 set_next_poll）；
- ``StageResult(kind="review")``：成片收据或提交结果待核对，保留在途资格；
- ``StageResult(kind="failed")``：失败出口（调用方 settle_failure，DRAINING 由
  ``_failure_exit_status`` 裁决）。
"""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from fastapi import HTTPException

from app import replica_pipeline as rp
from app.analysis import enqueue_analysis_task, insert_version
from app.auth import CurrentUser, Role
from app.character_reference_matching import (
    create_character_reference_selection,
    current_character_reference_selection_for_generation,
)
from app.db_portable import BusinessConnection, BusinessRow, IntegrityConstraintError
from app.first_frames import (
    SOURCE_OPENING_RECONSTRUCTION_MODE,
    confirm_first_frame,
    current_first_frame_candidates,
    quality_retry_prompt,
)
from app.generation import (
    PromptCompileRequest,
    ScriptRequest,
    compile_prompt_version,
    confirmed_first_frame_sources,
    create_script_version,
    shot_timeline_duration,
)
from app.h3_prompts import OPENING_FRAME_TOLERANCE_SECONDS, opening_frame_requires_alignment
from app.image_tasks import enqueue_first_frame_task
from app.project_character_selection import choose_project_character_version
from app.replica_pipeline_authorization import has_total_authorization, load_total_authorization
from app.source_frames import (
    REPLICA_OPENING_FALLBACK_TIMESTAMPS,
    REPLICA_OPENING_TIMESTAMPS,
    confirm_source_frame,
    enqueue_source_frame_task,
    latest_version,
)
from app.storyboard_consistency import storyboard_consistency_issues
from app.viral_import import ViralImportError, ViralImportRequest, enqueue_viral_import_task
from app.viral_store import apply_customer_resolution, get_viral_video

logger = logging.getLogger(__name__)

# 首帧付费预算：与前端 GenerateFirstFramesRequest 默认一致（1–3 上界），也是总价
# 授权里首帧报价的张数。全自动链路按这个预算逐张生成，按实际张数结算。
FIRST_FRAME_QUANTITY = 3
# 付费预算内全部未通过质检后，平台承担再生成一轮的上限（不向客户预占）。
FIRST_FRAME_FREE_REGENERATION_QUANTITY = 3
# 「只换头 / 未换装 / 全身重构不足 / 保留原身体」是结构性问题：同一提示词再出一张
# 大概率还是同样的结果（2026-12-30 生产上一条任务连出 4 张同因候选，客户的付费
# 预算 7 分钟内耗尽后仍要人工选图）。连续两张同因就不再花第 3 张付费与平台额度，
# 带着已有候选转人工。身份相似度处于复核带（IDENTITY_REVIEW）的候选不计入——
# 那类重试有相当概率通过，保留原有预算。
_STRUCTURAL_FIRST_FRAME_ISSUES = frozenset(
    {
        "HEAD_ONLY_REPLACEMENT",
        "OUTFIT_MISMATCH",
        "FULL_PERSON_RECONSTRUCTION_INCOMPLETE",
        "ORIGINAL_BODY_RETAINED",
    }
)
FIRST_FRAME_STRUCTURAL_REJECTION_LIMIT = 2
# 首帧任务停在「提交结果待核对」时的观察上限：留给管理员核对回执，核对通过后
# 任务自行续跑、流水线照常推进；超时就不再让一条停住的任务拖住整条复刻。
FIRST_FRAME_UNCERTAIN_GRACE_SECONDS = 2 * 3600
# 授权链路等客户确认分镜的上限：老流程等多久都不算机器超时，会长期占着在途
# 名额；授权链路同样等客户在原项目改好分镜自动继续，但超过这个窗口就按原
# 错误码转手动。
STORYBOARD_REVIEW_WAIT_SECONDS = 2 * 3600
# 首帧模型：与前端默认一致（first_frame_routes.GenerateFirstFramesRequest）。
_FIRST_FRAME_MODEL = "gpt-image-2"
_GENERIC_OPENING_SUBJECTS = frozenset(
    {
        "人",
        "人物",
        "多人",
        "多个人",
        "几个人",
        "一群人",
        "人群",
        "大家",
        "众人",
        "一家人",
        "一家四口",
    }
)


_OPENING_POSITIONS = (
    ("左侧", "左边", "最左", "画面偏左"),
    ("右侧", "右边", "最右", "画面偏右"),
    ("正中", "中间", "中央", "居中"),
    ("前排", "前景"),
    ("后排",),
)
_OPENING_OUTFIT = re.compile(
    r"穿着?[深浅]?([黑白红黄蓝橙紫灰粉绿棕褐青])色?"
    r"(?:衬衫|上衣|外套|西装|夹克|短袖|长袖|衣|裙|裤|背心|马甲|T恤)"
)
# 「身穿/戴着/手持…的」这类修饰语：其中的「和 / 与 / 以及」连接的是衣着、配饰
# 或道具（「身穿黄色反光背心与黑色短袖的男子」），不是并列的两个人。
_OPENING_ATTRIBUTE_MODIFIER = re.compile(
    r"(?:身穿|身着|穿着|披着|背着|提着|抱着|手持|手拿|拿着|撑着|围着|系着|穿|戴)([^的，,；;。]*)的"
)


def _joiner_joins_people(subject: str, joiner: str) -> bool:
    """并列词是否把人并列在一起：只要有一处不在衣着/配饰修饰语内部，就按多人并列处理。"""
    spans = [match.span(1) for match in _OPENING_ATTRIBUTE_MODIFIER.finditer(subject)]
    start = subject.find(joiner)
    while start != -1:
        end = start + len(joiner)
        if not any(begin <= start and end <= finish for begin, finish in spans):
            return True
        start = subject.find(joiner, end)
    return False


def _opening_subject_is_specific(shot: dict[str, Any]) -> bool:
    subject = shot.get("subject")
    count = shot.get("person_count")
    if not isinstance(subject, str) or type(count) is not int or count < 1:
        return False
    subject = subject.strip()
    if not subject or subject in _GENERIC_OPENING_SUBJECTS:
        return False
    if re.search(r"(?:[两二三四五六七八九十几2-9]|[1-9][0-9]{1,2})\s*[个位名口人男女]", subject):
        return False
    if count == 1:
        return True

    facts = shot.get("facts")
    other_labels: list[str] = []
    if isinstance(facts, dict):
        people = facts.get("subjects")
        if not isinstance(people, list):
            return False
        # 内部 ID 在图像中不可见；主角标签必须在画面可见人物里唯一。
        visible = [
            person
            for person in people
            if isinstance(person, dict)
            and person.get("kind") == "PERSON"
            and person.get("visibility") != "OFFSCREEN"
        ]
        matches = [person for person in visible if person.get("label") == subject]
        if not (
            len(matches) == 1
            and bool(facts.get("primary_subject_id"))
            and matches[0].get("subject_id") == facts["primary_subject_id"]
            and matches[0].get("visibility") in {"VISIBLE", "PARTIAL"}
        ):
            return False
        other_labels = [
            str(person.get("label") or "") for person in visible if person is not matches[0]
        ]

    structured = isinstance(facts, dict)
    # 顿号常用来并列同一个人的穿着（「西装套装、系领巾」），结构化事实已确认是
    # 单个主体时不算多人并列；没有事实背书时它是这条路径上唯一的并列守卫。
    if not structured and "、" in subject:
        return False
    # 「和 / 与 / 以及」连接衣着、配饰或道具时不是多人并列（2026-12-23 生产：
    # 「画面前景身穿黄色反光背心与黑色短袖的男子」被误杀）；只有并列了两个人
    # （「穿红色外套的男子和同事」）才判为不具体。
    if any(
        joiner in subject and _joiner_joins_people(subject, joiner)
        for joiner in ("以及", "和", "与")
    ):
        return False
    if any(word in subject for word in ("一群", "一对", "们")):
        return False
    shared_position = False
    for position in _OPENING_POSITIONS:
        if any(cue in subject for cue in position):
            if not any(cue in label for label in other_labels for cue in position):
                return True
            shared_position = True
    # “穿白衬衫”与“身穿白衬衫”含义相同。只有衣着可以定位时，排除同色或同款。
    # 同色同款只认「穿 + 颜色紧接款式」这一种形态：中间夹字（「黄色反光背心」）、
    # 换了动词（「戴白色安全帽」）或省略「穿」字（「白衣男子」）都认不出，这类
    # 同色描述不会被否决。边界由 _OPENING_OUTFIT 决定，用对称用例钉住。
    outfit = _OPENING_OUTFIT.search(subject)
    if outfit and structured:
        color = outfit.group(1)
        return (
            len(other_labels) == count - 1
            and all(other_labels)
            and not any(
                color in label or "同色" in label or "同款" in label for label in other_labels
            )
        )
    # 词表里的视觉线索仍然算数：与他人共用位置词，不能把它一票否决。
    if any(cue in subject for cue in ("身穿", "身着", "穿着", "戴着", "手持", "手拿")):
        return True
    if shared_position:
        # 与他人共用同一个位置词，描述里又没有任何可核对的区分点。区分点不在词表
        # 里时（「中间偏左的主持人」对「中间的游客」）也会落在这里，属保守拒绝。
        return False
    # 结构化事实已确认主角标签唯一、可见且就是本人，描述不必再命中固定词表：
    # 2026-12 生产 15 条多人开场全部败在词表（「戴白色安全帽」「骑车男子」「左前方」）。
    # 没有结构化事实就没有背书，只认上面的词表线索。
    return structured


def _opening_frame_rank(candidate: dict[str, Any]) -> tuple[float, float]:
    """在已对齐的源帧中优先选看得清的人，分数相同时取较早一帧。"""
    assessment = candidate.get("semantic_assessment")
    score = 0.0
    if isinstance(assessment, dict):
        # 通用源帧分数对多人恒为零，这里按原始逐项评价比较；人数门槛由上方的选帧过滤保证。
        for key in (
            "face_clarity_score",
            "unobstructed_score",
            "person_visibility_score",
            "pose_suitability_score",
        ):
            value = assessment.get(key)
            if isinstance(value, int | float) and not isinstance(value, bool) and 0 <= value <= 1:
                score += value
    return (score, -float(candidate["timestamp_seconds"]))


def auto_confirm_authorized_pipeline(conn: BusinessConnection, **kwargs: Any) -> dict[str, object]:
    """延迟导入避免 confirm 模块复用 ``_stage_detail`` 形成循环导入。"""
    from app.replica_pipeline_confirm import auto_confirm_authorized_pipeline as confirm_authorized

    return confirm_authorized(conn, **kwargs)


@dataclass(frozen=True)
class StageResult:
    kind: str  # "advanced" | "waiting" | "review" | "failed"
    failure_code: str = ""
    failure_message: str = ""
    retryable: bool = False


ADVANCED = StageResult(kind="advanced")
WAITING = StageResult(kind="waiting")


def _failed(code: str, message: str, *, retryable: bool = False) -> StageResult:
    return StageResult(
        kind="failed", failure_code=code, failure_message=message, retryable=retryable
    )


def _pipeline_actor(conn: BusinessConnection, owner_user_id: str) -> CurrentUser:
    """按 owner 的真实用户行构造 CurrentUser（角色/权限由域内校验兜底）."""
    row = conn.execute(
        "SELECT id, username, display_name, role FROM users WHERE id = %s",
        (owner_user_id,),
    ).fetchone()
    if row is None:
        raise rp.ReplicaPipelineError(404, "REPLICA_PIPELINE_OWNER_MISSING", "发起用户不存在。")
    return CurrentUser(
        id=str(row["id"]),
        username=str(row["username"]),
        display_name=str(row["display_name"]),
        role=cast(Role, row["role"]),
    )


def _load_row(conn: BusinessConnection, lease: rp.ReplicaPipelineLease) -> BusinessRow:
    row = conn.execute("SELECT * FROM replica_pipeline_tasks WHERE id = %s", (lease.id,)).fetchone()
    if row is None:
        raise rp.ReplicaPipelineError(404, "REPLICA_PIPELINE_NOT_FOUND", "编排任务不存在。")
    return cast(BusinessRow, row)


def _stage_detail(row: BusinessRow) -> dict[str, object]:
    raw = row["stage_detail"]
    if not raw:
        return {}
    if isinstance(raw, dict):
        return cast(dict[str, object], raw)
    return cast(dict[str, object], json.loads(str(raw)))


def _save_stage_detail(
    conn: BusinessConnection, pipeline_id: str, detail: dict[str, object]
) -> None:
    conn.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail = %s, updated_at = now() WHERE id = %s",
        (json.dumps(detail, ensure_ascii=False), pipeline_id),
    )


def _video_duration_ms(
    conn: BusinessConnection,
    platform: str,
    video_id: str,
    *,
    user_id: str,
    project_id: str,
    asset_id: str,
) -> float:
    # 已导入的素材确定本次分析时长；后来重新解析不能改变这次素材的计费长度。
    row = conn.execute(
        "SELECT metadata_json FROM assets WHERE id=%s AND project_id=%s "
        "AND created_by_user_id=%s AND kind='reference_video'",
        (asset_id, project_id, user_id),
    ).fetchone()
    try:
        metadata = json.loads(str(row["metadata_json"])) if row is not None else {}
    except (TypeError, ValueError):
        metadata = {}
    duration = metadata.get("duration_seconds") if isinstance(metadata, dict) else None
    if (
        isinstance(duration, (int, float))
        and not isinstance(duration, bool)
        and math.isfinite(duration)
        and duration > 0
    ):
        return float(duration) * 1000
    # 旧资产可能尚无时长元数据，沿用本人回执与共享目录的兼容回落。
    video = get_viral_video(conn, platform=platform, video_id=video_id)
    if video is None:
        return 0
    return float(apply_customer_resolution(conn, video, user_id=user_id).duration_ms)


def _version_payload(conn: BusinessConnection, version_id: str) -> dict[str, object] | None:
    """读版本 payload（测试可桩化；真实实现读 versions.payload_json）."""
    row = conn.execute("SELECT payload_json FROM versions WHERE id = %s", (version_id,)).fetchone()
    if row is None:
        return None
    payload = json.loads(str(row["payload_json"]))
    return cast(dict[str, object], payload) if isinstance(payload, dict) else {}


def _shot_output_duration(conn: BusinessConnection, detail: dict[str, object]) -> int:
    """和编译器使用同一分镜时间轴，避免目录估算时长覆盖实际媒体时长。

    总价授权链路以授权时长为唯一口径：分镜时长向上取整后不超过授权秒数
    （授权按目录元数据取整、分镜按实测取整，边界秒可能差 1 秒）时按授权
    时长编译与生成——价格与授权一致，分镜原始时长在授权秒数内不会触发
    时间轴冲突；分镜比授权更长才说明素材与授权时不一致，按授权不符失败。
    """
    version_id = detail.get("shotCardVersionId")
    payload = _version_payload(conn, version_id) if isinstance(version_id, str) else None
    if payload is None:
        raise rp.ReplicaPipelineError(422, "SHOT_CARD_TIMELINE_INVALID", "缺少有效分镜时长。")
    try:
        duration_seconds = shot_timeline_duration(payload)
    except HTTPException as exc:
        raise rp.ReplicaPipelineError(
            422, "SHOT_CARD_TIMELINE_INVALID", "缺少有效分镜时长。"
        ) from exc
    storyboard_seconds = rp.require_output_duration(duration_seconds * 1000)
    if not has_total_authorization(detail):
        return storyboard_seconds
    raw = detail.get("totalAuthorization")
    authorized = raw.get("durationSeconds") if isinstance(raw, dict) else None
    if type(authorized) is not int or authorized <= 0:
        # 授权记录损坏交给 load_total_authorization 报 INVALID/MISMATCH。
        return storyboard_seconds
    if storyboard_seconds <= authorized:
        return authorized
    raise rp.ReplicaPipelineError(
        409,
        "REPLICA_AUTHORIZATION_MISMATCH",
        "素材实际时长与授权时长不一致，请重新发起复刻。",
    )


def _sub_task_status(
    conn: BusinessConnection, table: str, task_id: str
) -> tuple[str, BusinessRow] | None:
    row = conn.execute(f"SELECT * FROM {table} WHERE id = %s", (task_id,)).fetchone()
    if row is None:
        return None
    return str(row["status"]), cast(BusinessRow, row)


def _draining_over_limit(
    conn: BusinessConnection, lease: rp.ReplicaPipelineLease, detail: dict[str, object]
) -> bool:
    """排空是否超过上限。没有起点的旧任务先补记起点，从这一轮开始计时。"""
    since = detail.get("drainingSince")
    if not isinstance(since, str) or not since:
        detail["drainingSince"] = datetime.now(UTC).isoformat()
        _save_stage_detail(conn, lease.id, detail)
        return False
    try:
        started = datetime.fromisoformat(since)
    except ValueError:
        detail["drainingSince"] = datetime.now(UTC).isoformat()
        _save_stage_detail(conn, lease.id, detail)
        return False
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    return (datetime.now(UTC) - started).total_seconds() > rp.DRAINING_MAX_SECONDS


def run_pipeline_stage(conn: BusinessConnection, lease: rp.ReplicaPipelineLease) -> StageResult:
    """按当前状态分派阶段执行（调用方负责 set_next_poll / settle_failure）."""
    row = _load_row(conn, lease)
    status = str(row["status"])
    if status == rp.STATUS_DRAINING:
        # 只观察已经创建的子任务；未收口时不能重复失败迁移或再入队。
        if rp._failure_exit_status(conn, lease.id) == rp.STATUS_DRAINING:
            detail = _stage_detail(row)
            if _draining_over_limit(conn, lease, detail):
                logger.warning(
                    "replica pipeline draining exceeded limit, settling anyway: %s",
                    lease.id,
                )
                rp.settle_failure(
                    conn,
                    lease,
                    code=str(detail.get("failureCode") or "REPLICA_PIPELINE_FAILED"),
                    message=str(detail.get("failureMessage") or "任务失败。"),
                    retryable=bool(detail.get("retryable", False)),
                    force=True,
                )
                return ADVANCED
            return WAITING
        detail = _stage_detail(row)
        rp.settle_failure(
            conn,
            lease,
            code=str(detail.get("failureCode") or "REPLICA_PIPELINE_FAILED"),
            message=str(detail.get("failureMessage") or "任务失败。"),
            retryable=bool(detail.get("retryable", False)),
        )
        return ADVANCED
    if status == rp.STATUS_ENQUEUED:
        return _stage_enqueue_import(conn, lease, row)
    if status == rp.STATUS_IMPORTING:
        return _stage_poll_import(conn, lease, row)
    if status == rp.STATUS_ANALYZING:
        return _stage_poll_analysis(conn, lease, row)
    if status == rp.STATUS_SCRIPT_VERSIONING:
        return _stage_bridge_script(conn, lease, row)
    if status == rp.STATUS_FIRST_FRAMING:
        return _stage_first_framing(conn, lease, row)
    if status == rp.STATUS_COMPOSING:
        return _stage_compose(conn, lease, row)
    # 生成域与观察态（M5）。
    from app import replica_pipeline_generation as generation

    if status in {rp.STATUS_GENERATING, rp.STATUS_NEEDS_REVIEW}:
        return generation.observe_generation(conn, lease, row)
    if status == rp.STATUS_NEEDS_REVIEW_SETTLED:
        return generation.observe_settled_recovery(conn, lease, row)
    return _failed("STAGE_UNSUPPORTED", f"状态 {status} 无执行器。")


# ---------------------------------------------------------------- IMPORTING


def _stage_enqueue_import(
    conn: BusinessConnection, lease: rp.ReplicaPipelineLease, row: BusinessRow
) -> StageResult:
    """首次入队和恢复引用都使用当前重试轮次的操作键。"""
    if lease.platform == "upload":
        # 上传受理已验证原项目和素材，保留相同状态机但跳过平台下载。
        rp.advance_status(conn, lease, rp.STATUS_IMPORTING)
        return ADVANCED
    actor = _pipeline_actor(conn, lease.owner_user_id)
    key = rp.stage_operation_key(lease.id, rp.STAGE_IMPORT, lease.stage_retry_no)
    request = ViralImportRequest.model_validate(
        {
            "platform": lease.platform,
            "videoId": lease.video_id,
            "purpose": "replica",
            "projectId": lease.project_id,
        }
    )
    try:
        task = enqueue_viral_import_task(conn, actor=actor, request=request, idempotency_key=key)
    except ViralImportError as exc:
        detail = cast("dict[str, str]", exc.detail)
        return _failed(detail["code"], detail["message"], retryable=exc.retryable)
    except IntegrityConstraintError:
        # 并发同键（另一个 worker 抢先入队）：按键找回在途任务继续。
        existing = conn.execute(
            "SELECT * FROM viral_import_tasks WHERE owner_user_id = %s AND idempotency_key = %s",
            (lease.owner_user_id, key),
        ).fetchone()
        if existing is None:
            raise
        task = existing
    if row["status"] == rp.STATUS_IMPORTING:
        conn.execute(
            "UPDATE replica_pipeline_tasks SET import_task_id = %s WHERE id = %s",
            (str(task["id"]), lease.id),
        )
        return WAITING
    rp.advance_status(conn, lease, rp.STATUS_IMPORTING, sub_task_id=str(task["id"]))
    return ADVANCED


def _stage_poll_import(
    conn: BusinessConnection, lease: rp.ReplicaPipelineLease, row: BusinessRow
) -> StageResult:
    """IMPORTING：等待导入完成 → 入队拆解 → ANALYZING."""
    if lease.platform == "upload":
        return _enqueue_source_analysis(conn, lease, row, lease.video_id)
    import_task_id = row["import_task_id"]
    if not import_task_id:
        # 引用未回填（崩溃窗口/重试清引用后）：同状态重新入队，不迁移
        # （IMPORTING→IMPORTING 是非法自迁移，评审 A-r1#8）。
        return _stage_enqueue_import(conn, lease, row)
    observed = _sub_task_status(conn, "viral_import_tasks", str(import_task_id))
    if observed is None:
        return _failed("IMPORT_TASK_MISSING", "导入任务不存在，请重试。")
    status, task = observed
    if status in {"PENDING", "RUNNING"}:
        return WAITING
    if status != "SUCCEEDED":
        return _failed(
            str(task["error_code"] or "IMPORT_FAILED"),
            str(task["error_message_redacted"] or "导入失败。"),
            retryable=bool(task["retryable"]),
        )
    asset_id = task["source_asset_id"]
    if not asset_id:
        return _failed("IMPORT_NO_ASSET", "导入结果缺少素材。")
    return _enqueue_source_analysis(conn, lease, row, str(asset_id))


def _enqueue_source_analysis(
    conn: BusinessConnection,
    lease: rp.ReplicaPipelineLease,
    row: BusinessRow,
    asset_id: str,
    *,
    advance: bool = True,
) -> StageResult:
    if lease.platform == "upload" and asset_id != lease.video_id:
        return _failed("REPLICA_SOURCE_INVALID", "上传来源与受理记录不一致。")
    detail = _stage_detail(row)
    detail["sourceAssetId"] = str(asset_id)
    analyze_key = rp.stage_operation_key(lease.id, rp.STAGE_ANALYZE, lease.stage_retry_no)
    # 分析域只去重在途任务；父引用丢失时还必须找回已完成的同轮收据，
    # 否则恢复会再次付费。显式业务重试会递增 retry_no，不会复用失败收据。
    analysis_task = conn.execute(
        "SELECT * FROM analysis_tasks WHERE project_id = %s AND asset_id = %s "
        "AND created_by_user_id = %s AND request_id = %s ORDER BY created_at DESC LIMIT 1",
        (lease.project_id, asset_id, lease.owner_user_id, analyze_key),
    ).fetchone()
    if analysis_task is None:
        # 分析域先插子任务再做资金准入；确定性拒绝必须连同子任务回滚，
        # 不能留下没有计费收据的 PENDING 任务供分析 worker 继续执行。
        conn.execute("SAVEPOINT replica_analysis_enqueue")
        try:
            if lease.platform == "upload":
                from app.analysis_routes import CreateAnalysisRequest, validate_analysis_enqueue

                # 等待和重试期间素材可能变化；只在新付费分析前复查。
                _asset, duration_seconds = validate_analysis_enqueue(
                    conn,
                    actor=_pipeline_actor(conn, lease.owner_user_id),
                    project_id=lease.project_id,
                    request=CreateAnalysisRequest(asset_id=asset_id),
                )
                output_duration = rp.require_output_duration(duration_seconds * 1000)
                detail["sourceDurationMs"] = duration_seconds * 1000
            else:
                duration_ms = _video_duration_ms(
                    conn,
                    lease.platform,
                    lease.video_id,
                    user_id=lease.owner_user_id,
                    project_id=lease.project_id,
                    asset_id=asset_id,
                )
                if duration_ms <= 0:
                    raise rp.ReplicaPipelineError(
                        422, "ANALYZE_NO_DURATION", "素材时长未知，无法拆解。"
                    )
                duration_seconds = duration_ms / 1000
                output_duration = rp.require_output_duration(duration_ms)
            authorization = load_total_authorization(
                conn,
                detail=detail,
                pipeline_id=lease.id,
                actor_user_id=lease.owner_user_id,
                expected_duration_seconds=output_duration,
            )
            if authorization is None and lease.platform == "upload" and output_duration > 15:
                from app.generation import generation_price_quote

                generation_price_quote(
                    conn,
                    resolution="768P",
                    duration_seconds=output_duration,
                    quantity=1,
                    user_id=lease.owner_user_id,
                )
            analysis_task, created = enqueue_analysis_task(
                conn,
                project_id=lease.project_id,
                asset_id=asset_id,
                created_by_user_id=lease.owner_user_id,
                duration_seconds=duration_seconds,
                request_id=analyze_key,
                pricing_snapshot=(
                    None if authorization is None else authorization["analysisSnapshot"]
                ),
            )
            # 拆解域按项目和素材复用在途任务。不能把手动拆解挂到编排上，
            # 否则停机挂起、取消和费用汇总都会错误地作用到别的请求。
            if not created and (
                analysis_task["request_id"] != analyze_key
                or analysis_task["created_by_user_id"] != lease.owner_user_id
            ):
                raise rp.ReplicaPipelineError(
                    409,
                    "ANALYSIS_CONTEXT_CONFLICT",
                    "该素材已有其他拆解任务，请等待原任务完成后再发起复刻。",
                )
        except rp.ReplicaPipelineError as exc:
            conn.execute("ROLLBACK TO SAVEPOINT replica_analysis_enqueue")
            conn.execute("RELEASE SAVEPOINT replica_analysis_enqueue")
            return _failed(exc.code, exc.message)
        except HTTPException as exc:
            conn.execute("ROLLBACK TO SAVEPOINT replica_analysis_enqueue")
            conn.execute("RELEASE SAVEPOINT replica_analysis_enqueue")
            code = "ANALYSIS_PRECHECK_FAILED"
            if isinstance(exc.detail, dict) and isinstance(exc.detail.get("code"), str):
                code = exc.detail["code"]
            if code == "INSUFFICIENT_CREDITS":
                return _failed(code, "可用积分不足，拆解未开始。请核对账户余额。")
            return _failed(code, "素材或生成档位当前不可用，请检查后重试。")
        conn.execute("RELEASE SAVEPOINT replica_analysis_enqueue")
    _save_stage_detail(conn, lease.id, detail)
    if not advance:
        conn.execute(
            "UPDATE replica_pipeline_tasks SET analysis_task_id = %s WHERE id = %s",
            (str(analysis_task["id"]), lease.id),
        )
        return WAITING
    rp.advance_status(conn, lease, rp.STATUS_ANALYZING, sub_task_id=str(analysis_task["id"]))
    return ADVANCED


# ---------------------------------------------------------------- ANALYZING


def _storyboard_review_started(review: object) -> datetime | None:
    """读分镜复核等待的起算点（仅授权链路写）；读不出来按首次等待重新起算。"""
    if not isinstance(review, dict):
        return None
    since = review.get("storyboardReviewSince")
    if not isinstance(since, str) or not since:
        return None
    try:
        started = datetime.fromisoformat(since)
    except ValueError:
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    return started


def _stage_poll_analysis(
    conn: BusinessConnection, lease: rp.ReplicaPipelineLease, row: BusinessRow
) -> StageResult:
    """ANALYZING：等待拆解完成（analysis 版本）→ 反查 shot card → SCRIPT_VERSIONING.

    真实契约（评审 A-r1#1）：``analysis_tasks.result_version_id`` 指向 **analysis**
    版本，不是 shot card；shot card 由分析完成时同步创建，payload 里带
    ``source_analysis_version_id`` 反向引用——按它反查本次拆解的 shot card。
    """
    analysis_task_id = row["analysis_task_id"]
    if not analysis_task_id:
        # 引用未回填（崩溃窗口/重试清引用后）：同状态重新入队，不迁移。
        return _enqueue_analysis_again(conn, lease, row)
    observed = _sub_task_status(conn, "analysis_tasks", str(analysis_task_id))
    if observed is None:
        return _failed("ANALYSIS_TASK_MISSING", "拆解任务不存在。")
    status, task = observed
    if status in {"PENDING", "RUNNING"}:
        return WAITING
    if status != "SUCCEEDED":
        return _failed(
            str(task["error_code"] or "ANALYSIS_FAILED"),
            str(task["error_message_redacted"] or "拆解失败。"),
            retryable=bool(task["retryable"]),
        )
    analysis_version_id = task["result_version_id"]
    if not analysis_version_id:
        return _failed("ANALYSIS_NO_RESULT", "拆解结果缺少分析版本。")
    shot_card = conn.execute(
        "SELECT id FROM versions WHERE project_id = %s AND kind = 'shot_card' "
        "AND (payload_json::jsonb ->> 'source_analysis_version_id') = %s "
        "ORDER BY version_number DESC LIMIT 1",
        (lease.project_id, str(analysis_version_id)),
    ).fetchone()
    if shot_card is None:
        return _failed("ANALYSIS_NO_SHOT_CARD", "拆解结果缺少分镜版本。")
    detail = _stage_detail(row)
    detail["analysisVersionId"] = str(analysis_version_id)
    detail["shotCardVersionId"] = str(shot_card["id"])
    payload = _version_payload(conn, str(shot_card["id"])) or {}
    shots = payload.get("shots")
    script = payload.get("original_script")
    if not isinstance(script, str):
        source = (_version_payload(conn, str(analysis_version_id)) or {}).get("analysis")
        script = source.get("original_script") if isinstance(source, dict) else None
    issues = (
        storyboard_consistency_issues(
            cast(list[dict[str, Any]], shots), script if isinstance(script, str) else None
        )
        if isinstance(shots, list)
        else []
    )
    review = detail.get("storyboardReview")
    now = datetime.now(UTC)
    if issues:
        # 等待起点两条链路都记：授权链路拿它算等待上限（等客户在原项目改好分镜
        # 自动继续，超时仍按 STORYBOARD_REVIEW_REQUIRED 转手动，不无限占名额）；
        # 消息中心拿它当「等待确认分镜」的发生时刻——updated_at 每轮轮询都刷新，
        # 用它会让已读的提醒反复变回未读。
        review_started = _storyboard_review_started(review)
        if review_started is None:
            review_started = now
        if (
            has_total_authorization(detail)
            and (now - review_started).total_seconds() > STORYBOARD_REVIEW_WAIT_SECONDS
        ):
            return _failed(
                "STORYBOARD_REVIEW_REQUIRED",
                "分镜一致性校验未通过，等待人工复核超时，请转手动复核。",
                retryable=False,
            )
        started = (
            review.get("startedElapsedSeconds")
            if isinstance(review, dict)
            else rp.effective_elapsed_seconds(row, now=now)
        )
        next_review: dict[str, object] = {
            "issues": issues,
            "analysisVersionId": str(analysis_version_id),
            "shotCardVersionId": str(shot_card["id"]),
            "startedElapsedSeconds": started,
            "storyboardReviewSince": review_started.isoformat(),
        }
        detail["storyboardReview"] = next_review
        _save_stage_detail(conn, lease.id, detail)
        return WAITING
    if isinstance(review, dict):
        elapsed = rp.effective_elapsed_seconds(row, now=now)
        started = float(review.get("startedElapsedSeconds", elapsed))
        # 使用有效运行时间差，避免与全局开关挂起的时间重复抵扣。
        detail["storyboardReviewWaitSeconds"] = float(
            cast(float, detail.get("storyboardReviewWaitSeconds", 0))
        ) + max(0.0, elapsed - started)
        detail.pop("storyboardReview", None)
    _save_stage_detail(conn, lease.id, detail)
    rp.advance_status(conn, lease, rp.STATUS_SCRIPT_VERSIONING)
    return ADVANCED


# ------------------------------------------------------------ SCRIPT_VERSIONING


def _stage_bridge_script(
    conn: BusinessConnection, lease: rp.ReplicaPipelineLease, row: BusinessRow
) -> StageResult:
    """文案桥接（r1#4：拆解不产 script version）：从拆解稿建版本 → FIRST_FRAMING.

    真实契约（评审 A-r1#1）：``original_script`` 在 analysis 版本 payload 的
    ``analysis`` 对象内（shot card payload 没有顶层文案字段）；空文案走
    ``source=no_narration``——不走 AI 改写（规避迭代清单 N5 依赖）。
    """
    detail = _stage_detail(row)
    shot_card_version_id = detail.get("shotCardVersionId")
    analysis_version_id = detail.get("analysisVersionId")
    if not isinstance(shot_card_version_id, str) or not shot_card_version_id:
        return _failed("SCRIPT_NO_SHOT_CARD", "缺少分镜版本，无法保存文案。")
    if not isinstance(analysis_version_id, str) or not analysis_version_id:
        return _failed("SCRIPT_NO_ANALYSIS", "缺少分析版本，无法读取文案。")
    payload = _version_payload(conn, analysis_version_id)
    if payload is None:
        return _failed("SCRIPT_ANALYSIS_MISSING", "分析版本不存在。")
    analysis_payload = payload.get("analysis")
    shot_payload = _version_payload(conn, shot_card_version_id) or {}
    script_text = shot_payload.get("original_script")
    if not isinstance(script_text, str):
        script_text = (
            analysis_payload.get("original_script") if isinstance(analysis_payload, dict) else None
        )
    text = script_text.strip()[:8000] if isinstance(script_text, str) else ""
    actor = _pipeline_actor(conn, lease.owner_user_id)
    request = ScriptRequest(
        source="original" if text else "no_narration",
        text=text,
        shot_card_version_id=shot_card_version_id,
    )
    try:
        script_version = create_script_version(
            conn, project_id=lease.project_id, actor=actor, request=request
        )
    except HTTPException as exc:
        # 人工修改分镜后，反复用旧版本保存只会等到执行超时。保留原项目供复核。
        if exc.status_code not in {400, 403, 404, 409, 422}:
            raise
        code = exc.detail.get("code") if isinstance(exc.detail, dict) else None
        return _failed(
            code if isinstance(code, str) and code else "SCRIPT_SAVE_FAILED",
            "文案保存失败，请在原项目核对最新分镜和文案。",
        )
    detail["scriptSource"] = request.source
    _save_stage_detail(conn, lease.id, detail)
    rp.advance_status(conn, lease, rp.STATUS_FIRST_FRAMING, sub_task_id=str(script_version["id"]))
    return ADVANCED


# --------------------------------------------------------------- FIRST_FRAMING


def _stage_first_framing(
    conn: BusinessConnection, lease: rp.ReplicaPipelineLease, row: BusinessRow
) -> StageResult:
    """首帧前置链（r1#5/r2#2）：源帧抽取与选定 → 人物绑定 → 候选 → 自动确认.

    子步骤进度存 stage_detail.firstFrame.substage（不新增状态，方案 16 态不变）：
    ``source_frames`` → ``candidates`` → 完成迁 COMPOSING。
    """
    detail = _stage_detail(row)
    first_frame = cast(dict[str, object], detail.setdefault("firstFrame", {}))
    substage = str(first_frame.get("substage") or "source_frames")
    try:
        if substage == "source_frames":
            return _first_frame_source_frames(conn, lease, row, detail, first_frame)
        if substage == "candidates":
            return _first_frame_candidates(conn, lease, row, detail, first_frame)
        return _failed("FIRST_FRAME_SUBSTAGE_INVALID", "首帧子步骤异常。")
    except HTTPException as exc:
        # 原项目重新抽帧或更换素材后，旧候选不再有效。不能持旧版本反复确认。
        if exc.status_code not in {400, 403, 404, 409, 422}:
            raise
        code = exc.detail.get("code") if isinstance(exc.detail, dict) else None
        return _failed(
            code if isinstance(code, str) and code else "FIRST_FRAME_INPUT_INVALID",
            "开场画面或首帧候选已不可用，请在原项目核对素材和选图。",
        )


def _first_frame_source_frames(
    conn: BusinessConnection,
    lease: rp.ReplicaPipelineLease,
    row: BusinessRow,
    detail: dict[str, object],
    first_frame: dict[str, object],
) -> StageResult:
    """只在已确认的第一段分镜内选取可衔接的开场帧；开场 0.25 秒内没有可用画面时往后补抽一次。"""

    actor = _pipeline_actor(conn, lease.owner_user_id)
    source_asset_id = detail.get("sourceAssetId")
    if not isinstance(source_asset_id, str) or not source_asset_id:
        return _failed("FIRST_FRAME_NO_SOURCE", "缺少导入素材，无法抽取源帧。")
    task_id = first_frame.get("sourceFrameTaskId")
    if not isinstance(task_id, str) or not task_id:
        key = rp.stage_operation_key(
            lease.id, f"{rp.STAGE_FIRST_FRAME}:source", lease.stage_retry_no
        )
        task = enqueue_source_frame_task(
            conn,
            actor=actor,
            project_id=lease.project_id,
            asset_id=source_asset_id,
            timestamps_seconds=REPLICA_OPENING_TIMESTAMPS,
            idempotency_key=key,
        )
        first_frame["sourceFrameTaskId"] = str(task["id"])
        _save_stage_detail(conn, lease.id, detail)
        return WAITING
    # 补抽过一次之后以补抽任务为准：它产出新的候选版本，确认选帧只认最新那一版。
    fallback_task_id = first_frame.get("sourceFrameFallbackTaskId")
    observed = _sub_task_status(
        conn,
        "source_frame_tasks",
        fallback_task_id if isinstance(fallback_task_id, str) else task_id,
    )
    if observed is None:
        return _failed("SOURCE_FRAME_TASK_MISSING", "源帧任务不存在。")
    status, task = observed
    if status in {"PENDING", "RUNNING"}:
        return WAITING
    if status != "SUCCEEDED":
        return _failed(
            str(task["error_code"] or "SOURCE_FRAME_FAILED"),
            str(task["error_message_redacted"] or "源帧抽取失败。"),
            retryable=bool(task["retryable"]),
        )
    candidates_version_id = task["result_version_id"]
    if not candidates_version_id:
        return _failed("SOURCE_FRAME_NO_RESULT", "源帧抽取缺少候选。")
    payload = _version_payload(conn, str(candidates_version_id))
    if payload is None:
        return _failed("SOURCE_FRAME_NO_RESULT", "源帧候选版本不存在。")
    shot_version = detail.get("shotCardVersionId")
    shot_payload = _version_payload(conn, shot_version) if isinstance(shot_version, str) else None
    shots = shot_payload.get("shots") if shot_payload else None
    opening = shots[0] if isinstance(shots, list) and shots and isinstance(shots[0], dict) else {}
    count = opening.get("person_count")
    source_only = (
        isinstance(shots, list)
        and bool(shots)
        and all(isinstance(shot, dict) and shot.get("person_count") == 0 for shot in shots)
    )
    if count == 0 and not source_only:
        return _failed(
            "FIRST_FRAME_NO_OPENING_PERSON",
            "开场无人，后续镜头有人或人数未确认。请在原项目核对开场与人物出场。",
        )
    if not source_only and not _opening_subject_is_specific(opening):
        return _failed(
            "FIRST_FRAME_OPENING_UNVERIFIED",
            "请在原项目的第一镜头中标明要替换的人物，例如位置或穿着，再继续准备首帧。",
        )
    semantic_status = payload.get("semantic_quality_status", "VERIFIED")
    if not source_only and semantic_status != "VERIFIED":
        # 逐帧检查没做成（视觉模型没返回结果，UNAVAILABLE）是瞬时故障：按阶段重试
        # 重新抽帧并重新检查，最多 MAX_STAGE_RETRIES 次；检查器没配置
        # （NOT_REQUESTED）是配置问题，重试也不会变好，直接转手动。
        return _failed(
            "FIRST_FRAME_ALIGNMENT_REQUIRED",
            "开场画面未完成逐帧检查，请在原项目核对人数和清晰度。",
            retryable=semantic_status == "UNAVAILABLE",
        )
    start, end = opening.get("start_time"), opening.get("end_time")
    candidates = payload.get("candidates")
    valid = []
    if (
        isinstance(candidates, list)
        and isinstance(start, int | float)
        and isinstance(end, int | float)
    ):
        for candidate in candidates:
            if not isinstance(candidate, dict) or not isinstance(candidate.get("asset_id"), str):
                continue
            timestamp = candidate.get("timestamp_seconds")
            if (
                isinstance(timestamp, bool)
                or not isinstance(timestamp, int | float)
                or not start <= timestamp < end
            ):
                continue
            if opening_frame_requires_alignment(timestamp):
                continue
            assessment = candidate.get("semantic_assessment")
            if not isinstance(assessment, dict) and not source_only:
                continue
            # 分镜人数是整段镜头的统计，开场这一帧常有人还没入镜或已经离场（2026-12
            # 生产的对齐失败样本里，开场帧人数比分镜少、比分镜多的都有）。要换人的视频
            # 只要求画面清晰且确实有人，生成首帧时再按选中这一帧的实测人数核对。
            # 全片确认无人的视频沿用原开场、不付费换人，不在此列：画面里检出人说明
            # 分镜漏了人，仍按分镜人数拦下供核对。
            if isinstance(assessment, dict) and (
                type(assessment.get("person_count")) is not int
                or assessment.get("motion_blur_detected") is not False
                or (
                    assessment["person_count"] != count
                    if source_only
                    else assessment["person_count"] < 1
                )
            ):
                continue
            valid.append(candidate)
    if not valid and not source_only and not isinstance(fallback_task_id, str):
        # 开场 0.25 秒内没有清晰且有人的画面（有时是开头镜头晃动、人物稍晚入镜）：
        # 往后到 0.9 秒补抽一次再判。第一镜头在补抽的最早一帧（0.3 秒）之前就
        # 结束时没有可补抽的区间，不白抽一次、白检一次。
        # 补抽这一轮仍按清晰度优先而不是取最早：能过首帧质检比少零点几秒的偏移
        # 更要紧，不过质检的代价是白付一次出图。
        if (
            isinstance(end, int | float)
            and not isinstance(end, bool)
            and end > REPLICA_OPENING_FALLBACK_TIMESTAMPS[0]
        ):
            task = enqueue_source_frame_task(
                conn,
                actor=actor,
                project_id=lease.project_id,
                asset_id=source_asset_id,
                timestamps_seconds=REPLICA_OPENING_FALLBACK_TIMESTAMPS,
                # 与首次抽取分开记键：崩溃后重放找回同一次补抽，阶段级重试换新键重抽。
                idempotency_key=rp.stage_operation_key(
                    lease.id, f"{rp.STAGE_FIRST_FRAME}:source:fallback", lease.stage_retry_no
                ),
            )
            first_frame["sourceFrameFallbackTaskId"] = str(task["id"])
            _save_stage_detail(conn, lease.id, detail)
            return WAITING
    if not valid:
        if source_only:
            return _failed(
                "FIRST_FRAME_ALIGNMENT_REQUIRED",
                "没有与第一镜头一致的开场帧，请在原项目重选源画面。",
            )
        return _failed(
            "FIRST_FRAME_ALIGNMENT_REQUIRED",
            f"开场 {OPENING_FRAME_TOLERANCE_SECONDS:g} 秒内没有画面清晰且有人的源画面，"
            "请在原项目重选。",
        )
    selected = (
        min(valid, key=lambda candidate: candidate["timestamp_seconds"])
        if source_only
        else max(valid, key=_opening_frame_rank)
    )
    opening_asset_id = str(selected["asset_id"])
    selection = confirm_source_frame(
        conn,
        project_id=lease.project_id,
        source_frame_asset_id=opening_asset_id,
        actor=actor,
    )
    first_frame["sourceFrameSelectionVersionId"] = str(selection["id"])
    first_frame["sourceFrameAssetId"] = opening_asset_id
    first_frame["sourceFrameTimeSeconds"] = selected["timestamp_seconds"]
    first_frame["openingShot"] = {
        key: opening[key] for key in ("scene", "subject", "action") if key in opening
    }
    selected_assessment = selected.get("semantic_assessment")
    first_frame["expectedPersonCount"] = (
        selected_assessment["person_count"] if isinstance(selected_assessment, dict) else count
    )
    if source_only:
        candidates_version = insert_version(
            conn,
            project_id=lease.project_id,
            asset_id=opening_asset_id,
            kind="first_frame_candidates",
            created_by_user_id=actor.id,
            commit=False,
            payload={
                "reconstruction_mode": SOURCE_OPENING_RECONSTRUCTION_MODE,
                "source_frame_selection_version_id": str(selection["id"]),
                "source_frame_asset_id": opening_asset_id,
                "project_appearance": {"shot_card_version_id": shot_version},
                "candidates": [{"asset_id": opening_asset_id}],
            },
        )
        reused = insert_version(
            conn,
            project_id=lease.project_id,
            asset_id=opening_asset_id,
            kind="first_frame_selection",
            created_by_user_id=actor.id,
            commit=False,
            payload={
                "first_frame_candidates_version_id": str(candidates_version["id"]),
                "first_frame_asset_id": opening_asset_id,
                "review_mode": "SOURCE_OPENING",
            },
        )
        first_frame.update(
            {
                "firstFrameSelectionVersionId": str(reused["id"]),
                "firstFrameAssetId": opening_asset_id,
                "preservedOpening": True,
            }
        )
        _save_stage_detail(conn, lease.id, detail)
        rp.advance_status(conn, lease, rp.STATUS_COMPOSING)
        return ADVANCED
    first_frame["substage"] = "candidates"
    _save_stage_detail(conn, lease.id, detail)
    # 同一轮继续入队候选（省一次领取往返）。
    return _first_frame_candidates(conn, lease, row, detail, first_frame)


def _first_frame_candidates(
    conn: BusinessConnection,
    lease: rp.ReplicaPipelineLease,
    row: BusinessRow,
    detail: dict[str, object],
    first_frame: dict[str, object],
) -> StageResult:
    """生图完成后按质检证据选图，或等待用户确认同一批候选。"""
    actor = _pipeline_actor(conn, lease.owner_user_id)
    selection_id = first_frame.get("sourceFrameSelectionVersionId")
    if not isinstance(selection_id, str) or not selection_id:
        return _failed("FIRST_FRAME_NO_SELECTION", "缺少源帧选定。")
    task_id = first_frame.get("candidateTaskId")
    if not isinstance(task_id, str) or not task_id:
        return _enqueue_first_frame_candidate(conn, lease, detail, first_frame, actor=actor)
    observed = _sub_task_status(conn, "first_frame_tasks", task_id)
    if observed is None:
        return _failed("FIRST_FRAME_TASK_MISSING", "首帧任务不存在。")
    status, task = observed
    authorized = has_total_authorization(detail)
    if status == "SUBMISSION_UNCERTAIN" and authorized:
        # 只观察原任务；核对已有回执后仍沿用这一次总价授权，不新建候选。
        if isinstance(first_frame.get("review"), dict) and not rp.first_frame_wait_is_temporary(
            first_frame
        ):
            # 升级前（观察期满直接转人工、不带来源的版本）留下的等待：任务还在待核对的
            # 等待只可能是观察超时写下的——真正的转人工，任务早已终态。首轮轮询补上临时
            # 来源与起点，之后按临时等待处理；否则管理员恢复核对后会被下面的短路当成
            # 「已转人工」，新终态永远不裁决（评审 R4-05）。
            first_frame["reviewReason"] = rp.FIRST_FRAME_REVIEW_REASON_UNCERTAIN_TIMEOUT
            _mark_first_frame_review_since(first_frame)
            _save_stage_detail(conn, lease.id, detail)
        return _observe_uncertain_first_frame(
            conn, lease, detail, first_frame, task_id=str(task_id)
        )
    if authorized and _first_frame_wait_is_expired(first_frame):
        # 观察超时写下的等待是临时的：首帧任务已被管理员核对恢复（重新在途，或有了
        # 新的终态）。不清掉的话新终态会被下面的短路当成「已消费」拦住——恢复后即使
        # 候选通过质检也不会自动确认，可重试的失败也走不了正常裁决（评审 R2-01）；
        # 等待起点也要一起清，之后若真的转人工，从客户可操作的时刻重新起算（R2-04）。
        # 起点留到本轮裁决结束（uncertainWaitResolvedSince）：客户在等待期间做过的人工
        # 确认要先采纳；付费任务恢复后若已无重试机会，带着已有候选转人工，而不是让
        # 整条复刻失败（评审 R3-01 / R3-02）。
        first_frame.pop("review", None)
        first_frame.pop("reviewReason", None)
        first_frame.pop(_SELECTION_NOT_BEFORE, None)
        first_frame["uncertainWaitResolvedSince"] = first_frame.pop("reviewSince", None)
        # 临时等待期间任务若再次进入待核对，第二轮观察的起点随本轮一起结束。
        first_frame.pop("uncertainSince", None)
        first_frame.pop("uncertainTaskId", None)
        _save_stage_detail(conn, lease.id, detail)
    elif (
        authorized
        and not isinstance(first_frame.get("review"), dict)
        and first_frame.get("uncertainTaskId") == task_id
        and isinstance(first_frame.get("uncertainSince"), str)
    ):
        # 观察窗口内就被管理员核对恢复（没等到观察期满，所以没有临时等待）：这一轮裁决
        # 同样接在待核对之后，起点取进入待核对的时刻——客户在这期间做过的人工确认要
        # 先采纳，付费任务没有重试机会时带着已有候选转人工（评审 R3-01 / R3-02）。
        first_frame["uncertainWaitResolvedSince"] = first_frame.pop("uncertainSince")
        first_frame.pop("uncertainTaskId", None)
        _save_stage_detail(conn, lease.id, detail)
    if status in {"PENDING", "RUNNING"}:
        return WAITING
    if authorized and isinstance(first_frame.get("review"), dict):
        # 已经带着候选转人工选图（预算用尽 / 结构性早停 / 平台承担那张没出图）：
        # 之后每轮轮询只等客户确认，不再重跑裁决——重跑会把同一张候选的终态
        # 再消费一次（结构性否决计数逐轮累加），存量任务还可能因为缺新标记而
        # 重新入队（评审 F02）。
        return _request_authorized_first_frame_choice(conn, lease, detail, first_frame)
    if authorized and first_frame.get("reviewRequired") is True:
        # 首帧曾因输入变化失效：旧候选不能再被自动选中，只认客户用当前输入
        # 做出的有效确认。
        return _request_authorized_first_frame_choice(conn, lease, detail, first_frame)
    if authorized:
        return _decide_authorized_first_frame(
            conn, lease, detail, first_frame, status=status, task=task, actor=actor
        )
    if status != "SUCCEEDED":
        return _failed(
            str(task["error_code"] or "FIRST_FRAME_FAILED"),
            str(task["error_message_redacted"] or "首帧生成失败。"),
            retryable=bool(task["retryable"]),
        )
    candidates_version_id = task["result_version_id"]
    if not candidates_version_id:
        return _failed("FIRST_FRAME_NO_RESULT", "首帧候选缺失。")
    payload = _version_payload(conn, str(candidates_version_id))
    if payload is None:
        return _failed("FIRST_FRAME_NO_RESULT", "首帧候选版本不存在。")
    expected_person_count = _expected_first_frame_person_count(conn, detail, first_frame)
    chosen_asset_id, quality_available = _choose_first_frame_candidate(
        payload.get("candidates"), expected_person_count, require_multi_person_evidence=False
    )
    first_frame["qualityAvailable"] = quality_available
    if quality_available and chosen_asset_id is None:
        return _failed("FIRST_FRAME_QUALITY_REJECTED", "首帧候选未通过质检，请在原项目查看。")
    if chosen_asset_id is not None:
        selection = confirm_first_frame(
            conn,
            project_id=lease.project_id,
            first_frame_asset_id=chosen_asset_id,
            actor=actor,
            first_frame_candidates_version_id=str(candidates_version_id),
            review_mode="AUTO_PIPELINE",
        )
        return _advance_with_first_frame_selection(
            conn, lease, detail, first_frame, selection=selection, asset_id=chosen_asset_id
        )
    return _request_human_first_frame(
        conn,
        lease,
        detail,
        first_frame,
        candidates_version_id=str(candidates_version_id),
        payload=payload,
    )


def _observe_uncertain_first_frame(
    conn: BusinessConnection,
    lease: rp.ReplicaPipelineLease,
    detail: dict[str, object],
    first_frame: dict[str, object],
    *,
    task_id: str,
) -> StageResult:
    """首帧任务停在待核对：限期观察，超时后转人工选图或明确失败。

    待核对的任务只能由管理员核对收口，流水线等不到它就会一直空转，还占着
    客户的在途名额（2026-12 生产上两条复刻任务各空转了一到三天）。
    """
    since = first_frame.get("uncertainSince")
    started: datetime | None = None
    # 观察窗口只对同一条任务计时：任务号换了（重试后入队了新的一张）重新起算。
    if isinstance(since, str) and since and first_frame.get("uncertainTaskId") == task_id:
        try:
            started = datetime.fromisoformat(since)
        except ValueError:
            started = None
    if started is None:
        first_frame["uncertainSince"] = datetime.now(UTC).isoformat()
        first_frame["uncertainTaskId"] = task_id
        _save_stage_detail(conn, lease.id, detail)
        return WAITING
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    if (datetime.now(UTC) - started).total_seconds() < FIRST_FRAME_UNCERTAIN_GRACE_SECONDS:
        return WAITING
    first_frame.pop("uncertainSince", None)
    first_frame.pop("uncertainTaskId", None)
    _save_stage_detail(conn, lease.id, detail)
    # 等待期满：客户做过仍然有效的人工确认就直接采纳并推进——先于「流水线自己有没有
    # 出过候选」判断（评审 R5-02）。首张候选就进待核对时客户也可能在原项目另外生成并
    # 确认了首帧，此前要先有流水线候选才会去看确认，否则直接判整条复刻失败。
    # 客户明明选了图，不该再等管理员核对、更不该失败（决策 13，评审 R4-02）。
    selection = _current_human_first_frame_selection(conn, lease, detail)
    if selection is not None:
        return _advance_with_first_frame_selection(
            conn,
            lease,
            detail,
            first_frame,
            selection=selection,
            asset_id=str(selection["asset_id"]),
        )
    # 没有确认：之前已有候选就让客户从现有候选里选，一张都没有只能明确失败。临时
    # 等待期间再做的确认，下一次观察期满同样在这里采纳——临时等待只是不提醒客户去
    # 选，不是不认客户的选择。
    if isinstance(first_frame.get("candidatesVersionId"), str):
        return _ask_human_to_choose_first_frame(
            conn, lease, detail, first_frame, uncertain_timeout=True
        )
    return _failed(
        "FIRST_FRAME_SUBMISSION_UNCERTAIN",
        "首帧生成中断且结果待核对，已停止自动推进。可以重新发起；"
        "中断的这一张由平台核对后按实际结果结算。",
        retryable=False,
    )


def _enqueue_first_frame_candidate(
    conn: BusinessConnection,
    lease: rp.ReplicaPipelineLease,
    detail: dict[str, object],
    first_frame: dict[str, object],
    *,
    actor: CurrentUser,
    issue_codes: list[str] | None = None,
    reuse_guidance: bool = False,
) -> StageResult:
    """入队下一张首帧候选。

    总价授权链路逐张入队（首张通过即停）；付费预算内全部未通过后，平台承担
    再生成一轮（不向客户预占）。存量二次确认链路沿用一次三张。

    ``issue_codes`` 是上一张候选的质检问题：传入时本次出图附带对应的修正要求。
    它走 ``retry_guidance`` 通道——进请求哈希（同一条要求的重试仍能命中失败前驱
    留下的可恢复候选），但不进候选池绑定：候选池按「同一组输入」结转上一批候选，
    修正要求若并进用户提示词，带上它的第二张会与第一张断开结转，转人工时客户
    只能在最新一张里选（评审 F03）。``reuse_guidance`` 用于同一张的技术性重试：
    原样复用上一次的修正要求，请求哈希不变。本张实际带的要求记在
    ``candidateGuidance``。
    """
    shot_version = detail.get("shotCardVersionId")
    if not isinstance(shot_version, str):
        return _failed("FIRST_FRAME_OPENING_UNVERIFIED", "缺少已确认分镜，请在原项目继续。")
    # 首帧域先插任务再预占。准入被拒时须撤销子任务，避免父任务记录失败后仍有
    # 生图工作出队；逐张入队的每一张都走这条保护。
    conn.execute("SAVEPOINT replica_first_frame_enqueue")
    try:
        # 拆解会用实际媒体时长校正目录估算；新付费首帧前复查，
        # 已有在途候选只观察，不因价目变化重复提交或丢弃产物。
        duration_seconds = _shot_output_duration(conn, detail)
        authorization = load_total_authorization(
            conn,
            detail=detail,
            pipeline_id=lease.id,
            actor_user_id=lease.owner_user_id,
            expected_duration_seconds=duration_seconds,
        )
        if authorization is None and duration_seconds > 15:
            from app.generation import generation_price_quote

            generation_price_quote(
                conn,
                resolution="768P",
                duration_seconds=duration_seconds,
                quantity=1,
                user_id=lease.owner_user_id,
            )
        if "sourceFrameTimeSeconds" not in first_frame:
            raise rp.ReplicaPipelineError(
                409,
                "FIRST_FRAME_ALIGNMENT_REQUIRED",
                "原开场帧未通过对齐检查，请在原项目继续。",
            )
        character_version_id, reference_selection_id = _resolve_character_binding(
            conn, lease, str(first_frame["sourceFrameSelectionVersionId"]), actor=actor
        )
        paid = _candidate_task_counter(first_frame, "paidCandidateTasks")
        free = _candidate_task_counter(first_frame, "freeCandidateTasks")
        authorized = authorization is not None
        compensated = authorized and paid >= FIRST_FRAME_QUANTITY
        # 操作键带尝试序号：逐张入队每张一个键，崩溃后重放找回同一张、不重复付费。
        attempt = f"{rp.STAGE_FIRST_FRAME}:candidates"
        if authorized:
            attempt += f":{paid + free}"
        if reuse_guidance:
            # 技术性失败后的同一张重试：原样复用上一次的修正要求。
            previous_guidance = first_frame.get("candidateGuidance")
            guidance = previous_guidance if isinstance(previous_guidance, str) else None
        elif issue_codes:
            # 此前 quality_retry_prompt 写好了却从未接入，重试全是同一提示词的盲重试。
            guidance = quality_retry_prompt("", issue_codes, paid + free + 1).strip() or None
        else:
            guidance = None
        task = enqueue_first_frame_task(
            conn,
            actor=actor,
            project_id=lease.project_id,
            model=_FIRST_FRAME_MODEL,
            prompt=None,
            quantity=1 if authorized else FIRST_FRAME_QUANTITY,
            character_version_id=character_version_id,
            character_reference_selection_id=reference_selection_id,
            idempotency_key=rp.stage_operation_key(lease.id, attempt, lease.stage_retry_no),
            shot_card_version_id=shot_version,
            pricing_snapshot=(
                None if authorization is None else authorization["firstFrameSnapshot"]
            ),
            pipeline_id=lease.id if authorized else None,
            compensated=compensated,
            retry_guidance=guidance if authorized else None,
        )
    except rp.ReplicaPipelineError as exc:
        conn.execute("ROLLBACK TO SAVEPOINT replica_first_frame_enqueue")
        conn.execute("RELEASE SAVEPOINT replica_first_frame_enqueue")
        # 确定性业务失败转失败出口（不重试、转手动），而不是让异常穿透
        # driver（评审 A-r2#7：穿透就不会 settle_failure，「转手动」不落库）。
        return _failed(exc.code, exc.message, retryable=False)
    except HTTPException as exc:
        conn.execute("ROLLBACK TO SAVEPOINT replica_first_frame_enqueue")
        conn.execute("RELEASE SAVEPOINT replica_first_frame_enqueue")
        # 档位不可用或参考选择过期等域异常不能穿透 driver，
        # 否则失败状态不落库。
        detail_code = exc.detail
        code = "REPLICA_PIPELINE_CHARACTER_STALE"
        message = "生成前置检查未通过，请转手动处理。"
        if isinstance(detail_code, dict) and isinstance(detail_code.get("code"), str):
            code = detail_code["code"]
        if code == "INSUFFICIENT_CREDITS":
            message = "可用积分不足，首帧未生成。请核对账户余额和已结算的拆解费用。"
        elif code == "LONG_DURATION_TIER_DISABLED":
            message = "当前未开放 16–30 秒生成，请转手动处理。"
        return _failed(code, message, retryable=False)
    conn.execute("RELEASE SAVEPOINT replica_first_frame_enqueue")
    previous_task_id = first_frame.get("candidateTaskId")
    if authorized and isinstance(previous_task_id, str) and previous_task_id != str(task["id"]):
        # 被替换的上一张计入 history：确认卡的费用汇总按全部尝试的 source 聚合。
        history = detail.get("history")
        if not isinstance(history, list):
            history = []
            detail["history"] = history
        history.append(previous_task_id)
    first_frame["candidateTaskId"] = str(task["id"])
    first_frame["characterVersionId"] = character_version_id
    first_frame["characterReferenceSelectionId"] = reference_selection_id
    if authorized:
        first_frame["candidateTaskCompensated"] = compensated
        first_frame["paidCandidateTasks"] = paid + (0 if compensated else 1)
        first_frame["freeCandidateTasks"] = free + (1 if compensated else 0)
        first_frame["candidateGuidance"] = guidance
    _save_stage_detail(conn, lease.id, detail)
    # 引用回填（评审 A-r1#9）：失败出口（_failure_exit_status）靠该列
    # 判断未收口候选任务——只存 stage_detail 会让期限失败直接落 FAILED。
    conn.execute(
        "UPDATE replica_pipeline_tasks SET first_frame_task_id = %s WHERE id = %s",
        (str(task["id"]), lease.id),
    )
    return WAITING


def _decide_authorized_first_frame(
    conn: BusinessConnection,
    lease: rp.ReplicaPipelineLease,
    detail: dict[str, object],
    first_frame: dict[str, object],
    *,
    status: str,
    task: BusinessRow,
    actor: CurrentUser,
) -> StageResult:
    """总价授权链路的首帧裁决。

    候选池里首张通过质检者直接确认；可重试的单张失败在付费预算内换下一张
    （失败任务已释放该张预占，不会重复收费）；预算内全部未通过后由平台承担
    再生成一轮；仍不过转人工从候选池选图——「候选未通过质检」不再直接判成
    整条复刻失败（2026-12-04 生产上两位客户即因此全败且被照常扣费）。

    两处止损（2026-12-30）：下一张出图附带上一张的质检修正要求；结构性问题连续
    两张同因即提前转人工；平台承担的那张遇可重试失败（上游回报成功但没有图）
    在额度内补发一张，不再直接转人工。
    """
    paid = _candidate_task_counter(first_frame, "paidCandidateTasks")
    free = _candidate_task_counter(first_frame, "freeCandidateTasks")
    resolved_since = first_frame.pop("uncertainWaitResolvedSince", _UNSET)
    if resolved_since is not _UNSET:
        # 这一轮裁决接在观察超时的临时等待之后（管理员刚恢复核对）。标记只管这一轮：
        # 先落库清掉，之后追加生成的下一张不再按「刚恢复」处理。
        _save_stage_detail(conn, lease.id, detail)
        selection = (
            _human_first_frame_selection_since(conn, lease, detail, str(resolved_since))
            if isinstance(resolved_since, str)
            else None
        )
        if selection is not None:
            # 客户在等待期间已经选了图：先采纳，不再自动改选或追加生成——否则客户明明
            # 选了 A，流水线却自动确认 B 或又入队一张（评审 R3-02）。
            return _advance_with_first_frame_selection(
                conn,
                lease,
                detail,
                first_frame,
                selection=selection,
                asset_id=str(selection["asset_id"]),
            )
    # 接在等待之后的这一轮若转人工，只认等待开始之后的新确认（评审 R5-01）。
    bound = resolved_since if isinstance(resolved_since, str) else None
    if status != "SUCCEEDED":
        if first_frame.get("candidateTaskCompensated") is True:
            if (
                bool(task["retryable"])
                and first_frame.get("compensatedRetried") is not True
                and free < FIRST_FRAME_FREE_REGENERATION_QUANTITY
            ):
                # 这一张没有产出任何候选：平台额度还有余量时补发一次，只补一次。
                # 补发本身要占一张额度，所以额度（含失败的本张）已用满就不再追加，
                # 带着已有候选转人工——否则第三张首次失败会入队第四张，突破 3+3
                # （评审 F01）。
                first_frame["compensatedRetried"] = True
                return _enqueue_first_frame_candidate(
                    conn, lease, detail, first_frame, actor=actor, reuse_guidance=True
                )
            # 平台承担的这一张没出图：不再追加投入，带着已有候选转人工。
            return _ask_human_to_choose_first_frame(
                conn, lease, detail, first_frame, selection_not_before=bound
            )
        if bool(task["retryable"]) and paid < FIRST_FRAME_QUANTITY:
            # 同一张的技术性重试原样复用上一次的修正要求：请求哈希不变，才能命中
            # 失败前驱留下的可恢复候选检查点（评审 F04）。
            return _enqueue_first_frame_candidate(
                conn, lease, detail, first_frame, actor=actor, reuse_guidance=True
            )
        if resolved_since is not _UNSET:
            if isinstance(first_frame.get("candidatesVersionId"), str):
                # 这张付费候选是管理员刚从待核对里恢复出来的，又没有重试机会了：客户已经
                # 等了整个观察窗口，此前也出过候选——带着候选转人工，不让整条复刻失败
                # （评审 R3-01）。从没出过候选的任务照旧失败，结算规则不变。
                return _ask_human_to_choose_first_frame(
                    conn, lease, detail, first_frame, selection_not_before=bound
                )
            # 从没出过候选、又没有重试机会：本该照旧判失败，但客户手里有对当前输入
            # 仍然有效的人工确认（比如在原项目另外生成并确认的）时先采纳——观察期满
            # 那条路同样先看确认（评审 R5-02），管理员早一步核对不该反而让客户失败。
            # 这里的确认不分早晚：没有候选就没有「转人工选图」可等，失败才是替代结局。
            adopted = _current_human_first_frame_selection(conn, lease, detail)
            if adopted is not None:
                return _advance_with_first_frame_selection(
                    conn,
                    lease,
                    detail,
                    first_frame,
                    selection=adopted,
                    asset_id=str(adopted["asset_id"]),
                )
        return _failed(
            str(task["error_code"] or "FIRST_FRAME_FAILED"),
            str(task["error_message_redacted"] or "首帧生成失败。"),
            retryable=False,
        )
    candidates_version_id = task["result_version_id"]
    if not candidates_version_id:
        return _failed("FIRST_FRAME_NO_RESULT", "首帧候选缺失。")
    payload = _version_payload(conn, str(candidates_version_id))
    if payload is None:
        return _failed("FIRST_FRAME_NO_RESULT", "首帧候选版本不存在。")
    expected_person_count = _expected_first_frame_person_count(conn, detail, first_frame)
    if expected_person_count is None or expected_person_count < 1:
        return _failed(
            "FIRST_FRAME_QUALITY_UNAVAILABLE",
            "缺少开场画面的已确认人数，已安全停止自动推进。",
        )
    chosen_asset_id, quality_available = _choose_first_frame_candidate(
        payload.get("candidates"), expected_person_count, require_multi_person_evidence=True
    )
    first_frame["qualityAvailable"] = quality_available
    first_frame["candidatesVersionId"] = str(candidates_version_id)
    if not quality_available:
        return _failed(
            "FIRST_FRAME_QUALITY_UNAVAILABLE",
            "首帧候选缺少可核验的质检证据，已安全停止自动推进。",
        )
    if chosen_asset_id is not None:
        # 连续否决是「这一轮重试」的连击：出图通过即归零，否则任务交付后管理端还
        # 挂着「连续结构性否决 N 张」。人工接受被否候选时保留下来作历史（评审 R2-05）。
        first_frame["structuralRejections"] = 0
        first_frame.pop("lastIssueCodes", None)
        try:
            selection = confirm_first_frame(
                conn,
                project_id=lease.project_id,
                first_frame_asset_id=chosen_asset_id,
                actor=actor,
                first_frame_candidates_version_id=str(candidates_version_id),
                review_mode="AUTO_PIPELINE",
            )
        except HTTPException as exc:
            if not _is_stale_first_frame_error(exc):
                raise
            return _return_to_first_frame_choice(conn, lease, detail, first_frame)
        if not _first_frame_still_confirmed(conn, lease, detail, chosen_asset_id):
            # 候选生成之后输入又变了（客户同时在原项目重选了源画面或人物）：
            # 不能带着已经过期的首帧去合成。
            return _return_to_first_frame_choice(conn, lease, detail, first_frame)
        return _advance_with_first_frame_selection(
            conn, lease, detail, first_frame, selection=selection, asset_id=chosen_asset_id
        )
    issue_codes = _last_candidate_issue_codes(payload.get("candidates"))
    structural = _candidate_task_counter(first_frame, "structuralRejections")
    structural = structural + 1 if _STRUCTURAL_FIRST_FRAME_ISSUES.intersection(issue_codes) else 0
    first_frame["structuralRejections"] = structural
    first_frame["lastIssueCodes"] = issue_codes
    compensated = paid >= FIRST_FRAME_QUANTITY
    budget = FIRST_FRAME_FREE_REGENERATION_QUANTITY if compensated else FIRST_FRAME_QUANTITY
    if (free if compensated else paid) >= budget:
        _save_stage_detail(conn, lease.id, detail)
        return _ask_human_to_choose_first_frame(
            conn, lease, detail, first_frame, selection_not_before=bound
        )
    if structural >= FIRST_FRAME_STRUCTURAL_REJECTION_LIMIT:
        first_frame["autoRetryStopped"] = "STRUCTURAL_QUALITY_FAILURE"
        _save_stage_detail(conn, lease.id, detail)
        return _ask_human_to_choose_first_frame(
            conn, lease, detail, first_frame, selection_not_before=bound
        )
    return _enqueue_first_frame_candidate(
        conn, lease, detail, first_frame, actor=actor, issue_codes=issue_codes
    )


def _last_candidate_issue_codes(candidates: object) -> list[str]:
    """本张候选的质检问题码。候选池按时间结转，最后一张就是刚完成的这张。"""
    if not isinstance(candidates, list) or not candidates:
        return []
    latest = candidates[-1]
    quality = latest.get("quality") if isinstance(latest, dict) else None
    codes = quality.get("issue_codes") if isinstance(quality, dict) else None
    if not isinstance(codes, list):
        return []
    return [str(code) for code in codes if isinstance(code, str) and code]


def _candidate_task_counter(first_frame: dict[str, object], key: str) -> int:
    """首帧尝试计数：缺失或损坏一律按 0（宁可少出图，不多扣费）。"""
    value = first_frame.get(key)
    return value if type(value) is int else 0


def _expected_first_frame_person_count(
    conn: BusinessConnection, detail: dict[str, object], first_frame: dict[str, object]
) -> int | None:
    raw = first_frame.get("expectedPersonCount")
    if type(raw) is int:
        return raw
    shot_version = detail.get("shotCardVersionId")
    shot_payload = _version_payload(conn, shot_version) if isinstance(shot_version, str) else None
    shots = shot_payload.get("shots") if shot_payload else None
    opening = shots[0] if isinstance(shots, list) and shots and isinstance(shots[0], dict) else {}
    raw = opening.get("person_count")
    return raw if type(raw) is int else None


def _choose_first_frame_candidate(
    candidates: object, expected_person_count: int | None, *, require_multi_person_evidence: bool
) -> tuple[str | None, bool]:
    """候选池里首张通过质检者；返回 (asset_id, 池内是否有质检证据)。"""
    chosen_asset_id: str | None = None
    quality_available = False
    if isinstance(candidates, list):
        for value in candidates:
            if not isinstance(value, dict):
                continue
            quality = value.get("quality")
            if quality is None:
                continue
            quality_available = True
            passed = (isinstance(quality, dict) and quality.get("passed") is True) or (
                quality is True
            )
            if (
                passed
                and require_multi_person_evidence
                and expected_person_count is not None
                and expected_person_count > 1
            ):
                inspection = quality.get("inspection") if isinstance(quality, dict) else None
                passed = (
                    isinstance(inspection, dict)
                    and inspection.get("person_count") == expected_person_count
                    and inspection.get("other_people_preserved") is True
                )
            if passed and isinstance(value.get("asset_id"), str):
                chosen_asset_id = cast(str, value["asset_id"])
                break
    return chosen_asset_id, quality_available


def _advance_with_first_frame_selection(
    conn: BusinessConnection,
    lease: rp.ReplicaPipelineLease,
    detail: dict[str, object],
    first_frame: dict[str, object],
    *,
    selection: BusinessRow,
    asset_id: str,
) -> StageResult:
    first_frame.pop("review", None)
    first_frame.pop("reviewSince", None)
    first_frame.pop("reviewReason", None)
    first_frame.pop("reviewRequired", None)
    first_frame.pop("uncertainWaitResolvedSince", None)
    first_frame.pop(_SELECTION_NOT_BEFORE, None)
    first_frame["firstFrameSelectionVersionId"] = str(selection["id"])
    first_frame["firstFrameAssetId"] = asset_id
    _save_stage_detail(conn, lease.id, detail)
    rp.advance_status(conn, lease, rp.STATUS_COMPOSING)
    return ADVANCED


# 首帧等待标记的来源：常规裁决（预算用尽 / 结构性早停 / 平台承担那张没出图）写下的
# 等待是终态，之后只等客户；观察超时写下的等待是临时的，首帧任务被核对恢复后作废。
# 取值与判定放在 replica_pipeline：客户摘要、消息中心与告警要用同一口径把临时等待
# 排除在「轮到客户操作」之外（评审 R3-02）。
_REVIEW_REASON_UNCERTAIN_TIMEOUT = rp.FIRST_FRAME_REVIEW_REASON_UNCERTAIN_TIMEOUT

# 区分「没有这个标记」与「标记的值是空」：临时等待的起点可能缺省（旧数据），但只要
# 这一轮是接在临时等待之后，裁决就要按「刚恢复」处理。
_UNSET = object()


def _first_frame_wait_is_expired(first_frame: dict[str, object]) -> bool:
    """观察超时写下的临时等待，是否已因首帧任务离开待核对而作废。"""
    return isinstance(first_frame.get("review"), dict) and rp.first_frame_wait_is_temporary(
        first_frame
    )


def _utc_moment(value: object) -> datetime | None:
    """库里的时刻 → 带时区的 datetime：``versions.created_at`` 这类列是文本型的 UTC 字面量，
    读出来是字符串；拿不到或解析不了返回 None。"""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _human_first_frame_selection_since(
    conn: BusinessConnection, lease: rp.ReplicaPipelineLease, detail: dict[str, object], since: str
) -> BusinessRow | None:
    """客户在 ``since`` 之后做出的、对当前输入仍然有效的人工确认；没有则返回 None。

    只认等待开始之后的确认：更早的人工确认（比如上一段等待里选的、后来输入变了）
    按既有裁决处理，不借这次恢复翻出来。
    """
    return _selection_made_since(_current_human_first_frame_selection(conn, lease, detail), since)


def _selection_made_since(selection: BusinessRow | None, since: object) -> BusinessRow | None:
    """``selection`` 是否在 ``since`` 之后做出；不是（或时刻读不出来）返回 None。

    确认时间是数据库写的文本（评审 R4-01：``versions.created_at`` 是 text 列，只认
    datetime 会让真实库里的确认永远不被采纳）。
    """
    if selection is None:
        return None
    started = _utc_moment(since)
    if started is None:
        return None
    try:
        created = _utc_moment(selection["created_at"])
    except (IndexError, KeyError):
        return None
    if created is None:
        return None
    return selection if created >= started else None


# 接在临时等待 / 待核对之后转来的人工等待，只认这段等待开始之后做出的确认（评审
# R5-01）：恢复裁决已经排除了等待之前的旧确认，转人工那一步不能又把它采纳回来。
# 与 review 同生命周期：等待结束（采纳、回到选图、重置）一起清掉。
_SELECTION_NOT_BEFORE = "selectionNotBefore"


def _ask_human_to_choose_first_frame(
    conn: BusinessConnection,
    lease: rp.ReplicaPipelineLease,
    detail: dict[str, object],
    first_frame: dict[str, object],
    *,
    uncertain_timeout: bool = False,
    selection_not_before: str | None = None,
) -> StageResult:
    """转人工选图。``selection_not_before`` 见 ``_request_authorized_first_frame_choice``。"""
    reason = _REVIEW_REASON_UNCERTAIN_TIMEOUT if uncertain_timeout else None
    if first_frame.get("reviewReason") != reason:
        # 常规裁决转人工时不带来源：此前若留过观察超时的临时来源，一并清掉，
        # 否则下一次核对恢复会把这次真正的等待也当成临时的清掉。
        if reason is None:
            first_frame.pop("reviewReason", None)
        else:
            first_frame["reviewReason"] = reason
        _save_stage_detail(conn, lease.id, detail)
    if has_total_authorization(detail):
        # 授权链路按「当前仍然有效的候选 + 客户最新的有效确认」判定，不依赖流水线
        # 自己那一张任务的产物版本。
        return _request_authorized_first_frame_choice(
            conn, lease, detail, first_frame, selection_not_before=selection_not_before
        )
    candidates_version_id = first_frame.get("candidatesVersionId")
    payload = (
        _version_payload(conn, str(candidates_version_id))
        if isinstance(candidates_version_id, str) and candidates_version_id
        else None
    )
    if payload is None:
        return _failed("FIRST_FRAME_NO_RESULT", "首帧候选缺失，请在原项目查看。")
    return _request_human_first_frame(
        conn,
        lease,
        detail,
        first_frame,
        candidates_version_id=str(candidates_version_id),
        payload=payload,
    )


# 「已确认的首帧不再有效」的错误码：输入（源画面、人物、拆解）变了，确认记录还在，
# 但不能再拿它去合成。其余首帧错误（越权、素材不存在等）是确定性失败，照旧走失败出口。
_STALE_FIRST_FRAME_CODES = frozenset(
    {
        "FIRST_FRAME_CANDIDATES_STALE",
        "FIRST_FRAME_CONFIRMATION_REQUIRED",
        "FIRST_FRAME_PROJECT_APPEARANCE_STALE",
    }
)


def _is_stale_first_frame_error(exc: HTTPException) -> bool:
    return isinstance(exc.detail, dict) and exc.detail.get("code") in _STALE_FIRST_FRAME_CODES


def _matches_pipeline_scene(
    lease: rp.ReplicaPipelineLease, detail: dict[str, object], payload: object
) -> bool:
    if detail.get("sceneLookRequired") is not True:
        return True
    return (
        isinstance(payload, dict)
        and bool(lease.character_version_id)
        and payload.get("character_version_id") == lease.character_version_id
    )


def _first_frame_still_confirmed(
    conn: BusinessConnection,
    lease: rp.ReplicaPipelineLease,
    detail: dict[str, object],
    asset_id: str,
) -> bool:
    """与合成、生成用的是同一道校验：这里通过，合成阶段就不会再因首帧失效而失败。"""
    try:
        sources = confirmed_first_frame_sources(
            conn, project_id=lease.project_id, first_frame_asset_id=asset_id
        )
    except HTTPException:
        return False
    return _matches_pipeline_scene(lease, detail, sources)


def _return_to_first_frame_choice(
    conn: BusinessConnection,
    lease: rp.ReplicaPipelineLease,
    detail: dict[str, object],
    first_frame: dict[str, object],
) -> StageResult:
    """首帧失效：回到首帧阶段等客户用当前输入重新选定，而不是把整条复刻判失败。

    2026-12 生产上三条复刻都败在这里：客户在卡片上选了图，流水线要等到下一轮
    退避轮询才处理；客户以为没反应，进原项目重选了人物或源画面，刚选的首帧随即
    失效，下一轮轮询直接判「需要重新确认」。三位客户随后都在原项目里手动把首帧
    做好并确认了，但一键流程已经失败。回到等待选择后，客户在卡片或原项目任一处
    做出的有效确认都会被采纳。
    """
    first_frame["reviewRequired"] = True
    # 回到等待选择 = 新的一段等待：上一段选图时清掉的等待标记不能带进来，
    # 否则消息中心会把新的提醒当成已读、超时告警会按上一段的起点误报。
    first_frame.pop("review", None)
    first_frame.pop("reviewSince", None)
    first_frame.pop("reviewReason", None)
    first_frame.pop(_SELECTION_NOT_BEFORE, None)
    first_frame.pop("firstFrameAssetId", None)
    first_frame.pop("firstFrameSelectionVersionId", None)
    first_frame["substage"] = "candidates"
    _save_stage_detail(conn, lease.id, detail)
    if lease.status != rp.STATUS_COMPOSING:
        # 本来就在首帧阶段（自动选中的候选确认后才发现失效）：不用迁移，
        # 同一轮直接进「等客户选择」。
        return _request_authorized_first_frame_choice(conn, lease, detail, first_frame)
    rp.advance_status(conn, lease, rp.STATUS_FIRST_FRAMING)
    return ADVANCED


def _current_human_first_frame_selection(
    conn: BusinessConnection, lease: rp.ReplicaPipelineLease, detail: dict[str, object]
) -> BusinessRow | None:
    """客户最新的一条人工确认，且它对当前输入仍然有效；否则返回 None。

    只认人工确认（AUTO_PIPELINE 的自动选定不算），且必须由确认人本人作出——
    与生成门禁对「人工复核」的口径一致。是否仍然有效交给合成前同一道校验。
    """
    selection = latest_version(conn, lease.project_id, "first_frame_selection")
    if selection is None:
        return None
    try:
        payload = json.loads(str(selection["payload_json"]))
    except (TypeError, ValueError):
        return None
    asset_id = str(selection["asset_id"]) if selection["asset_id"] else None
    if not (
        isinstance(payload, dict)
        and payload.get("review_mode") == "HUMAN_CONFIRMATION"
        and selection["created_by_user_id"]
        and payload.get("reviewed_by_user_id") == selection["created_by_user_id"]
        and asset_id
        and payload.get("first_frame_asset_id") == asset_id
    ):
        return None
    if not _first_frame_still_confirmed(conn, lease, detail, asset_id):
        return None
    return selection


def _current_first_frame_pool(
    conn: BusinessConnection, lease: rp.ReplicaPipelineLease, detail: dict[str, object]
) -> tuple[str, list[str]] | None:
    """当前输入下仍然有效的候选池（最新候选版本）；输入已变、暂无有效候选时返回 None。"""
    try:
        version = current_first_frame_candidates(conn, project_id=lease.project_id)
    except HTTPException:
        return None
    try:
        payload = json.loads(str(version["payload_json"]))
    except (TypeError, ValueError):
        return None
    if not _matches_pipeline_scene(lease, detail, payload):
        return None
    candidates = payload.get("candidates") if isinstance(payload, dict) else None
    asset_ids = (
        [
            str(candidate["asset_id"])
            for candidate in candidates
            if isinstance(candidate, dict) and isinstance(candidate.get("asset_id"), str)
        ]
        if isinstance(candidates, list)
        else []
    )
    if not asset_ids:
        return None
    return str(version["id"]), asset_ids


def _request_authorized_first_frame_choice(
    conn: BusinessConnection,
    lease: rp.ReplicaPipelineLease,
    detail: dict[str, object],
    first_frame: dict[str, object],
    *,
    selection_not_before: str | None = None,
) -> StageResult:
    """授权链路等客户选图：只认客户用当前输入做出、且仍然有效的确认。

    客户可能在复刻卡片上选，也可能进原项目重做首帧后在那里确认——两处写入的是
    同一条确认记录，所以不看确认落在哪个候选版本上，只看它是否仍然有效。上一批
    候选随输入变化失效时，卡片自动换成客户最新的一批；暂时没有可用候选时提示去
    原项目重新生成。

    ``selection_not_before``：这一段等待接在临时等待 / 待核对之后（管理员刚恢复
    核对）时传入等待起点。恢复裁决只采纳等待开始之后的确认，等待之前的旧确认按
    既有裁决处理；转人工是既有裁决的一种，不能在这里又把刚排除的旧确认采纳回来
    ——否则「带着候选转人工并重新登记等待起点」根本不会发生，流水线直接推进合成
    （评审 R5-01）。起点随等待记下来（``selectionNotBefore``），之后每一轮轮询都按
    它排除，直到客户在等待开始之后重新选。普通裁决转人工不传，行为不变。
    """
    bound_changed = False
    if (
        isinstance(selection_not_before, str)
        and first_frame.get(_SELECTION_NOT_BEFORE) != selection_not_before
    ):
        first_frame[_SELECTION_NOT_BEFORE] = selection_not_before
        bound_changed = True
    selection = _current_human_first_frame_selection(conn, lease, detail)
    if selection is not None and isinstance(first_frame.get(_SELECTION_NOT_BEFORE), str):
        selection = _selection_made_since(selection, first_frame[_SELECTION_NOT_BEFORE])
    if selection is not None:
        return _advance_with_first_frame_selection(
            conn,
            lease,
            detail,
            first_frame,
            selection=selection,
            asset_id=str(selection["asset_id"]),
        )
    previous = first_frame.get("review")
    previous_version = (
        str(previous.get("candidatesVersionId"))
        if isinstance(previous, dict) and previous.get("candidatesVersionId")
        else None
    )
    pool = _current_first_frame_pool(conn, lease, detail)
    review: dict[str, object]
    if pool is None:
        # 上一批候选随输入变化整体失效，客户还没做出新的：卡片只保留去原项目的入口。
        review = {
            "candidatesVersionId": previous_version
            or str(first_frame.get("candidatesVersionId") or ""),
            "assetIds": [],
            "inputsChanged": True,
        }
    else:
        # 有可选候选就能选，「输入变化」只在没有候选时才提。此前还按「池里一张旧
        # 候选都没有」标记并一直沿用：客户在原项目重新生成出有效候选后，卡片仍
        # 提示「请重新生成」、却同时摆出可选的新候选，详情与消息中心的口径也对
        # 不上（评审 R2-06）。
        version_id, asset_ids = pool
        review = {"candidatesVersionId": version_id, "assetIds": asset_ids}
    changed = first_frame.get("review") != review
    if changed:
        first_frame["review"] = review
    changed = _mark_first_frame_review_since(first_frame) or changed or bound_changed
    if changed:
        _save_stage_detail(conn, lease.id, detail)
    return WAITING


def _mark_first_frame_review_since(first_frame: dict[str, object]) -> bool:
    """登记等待客户选图的起点；返回是否有写入。

    只在第一次登记（或旧数据缺省）时写：消息中心的已读判定与「等待选图超时」告警
    都以它为准——updated_at 会被 30 秒一次的轮询不断刷新，拿它当起点会让已读的
    提醒反复变回未读、超时告警永远不会触发。随 review 标记一起清除。
    """
    if isinstance(first_frame.get("reviewSince"), str):
        return False
    first_frame["reviewSince"] = datetime.now(UTC).isoformat()
    return True


def _request_human_first_frame(
    conn: BusinessConnection,
    lease: rp.ReplicaPipelineLease,
    detail: dict[str, object],
    first_frame: dict[str, object],
    *,
    candidates_version_id: str,
    payload: dict[str, object],
) -> StageResult:
    """登记待人工选图并等待；用户已对这批候选完成选定则直接推进。"""
    candidates = payload.get("candidates")
    asset_ids = (
        [
            candidate["asset_id"]
            for candidate in candidates
            if isinstance(candidate, dict) and isinstance(candidate.get("asset_id"), str)
        ]
        if isinstance(candidates, list)
        else []
    )
    if not asset_ids:
        return _failed("FIRST_FRAME_NO_RESULT", "首帧候选为空，请在原项目查看。")
    user_selection = latest_version(conn, lease.project_id, "first_frame_selection")
    selected = json.loads(str(user_selection["payload_json"])) if user_selection is not None else {}
    if (
        user_selection is None
        or not isinstance(selected, dict)
        or selected.get("review_mode") != "HUMAN_CONFIRMATION"
        or selected.get("first_frame_candidates_version_id") != candidates_version_id
        or selected.get("first_frame_asset_id") not in asset_ids
    ):
        review = {"candidatesVersionId": candidates_version_id, "assetIds": asset_ids}
        changed = first_frame.get("review") != review
        if changed:
            first_frame["review"] = review
            first_frame.setdefault("sourceFrameAssetId", payload.get("source_frame_asset_id"))
        changed = _mark_first_frame_review_since(first_frame) or changed
        if changed:
            _save_stage_detail(conn, lease.id, detail)
        return WAITING
    return _advance_with_first_frame_selection(
        conn,
        lease,
        detail,
        first_frame,
        selection=user_selection,
        asset_id=str(selected["first_frame_asset_id"]),
    )


def _resolve_character_binding(
    conn: BusinessConnection,
    lease: rp.ReplicaPipelineLease,
    source_frame_selection_version_id: str,
    *,
    actor: CurrentUser,
) -> tuple[str | None, str | None]:
    """解析人物绑定：建主角绑定 + 建参考图 selection，再取可供生成的 selection.

    评审 A-r1#2 + A-r2#1：新项目没有 project_main_characters 与参考图选择；
    只读解析必然返回 None 并在真实首帧原语处失败。这里按冻结版本：
    ① choose_project_character_version 建立主角绑定；
    ② current selection 为空时 create_character_reference_selection 建立
       （selected_asset_ids=None 走自动选择）；
    ③ 最终仍无可用 selection → 显式失败转手动（绝不静默降级到无人物生成）。
    """
    if not lease.character_version_id:
        # 发起时未冻结人物（M7 预检保证不会走到这里）：按无人物生成。
        return (None, None)
    try:
        choose_project_character_version(
            conn,
            actor=actor,
            project_id=lease.project_id,
            character_version_id=lease.character_version_id,
        )
    except Exception as exc:  # 建绑失败是确定性失败：不重试、转手动
        raise rp.ReplicaPipelineError(
            409,
            "REPLICA_PIPELINE_CHARACTER_BINDING",
            "人物绑定失败，请转手动处理。",
        ) from exc
    selection = current_character_reference_selection_for_generation(
        conn,
        project_id=lease.project_id,
        source_frame_version_id=source_frame_selection_version_id,
        require_usable_character=False,
    )
    if selection is None:
        try:
            created = create_character_reference_selection(
                conn,
                actor=actor,
                project_id=lease.project_id,
                expected_source_frame_version_id=source_frame_selection_version_id,
                expected_character_version_id=lease.character_version_id,
                selected_asset_ids=None,
            )
        except Exception as exc:
            raise rp.ReplicaPipelineError(
                409,
                "REPLICA_PIPELINE_CHARACTER_BINDING",
                "参考图选择建立失败，请转手动处理。",
            ) from exc
        return (created.character_version_id, created.id)
    if selection.character_version_id != lease.character_version_id:
        raise rp.ReplicaPipelineError(
            409,
            "REPLICA_PIPELINE_CHARACTER_STALE",
            "人物版本已变化，请转手动处理。",
        )
    return (selection.character_version_id, selection.id)


# ------------------------------------------------------------------ COMPOSING


def _stage_compose(
    conn: BusinessConnection, lease: rp.ReplicaPipelineLease, row: BusinessRow
) -> StageResult:
    """提示词编译（确定性本地合成，无计费）→ AWAIT_CONFIRM.

    编译参数固定策略（方案 §3.4）：768P / 画幅跟随原片（adaptive）/
    timeline_policy=preserve / 时长跟随原片（4–30s 门禁内）。编译冲突
    （TIMELINE_CONFIRMATION_REQUIRED / FIRST_FRAME_ALIGNMENT_REQUIRED）
    不自动代答——落失败出口转手动（人工链路本就有对应交互分支）。
    """
    detail = _stage_detail(row)
    script_version_id = detail.get("scriptVersionId")
    shot_card_version_id = detail.get("shotCardVersionId")
    first_frame = cast(dict[str, object], detail.get("firstFrame") or {})
    first_frame_asset_id = first_frame.get("firstFrameAssetId")
    if not isinstance(script_version_id, str):
        script_version_id = str(row["script_version_id"] or "")
    if not isinstance(shot_card_version_id, str) or not isinstance(first_frame_asset_id, str):
        return _failed("COMPOSE_INPUT_MISSING", "编译输入缺失。")
    authorized = has_total_authorization(detail)
    check_scene = detail.get("sceneLookRequired") is True and not first_frame.get(
        "preservedOpening"
    )
    if authorized:
        # 客户可能在选定后进了原项目重选人物或源画面。合成前用与生成相同的校验
        # 确认首帧仍然有效；失效就回到首帧阶段等客户重新选定，而不是判失败。
        try:
            sources = confirmed_first_frame_sources(
                conn, project_id=lease.project_id, first_frame_asset_id=first_frame_asset_id
            )
            if check_scene and not _matches_pipeline_scene(lease, detail, sources):
                return _return_to_first_frame_choice(conn, lease, detail, first_frame)
        except HTTPException as exc:
            if _is_stale_first_frame_error(exc):
                return _return_to_first_frame_choice(conn, lease, detail, first_frame)
            # 其余首帧错误是确定性失败，交给下面的编译统一转成失败出口。
    try:
        duration_seconds = _shot_output_duration(conn, detail)
    except rp.ReplicaPipelineError as exc:
        return _failed(exc.code, exc.message)
    actor = _pipeline_actor(conn, lease.owner_user_id)
    request = PromptCompileRequest(
        script_version_id=script_version_id,
        shot_card_version_id=shot_card_version_id,
        first_frame_asset_id=first_frame_asset_id,
        output_duration_seconds=duration_seconds,
        resolution="768P",
        ratio="adaptive",
        timeline_policy="preserve",
    )
    try:
        prompt_version = compile_prompt_version(
            conn, project_id=lease.project_id, actor=actor, request=request
        )
    except HTTPException as exc:
        code = "COMPILE_FAILED"
        detail_obj = exc.detail
        if isinstance(detail_obj, dict) and isinstance(detail_obj.get("code"), str):
            code = detail_obj["code"]
        if code == "REPLICA_VOICE_CONFLICT":
            return _failed(code, "分镜中混入语音指令，请手动核对动作描述后重新合成。")
        return _failed(code, "提示词编译冲突，请转手动处理。")
    # 合成会重新读取确认记录，需比对实际编译出的版本，避免两次读取间改选了人物。
    if check_scene and not _matches_pipeline_scene(
        lease, detail, json.loads(str(prompt_version["payload_json"]))
    ):
        if authorized:
            return _return_to_first_frame_choice(conn, lease, detail, first_frame)
        return _failed("REPLICA_PIPELINE_CHARACTER_STALE", "首帧场景形象已变化，请转手动处理。")
    detail["scriptVersionId"] = script_version_id
    detail["promptVersionId"] = str(prompt_version["id"])
    detail["outputDurationSeconds"] = duration_seconds
    if authorized:
        try:
            auto_confirm_authorized_pipeline(
                conn,
                lease=lease,
                detail=detail,
                prompt_version_id=str(prompt_version["id"]),
                duration_seconds=duration_seconds,
            )
        except rp.ReplicaPipelineError as exc:
            if exc.code == "REPLICA_PIPELINE_DISABLED":
                raise
            return _failed(exc.code, exc.message)
        except HTTPException as exc:
            code = "REPLICA_AUTHORIZED_GENERATION_FAILED"
            message = "已授权成片任务未能安全入队。"
            if isinstance(exc.detail, dict):
                code = str(exc.detail.get("code") or code)
                message = str(exc.detail.get("message") or message)
            return _failed(code, message)
        return ADVANCED
    _save_stage_detail(conn, lease.id, detail)
    # 进入确认点前冻结授权基准（方案 §4）：档位/时长/名额/金额上限/产物指纹。
    from app.replica_pipeline_confirm import freeze_confirm_quote

    row_after = _load_row(conn, lease)
    try:
        snapshot = freeze_confirm_quote(
            conn,
            row=row_after,
            owner_user_id=lease.owner_user_id,
            duration_seconds=duration_seconds,
        )
    except HTTPException as exc:
        if isinstance(exc.detail, dict) and exc.detail.get("code") == "LONG_DURATION_TIER_DISABLED":
            return _failed("LONG_DURATION_TIER_DISABLED", "当前未开放 16–30 秒生成，请转手动处理。")
        raise
    conn.execute(
        "UPDATE replica_pipeline_tasks SET quote_snapshot = %s, "
        "awaiting_since = now() WHERE id = %s",
        (json.dumps(snapshot, ensure_ascii=False), lease.id),
    )
    rp.advance_status(conn, lease, rp.STATUS_AWAIT_CONFIRM, sub_task_id=str(prompt_version["id"]))
    return ADVANCED


def _enqueue_analysis_again(
    conn: BusinessConnection, lease: rp.ReplicaPipelineLease, row: BusinessRow
) -> StageResult:
    """同状态（ANALYZING）重新入队拆解：素材从 stage_detail 找回."""
    detail = _stage_detail(row)
    asset_id = detail.get("sourceAssetId")
    if not isinstance(asset_id, str) or not asset_id:
        return _failed("ANALYZE_NO_ASSET", "缺少导入素材，无法重新拆解。")
    return _enqueue_source_analysis(conn, lease, row, asset_id, advance=False)


def drive_pipeline_once(conn: BusinessConnection, lease: rp.ReplicaPipelineLease) -> str:
    """worker 侧一次驱动：统一处理阶段结果与租约释放。

    - waiting → set_next_poll（退避，等待期不占执行槽）；
    - review → 待核对并退避，不得按失败结清或重新生成；
    - failed → 业务重试预算内：原子递增 stage_retry_no、清理本阶段子任务引用、
      下一轮同状态重新入队（操作键换新键，首帧域不会重放失败终态）；
      预算耗尽 → settle_failure（DRAINING/终态由 _failure_exit_status 裁决）。
    - advanced → 状态机已迁移并释放租约。
    """
    row = _load_row(conn, lease)
    status = str(row["status"])
    # 总开关关闭：挂起父编排、不产生任何新付费子任务（方案 §6）。已入队子
    # 任务的供应商调用点 fencing 属 M6b 迭代（如实登记，不在此声称已覆盖）。
    if not rp.pipeline_enabled(conn):
        rp.mark_suspended(conn, lease.id)
        rp.release_lease(conn, lease)
        return "suspended"
    # 执行新阶段前检查有效运行时长，避免过期任务继续产生预处理费用。
    if rp.check_deadlines(conn, row, now=datetime.now(UTC)):
        rp.settle_failure(
            conn,
            lease,
            code="REPLICA_PIPELINE_EXECUTION_EXPIRED",
            message="任务执行已超时，请重新发起。",
        )
        return "failed"
    result = run_pipeline_stage(conn, lease)
    if result.kind == "review":
        rp.defer_generation_review(conn, lease, code=result.failure_code)
        return "waiting"
    if result.kind == "waiting":
        rp.set_next_poll(conn, lease, observed_poll_at=row["next_poll_at"])
        return "waiting"
    if result.kind == "advanced":
        return "advanced"
    retry_no = int(row["stage_retry_no"] or 0)
    clear_columns = _STAGE_CLEAR_COLUMNS.get(status, ())
    current_detail = _stage_detail(row)
    first_frame_detail = current_detail.get("firstFrame")
    has_paid_first_frame_attempt = row["first_frame_task_id"] is not None or (
        isinstance(first_frame_detail, dict)
        and isinstance(first_frame_detail.get("candidateTaskId"), str)
    )
    # 总价授权后首帧已发起过付费尝试就不再走阶段级重试：那会再入队一批并重复
    # 收费（单张替换由首帧阶段自己的预算逻辑处理）。拆解不在此列：失败的拆解
    # 任务已释放预占，按同一份冻结授权重跑只会在成功时结算一次（生产上拆解服务
    # 商瞬断曾让整条一键复刻直接失败）。
    authorized_paid_retry = has_total_authorization(current_detail) and (
        status == rp.STATUS_FIRST_FRAMING and has_paid_first_frame_attempt
    )
    if result.retryable and retry_no < rp.MAX_STAGE_RETRIES and not authorized_paid_retry:
        import json as _json

        sets = ["stage_retry_no = %s", "updated_at = now()"]
        params: list[object] = [retry_no + 1]
        # stage_detail 只允许在一条 UPDATE 里赋值一次（评审 M8-r3#2：同列重复
        # 赋值 PG 拒绝）——先拼一个复合 jsonb 表达式，最后统一追加。
        detail_expr: str | None = None
        detail_params: list[object] = []
        # 清引用前把旧子任务 id 记入 stage_detail.history（评审 M8-r2#4）：
        # 确认卡的费用汇总按全部尝试的 source 聚合，丢失旧 id 会漏计已结算费用。
        # 首次重试没有 history 键——必须 COALESCE(…->'history', '[]')，否则
        # 拼接结果为 NULL 会把整个 stage_detail 写成 NULL（评审 M8-r3#1）。
        history_ids = [str(row[column]) for column in clear_columns if row[column] is not None]
        if history_ids:
            detail_expr = (
                "jsonb_set(COALESCE(stage_detail, '{}'::jsonb), '{history}', "
                "COALESCE(stage_detail -> 'history', '[]'::jsonb) || %s::jsonb, true)"
            )
            detail_params.append(_json.dumps(history_ids))
        if status == rp.STATUS_FIRST_FRAMING:
            # 首帧重试按子步骤回退 JSON 断点（评审 A-r2#6）：不清候选任务
            # 引用会让 handler 永远观察旧失败任务直至预算耗尽。与 history
            # 追加合成为一次表达式（外层再包一层 jsonb_set）。
            inner = detail_expr or "COALESCE(stage_detail, '{}'::jsonb)"
            # 断点来源只用无参的原始 stage_detail（评审 M8-r4#1）：含 %s 的
            # inner 若插入两次会造成占位符多于参数（6 vs 5）的直接绑定错误。
            detail_expr = (
                f"jsonb_set({inner}, '{{firstFrame}}', "
                "(COALESCE(stage_detail, '{}'::jsonb) #> '{firstFrame}') "
                "- 'candidateTaskId' - 'sourceFrameTaskId' - 'sourceFrameFallbackTaskId' "
                "- 'review' - 'reviewSince' - 'reviewReason' - 'uncertainWaitResolvedSince' "
                f"- '{_SELECTION_NOT_BEFORE}' "
                "- 'structuralRejections' "
                "- 'lastIssueCodes' - 'autoRetryStopped' - 'compensatedRetried' "
                "- 'candidateGuidance', true)"
            )
        for column in clear_columns:
            sets.append(f"{column} = NULL")
        if detail_expr is not None:
            sets.append(f"stage_detail = {detail_expr}")
            params.extend(detail_params)
        params.extend([lease.id, lease.attempt, lease.worker_id])
        moved = conn.execute(
            f"UPDATE replica_pipeline_tasks SET {', '.join(sets)} "
            "WHERE id = %s AND attempt = %s AND locked_by = %s "
            "AND locked_until IS NOT NULL AND locked_until > clock_timestamp()",
            tuple(params),
        ).rowcount
        if moved != 1:
            raise rp.ReplicaPipelineError(
                409, "REPLICA_PIPELINE_LEASE_LOST", "编排任务租约已失效。"
            )
        rp.set_next_poll(conn, lease, wait_failures=1)
        return "retrying"
    rp.settle_failure(
        conn,
        lease,
        code=result.failure_code or "STAGE_FAILED",
        message=result.failure_message or "阶段失败。",
        retryable=False,
    )
    return "failed"


# 各推进态重试时需清理的引用列（子任务/版本句柄交给操作键重建）。
_STAGE_CLEAR_COLUMNS: dict[str, tuple[str, ...]] = {
    rp.STATUS_ENQUEUED: (),
    rp.STATUS_IMPORTING: ("import_task_id",),
    rp.STATUS_ANALYZING: ("analysis_task_id",),
    rp.STATUS_SCRIPT_VERSIONING: ("script_version_id",),
    rp.STATUS_FIRST_FRAMING: ("first_frame_task_id",),
    rp.STATUS_COMPOSING: ("prompt_version_id",),
}
