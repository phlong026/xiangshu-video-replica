from __future__ import annotations

import json
import logging
import math
import re
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal, Protocol, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    field_validator,
    model_validator,
)

from app.billing_meter import meter_call
from app.db_portable import BusinessConnection, BusinessRow
from app.external_calls import (
    endpoint_from_url,
    external_call_context,
    external_call_model,
    recorded_urlopen,
)
from app.first_frame_guards import require_first_frame_idle
from app.llm_json import parse_llm_json
from app.storyboard_consistency import (
    SUBJECT_MOTION_STATES,
    StoryboardConsistencyError,
    storyboard_consistency_issues,
)
from app.storyboard_facts import (
    normalize_storyboard_shots,
    storyboard_facts_issues,
    storyboard_facts_review_gaps,
)

# SQL 表名只允许来自固定映射，任务参数不能参与标识符拼接。
VIDEO_TASK_TABLES = {"analysis": "analysis_tasks", "replica_prompt": "replica_prompt_tasks"}
ANALYSIS_KIND = "analysis"
SHOT_CARD_KIND = "shot_card"
# 长视频复刻提示词：独立任务族与结果 kind（4–180 秒源片 → 一段完整复刻提示词）。
REPLICA_PROMPT_KIND = "replica_prompt"
REPLICA_PROMPT_SCHEMA_VERSION = "replica-prompt.v1"
# 长视频分镜表拆解（storyboard 模式，2026-11-22 推翻 11-11 D3）：同一任务族
# 的 mode='storyboard' 产出，kind 独立于 replica_prompt——分镜表与提示词是
# 两种结果形态，前端按 kind 分别渲染与回看历史。
LONG_ANALYSIS_KIND = "long_analysis"
LONG_ANALYSIS_SCHEMA_VERSION = "long-analysis.v1"
SCHEMA_VERSION = "b3.analysis.v1"
APILIO_DEFAULT_BASE_URL = "https://api.apilio.ai"
# 视频拆解的结构化输出格式：只要求「是一个 JSON 对象」（json_object）。
#
# 2026-11-17（#144）曾把这里换成顶层 json_schema 信封约束，用来消除「模型
# 自由发挥信封结构」的失败。信封确实稳了，但代价是空壳：那份 schema 把
# analysis 声明成没有 properties 的自由对象（required 只到 analysis 这一层），
# 等于对上游说「空对象也是合法答案」。上游在严格应用 schema 的账号/后端上
# 就按语法把 analysis 解成 {}，41 个 token 便 finish_reason=stop。
#
# 生产证据（2026-11-20 任务 e43220c1 / 报障 F82C66E9）：
#   - 首调 5911 prompt → 41 completion，正文是 {"analysis":{}}，耗时 10.8s；
#   - 自动修复重问（json_object）只能把空壳抄成空串 + shots:[]；
#   - 同期回归：11-17 之前跑 json_object 的 156 次成功调用里空壳 0 次，
#     completion 最低 505、中位 831；11-17 之后 143 次 json_schema 首调里
#     30 次（21%）是空壳。
#
# 结论：信封约束只该在「schema 能写全字段」时启用；只约束信封 = 保证空对象。
# 想重新引入必须先给 analysis/shots 写全 properties + required，并在网关
# 侧做 A/B 探测，不能只声明信封。空壳本身的兜底见 EmptyAnalysisPayload。
_JSON_OBJECT_RESPONSE_FORMAT = {"type": "json_object"}
# 图像语义检查（人物识别源图、源帧逐帧检查、首帧复核）：2026-12-24 真实样本
# A/B 实测 gemini-3.8-flash 出现 401 Invalid token（近 30 天占全部 401/429/5xx
# 的 100%），而 gemini-4-hydrogen-thinking-low 6/6 全通、人数 100% 一致、源帧
# 提速 26%-45% 且输出 token 更省。该常量只服务图像链路（决策 D2）。
APILIO_GEMINI_MODEL = "gemini-4-hydrogen-thinking-low"
# 分镜主链路模型：2026-12-24 真实短视频 A/B 实测 gemini-3.8-flash 2/3 命中
# HTTP 401，gemini-4-hydrogen 3/3 全通且严格返回合法 JSON（thinking-low 在视频
# 上严重欠分段，故拆解主模型必须用默认思考档）。生产可经设置页 analysis_model 覆盖。
APILIO_ANALYSIS_MODEL = "gemini-4-hydrogen"
# 分镜主链路备选：切到 gemini-4-carbon 作异池容灾（近 30 天 0 次 401/429/5xx，
# 拆解 12/12 全通，仅在主模型失败时触发）。可用设置项 analysis_model_fallbacks 覆盖。
APILIO_ANALYSIS_FALLBACK_MODELS: tuple[str, ...] = ("gemini-4-carbon",)
# 长视频复刻提示词链路（决策 D9）：一段式提示词无分段需求，2026-12-24 由
# gemini-4-carbon 切到 gemini-4-hydrogen（同为 Gemini 4 系、便宜 62.5%）；
# 备选走 gemini-4-carbon 异池容灾。可用可选设置键 replica_prompt_model /
# replica_prompt_model_fallbacks 覆盖（留空走出厂值）。
APILIO_REPLICA_PROMPT_MODEL = "gemini-4-hydrogen"
APILIO_REPLICA_PROMPT_FALLBACK_MODELS: tuple[str, ...] = ("gemini-4-carbon",)
MAX_ANALYSIS_FALLBACK_MODELS = 1
# 限流切换前只留礼貌性停顿；是否有独立配额仍需真实账户验证。
# 租约 13 分钟（主流程可用约 555 秒）、单次调用上限 240s，因此最多只尝试一个备选。
FAILOVER_RETRY_WAIT_SECONDS = 2.0

# 结构化运动枚举：拆解结果必须对“人物是否在动、机位是否在动”显式表态，
# 下游（H3 Prompt 编译）据此确定性渲染运动指令，避免“边走边说”被
# 概括成“站着说话”后生成的人物僵立原地。
SUBJECT_DIRECTIONS = (
    "toward_camera",
    "away_from_camera",
    "left",
    "right",
    "lateral",
    "in_place",
    "none",
    "unknown",
)
MOTION_CAMERA_MODES = (
    "STATIC",
    "PUSH_IN",
    "PULL_BACK",
    "HANDHELD_TRACKING",
    "PAN",
    "TILT",
    "FOLLOW",
    "ORBIT",
    "CRANE_UP",
    "CRANE_DOWN",
    "ZOOM_IN",
    "ZOOM_OUT",
    "UNKNOWN",
)
# 并列主态分隔符：真实视频里位移与手势常常同等主导（边走边做手势），只留其一
# 会把「在动」拆成两个都不完整的描述，下游合成因此丢失运动。
SUBJECT_MOTION_STATE_SEPARATOR = "+"


def _canonical_subject_motion_state(value: str) -> str:
    """校验人物运动状态；允许用「+」并列多个主导状态。

    并列只放宽「可同时表态」，分量仍必须是 ``SUBJECT_MOTION_STATES`` 成员，
    且不得重复——未知分量与重复分量照旧 fail closed。
    """
    parts = [part.strip() for part in str(value).split(SUBJECT_MOTION_STATE_SEPARATOR)]
    if not parts or any(part not in SUBJECT_MOTION_STATES for part in parts):
        raise ValueError(
            "subject_motion_state must be one of "
            f"{', '.join(SUBJECT_MOTION_STATES)}, optionally joined by "
            f"'{SUBJECT_MOTION_STATE_SEPARATOR}'"
        )
    if len(set(parts)) != len(parts):
        raise ValueError("subject_motion_state must not repeat the same state")
    return SUBJECT_MOTION_STATE_SEPARATOR.join(parts)


# Failure phases let the desktop tell "the network hiccuped, retry" apart from
# "the model answered with something we cannot use".
REQUEST_FAILURE_PHASE = "request"
NETWORK_FAILURE_PHASE = "network"
HTTP_FAILURE_PHASE = "http"
RESPONSE_FAILURE_PHASE = "response"
# Provider timelines are commonly rounded to 1–3 decimal places while ffprobe
# reports microsecond precision.  A small frame-scale tolerance absorbs that
# harmless representation drift without accepting materially invalid timelines.
TIMELINE_ROUNDING_TOLERANCE_SECONDS = 0.05

logger = logging.getLogger(__name__)

# Provider-call warnings are emitted deep inside the transport while the task
# identity lives with the worker; a context variable carries the reference so
# every line answers "which task/project/asset" without threading extra
# parameters through the transport protocol.
_analysis_task_ref: ContextVar[str | None] = ContextVar("analysis_task_ref", default=None)


@contextmanager
def analysis_task_context(
    *,
    task_id: str,
    project_id: str,
    asset_id: str,
    attempt: int | None = None,
) -> Iterator[None]:
    """Bind the task reference for provider-call log lines in this scope."""
    token = _analysis_task_ref.set(f"task={task_id} project={project_id} asset={asset_id}")
    try:
        # 同一作用域内的第三方调用日志也归到这条拆解任务（方案 P0-9）。重试轮次由调用方
        # 透传：这个内层上下文会覆盖外层绑定的 attempt，不透传会把轮次抹成空。
        with external_call_context("ANALYSIS", task_id, attempt=attempt):
            yield
    finally:
        _analysis_task_ref.reset(token)


def analysis_log_ref() -> str:
    """Log-line prefix tying a provider call to its task, placeholder when unbound."""
    return _analysis_task_ref.get() or "task=- project=- asset=-"


class ShotMotion(BaseModel):
    """镜头运动的结构化描述：人物运动 / 机位运动 / 相对运动三分。"""

    model_config = ConfigDict(extra="forbid")

    subject_motion_state: str
    subject_direction: Literal[
        "toward_camera",
        "away_from_camera",
        "left",
        "right",
        "lateral",
        "in_place",
        "none",
        "unknown",
    ]
    subject_displacement: str = Field(min_length=1)
    hand_action: str = Field(min_length=1)
    camera_motion: Literal[
        "STATIC",
        "PUSH_IN",
        "PULL_BACK",
        "HANDHELD_TRACKING",
        "PAN",
        "TILT",
        "FOLLOW",
        "ORBIT",
        "CRANE_UP",
        "CRANE_DOWN",
        "ZOOM_IN",
        "ZOOM_OUT",
        "UNKNOWN",
    ]
    relative_motion: str = Field(min_length=1)

    @field_validator("subject_motion_state")
    @classmethod
    def validate_subject_motion_state(cls, value: str) -> str:
        return _canonical_subject_motion_state(value)


class ShotCard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    shot_id: str = Field(min_length=1)
    start_time: float = Field(ge=0)
    end_time: float = Field(gt=0)
    shot_type: str = Field(min_length=1)
    composition: str = Field(min_length=1)
    camera_motion: str = Field(min_length=1)
    subject: str = Field(min_length=1)
    # Optional only for backward compatibility. New provider responses still
    # populate it as useful scene metadata; first-frame generation targets the
    # analysed primary subject and preserves other people in place.
    person_count: int | None = Field(default=None, ge=0)
    action: str = Field(min_length=1)
    scene: str = Field(min_length=1)
    scene_dressing: str = ""
    scene_lighting: str = ""
    wardrobe_pose_detail: str = ""
    ambient_sound: str = ""
    music_style_hint: str = ""
    spoken_text: str
    transition: str = Field(min_length=1)
    # ``shots`` remains the compatibility name consumed by the existing
    # editor/compiler, but it now represents executable timeline segments.
    # A segment can start at a physical cut or at an action/semantic beat
    # inside one continuous camera take.
    segment_kind: Literal["SHOT_CUT", "ACTION_BEAT"] | None = None
    boundary_reason: str | None = Field(default=None, min_length=1)
    # 缺少运动证据时保留原动作文字，界面提示待核对，不能补造 STATIC。
    motion: ShotMotion | None = None
    # 正常入口均经过 normalize_storyboard_shots 严格校验；已付费初稿可保留
    # 不合法的原始 facts，并附 FACTS_SCHEMA_INVALID 供复核和编辑定位，
    # 不得通过删除 facts 静默降级为旧版数据。
    facts: JsonValue = None

    @model_validator(mode="after")
    def validate_time_range(self) -> ShotCard:
        if self.end_time <= self.start_time:
            raise ValueError("shot end_time must be greater than start_time")
        return self


class SourceReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["PASSED", "INCOMPLETE", "UNAVAILABLE"]
    attempted: bool
    issues: list[dict[str, str]] = Field(default_factory=list)


class VideoAnalysis(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=1)
    duration_seconds: float = Field(gt=0)
    aspect_ratio: str = Field(min_length=1)
    resolution: str = Field(min_length=1)
    fps: float = Field(gt=0)
    theme: str = Field(min_length=1)
    visual_style: str = Field(min_length=1)
    color_tone: str = ""
    pace: str = Field(min_length=1)
    camera_language: str = Field(min_length=1)
    original_script: str
    shots: list[ShotCard] = Field(min_length=1)
    # 服务端计算；冲突仍保留原片描述供用户纠正，不能假装格式修复等于事实复核。
    consistency_issues: list[dict[str, str]] = Field(default_factory=list)
    source_review: SourceReview | None = None

    @model_validator(mode="after")
    def validate_shot_timeline(self) -> VideoAnalysis:
        previous_end = 0.0
        for shot in self.shots:
            if shot.start_time < previous_end - TIMELINE_ROUNDING_TOLERANCE_SECONDS:
                raise ValueError("shots must not overlap")
            if shot.start_time > previous_end + TIMELINE_ROUNDING_TOLERANCE_SECONDS:
                raise ValueError("shots must form a continuous timeline")
            if shot.end_time > self.duration_seconds:
                raise ValueError("shot end_time must not exceed duration_seconds")
            previous_end = shot.end_time
        if abs(previous_end - self.duration_seconds) > TIMELINE_ROUNDING_TOLERANCE_SECONDS:
            raise ValueError("shots must cover the full video")
        return self


class ProviderShotCard(ShotCard):
    """Strict contract for newly purchased provider analysis output.

    ``ShotCard`` remains backward-compatible for stored/manual legacy rows.
    Fresh responses keep subject/boundary metadata strict. Missing motion is
    visible uncertainty; malformed supplied motion still fails validation.
    """

    person_count: int | None = Field(default=None, ge=0)
    segment_kind: Literal["SHOT_CUT", "ACTION_BEAT"] | None = None
    boundary_reason: str = Field(min_length=1)
    motion: ShotMotion | None = None

    @model_validator(mode="after")
    def require_legacy_metadata(self) -> ProviderShotCard:
        if self.facts is None and (self.person_count is None or self.segment_kind is None):
            raise ValueError("未提供规范化事实的分析分镜必须包含人数和段落类型")
        return self


class ProviderResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    raw: dict[str, Any]


class VideoAnalysisProvider(Protocol):
    requires_https_video_url: bool

    def analyze(self, *, video_uri: str, duration_seconds: float) -> ProviderResponse: ...


class AnalysisProviderFailed(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        http_status: int | None = None,
        failure_phase: str = RESPONSE_FAILURE_PHASE,
        retryable: bool = False,
        upstream_diagnostic: dict[str, Any] | None = None,
        failover_note: str | None = None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.failure_phase = failure_phase
        self.retryable = retryable
        # Structured, already-redacted provider evidence (status / phase /
        # bounded reason) so the FAILED terminal state can persist *why* the
        # provider refused instead of only the status code.
        self.upstream_diagnostic = upstream_diagnostic
        # 已尝试的模型/次数摘录。429 与网络类失败的对外文案会被
        # ``analysis_provider_error`` 改写成固定话术，结构化保留这段摘录才能
        # 追加而不是覆盖（方案 T7）。
        self.failover_note = failover_note


class EmptyAnalysisPayload(ValueError):
    """上游返回了合法 JSON，但分析内容是空的（2026-11-20 F82C66E9）。

    与格式错误严格区分：格式错误可以靠「重问一次修 JSON」救回来，空内容
    救不回来——修复指令要求「保持内容与字段完全不变，只修格式」，模型只会
    把空壳抄成空字符串 + ``shots: []``（生产实测 153→135 token，二次校验
    依旧失败）。所以空结果必须单独归类、跳过修复重问。
    """


# 判定「空壳」只看业务内容：没有任何镜头、且全部叙述字段为空。
# 只命中「结构对、内容零」这一种形态；有 summary 但缺 shots 的残缺输出
# 仍走原有校验/修复通道，不当成空壳。
_ANALYSIS_TEXT_FIELDS = (
    "summary",
    "theme",
    "visual_style",
    "pace",
    "camera_language",
    "original_script",
)


def _analysis_payload_is_empty(payload: dict[str, Any]) -> bool:
    # 兼容三种已知形态：带 schema_version 的信封、只有 analysis 键的信封、
    # 以及早期 json_object 常见的扁平输出（字段直接放顶层）。
    nested = payload.get("analysis")
    candidate = nested if isinstance(nested, dict) else payload
    shots = candidate.get("shots")
    if isinstance(shots, list) and shots:
        return False
    return not any(
        isinstance(candidate.get(field), str) and candidate[field].strip()
        for field in _ANALYSIS_TEXT_FIELDS
    )


def _is_timeout_failure(exc: Exception) -> bool:
    """区分网络超时与连接失败——仅作诊断分类（``failure_kind``）。

    两者都不在同模型上自动重试（决策 D5 经评审 #1 修订）：断连可能发生在请求
    已提交之后，异常本身无法证明「请求未到达对端」。视频入口对超时会换备选
    模型，连接失败仍不自动重发，见 ``_should_switch_video_model``。
    """
    if isinstance(exc, TimeoutError):
        return True
    # urllib 在部分路径把 socket 超时包进 URLError(reason=timeout)。
    return isinstance(exc, URLError) and isinstance(getattr(exc, "reason", None), TimeoutError)


# 视频入口的调用预算：绝对单调时钟截止线 + 全局物理请求上限 + 同模型有界
# 重试。截止线由任务工厂在领取租约后即刻定格（attempt_deadline = 当前单调
# 时钟 + 租约剩余 − 落库缓冲），预处理（ffprobe/场景检测/签名）的耗时因此
# 被自然计入，重试/换道/token 回退共享同一条线、不可能突破任务租约（评审
# 变更集 #2）。只由视频任务工厂启用；优化器等文本入口保持「一次请求、直接
# 按既有语义换道」的行为，避免隐式继承重试把它的租约吃满（方案 T14）。
@dataclass(frozen=True)
class VideoCallBudget:
    attempt_deadline: float
    # 主流程必须容得下「主模型首发 + 同模型重试 2 次 + 备选模型 1 次」：源片复核
    # 预留一次调用后，上限取 4 时主流程只剩 3 次，恰好被主模型自己的重试耗尽，
    # 主模型持续限流时备选模型一次请求都发不出去（2026-12-18，24 个拆解任务全失败）。
    max_provider_calls: int = 5
    max_retries_per_model: int = 2
    retry_backoff_seconds: tuple[float, ...] = (2.0, 8.0)
    source_review_timeout_seconds: float = 0.0


@dataclass
class _BudgetTracker:
    """一次视频任务尝试的调用预算状态；与工厂为本次任务创建的 provider 同寿命。

    截止时间继承工厂定格的绝对线（``budget.attempt_deadline``），此后只减不
    增；token 回退触发的第二次 ``_complete`` 共享同一 tracker，总次数与截止
    时间因此不会被回退或格式修复绕过。
    """

    budget: VideoCallBudget
    calls_used: int = 0

    def _main_deadline(self) -> float:
        """主流程的截止线：预留了源片复核时，扣掉复核一次调用与交接时间。"""
        deadline = self.budget.attempt_deadline
        if self.budget.source_review_timeout_seconds > 0:
            deadline -= self.budget.source_review_timeout_seconds + SOURCE_REVIEW_HANDOFF_SECONDS
        return deadline

    def fits(self, seconds: float) -> bool:
        """主流程从现在起 ``seconds`` 秒内能否结束。"""
        return time.monotonic() + seconds <= self._main_deadline()

    def can_start(self, timeout_seconds: object, *, source_review: bool = False) -> bool:
        reserved = self.budget.source_review_timeout_seconds > 0 and not source_review
        call_limit = self.budget.max_provider_calls - int(reserved)
        if self.calls_used >= call_limit:
            return False
        if not isinstance(timeout_seconds, int | float):
            return True
        if reserved:
            return self.fits(timeout_seconds)
        return time.monotonic() + timeout_seconds <= self.budget.attempt_deadline


def _is_auto_retryable(failure: AnalysisProviderFailed) -> bool:
    """同模型自动重试的白名单；换道与否另由换道判定决定（``_should_try_fallback``
    与视频入口的 ``_should_switch_video_model``）。

    网络类失败一律不在同模型上自动重试（评审变更集 #1）：``RemoteDisconnected``
    等断连可能发生在请求已提交之后，无法从异常证明「请求未到达对端」，盲目重发
    会叠加一次结果不确定的付费调用。视频入口的超时失败改为换备选模型
    （``_should_switch_video_model``），其余仍交由用户重新提交。
    """
    if failure.failure_phase == HTTP_FAILURE_PHASE:
        status = failure.http_status
        return status == 429 or (status is not None and status >= 500)
    if failure.failure_phase == RESPONSE_FAILURE_PHASE:
        return (failure.upstream_diagnostic or {}).get("reason") == "empty_completion"
    return False


# 拆解输出的 token 预算随源片时长线性放大、到上限封顶：分段越多输出越长，
# 但镜头卡单段体量固定，20 秒以上长尾段数的边际增长已被上限覆盖（T0 实测
# 用量定标后允许调整常量，见 docs 方案 T5）。
ANALYSIS_MIN_MAX_TOKENS = 16000
ANALYSIS_MAX_TOKENS_CAP = 32000
ANALYSIS_MAX_TOKENS_PER_SECOND = 800
# 修复只接收完整原文；超出边界明确拒绝，不能截掉后半段让模型猜。
ANALYSIS_REPAIR_MAX_CHARS = 128_000
SOURCE_REVIEW_TIMEOUT_SECONDS = 120.0
SOURCE_REVIEW_HANDOFF_SECONDS = 15.0


def _analysis_max_tokens(duration_seconds: float) -> int:
    return min(
        ANALYSIS_MAX_TOKENS_CAP,
        ANALYSIS_MIN_MAX_TOKENS + max(0, int(duration_seconds)) * ANALYSIS_MAX_TOKENS_PER_SECOND,
    )


# 上游拒绝输出预算（请求期 400）的特征词；与「输入超限」「无关 400」区分开，
# 只有命中才允许把预算回退到保守值再试一次（方案 T5）。输入超限必须显式
# 排除——降输出预算救不了过长的输入，只会白烧一次请求（评审变更集 #5）。
_OUTPUT_LIMIT_PATTERN = re.compile(
    r"max[_ ]?tokens\b|output[_ ]?tokens?\b|max[_ ]?output", re.IGNORECASE
)
_INPUT_LIMIT_PATTERN = re.compile(
    r"input[_ ]?tokens?\b|prompt[_ ]?tokens?\b|prompt is too long|context[_ ]?length",
    re.IGNORECASE,
)


def _external_usage(usage: object) -> dict[str, int] | None:
    """白名单读取 usage 数值字段；未知名段一律不外带（方案 T3/T7b）。"""
    if not isinstance(usage, dict):
        return None
    picked: dict[str, int] = {}
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = usage.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            picked[key] = value
    return picked or None


def _parse_completion_body(raw_body: bytes) -> tuple[Any, bool]:
    """解析补全响应体；网关注入换行时剔除 \\r\\n 重解析一次（方案 T15）.

    2026-11-12 Phase 0 实测：网关流式分块会把 \\r\\n 周期性地注入响应体内部
    （插进键名与数字字面量中间），gemini-4-carbon 路线 18/18 命中，原始
    json.loads 必然失败。0x0D/0x0A 不会出现在 UTF-8 多字节序列内部，字节级
    剔除是安全的；正文里转义形态的 \\n 是反斜杠+n 两个字符，不受影响。
    返回 (解析结果, 是否触发了剔除)；剔除后仍失败则由调用方按不可读处理。
    """
    try:
        return json.loads(raw_body.decode("utf-8")), False
    except (UnicodeDecodeError, json.JSONDecodeError):
        pass
    cleaned_body = raw_body.replace(b"\r", b"").replace(b"\n", b"")
    return json.loads(cleaned_body.decode("utf-8")), True


class ApilioChatTransport(Protocol):
    def post(
        self, url: str, *, headers: Mapping[str, str], body: bytes
    ) -> tuple[bytes, Mapping[str, str]]: ...


# The refusal body is the only place that says *why* the provider said no, but
# providers routinely echo the request back — signed video URL included.  Strip
# anything URL-shaped and cap the length before the reason reaches a log line or
# the ``error_message_redacted`` column.
_URL_PATTERN = re.compile(r"https?://\S+")
UPSTREAM_REASON_LIMIT = 300


def redacted_upstream_reason(raw: bytes | str) -> str:
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        payload = None
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            text = error["message"]
        elif isinstance(error, str):
            text = error
        elif isinstance(payload.get("message"), str):
            text = payload["message"]
    text = " ".join(_URL_PATTERN.sub("[已脱敏地址]", text).split())
    if len(text) > UPSTREAM_REASON_LIMIT:
        text = text[:UPSTREAM_REASON_LIMIT] + "…"
    return text


class UrllibApilioChatTransport:
    # Measured on a real 15s reference video: 71–91s per call for the full
    # shot-card prompt. 90s cut real traffic in half; 240s leaves headroom for
    # slower days while the desktop timeout (300s) still bounds the wait.
    def __init__(self, *, timeout_seconds: float = 240.0) -> None:
        self.timeout_seconds = timeout_seconds

    def post(
        self, url: str, *, headers: Mapping[str, str], body: bytes
    ) -> tuple[bytes, Mapping[str, str]]:
        try:
            request = Request(url, data=body, headers=dict(headers), method="POST")
            # 调用与原始响应落到调用日志（方案 P0-9）；opener 取本模块的 urlopen，
            # 测试替换它时照样生效。
            response_body, response_headers, _status = recorded_urlopen(
                request,
                expected_json=True,
                timeout=self.timeout_seconds,
                provider="apilio_gemini",
                endpoint=endpoint_from_url(url),
                opener=urlopen,
            )
            return response_body, response_headers
        except HTTPError as exc:
            try:
                reason = redacted_upstream_reason(exc.read())
            except (OSError, ValueError, AttributeError):
                # Reading the refusal body is best-effort diagnostics; it must
                # never replace the failure it was meant to explain.
                reason = ""
            logger.warning(
                "%s 视频分析请求失败，HTTP 状态 %s：%s",
                analysis_log_ref(),
                exc.code,
                reason or "(上游未返回可读原因)",
            )
            raise AnalysisProviderFailed(
                f"视频拆解服务拒绝了请求（HTTP {exc.code}）"
                + (f"：{reason}" if reason else "，且未说明原因。"),
                http_status=exc.code,
                failure_phase=HTTP_FAILURE_PHASE,
                retryable=exc.code == 429 or exc.code >= 500,
                upstream_diagnostic={
                    "http_status": exc.code,
                    "failure_phase": HTTP_FAILURE_PHASE,
                    "reason": reason or None,
                },
            ) from exc
        except (TimeoutError, URLError, OSError) as exc:
            # Only the exception class name is carried forward: the original reason can
            # embed the signed video URL or the request headers.
            reason = type(exc).__name__
            timed_out = _is_timeout_failure(exc)
            logger.warning("%s 视频分析请求失败：%s", analysis_log_ref(), reason)
            raise AnalysisProviderFailed(
                f"视频分析请求失败（{reason}）",
                failure_phase=NETWORK_FAILURE_PHASE,
                # 对用户「可重试」；同模型不自动重试（决策 D5 经评审 #1 修订）：
                # 断连可能发生在请求已提交之后，重发会叠加一次结果不确定的付费
                # 调用。failure_kind 区分超时与连接失败：视频入口对超时换备选
                # 模型，连接失败不自动重发。
                retryable=True,
                upstream_diagnostic={
                    "http_status": None,
                    "failure_phase": NETWORK_FAILURE_PHASE,
                    "reason": reason,
                    "failure_kind": "timeout" if timed_out else "connect",
                },
            ) from exc


class _SourceReviewTransport:
    """独立复核缩短外呼超时，只在真实请求边界登记平台质检成本。"""

    def __init__(
        self,
        transport: ApilioChatTransport,
        *,
        timeout_seconds: float,
        on_request: Callable[[], None],
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.transport = (
            UrllibApilioChatTransport(timeout_seconds=timeout_seconds)
            if isinstance(transport, UrllibApilioChatTransport)
            else transport
        )
        self.on_request = on_request

    def post(
        self, url: str, *, headers: Mapping[str, str], body: bytes
    ) -> tuple[bytes, Mapping[str, str]]:
        self.on_request()
        with meter_call("quality_inspection") as charge:
            response = self.transport.post(url, headers=headers, body=body)
            charge.record_usage()
            return response


class ApilioGemini:
    """Apilio's OpenAI-compatible Gemini adapter for a signed reference-video URL."""

    requires_https_video_url = True

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = APILIO_DEFAULT_BASE_URL,
        model: str = APILIO_ANALYSIS_MODEL,
        fallback_models: Sequence[str] = (),
        transport: ApilioChatTransport | None = None,
        failover_pause: Callable[[float], None] | None = None,
        video_call_budget: VideoCallBudget | None = None,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        # 手误防御：空串、与主模型重复的名字在链条里只是浪费一次注定失败的
        # 付费请求；保持顺序、原地去重。
        deduped: list[str] = []
        for candidate in fallback_models:
            name = str(candidate).strip()
            if name and name != model and name not in deduped:
                deduped.append(name)
        if len(deduped) > MAX_ANALYSIS_FALLBACK_MODELS:
            raise ValueError("只能配置一个备选视频分析模型")
        self.fallback_models = tuple(deduped)
        self.transport = transport or UrllibApilioChatTransport()
        self.failover_pause = failover_pause or time.sleep
        # 仅视频任务工厂启用（方案 T14）：截止预算/有界重试/token 回退都不属于
        # 文本入口（优化器显式传 None，行为与历史一致）。
        self.video_call_budget = video_call_budget
        # 工厂每次任务创建独立 provider，格式修复也必须消耗这次任务的同一预算。
        self._video_call_tracker = (
            _BudgetTracker(budget=video_call_budget) if video_call_budget is not None else None
        )
        self.source_review_attempted = False
        self._source_review_requested = False

    def analyze(self, *, video_uri: str, duration_seconds: float) -> ProviderResponse:
        if not is_https_video_url(video_uri):
            logger.warning(
                "%s Video analysis refused: the reference video URL is not HTTPS",
                analysis_log_ref(),
            )
            raise AnalysisProviderFailed(
                "参考视频没有可用的 HTTPS 签名地址，无法送去拆解；请重新上传参考视频后再试。",
                failure_phase=REQUEST_FAILURE_PHASE,
            )
        payload = {
            "model": self.model,
            "temperature": 0,
            "response_format": _JSON_OBJECT_RESPONSE_FORMAT,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": analysis_instruction(duration_seconds)},
                        {"type": "image_url", "image_url": {"url": video_uri}},
                    ],
                }
            ],
        }
        text, raw = self._complete_video(payload, duration_seconds=duration_seconds)
        return ProviderResponse(text=text, raw=raw)

    def analyze_with_context(
        self,
        *,
        video_uri: str,
        duration_seconds: float,
        context: dict[str, Any],
        media: list[dict[str, Any]],
        analysis_guidance: dict[str, Any] | None = None,
    ) -> ProviderResponse:
        from app.h3_prompts import RULES

        if not is_https_video_url(video_uri):
            logger.warning(
                "%s Video analysis refused: the reference video URL is not HTTPS",
                analysis_log_ref(),
            )
            raise AnalysisProviderFailed(
                "参考视频没有可用的 HTTPS 签名地址，无法送去拆解；请重新上传参考视频后再试。",
                failure_phase=REQUEST_FAILURE_PHASE,
            )
        instruction = (RULES / "analysis.txt").read_text(encoding="utf-8")
        # 目标生成时长不得进入拆解提示词：拆解只描述源视频事实，成片时长由生成
        # 阶段的 H3 API duration 参数承载；注入前剥离，防止模型把目标时长当源
        # 时长或按目标时长凑段。
        # 源片观察不能受替换人物、场景、目标文案或参考图片影响；只保留兼容模式。
        prompt_context = {"mode": context.get("mode")}
        instruction = instruction.replace(
            "{MEDIA_INFO_JSON}",
            json.dumps(
                {
                    **context.get("media_info", {}),
                    "duration_seconds": duration_seconds,
                },
                ensure_ascii=False,
            ),
        ).replace("{GENERATION_CONTEXT_JSON}", json.dumps(prompt_context, ensure_ascii=False))
        instruction = instruction.replace(
            "{SCENE_BOUNDARY_GUIDANCE_JSON}",
            json.dumps(analysis_guidance or {}, ensure_ascii=False),
        ).replace("{STORYBOARD_FACTS_CONTRACT}", storyboard_facts_instruction())
        text, raw = self._complete_video(
            {
                "model": self.model,
                "temperature": 0,
                "response_format": _JSON_OBJECT_RESPONSE_FORMAT,
                "messages": [
                    {"role": "system", "content": instruction},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "只观察以下源视频及其音轨，记录源片事实。"},
                            {"type": "image_url", "image_url": {"url": video_uri}},
                        ],
                    },
                ],
            },
            duration_seconds=duration_seconds,
        )
        return ProviderResponse(text=text, raw=raw)

    def analyze_replica_prompt(
        self,
        *,
        video_uri: str,
        duration_seconds: float,
        media_info: dict[str, Any] | None = None,
    ) -> ProviderResponse:
        """长视频复刻提示词：看完整源片，产出一段完整提示词 + 口播 + 摘要."""
        if not is_https_video_url(video_uri):
            logger.warning(
                "%s Replica-prompt analysis refused: the reference video URL is not HTTPS",
                analysis_log_ref(),
            )
            raise AnalysisProviderFailed(
                "参考视频没有可用的 HTTPS 签名地址，无法送去拆解；请重新上传参考视频后再试。",
                failure_phase=REQUEST_FAILURE_PHASE,
            )
        from app.h3_prompts import RULES

        instruction = (RULES / "replica_prompt.txt").read_text(encoding="utf-8")
        # 与拆解同一纪律：目标生成时长不进提示词，媒体事实以服务端探测为准。
        info = dict(media_info or {})
        info.setdefault("duration_seconds", duration_seconds)
        instruction = instruction.replace("{MEDIA_INFO_JSON}", json.dumps(info, ensure_ascii=False))
        text, raw = self._complete_video(
            {
                "model": self.model,
                "temperature": 0,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": instruction},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "以下视频仅用于分析；不生成最终视频。"},
                            {"type": "image_url", "image_url": {"url": video_uri}},
                        ],
                    },
                ],
            },
            duration_seconds=duration_seconds,
        )
        return ProviderResponse(text=text, raw=raw)

    def analyze_replica_storyboard(
        self,
        *,
        video_uri: str,
        duration_seconds: float,
        media_info: dict[str, Any] | None = None,
    ) -> ProviderResponse:
        """长视频分镜表拆解（storyboard 模式）：同通道看完整源片.

        与 analyze_replica_prompt 的差异只在提示词与输出合同：本方法要求
        模型额外产出与短视频同构的完整镜头时间轴和结构化运动信息。
        保持 json_object（2026-11-20 空壳事故后 json_schema 在本网关已被
        证实不可靠，见 F82C66E9）。
        """
        if not is_https_video_url(video_uri):
            logger.warning(
                "%s Replica-storyboard analysis refused: the reference video URL is not HTTPS",
                analysis_log_ref(),
            )
            raise AnalysisProviderFailed(
                "参考视频没有可用的 HTTPS 签名地址，无法送去拆解；请重新上传参考视频后再试。",
                failure_phase=REQUEST_FAILURE_PHASE,
            )
        from app.h3_prompts import RULES

        instruction = (RULES / "replica_storyboard.txt").read_text(encoding="utf-8")
        instruction = instruction.replace(
            "{STORYBOARD_FACTS_CONTRACT}", storyboard_facts_instruction()
        )
        info = dict(media_info or {})
        info.setdefault("duration_seconds", duration_seconds)
        instruction = instruction.replace("{MEDIA_INFO_JSON}", json.dumps(info, ensure_ascii=False))
        request_payload: dict[str, Any] = {
            "model": self.model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": instruction},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "以下视频仅用于分析；不生成最终视频。"},
                        {"type": "image_url", "image_url": {"url": video_uri}},
                    ],
                },
            ],
        }
        text, raw = self._complete_video(request_payload, duration_seconds=duration_seconds)
        # 复核由业务层在保存初稿成本证据后统一执行，兼容 provider 同样有明确状态。
        return ProviderResponse(text=text, raw=raw)

    def review_consistency(
        self,
        *,
        video_uri: str,
        duration_seconds: float,
        analysis: dict[str, Any],
        issues: list[dict[str, str]],
        mode: str = "analysis",
        media_info: dict[str, Any] | None = None,
    ) -> ProviderResponse:
        """每份可用初稿独立重看源视频；最多一次物理请求，共享总调用与租约预算。"""
        if self._source_review_requested:
            raise AnalysisProviderFailed("本次源视频复核已安排，未重复发起请求。")
        self._source_review_requested = True
        if not is_https_video_url(video_uri):
            raise AnalysisProviderFailed("参考视频地址不可用，分镜仍需人工确认。")
        review = json.dumps({"analysis": analysis, "issues": issues}, ensure_ascii=False)
        if len(review) > ANALYSIS_REPAIR_MAX_CHARS:
            raise AnalysisProviderFailed("分镜复核内容过长，请确认标记的分镜。")
        if mode == "storyboard":
            from app.h3_prompts import RULES

            instruction = (RULES / "replica_storyboard.txt").read_text(encoding="utf-8")
            instruction = instruction.replace(
                "{STORYBOARD_FACTS_CONTRACT}", storyboard_facts_instruction()
            )
            instruction = instruction.replace(
                "{MEDIA_INFO_JSON}",
                json.dumps({**(media_info or {}), "duration_seconds": duration_seconds}),
            )
        else:
            instruction = analysis_instruction(duration_seconds)
        configured_timeout = (
            self.video_call_budget.source_review_timeout_seconds
            if self.video_call_budget is not None
            else 0
        )
        timeout = configured_timeout or min(
            float(
                getattr(self.transport, "timeout_seconds", None) or SOURCE_REVIEW_TIMEOUT_SECONDS
            ),
            SOURCE_REVIEW_TIMEOUT_SECONDS,
        )
        tracker = self._video_call_tracker
        if tracker is not None and not tracker.can_start(timeout, source_review=True):
            raise AnalysisProviderFailed("源视频复核预算不足，保留初稿待核对。")

        def mark_request() -> None:
            self.source_review_attempted = True

        transport = _SourceReviewTransport(
            self.transport, timeout_seconds=timeout, on_request=mark_request
        )
        if tracker is not None:
            tracker.calls_used += 1
        # 不走 _complete_video 的 token 回退或 _complete 的重试/换道。
        with external_call_model(self.model):
            text, raw = self._complete_once(
                {
                    "model": self.model,
                    "temperature": 0,
                    "response_format": _JSON_OBJECT_RESPONSE_FORMAT,
                    "max_tokens": _analysis_max_tokens(duration_seconds),
                    "messages": [
                        {"role": "system", "content": instruction},
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": (
                                        "这是独立源视频事实复核。即使初稿没有矛盾，也须重新观察"
                                        "完整源视频，检查每段人物身份、可见人数、位移与步态、手势、"
                                        "机位、真实切镜、相对运动及实际台词。facts是事实权威，"
                                        "旧action/motion/人数等字段从同一facts派生，不能只改标签消除报错。"
                                        "未知或遮挡保留UNKNOWN，不根据文字猜画面；不要采纳目标生成要求。"
                                        "返回一个对象：analysis为完整复核后分析（保持原分析的模式与结构），"
                                        "review_observations为逐段观察数组，每项必须包含shot_id、"
                                        "start_time、end_time、visual_observation、audio_observation。"
                                        "观察数组完整覆盖最终shots各一次，时间为该段源视频内实际观察区间；"
                                        "两类observation分别写具体看见/听见的事实，不能只复述预期。"
                                        "facts.evidence来源必须如实区分VIDEO和AUDIO，不能声称MANUAL。"
                                        "未看清/未听清时明确说明，不为补齐结构编造证据。"
                                        "不得输出source_review或自报PASSED。原分析与待核对线索：\n"
                                        + review
                                    ),
                                },
                                {"type": "image_url", "image_url": {"url": video_uri}},
                            ],
                        },
                    ],
                },
                transport=transport,
            )
        return ProviderResponse(text=text, raw=raw)

    def repair_json(
        self, *, broken_text: str, error_message: str, max_tokens: int
    ) -> ProviderResponse:
        """格式失败后的定向修复（P2 re-ask）：把坏输出与解析错误喂回同模型。

        修复格式不需要重看视频——只要求模型按原内容重排出合法 JSON。走
        ``_complete``（主→备选链与换道语义照常），成本为一次文本调用；
        调用与否由 analyze_video 决定（每任务至多一次），共享原视频任务预算。
        """
        payload = {
            "model": self.model,
            "temperature": 0,
            "response_format": _JSON_OBJECT_RESPONSE_FORMAT,
            "max_tokens": max_tokens,
            "messages": [
                {
                    "role": "user",
                    "content": (
                        "你上一次输出的 JSON 无法被解析。请把下面的原始输出修复为"
                        "严格合法的 JSON 后重新输出：只输出 JSON 本体，不要任何"
                        "解释、不要 markdown 代码围栏、不要把原始换行写进字符串"
                        "字面量或键名中间。保持内容与字段完全不变，只修格式。\n\n"
                        f"解析错误：{error_message}\n\n"
                        f"原始输出：\n{broken_text}"
                    ),
                }
            ],
        }
        text, raw = self._complete(payload, tracker=self._video_call_tracker)
        return ProviderResponse(text=text, raw=raw)

    def _complete_video(
        self, payload: dict[str, Any], *, duration_seconds: float
    ) -> tuple[str, dict[str, Any]]:
        """视频入口统一走这里：动态输出预算 + 预算被上游拒绝时的单次回退（方案 T5）。

        优化器等文本入口直接调 ``_complete``、自带 10000 预算，不经过本方法，
        因此不会被动态预算或回退逻辑波及。
        """
        budget = _analysis_max_tokens(duration_seconds)
        payload["max_tokens"] = budget
        if self.video_call_budget is None:
            # 无预算（历史行为/文本入口兜底）：仍然带动态预算，但不做回退。
            return self._complete(payload)
        tracker = self._video_call_tracker
        try:
            return self._complete(payload, tracker=tracker)
        except AnalysisProviderFailed as exc:
            reason = str((exc.upstream_diagnostic or {}).get("reason") or "")
            if (
                exc.http_status == 400
                and budget > ANALYSIS_MIN_MAX_TOKENS
                and _OUTPUT_LIMIT_PATTERN.search(reason)
                and not _INPUT_LIMIT_PATTERN.search(reason)
            ):
                logger.warning(
                    "%s 输出预算 %s 被上游拒绝，回退 %s 后重试一次",
                    analysis_log_ref(),
                    budget,
                    ANALYSIS_MIN_MAX_TOKENS,
                )
                payload["max_tokens"] = ANALYSIS_MIN_MAX_TOKENS
                return self._complete(payload, tracker=tracker)
            raise

    def _complete(
        self,
        payload: dict[str, Any],
        *,
        tracker: _BudgetTracker | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """按「主模型 → 备选模型」顺序尝试，把上游故障从任务失败降级为换道。

        不带预算的入口只对 429 和上游明确报告模型不可用的 400/404 切换；带预算
        的视频入口（生产任务）另对 5xx 与超时切换，见 ``_should_switch_video_model``。

        传入 ``tracker``（仅视频入口）时额外获得：每次发起新请求前的截止
        时间校验（剩余租约不足一次完整调用就停）、全局物理请求次数上限、
        同模型有界重试（白名单类别见 ``_is_auto_retryable``）。执行顺序固定
        为「同模型重试 → 换备选模型」，但重试挤不掉备选模型的一次完整调用；
        不传 tracker 时行为与历史完全一致。
        """
        models = (self.model, *self.fallback_models)
        last_failure: AnalysisProviderFailed | None = None
        attempted: list[str] = []
        stop = False
        for index, model in enumerate(models):
            payload["model"] = model
            if last_failure is not None:
                # 换道：文本入口只认 429 / 明确下线；视频入口（带预算）另加 5xx 与超时。
                allowed = (
                    _should_switch_video_model(last_failure, model=models[index - 1])
                    if tracker is not None
                    else _should_try_fallback(last_failure, model=models[index - 1])
                )
                if not allowed:
                    break
                logger.warning(
                    "%s 视频拆解模型 %s 请求失败（phase=%s status=%s），切换备选模型 %s",
                    analysis_log_ref(),
                    models[index - 1],
                    last_failure.failure_phase,
                    last_failure.http_status if last_failure.http_status is not None else "-",
                    model,
                )
                self.failover_pause(FAILOVER_RETRY_WAIT_SECONDS)
            model_calls = 0
            while True:
                if tracker is not None and not tracker.can_start(
                    getattr(self.transport, "timeout_seconds", None)
                ):
                    logger.warning(
                        "%s 任务调用预算已用尽（已发起 %s 次），停止后续视频拆解请求",
                        analysis_log_ref(),
                        tracker.calls_used,
                    )
                    stop = True
                    break
                # 只有真正发出请求的模型才算「已尝试」：预算在换道后耗尽时，对外
                # 备注不得把没调用过的备选模型写成「均未成功」，那会让客户和排障
                # 都以为换道救不回来。同模型重试不重复记名。
                if not attempted or attempted[-1] != model:
                    attempted.append(model)
                if tracker is not None:
                    tracker.calls_used += 1
                model_calls += 1
                call_started = time.monotonic()
                try:
                    # 每条调用日志记下本次实际使用的模型（命中备选时与主模型不同）。
                    with external_call_model(model):
                        return self._complete_once(payload)
                except AnalysisProviderFailed as exc:
                    last_failure = exc
                    if (
                        tracker is not None
                        and model_calls <= tracker.budget.max_retries_per_model
                        and _is_auto_retryable(exc)
                    ):
                        backoffs = tracker.budget.retry_backoff_seconds
                        delay = backoffs[min(model_calls - 1, len(backoffs) - 1)]
                        # 5xx 来得慢时（每次拖到快超时才报错），同模型重试会把剩余
                        # 时间吃到不够备选模型发一次完整调用，换道判定成立也发不出
                        # 请求。重试前先留出「换道等待 + 备选一次完整调用」的时间和
                        # 调用次数；留不出、且备选此刻接得上，就放弃这次重试直接
                        # 换道。重试的耗时按这次失败的实际耗时估：快速失败照旧重试
                        # （长视频车道只有快速失败才重试得起来），拖到快超时的失败
                        # 才让位。这次失败本来就换不了道（如空结果）、或备选也接
                        # 不上时，保留重试——那一次仍可能成功。
                        elapsed = time.monotonic() - call_started
                        timeout = getattr(self.transport, "timeout_seconds", 0)
                        if not isinstance(timeout, int | float):
                            timeout = 0
                        one_call = FAILOVER_RETRY_WAIT_SECONDS + timeout
                        # 主流程的调用次数上限：源片复核占去一次。
                        call_limit = tracker.budget.max_provider_calls - int(
                            tracker.budget.source_review_timeout_seconds > 0
                        )
                        backup_ready = (
                            index + 1 < len(models)
                            and _should_switch_video_model(exc, model=model)
                            and tracker.fits(one_call)
                            and tracker.calls_used < call_limit
                        )
                        retry_starves_backup = (
                            not tracker.fits(delay + elapsed + one_call)
                            or tracker.calls_used + 1 >= call_limit
                        )
                        if backup_ready and retry_starves_backup:
                            logger.warning(
                                "%s 视频拆解模型 %s 第 %s 次请求失败"
                                "（phase=%s status=%s reason=%s），"
                                "本次耗时 %s 秒，剩余预算不够再重试一次并换道，直接切换备选模型",
                                analysis_log_ref(),
                                model,
                                model_calls,
                                exc.failure_phase,
                                exc.http_status if exc.http_status is not None else "-",
                                (exc.upstream_diagnostic or {}).get("reason") or "-",
                                round(elapsed, 1),
                            )
                            break
                        logger.warning(
                            "%s 视频拆解模型 %s 第 %s 次请求失败（phase=%s status=%s reason=%s），"
                            "%s 秒后同模型重试",
                            analysis_log_ref(),
                            model,
                            model_calls,
                            exc.failure_phase,
                            exc.http_status if exc.http_status is not None else "-",
                            (exc.upstream_diagnostic or {}).get("reason") or "-",
                            delay,
                        )
                        self.failover_pause(delay)
                        continue
                    break
            if stop:
                break
        if last_failure is None:
            # 预算在首次请求前就耗尽：真实的预算永远大于单次超时，这里只是防御。
            raise AnalysisProviderFailed(
                "视频拆解调用预算不足，未发起请求。",
                failure_phase=REQUEST_FAILURE_PHASE,
            )
        if len(attempted) > 1:
            raise _with_failover_note(last_failure, attempted) from last_failure
        raise last_failure

    def _complete_once(
        self, payload: dict[str, Any], *, transport: ApilioChatTransport | None = None
    ) -> tuple[str, dict[str, Any]]:
        raw_body, _ = (transport or self.transport).post(
            f"{self.base_url}/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            body=json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode(),
        )
        try:
            response, body_salvaged = _parse_completion_body(raw_body)
            choice = response["choices"][0]
            finish_reason = choice.get("finish_reason")
        except (KeyError, IndexError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            logger.warning(
                "%s 视频分析响应结构无法识别：%s",
                analysis_log_ref(),
                type(exc).__name__,
            )
            raise AnalysisProviderFailed(
                "视频拆解服务返回的数据结构无法识别；请重试或更换参考视频。",
                upstream_diagnostic={
                    "http_status": None,
                    "failure_phase": RESPONSE_FAILURE_PHASE,
                    "reason": type(exc).__name__,
                },
            ) from exc
        if body_salvaged:
            # 命中的是网关流式分块缺陷（T15），不是内容问题：留痕供运维统计
            # 注入率，正文已完整恢复，不向用户暴露。
            logger.warning(
                "%s 补全响应体存在换行注入（网关分块缺陷），已剔除后解析成功",
                analysis_log_ref(),
            )
        # 终止原因先于正文可用性判定（方案 T2，评审变更集 #4）：截断/安全拦截
        # 的响应哪怕连 message 都缺失，也必须先归到明确原因，而不是笼统的
        # 「结构无法识别」；分类通过后才读取正文。
        reason_text = finish_reason.strip().lower() if isinstance(finish_reason, str) else ""
        diagnostic_finish = finish_reason if isinstance(finish_reason, str) else None
        if "length" in reason_text:
            logger.warning(
                "%s 视频分析响应被截断（finish_reason=%s）",
                analysis_log_ref(),
                finish_reason,
            )
            raise AnalysisProviderFailed(
                "拆解输出超出长度上限，已自动截断；请重试，若重复出现请联系管理员。",
                upstream_diagnostic={
                    "http_status": None,
                    "failure_phase": RESPONSE_FAILURE_PHASE,
                    "reason": "finish_reason_length",
                    "finish_reason": diagnostic_finish,
                },
            )
        if any(
            marker in reason_text for marker in ("filter", "safety", "recitation", "prohibited")
        ):
            logger.warning(
                "%s 视频分析响应被安全策略拦截（finish_reason=%s）",
                analysis_log_ref(),
                finish_reason,
            )
            raise AnalysisProviderFailed(
                "该视频内容被上游安全策略拦截，无法拆解；请更换参考视频或联系管理员。",
                upstream_diagnostic={
                    "http_status": None,
                    "failure_phase": RESPONSE_FAILURE_PHASE,
                    "reason": "finish_reason_content_filter",
                    "finish_reason": diagnostic_finish,
                },
            )
        try:
            content = choice["message"]["content"]
        except (KeyError, TypeError) as exc:
            logger.warning(
                "%s 视频分析响应缺少正文字段：%s",
                analysis_log_ref(),
                type(exc).__name__,
            )
            raise AnalysisProviderFailed(
                "视频拆解服务返回的数据结构无法识别；请重试或更换参考视频。",
                upstream_diagnostic={
                    "http_status": None,
                    "failure_phase": RESPONSE_FAILURE_PHASE,
                    "reason": "missing_content",
                    "finish_reason": diagnostic_finish,
                },
            ) from exc
        if not isinstance(content, str) or not content.strip():
            logger.warning("%s 视频分析响应正文为空", analysis_log_ref())
            raise AnalysisProviderFailed(
                "视频拆解服务返回了空结果；请重试或更换参考视频。",
                # 空结果属于「正常结束但内容不可用」，预算内可同模型重试（T4）；
                # 截断/拦截两类才不可重试。
                retryable=True,
                upstream_diagnostic={
                    "http_status": None,
                    "failure_phase": RESPONSE_FAILURE_PHASE,
                    "reason": "empty_completion",
                    "finish_reason": diagnostic_finish,
                },
            )
        return content, {
            "provider": "apilio_gemini",
            # 溯源记实际产出结果的模型：命中备选时下游记录、对账与排障都以它为准。
            "model": payload["model"],
            "response_id": response.get("id") if isinstance(response.get("id"), str) else None,
            # 成功元数据（方案 T3）：终止原因与白名单 usage 数值，供失败统计
            # 与对账使用；未知名段一律不外带。
            "finish_reason": diagnostic_finish,
            "usage": _external_usage(response.get("usage")),
            # 网关换行注入命中标记（T15）：生产据此统计注入率。
            "salvaged": body_salvaged,
        }


def _should_try_fallback(failure: AnalysisProviderFailed, *, model: str) -> bool:
    if failure.failure_phase != HTTP_FAILURE_PHASE:
        return False
    if failure.http_status == 429:
        return True
    if failure.http_status not in (400, 404):
        return False
    diagnostic = failure.upstream_diagnostic or {}
    reason = diagnostic.get("reason")
    if not isinstance(reason, str):
        return False
    model_unavailable = (
        rf"(?:\bmodel\s+|\bmodels/){re.escape(model)}\s+(?:is\s+)?"
        r"(?:not available|unavailable|not found|does not exist|deprecated|retired)\b"
    )
    return bool(re.search(model_unavailable, reason, re.IGNORECASE))


def _should_switch_video_model(failure: AnalysisProviderFailed, *, model: str) -> bool:
    """视频入口的换道判定：通用规则之外，5xx 与超时也换备选模型（2026-12-19 用户拍板）。

    5xx 是上游明确报错、没有产出结果，换道不会多付。超时那一次请求可能已被
    上游受理并计费，换道等于接受「平台多付一次」来换任务不整条失败；同模型
    不重发（``_is_auto_retryable`` 对网络类失败仍为假），直接换道。连接失败
    （断连、拒绝连接）不是超时，沿用「结果未知不自动重发」。只对带调用预算的
    视频入口生效，文本入口与优化器仍用 ``_should_try_fallback``。
    """
    if _should_try_fallback(failure, model=model):
        return True
    if failure.failure_phase == HTTP_FAILURE_PHASE:
        return failure.http_status is not None and failure.http_status >= 500
    return failure.failure_phase == NETWORK_FAILURE_PHASE and (
        (failure.upstream_diagnostic or {}).get("failure_kind") == "timeout"
    )


def _with_failover_note(
    failure: AnalysisProviderFailed,
    attempted_models: Sequence[str],
) -> AnalysisProviderFailed:
    """给最终失败附上已尝试的模型名单，让失败卡片和日志能回答「换过模型吗」。"""
    note = f"已自动依次尝试模型 {'、'.join(attempted_models)}，均未成功"
    return AnalysisProviderFailed(
        f"{failure}（{note}）",
        http_status=failure.http_status,
        failure_phase=failure.failure_phase,
        retryable=failure.retryable,
        upstream_diagnostic=failure.upstream_diagnostic,
        # 429/网络类失败对外文案会被固定话术改写，结构化保留这段摘录以便追加。
        failover_note=note,
    )


_FALLBACK_MODEL_SEPARATOR_PATTERN = re.compile(r"[,;，；\s]+")


def parse_analysis_fallback_models(raw: str | None) -> tuple[str, ...]:
    """解析设置项 analysis_model_fallbacks；未配置时返回出厂替补名单。

    允许逗号（中英文）、分号与空白混排；空片段与重复项丢弃。
    与主模型重复的项由 ``ApilioGemini`` 构造时统一去重。
    """
    if raw is None or not raw.strip():
        return APILIO_ANALYSIS_FALLBACK_MODELS
    parts = [part for part in _FALLBACK_MODEL_SEPARATOR_PATTERN.split(raw.strip()) if part]
    disabled_parts = [part for part in parts if part.lower() == "disabled"]
    if disabled_parts:
        if len(disabled_parts) == len(parts):
            return ()
        raise ValueError("disabled 不能与模型名混用")
    models: list[str] = []
    for part in parts:
        if part not in models:
            models.append(part)
    if len(models) > MAX_ANALYSIS_FALLBACK_MODELS:
        raise ValueError("只能配置一个备选视频分析模型")
    return tuple(models)


_REPLICA_PROMPT_SUMMARY_FIELDS = (
    "theme",
    "visual_style",
    "pace",
    "camera_language",
    "color_tone",
)


def default_replica_prompt_payload(duration_seconds: float) -> dict[str, Any]:
    """FakeGemini 的默认出参：结构与真实链路一致，供本地/测试全链路走通.

    文案不得含禁词表字样（「复刻」「原片」「源视频」），否则会被 T10 lint
    拒绝，Fake 全链路反而走不通。
    """
    return {
        "schema_version": REPLICA_PROMPT_SCHEMA_VERSION,
        "summary": {field: "测试摘要" for field in _REPLICA_PROMPT_SUMMARY_FIELDS},
        "spoken_script": [
            {"start_time": 0.0, "end_time": min(4.0, duration_seconds), "text": "测试口播一句。"}
        ],
        "replica_prompt": (
            "室内场景，一位讲解者面向镜头缓步介绍，镜头跟随，"
            f"整体时长约 {round(duration_seconds)} 秒。"
        ),
    }


# 长视频提示词的禁词表（方案 T10）：产出物是「可直接投喂生成模型的指令」，
# 出现这些字样说明模型把元任务写进了指令本身。
_REPLICA_FORBIDDEN_WORDS = ("复刻", "原片", "源视频")
# 软警告阈值：超出只记 warnings 不拒绝——唯一必须可靠的是那段提示词本身，
# 次要要素缺失不丢整次付费调用（与既有宽松校验取舍一致）。
_REPLICA_PROMPT_MAX_CHARS = 8000

_REPLICA_SHOT_TEXT_FIELDS = (
    "shot_id",
    "shot_type",
    "composition",
    "camera_motion",
    "subject",
    "action",
    "scene",
    "scene_dressing",
    "scene_lighting",
    "wardrobe_pose_detail",
    "ambient_sound",
    "music_style_hint",
    "spoken_text",
    "transition",
    "boundary_reason",
)


def _normalize_replica_storyboard_shots(
    raw: object,
    *,
    warnings: list[dict[str, str]] | None = None,
    allow_invalid_facts: bool = False,
) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    shots: list[dict[str, Any]] = []
    for item in _normalize_provider_shots(raw, allow_invalid_facts=allow_invalid_facts):
        if not isinstance(item, dict):
            continue
        source = {key.strip(): value for key, value in item.items() if isinstance(key, str)}
        shot = {
            field: source[field]
            for field in _REPLICA_SHOT_TEXT_FIELDS
            if isinstance(source.get(field), str)
        }
        if source.get("facts") is not None:
            shot["facts"] = source["facts"]
            shot["person_count"] = source.get("person_count")
            shot["segment_kind"] = source.get("segment_kind")
        for field in ("start_time", "end_time", "person_count"):
            value = source.get(field)
            try:
                number = _finite_number(value)
            except OverflowError:
                continue
            if number is None:
                continue
            if field == "person_count":
                if number < 0 or not number.is_integer():
                    continue
                shot[field] = value if isinstance(value, int) else int(number)
            else:
                shot[field] = value
        # 编号/人数不代表已完成拆解；描述可独立保留，纯时间行需有有效区间。
        has_description = any(
            shot.get(field, "").strip()
            for field in _REPLICA_SHOT_TEXT_FIELDS
            if field not in ("shot_id", "boundary_reason")
        )
        start, end = shot.get("start_time"), shot.get("end_time")
        if has_description or (start is not None and end is not None and 0 <= start < end):
            shot_id = str(shot.get("shot_id") or "")
            if source.get("segment_kind") in ("SHOT_CUT", "ACTION_BEAT"):
                shot["segment_kind"] = source["segment_kind"]
            elif warnings is not None and source.get("facts") is None:
                warnings.append(
                    {
                        "code": "STORYBOARD_SEGMENT_KIND_MISSING",
                        "shot_id": shot_id,
                        "message": "缺少有效的段落类型，尚不能区分真实切镜和连续动作阶段。",
                    }
                )
            if source.get("motion") is not None:
                try:
                    shot["motion"] = ShotMotion.model_validate(source["motion"]).model_dump(
                        mode="json"
                    )
                except ValidationError:
                    if warnings is not None:
                        warnings.append(
                            {
                                "code": "STORYBOARD_MOTION_INVALID",
                                "shot_id": shot_id,
                                "message": "运动信息格式不完整，请复核；未将缺失内容补成静止。",
                            }
                        )
            elif warnings is not None:
                warnings.append(
                    {
                        "code": "STORYBOARD_MOTION_MISSING",
                        "shot_id": shot_id,
                        "message": "缺少人物与摄影机运动信息，需复核；不代表人物静止。",
                    }
                )
            shots.append(shot)
    return shots


def _normalize_replica_spoken_script(raw: object) -> list[dict[str, Any]]:
    """口播是可选信息；过滤坏行并保留正文，不让次要字段丢掉整次拆解结果."""
    if not isinstance(raw, list):
        return []
    spoken_script: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        item_fields = {key.strip(): value for key, value in item.items() if isinstance(key, str)}
        line = item_fields.get("text")
        if not isinstance(line, str) or not line.strip():
            continue
        spoken_script.append(
            {
                "start_time": item_fields.get("start_time"),
                "end_time": item_fields.get("end_time"),
                "text": line,
            }
        )
    return spoken_script


def parse_replica_storyboard_payload(
    text: str,
    *,
    media_info: Mapping[str, Any] | None = None,
    allow_invalid_facts: bool = False,
) -> dict[str, Any]:
    """宽松校验长视频分镜表拆解出参（storyboard 模式，long-analysis.v1）.

    校验取舍与 parse_replica_prompt_payload 同源：宽容链恢复 JSON 后，
    要求非空提示词及至少一个可用镜头。镜头文本/数值按类型保留，缺少
    可选字段不补造内容，类型错误字段与空行丢弃；时间轴与时长的偏差仍
    记软警告，避免因长视频时间精度不足丢掉整次调用。禁词命中仍硬拒绝。
    """
    try:
        payload, _strategy = parse_llm_json(text)
    except (json.JSONDecodeError, ValueError) as exc:
        raise AnalysisProviderFailed(
            "长视频拆解结果格式无效，请重新拆解。",
            retryable=False,
        ) from exc
    if not isinstance(payload, dict):
        raise AnalysisProviderFailed(
            "长视频拆解结果格式无效，请重新拆解。",
            retryable=False,
        )
    payload.pop("source_review", None)
    payload.pop("provider_response_ref", None)
    prompt_text = payload.get("replica_prompt")
    if not isinstance(prompt_text, str) or not prompt_text.strip():
        raise AnalysisProviderFailed(
            "长视频拆解没有产出复刻提示词，请重新拆解。",
            retryable=False,
        )
    warnings: list[dict[str, str]] = []
    shots = _normalize_replica_storyboard_shots(
        payload.get("shots"), warnings=warnings, allow_invalid_facts=allow_invalid_facts
    )
    if not shots:
        raise AnalysisProviderFailed(
            "长视频拆解没有产出分镜表，请重新拆解。",
            retryable=False,
        )
    for word in _REPLICA_FORBIDDEN_WORDS:
        if word in prompt_text:
            raise AnalysisProviderFailed(
                "长视频拆解结果包含内部任务表述，不符合可直用提示词的要求，请重新拆解。",
                retryable=False,
            )
    info = dict(media_info or {})
    duration_seconds = info.get("duration_seconds")
    if isinstance(duration_seconds, int | float) and not isinstance(duration_seconds, bool):
        # 时间轴一致性软校验（不硬拒）：末段 end_time 应落在时长±1 秒内。
        end_times = [shot["end_time"] for shot in shots if "end_time" in shot]
        latest_end = max(end_times) if end_times else None
        if latest_end is None or abs(latest_end - duration_seconds) > 1.0:
            warnings.append(
                {
                    "code": "STORYBOARD_DURATION_MISMATCH",
                    "message": (
                        f"分镜表末段结束时间（{latest_end if latest_end is not None else '无'}）"
                        f"与视频时长（{duration_seconds} 秒）不一致，时间轴可能有漂移。"
                    ),
                }
            )
    spoken_script = _normalize_replica_spoken_script(payload.get("spoken_script"))
    original_script = (
        "".join(str(line["text"]) for line in spoken_script) if spoken_script else None
    )
    payload = {
        **payload,
        "shots": shots,
        "spoken_script": spoken_script,
        "warnings": warnings,
        "consistency_issues": storyboard_consistency_issues(shots, original_script),
    }
    return payload


def default_replica_storyboard_payload(duration_seconds: float) -> dict[str, Any]:
    """FakeGemini 的分镜表默认出参：字段形状与真实链路一致，shots 覆盖全片."""
    midpoint = round(duration_seconds / 2, 3)
    return {
        "schema_version": LONG_ANALYSIS_SCHEMA_VERSION,
        "summary": {field: "测试摘要" for field in _REPLICA_PROMPT_SUMMARY_FIELDS},
        "spoken_script": [
            {"start_time": 0.0, "end_time": min(4.0, duration_seconds), "text": "测试口播一句。"}
        ],
        "replica_prompt": (
            "室内场景，一位讲解者面向镜头缓步介绍，镜头跟随，"
            f"整体时长约 {round(duration_seconds)} 秒。"
        ),
        "shots": [
            {
                "shot_id": "s1",
                "start_time": 0,
                "end_time": midpoint,
                "shot_type": "中景",
                "composition": "人物居中",
                "camera_motion": "固定机位",
                "subject": "讲解者",
                "person_count": 1,
                "action": "面向镜头讲解",
                "scene": "室内",
                "spoken_text": "测试口播一句。",
                "transition": "视频开始",
                "segment_kind": "ACTION_BEAT",
                "boundary_reason": "视频开始",
                "motion": {
                    "subject_motion_state": "STATIC",
                    "subject_direction": "in_place",
                    "subject_displacement": "无位移",
                    "hand_action": "双手自然垂下",
                    "camera_motion": "STATIC",
                    "relative_motion": "人物和摄影机均未移动",
                },
            },
            {
                "shot_id": "s2",
                "start_time": midpoint,
                "end_time": duration_seconds,
                "shot_type": "近景",
                "composition": "人物偏左",
                "camera_motion": "手持跟拍",
                "subject": "讲解者",
                "person_count": 1,
                "action": "侧身示意环境",
                "scene": "室内",
                "spoken_text": "",
                "transition": "无切换",
                "segment_kind": "ACTION_BEAT",
                "boundary_reason": "同一镜头内人物侧身示意",
                "motion": {
                    "subject_motion_state": "TURNING+GESTURING_ONLY",
                    "subject_direction": "in_place",
                    "subject_displacement": "无位移",
                    "hand_action": "右手示意环境",
                    "camera_motion": "HANDHELD_TRACKING",
                    "relative_motion": "摄影机跟随人物侧身动作",
                },
            },
        ],
    }


def parse_replica_prompt_payload(
    text: str,
    *,
    media_info: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """宽松校验长视频拆解出参：键与类型正确即可，多余的键不拒绝.

    与分镜链路的严格 ProviderShotCard 校验刻意不同：本链路没有逐段时间轴
    合同，唯一必须可靠的是「一段完整提示词」本身；摘要与口播缺字段时按
    空值落库，不因次要字段失败丢掉整次付费调用。禁词命中是唯一的硬拒绝；
    画幅/时长要素缺失与超长记入 warnings 随 payload 落库（方案 T10）。
    """
    try:
        # gemini-4-carbon 经网关的产出会把原始换行注进 JSON 键名与数字字面量
        # 中间（T15 同源缺陷，实测次次命中，"replica_prompt" 键名亦会被切断）。
        # 原剥离逻辑（剔原始换行）已并入 llm_json 宽容解析链：这里额外获得
        # 围栏/杂文本/尾逗号等形态的恢复能力，行为对既有形态完全兼容。
        payload, _parse_strategy = parse_llm_json(text)
    except (json.JSONDecodeError, ValueError) as exc:
        raise AnalysisProviderFailed(
            "长视频拆解结果格式无效，请重新拆解。",
            retryable=False,
        ) from exc
    if not isinstance(payload, dict):
        raise AnalysisProviderFailed("长视频拆解结果格式无效，请重新拆解。", retryable=False)
    prompt_text = payload.get("replica_prompt")
    if not isinstance(prompt_text, str) or not prompt_text.strip():
        raise AnalysisProviderFailed(
            "长视频拆解没有产出复刻提示词，请重新拆解。",
            retryable=False,
        )
    warnings: list[dict[str, str]] = []
    for word in _REPLICA_FORBIDDEN_WORDS:
        if word in prompt_text:
            raise AnalysisProviderFailed(
                "长视频拆解结果包含内部任务表述，不符合可直用提示词的要求，请重新拆解。",
                retryable=False,
                upstream_diagnostic={
                    "http_status": None,
                    "failure_phase": RESPONSE_FAILURE_PHASE,
                    "reason": "replica_prompt_forbidden_word",
                },
            )
    info = media_info or {}
    duration_seconds = info.get("duration_seconds")
    if isinstance(duration_seconds, int | float) and not isinstance(duration_seconds, bool):
        whole_seconds = int(duration_seconds)
        # 数字后不得紧跟字母：把 "30fps" 的 30 当成时长会漏报（评审变更集 #7）。
        # 「约 180 秒」的四舍五入写法合法，容忍 +1 秒。
        duration_numbers = "|".join(
            rf"(?<!\d){value}(?:\.\d+)?(?![a-zA-Z])" for value in (whole_seconds, whole_seconds + 1)
        )
        if not re.search(duration_numbers, prompt_text):
            warnings.append(
                {
                    "code": "REPLICA_DURATION_MISSING",
                    "message": f"提示词未写明视频时长（约 {whole_seconds} 秒）。",
                }
            )
    aspect_ratio = info.get("aspect_ratio")
    if isinstance(aspect_ratio, str) and aspect_ratio and aspect_ratio not in prompt_text:
        warnings.append(
            {
                "code": "REPLICA_ASPECT_RATIO_MISSING",
                "message": f"提示词未写明画幅（{aspect_ratio}），生成端可能按默认画幅出片。",
            }
        )
    if len(prompt_text) > _REPLICA_PROMPT_MAX_CHARS:
        warnings.append(
            {
                "code": "REPLICA_PROMPT_TOO_LONG",
                "message": "提示词超出建议长度，生成端可能截断或稀释画面细节。",
            }
        )
    summary_raw = payload.get("summary")
    # 键名同样可能被网关注入换行（如 "\nvisual_style"）：strip 后再按字段取值。
    summary_source = (
        {key.strip(): value for key, value in summary_raw.items() if isinstance(key, str)}
        if isinstance(summary_raw, dict)
        else {}
    )
    summary = {field: summary_source.get(field, "") for field in _REPLICA_PROMPT_SUMMARY_FIELDS}
    return {
        "schema_version": REPLICA_PROMPT_SCHEMA_VERSION,
        "summary": summary,
        "spoken_script": _normalize_replica_spoken_script(payload.get("spoken_script")),
        "replica_prompt": prompt_text,
        "warnings": warnings,
    }


@dataclass(init=False)
class FakeGemini:
    analysis_json: str | None = None
    requires_https_video_url = False

    def __init__(self, analysis_json: str | None = None) -> None:
        self.analysis_json = analysis_json

    def analyze(self, *, video_uri: str, duration_seconds: float) -> ProviderResponse:
        text = self.analysis_json or json.dumps(
            _default_analysis_payload(duration_seconds), ensure_ascii=True, sort_keys=True
        )
        return ProviderResponse(
            text=text,
            raw={"provider": "fake_gemini", "text": text},
        )

    def analyze_replica_prompt(
        self,
        *,
        video_uri: str,
        duration_seconds: float,
        media_info: dict[str, Any] | None = None,
    ) -> ProviderResponse:
        text = self.analysis_json or json.dumps(
            default_replica_prompt_payload(duration_seconds), ensure_ascii=True, sort_keys=True
        )
        return ProviderResponse(
            text=text,
            raw={"provider": "fake_gemini", "text": text},
        )

    def analyze_replica_storyboard(
        self,
        *,
        video_uri: str,
        duration_seconds: float,
        media_info: dict[str, Any] | None = None,
    ) -> ProviderResponse:
        text = self.analysis_json or json.dumps(
            default_replica_storyboard_payload(duration_seconds), ensure_ascii=True, sort_keys=True
        )
        return ProviderResponse(
            text=text,
            raw={"provider": "fake_gemini", "text": text},
        )


class AnalysisResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    analysis: VideoAnalysis
    provider_response_ref: dict[str, Any]
    generation_prompt: dict[str, Any] | None = None


_SOURCE_UNOBSERVED = re.compile(
    r"无法(?:观察|判断|确认|辨认|识别|听清)|看不清|音轨不可用|"
    r"(?:未(?:曾|能)?|没有|并未|无法|不能)(?:实际|直接|亲自)?"
    r"(?:观察|观看|看过|获取|访问|加载|读取|打开|检查)(?:到|过)?"
    r"(?:实际|这段|该|源)?(?:视频|音轨|画面)|"
    r"(?:根据|按|依据|基于)[^。；！？\n]{0,24}(?:预期|提示词|描述|文字)"
    r"[^。；！？\n]{0,24}(?:推测|推断|猜测|假设|估计)|"
    r"(?:仅|只能|只是)(?:推测|推断|猜测|假设|估计)|"
    r"\b(?:not|haven't|hasn't|didn't|cannot|can't|unable to)\s+(?:actually\s+)?"
    r"(?:watch(?:ed)?|view(?:ed)?|see(?:n)?|observe(?:d)?|access(?:ed)?|inspect(?:ed)?)"
    r"(?:\s+\w+){0,3}\s+(?:video|footage|clip)\b|"
    r"\b(?:inferred|guessed|assumed|estimated)\s+(?:(?:only|solely)\s+)?from\s+"
    r"(?:the\s+)?(?:prompt|description|expectation|text)\b|"
    r"cannot (?:observe|determine|verify)|not observed|unavailable|unknown|unclear",
    re.IGNORECASE,
)


def _source_observation_present(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and not _SOURCE_UNOBSERVED.search(value)
        and value.strip() not in {"符合预期", "已观察", "同上", "一致", "MATCH", "PASSED"}
    )


def _source_review_issue(code: str, message: str, shot_id: str = "") -> dict[str, str]:
    return {"code": code, "shot_id": shot_id, "message": message}


def _source_review_issues(
    payload: dict[str, Any], observations: Any, *, duration_seconds: float
) -> list[dict[str, str]]:
    shots = payload.get("shots", [])
    issues = list(payload.get("consistency_issues", [])) + storyboard_facts_review_gaps(shots)
    by_id: dict[str, dict[str, Any]] = {}
    malformed = not isinstance(observations, list)
    for observed in observations if isinstance(observations, list) else []:
        if not isinstance(observed, dict):
            malformed = True
            continue
        shot_id = observed.get("shot_id")
        if not isinstance(shot_id, str) or not shot_id or shot_id in by_id:
            malformed = True
            continue
        by_id[shot_id] = observed
    expected_ids = {str(shot.get("shot_id") or "") for shot in shots}
    if malformed or set(by_id) != expected_ids or "" in expected_ids:
        issues.append(
            _source_review_issue("SOURCE_REVIEW_INCOMPLETE", "源视频复核未覆盖全部分镜。")
        )
    previous_end: float | None = 0.0
    for shot in shots:
        shot_id = str(shot.get("shot_id") or "")
        observed = by_id.get(shot_id, {})
        start, end = _finite_number(shot.get("start_time")), _finite_number(shot.get("end_time"))
        obs_start = _finite_number(observed.get("start_time"))
        obs_end = _finite_number(observed.get("end_time"))
        if (
            start is None
            or previous_end is None
            or abs(start - previous_end) > TIMELINE_ROUNDING_TOLERANCE_SECONDS
        ):
            issues.append(
                _source_review_issue(
                    "SOURCE_REVIEW_INCOMPLETE", "复核分镜时间轴存在缺段或重叠。", shot_id
                )
            )
        previous_end = end
        interval_valid = (
            start is not None
            and end is not None
            and 0 <= start < end <= duration_seconds
            and obs_start is not None
            and obs_end is not None
            and 0 <= obs_start < obs_end <= duration_seconds
            and abs(obs_start - start) <= TIMELINE_ROUNDING_TOLERANCE_SECONDS
            and abs(obs_end - end) <= TIMELINE_ROUNDING_TOLERANCE_SECONDS
        )
        if not interval_valid or not all(
            _source_observation_present(observed.get(field))
            for field in ("visual_observation", "audio_observation")
        ):
            issues.append(
                _source_review_issue(
                    "SOURCE_REVIEW_INCOMPLETE",
                    "本段缺少覆盖完整时间区间的画面或音轨观察。",
                    shot_id,
                )
            )
        facts = shot.get("facts")
        if isinstance(facts, dict):
            current = [
                e
                for e in facts.get("evidence", [])
                if isinstance(e, dict) and e.get("status", "CURRENT") == "CURRENT"
            ]
            if any(e.get("source") == "MANUAL" for e in current) or any(
                e.get("source") in {"VIDEO", "AUDIO"}
                and not _source_observation_present(e.get("observation"))
                for e in current
            ):
                issues.append(
                    _source_review_issue(
                        "SOURCE_REVIEW_INCOMPLETE", "本段证据不能证明已独立观察源视频。", shot_id
                    )
                )
    if (
        previous_end is None
        or abs(previous_end - duration_seconds) > TIMELINE_ROUNDING_TOLERANCE_SECONDS
    ):
        issues.append(
            _source_review_issue("SOURCE_REVIEW_INCOMPLETE", "源视频复核尚未覆盖完整视频时长。")
        )
    return issues


def _source_response_audit(response: ProviderResponse) -> dict[str, Any]:
    # 仅保留白名单引用；不存适配器任意原始字段、请求头、密钥或签名地址。
    refs: dict[str, Any] = {}
    for key in ("provider", "model", "response_id", "finish_reason"):
        value = response.raw.get(key)
        if isinstance(value, str):
            refs[key] = _URL_PATTERN.sub("[已脱敏地址]", value)[:300]
    usage = _external_usage(response.raw.get("usage"))
    if usage:
        refs["usage"] = usage
    text = _URL_PATTERN.sub("[已脱敏地址]", response.text)
    return {
        "text": text[:ANALYSIS_REPAIR_MAX_CHARS],
        "truncated": len(text) > ANALYSIS_REPAIR_MAX_CHARS,
        "ref": refs,
    }


def review_source_storyboard(
    *,
    provider: VideoAnalysisProvider,
    video_uri: str,
    duration_seconds: float,
    initial_payload: dict[str, Any],
    initial_response: ProviderResponse,
    parse_payload: Callable[[str], dict[str, Any]],
    mode: str = "analysis",
    media_info: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """每份可用初稿独立观察源视频复核一次；失败保留已付费取得的初稿。"""
    selected = initial_payload
    audit = {"initial": _source_response_audit(initial_response)}
    initial_gaps = storyboard_facts_review_gaps(initial_payload.get("shots", []))
    review = SourceReview(
        status="UNAVAILABLE",
        attempted=False,
        issues=[
            _source_review_issue(
                "SOURCE_REVIEW_UNAVAILABLE", "源视频事实复核暂未完成，已保留拆解结果。"
            )
        ],
    )
    reviewer = getattr(provider, "review_consistency", None)
    if callable(reviewer):
        try:
            kwargs: dict[str, Any] = {
                "video_uri": video_uri,
                "duration_seconds": duration_seconds,
                "analysis": {
                    key: value
                    for key, value in initial_payload.items()
                    if key not in {"source_review", "provider_response_ref", "consistency_issues"}
                },
                "issues": list(initial_payload.get("consistency_issues", [])) + initial_gaps,
            }
            if mode != "analysis":
                kwargs.update(mode=mode, media_info=media_info)
            # 自定义服务适配器未暴露物理请求标记时，以调用复核方法作为可观测尝试边界。
            review.attempted = True
            response = reviewer(**kwargs)
            audit["source_review"] = _source_response_audit(response)
            review.status = "INCOMPLETE"
            raw, _ = parse_llm_json(response.text)
            if not isinstance(raw, dict):
                raise ValueError("源视频复核结果必须为对象")
            candidate = raw.get("analysis", raw)
            proposed = parse_payload(json.dumps(candidate, ensure_ascii=False))
            review.issues = _source_review_issues(
                proposed, raw.get("review_observations"), duration_seconds=duration_seconds
            )
            review.status = "INCOMPLETE" if review.issues else "PASSED"
            # 未实际观察或存在矛盾的复核不能覆盖已付费初稿并新增硬性暂停；
            # 其原始文本仍留在审计中。
            # 只有证据齐全时才接受修订；真实观察后的局部未知可以保留。
            # 不按问题代码差集比较，避免同一缺项代码掩盖更大范围的证据丢失。
            if all(issue["code"] == "FACTS_UNKNOWN" for issue in review.issues):
                selected = proposed
        except Exception as exc:  # noqa: BLE001 — 复核失败必须保留可用初稿
            selected = initial_payload
            if "source_review" in audit:
                review.status = "INCOMPLETE"
                review.issues = [
                    _source_review_issue(
                        "SOURCE_REVIEW_INCOMPLETE", "源视频复核结果不完整，已保留初稿供核对。"
                    )
                ]
            logger.warning("%s 源视频事实复核未完成（%s）", analysis_log_ref(), type(exc).__name__)
        finally:
            if isinstance(provider, ApilioGemini):
                review.attempted = provider.source_review_attempted
    selected = {**selected, "source_review": review.model_dump(mode="json")}
    return selected, _provider_response_ref(audit)


def analyze_video(
    *,
    video_uri: str,
    video_duration_seconds: float,
    provider: VideoAnalysisProvider,
    on_provider_result: Callable[[], None] | None = None,
    generation_context: dict[str, Any] | None = None,
    generation_media: list[dict[str, Any]] | None = None,
    analysis_guidance: dict[str, Any] | None = None,
) -> AnalysisResult:
    from app.h3_prompts import analysis_prompt_result

    if isinstance(provider, ApilioGemini) and (
        generation_context is not None or analysis_guidance is not None
    ):
        provider_context = generation_context or {
            "mode": None,
            "duration_seconds": video_duration_seconds,
            "generation_assets": [],
            "issues": [],
            "media_info": {},
        }
        response = provider.analyze_with_context(
            video_uri=video_uri,
            duration_seconds=video_duration_seconds,
            context=provider_context,
            media=generation_media or [],
            analysis_guidance=analysis_guidance,
        )
    else:
        response = provider.analyze(video_uri=video_uri, duration_seconds=video_duration_seconds)
    if on_provider_result is not None:
        on_provider_result()

    def _unwrap_analysis_payload(
        payload_text: str, *, allow_invalid_facts: bool = False
    ) -> tuple[VideoAnalysis, Any]:
        # 宽容解析链（llm_json）：裸换行剥离只是其中一级，另覆盖 markdown
        # 围栏、前后杂文本、尾随逗号等已知形态；strategy 供运维统计注入率。
        payload, parse_strategy = parse_llm_json(payload_text)
        if parse_strategy != "raw":
            logger.warning(
                "%s 拆解响应走了宽容解析恢复（strategy=%s），原始解析未通过",
                analysis_log_ref(),
                parse_strategy,
            )
        candidate = None
        if isinstance(payload, dict) and payload.get("schema_version") == "analysis-h3.v1":
            candidate = payload.get("generation_prompt")
            payload = payload.get("analysis")
        if not isinstance(payload, dict):
            raise ValueError("analysis must be an object")
        if _analysis_payload_is_empty(payload):
            raise EmptyAnalysisPayload("analysis payload carries no content")
        if generation_context is not None:
            for key, value in generation_context.get("media_info", {}).items():
                if key in ("fps", "resolution", "aspect_ratio"):
                    payload[key] = value
        analysis = parse_analysis_response(
            json.dumps(payload),
            duration_seconds=video_duration_seconds,
            allow_invalid_facts=allow_invalid_facts,
        )
        return analysis, candidate

    try:
        analysis, candidate = _unwrap_analysis_payload(response.text, allow_invalid_facts=True)
    except EmptyAnalysisPayload as exc:
        # 空壳不是格式问题：重问「只修格式」只会把空内容再抄一遍，白烧一次
        # 付费调用（2026-11-20 实测修复后仍是空串 + shots:[]）。直接按
        # 「上游没给内容」归类，允许用户重试，并给出与事实一致的文案。
        logger.warning("%s 拆解返回空结果：上游未产出任何分析内容", analysis_log_ref())
        raise AnalysisProviderFailed(
            "拆解服务未返回有效分析内容，请重新拆解。",
            failure_phase=RESPONSE_FAILURE_PHASE,
            retryable=True,
            upstream_diagnostic={
                "http_status": None,
                "failure_phase": RESPONSE_FAILURE_PHASE,
                "reason": "empty_analysis",
            },
        ) from exc
    except (json.JSONDecodeError, ValidationError, ValueError) as exc:
        logger.warning("Video analysis validation failed: %s", _validation_diagnostic(exc))
        # P2 re-ask：把坏输出与解析错误喂回同模型定向修复一次（纯文本调用，
        # 不重看视频；每任务至多一次）。修复成功则任务照常完成，仍失败才
        # 按格式无效拒绝——「未自动调用付费修复」的保守语义升级为「已自动
        # 尝试一次格式修复」。
        repaired_text: str | None = None
        reask_error: Exception | None = None
        if hasattr(provider, "repair_json"):
            if len(response.text) > ANALYSIS_REPAIR_MAX_CHARS:
                raise AnalysisProviderFailed(
                    "拆解结果格式无效且内容过长，未发起自动修复；请重新拆解。"
                ) from exc
            try:
                repaired_response = provider.repair_json(
                    broken_text=response.text,
                    error_message=_validation_diagnostic(exc),
                    max_tokens=_analysis_max_tokens(video_duration_seconds),
                )
                repaired_text = repaired_response.text
            except Exception as reask_exc:  # noqa: BLE001 — 修复失败按原样拒绝
                reask_error = reask_exc
                logger.warning(
                    "%s 格式修复重问失败：%s",
                    analysis_log_ref(),
                    type(reask_exc).__name__,
                )
        if repaired_text is not None:
            try:
                analysis, candidate = _unwrap_analysis_payload(
                    repaired_text, allow_invalid_facts=True
                )
                logger.warning(
                    "%s 格式修复重问成功，拆解结果已恢复",
                    analysis_log_ref(),
                )
            except EmptyAnalysisPayload as still_empty:
                # 修复后仍为空 = 上游确实没产出内容，按空结果归类（可重试），
                # 不能谎称「格式修复失败」。
                logger.warning("%s 格式修复后仍为空结果：上游未产出分析内容", analysis_log_ref())
                raise AnalysisProviderFailed(
                    "拆解服务未返回有效分析内容，请重新拆解。",
                    failure_phase=RESPONSE_FAILURE_PHASE,
                    retryable=True,
                    upstream_diagnostic={
                        "http_status": None,
                        "failure_phase": RESPONSE_FAILURE_PHASE,
                        "reason": "empty_analysis_after_repair",
                    },
                ) from still_empty
            except (json.JSONDecodeError, ValidationError, ValueError) as revalidated:
                logger.warning(
                    "Video analysis validation failed after re-ask: %s",
                    _validation_diagnostic(revalidated),
                )
                raise AnalysisProviderFailed(
                    "拆解结果格式无效，自动修复未成功；请重新拆解。"
                ) from revalidated
        else:
            detail = (
                f"（格式修复重问失败：{type(reask_error).__name__}）"
                if reask_error is not None
                else "（已自动尝试一次格式修复，未成功）"
                if hasattr(provider, "repair_json")
                else ""
            )
            raise AnalysisProviderFailed(f"拆解结果格式无效{detail}；请重新拆解。") from exc
    reviewed_payload, response_ref = review_source_storyboard(
        provider=provider,
        video_uri=video_uri,
        duration_seconds=video_duration_seconds,
        initial_payload=analysis.model_dump(mode="json"),
        initial_response=response,
        parse_payload=lambda text: _unwrap_analysis_payload(text)[0].model_dump(mode="json"),
    )
    analysis = VideoAnalysis.model_validate(reviewed_payload)
    generation_prompt = None
    if generation_context is not None:
        try:
            generation_prompt = analysis_prompt_result(
                candidate, context=generation_context, analysis=analysis.model_dump(mode="json")
            )
        except (ValidationError, ValueError, TypeError):
            generation_prompt = {
                "mode": generation_context["mode"],
                "status": "INVALID",
                "prompt_text": None,
                "issues": [
                    {
                        "code": "H3_RESPONSE_INVALID",
                        "message": "H3 提示词格式无效，已保留分镜分析。",
                    }
                ],
            }
    return AnalysisResult(
        analysis=analysis,
        generation_prompt=generation_prompt,
        provider_response_ref=response_ref,
    )


def _normalize_provider_shots(shots: list[Any], *, allow_invalid_facts: bool = False) -> list[Any]:
    normalized: list[Any] = []
    for shot in shots:
        if not isinstance(shot, dict):
            normalized.append(shot)
            continue
        try:
            normalized.extend(normalize_storyboard_shots([shot], preserve_observations=True))
        except ValidationError:
            if not allow_invalid_facts:
                raise
            # 保留不合法的原始对象及硬性矛盾；纯文本修复不得补造缺少的观察。
            normalized.append(shot)
    return normalized


def parse_analysis_response(
    text: str, *, duration_seconds: float, allow_invalid_facts: bool = False
) -> VideoAnalysis:
    payload = json.loads(text)
    if not isinstance(payload, dict):
        raise ValueError("analysis response must be a JSON object")
    _normalize_timeline_rounding(payload, duration_seconds=duration_seconds)
    payload["duration_seconds"] = duration_seconds
    # 问题列表是服务端证据，不能采信模型或旧调用者传入的空列表。
    payload.pop("consistency_issues", None)
    payload.pop("source_review", None)
    shots = payload.get("shots")
    if isinstance(shots, list):
        payload["shots"] = _normalize_provider_shots(shots, allow_invalid_facts=allow_invalid_facts)
        for shot in payload["shots"]:
            ProviderShotCard.model_validate(shot)
    analysis = _with_original_script_fallback(VideoAnalysis.model_validate(payload))
    analysis.consistency_issues = storyboard_consistency_issues(
        [shot.model_dump(mode="json") for shot in analysis.shots], analysis.original_script
    )
    return analysis


def _with_original_script_fallback(analysis: VideoAnalysis) -> VideoAnalysis:
    """校验通过后，空 original_script 用分段台词回填。

    服务商偶尔把口播正确切进各段 ``spoken_text``，却把全片 ``original_script``
    留成空串；不兜底时爆款复刻页文案栏空白（前端直用空串）。这里与
    ``generation.py`` 的 ``full_text = original_script or "".join(spoken_texts)``
    编译兜底语义对齐，前端展示、提示词编译与历史恢复因此拿到同一份文案。

    源片确实无口播（分段台词也为空）时保持空字符串，不制造假文案。
    """
    if analysis.original_script.strip():
        return analysis
    joined = "".join(shot.spoken_text for shot in analysis.shots)
    if not joined.strip():
        return analysis
    return analysis.model_copy(update={"original_script": joined})


def _normalize_timeline_rounding(
    payload: dict[str, Any],
    *,
    duration_seconds: float,
) -> None:
    """Snap harmless provider rounding to the ffprobe-canonical timeline.

    The prompt and ffprobe can represent the same instant with different
    decimal precision (for example 12.067 versus 12.066667).  Only boundaries
    within a small frame-scale window are adjusted; larger overlaps and overruns remain schema
    errors so genuinely broken analyses still fail closed.
    """
    shots = payload.get("shots")
    if not isinstance(shots, list) or not shots:
        return

    previous_end = 0.0
    for index, shot in enumerate(shots):
        if not isinstance(shot, dict):
            continue
        start_time = _finite_number(shot.get("start_time"))
        if start_time is not None:
            expected_start = 0.0 if index == 0 else previous_end
            if abs(start_time - expected_start) <= TIMELINE_ROUNDING_TOLERANCE_SECONDS:
                shot["start_time"] = expected_start
        end_time = _finite_number(shot.get("end_time"))
        if end_time is not None:
            if index == len(shots) - 1 and (
                abs(end_time - duration_seconds) <= TIMELINE_ROUNDING_TOLERANCE_SECONDS
            ):
                end_time = duration_seconds
                shot["end_time"] = duration_seconds
            previous_end = end_time


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _canonical_duration_text(duration_seconds: float) -> str:
    return f"{duration_seconds:.6f}".rstrip("0").rstrip(".")


def _validation_diagnostic(exc: Exception) -> str:
    """Return field/type-only diagnostics without logging provider content."""
    if isinstance(exc, ValidationError):
        issues: list[str] = []
        for item in exc.errors(include_url=False, include_input=False)[:8]:
            location = ".".join(str(part) for part in item.get("loc", ())) or "root"
            issues.append(f"{location}:{item.get('type', 'validation_error')}")
        return "validation:" + ",".join(issues)
    if isinstance(exc, json.JSONDecodeError):
        return f"json_decode:line={exc.lineno}:column={exc.colno}"
    return type(exc).__name__


def is_https_video_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme == "https" and bool(parsed.hostname)


def storyboard_facts_instruction() -> str:
    return (
        "规范化事实合同（优先于旧字段描述）：每段新增 facts，schema_version 固定为 "
        "storyboard.facts.v1。先独立观察源片并填写 facts，再从同一事实派生旧 "
        "subject/person_count/action/motion/camera_motion/segment_kind/transition/boundary_reason；"
        "这些旧字段仅为兼容展示，不另作一套事实。不得把目标人物、换景、目标时长或改写文案混入源片。\n"
        "facts 的完整字段：\n"
        "camera_shot_id：真实摄影镜头编号 c1/c2…；同镜头连续动作阶段共用编号。\n"
        "entry_boundary：VIDEO_START/CUT/DISSOLVE/CONTINUOUS/UNKNOWN；只有真实剪辑改变镜头编号，"
        "动作阶段不等于切镜；未知不猜切镜。\n"
        "subjects：[{subject_id,label,kind,visibility}]，subject_id 为同一人物/物体稳定编号；"
        "kind=PERSON/OBJECT；visibility=VISIBLE/PARTIAL/OFFSCREEN/UNKNOWN，表示本段内是否曾可见。"
        "不同可见真人并集派生 person_count，未知可见性时人数为 null；镜像不重复计算。\n"
        "primary_subject_id：主要主体编号或 null，不把配角动作套到主角。\n"
        "第一镜头（首段）能辨认主要人物时，把此人当时可见的位置或衣着写入 "
        "primary_subject_id 对应的 facts.subjects[].label，标签与 subject 逐字一致。"
        "用“画面左侧/右侧/中间/前排/后排/正中”等位置，或“身穿/身着/穿着/戴着/手持/手拿”"
        "等可见线索唯一定位；不用“人/人物/多人/一群人/讲解者/男子/女子”等泛称，"
        "也不要用“和/与/以及/、”把多人拼成一句。"
        "多人同框时标签须能单独定位一人，例如“画面右侧身穿蓝色上衣的主讲人”。"
        "其他人物也要逐一记录，不得为突出主角而减少人数。"
        "无法确认时保留未知，不猜方位、衣着或人选，主要主体不明时 primary_subject_id 为 null。\n"
        "actions：每个主体至多一项 [{subject_id,description,translation,gait,turning,gesture,"
        "direction,path,hand_detail}]。description 保留明确属于该主体的原始动作观察；"
        "translation=STATIONARY/MOVING/UNKNOWN；gait=NONE/WALKING/RUNNING/UNKNOWN/NOT_APPLICABLE；"
        "turning=NONE/TURNING/UNKNOWN；gesture=NONE/GESTURING/UNKNOWN/NOT_APPLICABLE。"
        "位移、步态、转身、手势分别记录，可同时发生；原地踏步为 STATIONARY+WALKING，"
        "移动但下肢遮挡为 MOVING+UNKNOWN，不猜行走也不改成静止。"
        "direction=toward_camera/away_from_camera/left/right/lateral/in_place/none/unknown；"
        "path 写实际起终点和路径，hand_detail 写可见手部动作，未知明确说明。\n"
        "camera：{motion,detail}，motion=STATIC/PUSH_IN/PULL_BACK/HANDHELD_TRACKING/PAN/TILT/"
        "FOLLOW/ORBIT/CRANE_UP/CRANE_DOWN/ZOOM_IN/ZOOM_OUT/UNKNOWN；detail 写实际观察依据。\n"
        "relative_motion：人物、物体与摄影机之间实际相对运动的文字观察。\n"
        "evidence：[{source,fields,start_time,end_time,observation,status}]；source=VIDEO/AUDIO/METADATA，"
        "不得冒充 MANUAL；status=CURRENT；fields 是非空被支持字段数组，例如 subjects/actions/"
        "camera/entry_boundary/relative_motion/spoken_text，"
        "允许 actions.p1.translation 这类具体路径。"
        "时间为该分镜源片区间内实际观察秒数；observation 写具体看见或听见的事实。"
        "视觉事实只能用 VIDEO 支持，台词只能用 AUDIO 支持，不把画面字幕当成说过的话；"
        "无口播也描述实际音轨。无法观察时保留未知或证据空数组，不能为填满 JSON 编造。\n"
        "旧 motion 由主要主体 facts 派生：移动但步态不明用 MOVING，行走同时手势用 "
        "WALKING+GESTURING_ONLY；全静止才 STATIC；无人物和物体运动分别记录。"
        "entry_boundary=UNKNOWN 时旧 segment_kind=null。未知字段不是静止。"
        "不输出 source_review 或自报已通过复核；复核状态仅由服务端计算。\n"
    )


def analysis_instruction(duration_seconds: float) -> str:
    canonical_duration = _canonical_duration_text(duration_seconds)
    return (
        "分析这条参考短视频，只返回合法 JSON 对象，不要 markdown 代码块。\n"
        "JSON 结构：summary, aspect_ratio, resolution, fps, theme, visual_style, "
        "pace, camera_language, color_tone, original_script, shots。\n"
        "shots 内每个镜头必须包含 shot_id, start_time, end_time, shot_type, "
        "composition, camera_motion, subject, person_count, action, scene, "
        "scene_dressing, scene_lighting, wardrobe_pose_detail, ambient_sound, "
        "music_style_hint, spoken_text, transition, motion, segment_kind, "
        "boundary_reason。shots 的业务含义是可执行时间段，"
        "既可以来自真实剪辑切点，也可以来自同一连续镜头内的动作或语义阶段变化；"
        "时间段必须从 0 秒开始、连续覆盖全片、互不重叠且不得留空洞。\n"
        f"已验证的视频总时长为 {canonical_duration} 秒；最后一个镜头的 end_time "
        f"必须精确等于 {canonical_duration}。\n"
        "除 shot_id 和枚举值外，所有文本字段一律用中文填写。\n"
        "第一镜头的 subject 必须能在画面中唯一定位：写明“画面左侧/右侧/中间/前排/后排/正中”"
        "等位置或“身穿/穿着/戴着/手持”等穿着持有线索；禁用“人/人物/多人/讲解者/男子/女子”"
        "等泛称，也不要用“和/与/以及/、”把多人拼成一句；带 facts 时该要求同样适用于 "
        "primary_subject_id 指向的 subject.label。\n"
        "\n"
        "motion 是结构化运动描述，每个镜头都必须完整填写以下六个字段：\n"
        "- subject_motion_state（人物运动状态，枚举）：STATIC 静止 / WALKING 行走 / "
        "RUNNING 跑动 / TURNING 转身 / GESTURING_ONLY 仅手势站位不动 / "
        "OBJECT_MOTION 仅物体运动 / NO_PERSON 无人物 / UNKNOWN 无法判断；并列主态用“+”连接，"
        "如 WALKING+GESTURING_ONLY（边走边做手势），位移与手势同等主导时"
        "不得只留其一；\n"
        "- subject_direction（人物位移方向，枚举）：toward_camera 向镜头 / "
        "away_from_camera 背离镜头 / left 向画面左 / right 向画面右 / lateral 横向 / "
        "in_place 原地 / none 无 / unknown 无法判断；\n"
        "- subject_displacement（位移幅度，中文）：如“向镜头走近两三步”“无位移”；\n"
        "- hand_action（左右手动作，中文）：如“双臂随步态交替自然摆动，不指点不握拳”；\n"
        "- camera_motion（机位运动，枚举）：STATIC 固定 / PUSH_IN 推近 / PULL_BACK 拉远 / "
        "HANDHELD_TRACKING 手持跟拍 / PAN 横摇 / TILT 纵摇 / FOLLOW 跟随 / "
        "ORBIT 环绕 / CRANE_UP 升镜 / CRANE_DOWN 降镜 / ZOOM_IN 光学变焦推近 / "
        "ZOOM_OUT 光学变焦拉远 / UNKNOWN 无法判断；机位在动时禁止填 STATIC；\n"
        "- relative_motion（人物与摄影机相对运动，中文）：如“人物逐渐靠近镜头，画面占比增大”。\n"
        "\n"
        "color_tone（全片主色调，中文，如“暖橙偏黄，高对比”）用于统一整条视频的视觉风格锚点。\n"
        "scene_dressing（该镜头背景陈设/道具，中文，如“木质工作台，墙面挂满工具”）、"
        "scene_lighting（该镜头光线方向与质感，中文，如“侧逆光，硬光源，高反差”）、"
        "ambient_sound（该镜头环境音，中文，如“雨声，远处车流”）、"
        "music_style_hint（该镜头配乐风格倾向，中文，如“轻电子，节奏偏快”）"
        "均需逐镜头填写，不得只写“无”敷衍，除非画面确实无背景陈设/无环境声可辨识。\n"
        "wardrobe_pose_detail（该镜头人物非身份类外观细节，中文）：只描述服装款式、"
        "配饰、姿态动作等不涉及身份识别的信息，严禁描述面部长相、五官、发型等身份特征；"
        "无人物出镜的镜头写“无人物出镜”。\n"
        "\n"
        "关键规则：\n"
        "-1. person_count 必须统计该时间段画面内所有可见真人（包括局部露出者）；"
        "同一人的镜面反射不重复计数，海报、照片和屏幕中的人物不计数。\n"
        "0. 先逐段核对全片的真实剪辑边界，再在连续镜头内按清晰的动作、"
        "站位或运镜阶段变化细分。段数服从实际内容，不设固定目标；"
        "不得为了凑数制造不存在的切镜或动作。真实切镜填写 "
        "segment_kind=SHOT_CUT，同镜头内阶段变化填写 segment_kind=ACTION_BEAT，"
        "boundary_reason 用中文说明拆分原因。\n"
        "1. 人物位移、行走、寻找目标、走近或离开画面是首要产出，必须优先记录；"
        "分段边界不得默认落在静止姿态上。运动状态发生转换（如行走→停下、"
        "转身→面向镜头、寻找→发现）时应当分段，不要合并成一段笼统描述。\n"
        "2. 人物在镜头内移动（行走、跑动、转身）时，subject_motion_state 必须选对应"
        "运动状态，action 必须写明运动方向与幅度；不得把移动中的人物概括成“说话”或"
        "“站立”。人物运动与机位运动分别观察：固定机位可以拍到行走的人，"
        "跟拍时人物画面占比不变也不代表人物静止。\n"
        "3. 人物确实静止时选 STATIC，不得凭空增加运动。\n"
        "4. 无人物出镜的镜头 subject_motion_state 选 NO_PERSON 或 OBJECT_MOTION，"
        "文本字段写“无人物出镜”。\n"
        "4a. STATIC、NO_PERSON、OBJECT_MOTION、UNKNOWN 必须单独使用，"
        "WALKING 与 RUNNING 不并列；先走后停必须按实际阶段拆分，不能用“+”混合时间先后。"
        "motion 只描述 subject 指定的主体，不能混入配角动作；否定、计划、旁白不等于已发生动作。\n"
        "4b. shot_id 必须唯一；transition 表示进入本段的方式，ACTION_BEAT 不得写硬切。"
        "首段是视频开始。人数、人物动作、运动类别和机位文字描述必须一致；"
        "original_script 与按时间拼接的 spoken_text 忽略排版空白和普通标点后必须一致，"
        "小数点、正负号和百分比单位仍须准确。\n"
        "5. wardrobe_pose_detail 一旦出现任何面部/五官/发型描述视为不合规，必须"
        "改写为纯服装、配饰、姿态描述。\n"
    ) + storyboard_facts_instruction()


def create_analysis_version(
    conn: BusinessConnection,
    *,
    project_id: str,
    asset_id: str,
    asset_uri: str,
    created_by_user_id: str,
    result: AnalysisResult,
    commit: bool = True,
) -> BusinessRow:
    return insert_version(
        conn,
        project_id=project_id,
        asset_id=asset_id,
        kind=ANALYSIS_KIND,
        created_by_user_id=created_by_user_id,
        payload=analysis_version_payload(
            asset_id=asset_id,
            asset_uri=asset_uri,
            result=result,
        ),
        commit=commit,
    )


def create_or_recover_analysis_version(
    conn: BusinessConnection,
    *,
    project_id: str,
    asset_id: str,
    asset_uri: str,
    created_by_user_id: str,
    result: AnalysisResult,
) -> tuple[BusinessRow, bool]:
    """Create one analysis version, or reuse the winner of a concurrent recovery."""
    try:
        existing = find_analysis_version_for_asset(
            conn,
            project_id=project_id,
            asset_id=asset_id,
        )
        if existing is not None:
            conn.commit()
            return existing, False
        row = _insert_version(
            conn,
            project_id=project_id,
            asset_id=asset_id,
            kind=ANALYSIS_KIND,
            created_by_user_id=created_by_user_id,
            payload=analysis_version_payload(
                asset_id=asset_id,
                asset_uri=asset_uri,
                result=result,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return row, True


def find_analysis_version_for_asset(
    conn: BusinessConnection,
    *,
    project_id: str,
    asset_id: str,
) -> BusinessRow | None:
    row = conn.execute(
        """
        SELECT id, project_id, asset_id, kind, version_number, payload_json,
               created_by_user_id, created_at
        FROM versions
        WHERE project_id = %s AND asset_id = %s AND kind = %s
        ORDER BY version_number DESC
        LIMIT 1
        """,
        (project_id, asset_id, ANALYSIS_KIND),
    ).fetchone()
    return None if row is None else cast(BusinessRow, row)


def analysis_version_payload(
    *,
    asset_id: str,
    asset_uri: str,
    result: AnalysisResult,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "analysis": result.analysis.model_dump(mode="json"),
        "source_asset": {"id": asset_id, "storage_uri": asset_uri},
        "provider_response_ref": result.provider_response_ref,
        "generation_prompt": result.generation_prompt,
    }


def _changed_fact_paths(before: dict[str, Any], after: dict[str, Any]) -> set[str]:
    changed = {
        key
        for key in before.keys() | after.keys()
        if key not in {"subjects", "actions", "camera", "evidence"}
        and before.get(key) != after.get(key)
    }
    for group in ("subjects", "actions"):
        old_rows = {row["subject_id"]: row for row in before.get(group, [])}
        new_rows = {row["subject_id"]: row for row in after.get(group, [])}
        for subject_id in old_rows.keys() | new_rows.keys():
            old, new = old_rows.get(subject_id), new_rows.get(subject_id)
            prefix = f"{group}.{subject_id}"
            if old is None or new is None:
                changed.add(prefix)
                if group == "subjects":
                    changed.add(f"actions.{subject_id}")
                continue
            changed.update(
                f"{prefix}.{key}" for key in old.keys() | new.keys() if old.get(key) != new.get(key)
            )
            if group == "subjects" and old.get("kind") != new.get("kind"):
                changed.update({prefix, f"actions.{subject_id}"})
    old_camera, new_camera = before.get("camera", {}), after.get("camera", {})
    changed.update(
        f"camera.{key}"
        for key in old_camera.keys() | new_camera.keys()
        if old_camera.get(key) != new_camera.get(key)
    )
    return changed


def _stale_changed_shot_evidence(
    previous_shots: list[dict[str, Any]], shots: list[dict[str, Any]]
) -> None:
    previous = {shot["shot_id"]: shot for shot in previous_shots}
    for shot in shots:
        facts = shot.get("facts")
        if not isinstance(facts, dict):
            continue
        before = previous.get(shot["shot_id"])
        old_facts = before.get("facts") if before else None
        whole_segment = (
            before is None
            or not isinstance(old_facts, dict)
            or any(before.get(key) != shot.get(key) for key in ("start_time", "end_time"))
        )
        changed: set[str] = set()
        if isinstance(old_facts, dict):
            changed = _changed_fact_paths(old_facts, facts)
        speech_changed = before is not None and before.get("spoken_text") != shot.get("spoken_text")
        if speech_changed:
            changed.add("spoken_text")
        audio_changed = before is not None and any(
            before.get(key) != shot.get(key) for key in ("ambient_sound", "music_style_hint")
        )
        visual_changed = before is not None and any(
            before.get(key) != shot.get(key)
            for key in (
                "shot_type",
                "composition",
                "scene",
                "scene_dressing",
                "scene_lighting",
                "wardrobe_pose_detail",
            )
        )
        for evidence in facts.get("evidence", []):
            if evidence.get("source") == "MANUAL":
                continue
            fields = evidence.get("fields", [])
            affected = any(
                field == key or field.startswith(key + ".") or key.startswith(field + ".")
                for field in fields
                for key in changed
            )
            if (
                whole_segment
                or affected
                or evidence.get("source") == "AUDIO"
                and (speech_changed or audio_changed)
                or evidence.get("source") == "VIDEO"
                and visual_changed
            ):
                evidence["status"] = "STALE"


def create_shot_card_version(
    conn: BusinessConnection,
    *,
    analysis_version: BusinessRow,
    created_by_user_id: str,
    shots: list[ShotCard],
    manually_reviewed: bool = False,
    commit: bool = True,
) -> BusinessRow:
    source_payload = json.loads(str(analysis_version["payload_json"]))
    analysis_payload = source_payload["analysis"]
    shot_payloads = [shot.model_dump(mode="json") for shot in shots]
    if manually_reviewed:
        shot_payloads = normalize_storyboard_shots(shot_payloads)
    joined_script = "".join(shot.spoken_text for shot in shots)
    # 自动卡保留源分析的矛盾证据；用户确认后分段台词成为这一版卡的唯一全文来源。
    original_script = (
        joined_script
        if manually_reviewed
        else str(analysis_payload.get("original_script") or joined_script)
    )
    source_review = analysis_payload.get("source_review")
    if manually_reviewed:
        try:
            original_shots = [
                ShotCard.model_validate(shot).model_dump(mode="json")
                for shot in normalize_storyboard_shots(analysis_payload.get("shots", []))
            ]
            changed = original_shots != shot_payloads or original_script != str(
                analysis_payload.get("original_script") or ""
            )
        except (ValidationError, ValueError, TypeError):
            changed = True
            original_shots = []
        if changed:
            # 人工改事实不能改变旧观察；相关证据保留供追溯，但不继续证明新内容。
            _stale_changed_shot_evidence(original_shots, shot_payloads)
            source_review = SourceReview(
                status="INCOMPLETE",
                attempted=False,
                issues=[
                    _source_review_issue(
                        "SOURCE_REVIEW_STALE", "分镜内容已修改，原源视频复核不再代表当前版本。"
                    )
                ],
            ).model_dump(mode="json")
    payload = {
        "schema_version": SCHEMA_VERSION,
        "source_analysis_version_id": str(analysis_version["id"]),
        "duration_seconds": analysis_payload["duration_seconds"],
        # 顶层风格字段随镜头卡一起落库，否则 H3 Prompt 编译层的 style 段
        # 在正式保存后的镜头卡上永远读不到（分析版本本身不会再被读取）。
        "theme": analysis_payload.get("theme"),
        "visual_style": analysis_payload.get("visual_style"),
        "pace": analysis_payload.get("pace"),
        "camera_language": analysis_payload.get("camera_language"),
        "color_tone": analysis_payload.get("color_tone"),
        "shots": shot_payloads,
        "original_script": original_script,
        "manually_reviewed": manually_reviewed,
        "source_review": source_review,
        "consistency_issues": storyboard_consistency_issues(shot_payloads, original_script),
    }
    return insert_version(
        conn,
        project_id=str(analysis_version["project_id"]),
        asset_id=None
        if analysis_version["asset_id"] is None
        else str(analysis_version["asset_id"]),
        kind=SHOT_CARD_KIND,
        created_by_user_id=created_by_user_id,
        payload=payload,
        commit=commit,
    )


def validate_shot_cards(shots: list[dict[str, Any]], *, duration_seconds: float) -> list[ShotCard]:
    facts_issues = storyboard_facts_issues(shots)
    if facts_issues:
        raise StoryboardConsistencyError(facts_issues)
    shots = normalize_storyboard_shots(shots)
    analysis = VideoAnalysis(
        summary="manual shot cards",
        duration_seconds=duration_seconds,
        aspect_ratio="manual",
        resolution="manual",
        fps=1,
        theme="manual",
        visual_style="manual",
        pace="manual",
        camera_language="manual",
        original_script="",
        shots=[ShotCard.model_validate(shot) for shot in shots],
    )
    issues = storyboard_consistency_issues(
        [shot.model_dump(mode="json") for shot in analysis.shots]
    )
    if issues:
        raise StoryboardConsistencyError(issues)
    return analysis.shots


def insert_version(
    conn: BusinessConnection,
    *,
    project_id: str,
    asset_id: str | None,
    kind: str,
    created_by_user_id: str,
    payload: dict[str, Any],
    commit: bool = True,
) -> BusinessRow:
    row = _insert_version(
        conn,
        project_id=project_id,
        asset_id=asset_id,
        kind=kind,
        created_by_user_id=created_by_user_id,
        payload=payload,
    )
    if commit:
        conn.commit()
    return row


def find_latest_analysis_task(
    conn: BusinessConnection,
    *,
    project_id: str,
    asset_id: str,
) -> BusinessRow | None:
    row = conn.execute(
        """
        SELECT * FROM analysis_tasks
        WHERE project_id = %s AND asset_id = %s
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        (project_id, asset_id),
    ).fetchone()
    return None if row is None else cast(BusinessRow, row)


def enqueue_analysis_task(
    conn: BusinessConnection,
    *,
    project_id: str,
    asset_id: str,
    created_by_user_id: str,
    duration_seconds: float,
    generation_context: dict[str, Any] | None = None,
    request_id: str | None = None,
    pricing_snapshot: dict[str, Any] | None = None,
) -> tuple[BusinessRow, bool]:
    """Enqueue one analysis task, stamping the caller's request id.

    ``request_id`` is the API request that asked for the analysis (P0-1
    logging correlation key). It travels with the task row so the desktop
    failure card and support can name both the task and the request that
    created it, instead of grepping the API log first.
    """
    if generation_context is None:
        from app.auth import CurrentUser, Role
        from app.h3_prompts import GenerationContext
        from app.prompt_context import resolve_context

        user = conn.execute(
            "SELECT id, username, display_name, role FROM users WHERE id=%s", (created_by_user_id,)
        ).fetchone()
        if user is None:
            raise ValueError("analysis owner no longer exists")
        actor = CurrentUser(
            id=str(user["id"]),
            username=str(user["username"]),
            display_name=str(user["display_name"]),
            role=cast(Role, str(user["role"])),
        )
        generation_context = resolve_context(
            conn,
            actor=actor,
            request=GenerationContext(project_id=project_id, source_asset_id=asset_id),
        )
        asset = conn.execute("SELECT metadata_json FROM assets WHERE id=%s", (asset_id,)).fetchone()
        metadata = json.loads(str(asset["metadata_json"] or "{}")) if asset else {}
        generation_context["media_info"] = {
            key: metadata[key]
            for key in ("fps", "resolution", "aspect_ratio")
            if metadata.get(key) is not None
        }
    row, created = enqueue_video_task(
        conn,
        family="analysis",
        project_id=project_id,
        asset_id=asset_id,
        created_by_user_id=created_by_user_id,
        duration_seconds=duration_seconds,
        request_id=request_id,
        task_value=generation_context,
        pricing_snapshot=pricing_snapshot,
    )
    if (
        not created
        and json.loads(str(row["generation_context_json"] or "null")) != generation_context
    ):
        from fastapi import HTTPException

        raise HTTPException(
            409,
            detail={
                "code": "ANALYSIS_CONTEXT_CONFLICT",
                "message": "该视频正在按其他素材或参数拆解，请等待当前任务完成后重试。",
            },
        )
    return row, created


def enqueue_video_task(
    conn: BusinessConnection,
    *,
    family: Literal["analysis", "replica_prompt"],
    project_id: str,
    asset_id: str,
    created_by_user_id: str,
    duration_seconds: float,
    request_id: str | None,
    task_value: str | dict[str, Any],
    pricing_snapshot: dict[str, Any] | None = None,
) -> tuple[BusinessRow, bool]:
    """同素材活跃任务由唯一索引裁决，只有插入成功者可以预扣。"""
    active_sql = f"""
        SELECT * FROM {VIDEO_TASK_TABLES[family]}
        WHERE project_id = %s AND asset_id = %s
          AND status IN ('PENDING', 'RUNNING')
        ORDER BY created_at DESC, id DESC
        LIMIT 1
    """
    existing = conn.execute(active_sql, (project_id, asset_id)).fetchone()
    if existing is not None:
        return cast(BusinessRow, existing), False

    if family == "analysis":
        require_first_frame_idle(conn, project_id)
    column = "generation_context_json" if family == "analysis" else "mode"
    task_id = str(uuid4())
    inserted = conn.execute(
        f"""
        INSERT INTO {VIDEO_TASK_TABLES[family]} (
            id, project_id, asset_id, created_by_user_id,
            duration_seconds, status, request_id, {column}
        ) VALUES (%s, %s, %s, %s, %s, 'PENDING', %s, %s)
        ON CONFLICT DO NOTHING RETURNING *
        """,
        (
            task_id,
            project_id,
            asset_id,
            created_by_user_id,
            duration_seconds,
            request_id,
            json.dumps(task_value) if family == "analysis" else task_value,
        ),
    ).fetchone()
    if inserted is None:
        concurrent = conn.execute(active_sql, (project_id, asset_id)).fetchone()
        if concurrent is None:
            raise RuntimeError(
                f"{family.replace('_', ' ')} task enqueue conflict left no active task"
            )
        return cast(BusinessRow, concurrent), False

    from app.usage_billing import accept_operation

    accept_operation(
        conn,
        user_id=created_by_user_id,
        service="analysis",
        source_kind=f"{family}_task",
        source_id=task_id,
        units=1,
        pricing_snapshot=pricing_snapshot,
    )
    return cast(BusinessRow, inserted), True


def _insert_version(
    conn: BusinessConnection,
    *,
    project_id: str,
    asset_id: str | None,
    kind: str,
    created_by_user_id: str,
    payload: dict[str, Any],
) -> BusinessRow:
    version_number = next_version_number(conn, project_id=project_id, kind=kind)
    version_id = str(uuid4())
    conn.execute(
        """
        INSERT INTO versions (
            id,
            project_id,
            asset_id,
            kind,
            version_number,
            payload_json,
            created_by_user_id
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            version_id,
            project_id,
            asset_id,
            kind,
            version_number,
            json.dumps(payload, ensure_ascii=True, sort_keys=True),
            created_by_user_id,
        ),
    )
    return get_version(conn, version_id)


def get_version(conn: BusinessConnection, version_id: str) -> BusinessRow:
    row = conn.execute(
        """
        SELECT id, project_id, asset_id, kind, version_number, payload_json, created_by_user_id,
               created_at
        FROM versions
        WHERE id = %s
        """,
        (version_id,),
    ).fetchone()
    if row is None:
        raise LookupError("version not found")
    return cast(BusinessRow, row)


def next_version_number(conn: BusinessConnection, *, project_id: str, kind: str) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(MAX(version_number), 0) + 1
        FROM versions
        WHERE project_id = %s AND kind = %s
        """,
        (project_id, kind),
    ).fetchone()
    return int(row[0])


def _provider_response_ref(raw_response: dict[str, Any]) -> dict[str, Any]:
    return {"stored_as": "versions.payload_json", "raw": raw_response}


def _default_analysis_payload(duration_seconds: float) -> dict[str, Any]:
    midpoint = duration_seconds / 2
    return {
        "summary": "FakeGemini 演示拆解（未配置真实分析服务）",
        "duration_seconds": duration_seconds,
        "aspect_ratio": "9:16",
        "resolution": "1080x1920",
        "fps": 30,
        "theme": "人物口播",
        "visual_style": "写实竖屏",
        "pace": "快",
        "camera_language": "近景为主",
        "original_script": "",
        "shots": [
            {
                "shot_id": "S01",
                "start_time": 0,
                "end_time": midpoint,
                "shot_type": "中景",
                "composition": "人物居中",
                "camera_motion": "手持跟拍",
                "subject": "主讲人",
                "person_count": 1,
                "action": "边向镜头走近边口播",
                "scene": "室内",
                "spoken_text": "",
                "transition": "视频开始",
                "segment_kind": "ACTION_BEAT",
                "boundary_reason": "视频开始",
                "motion": {
                    "subject_motion_state": "WALKING",
                    "subject_direction": "toward_camera",
                    "subject_displacement": "向镜头走近两三步",
                    "hand_action": "双臂随步态交替自然摆动，不指点不握拳",
                    "camera_motion": "HANDHELD_TRACKING",
                    "relative_motion": "人物逐渐靠近镜头，画面占比增大",
                },
            },
            {
                "shot_id": "S02",
                "start_time": midpoint,
                "end_time": duration_seconds,
                "shot_type": "近景",
                "composition": "三分法",
                "camera_motion": "缓慢推近",
                "subject": "主讲人",
                "person_count": 1,
                "action": "站位固定，边做讲解手势边口播",
                "scene": "室内",
                "spoken_text": "",
                "transition": "同镜头连续，无切镜",
                "segment_kind": "ACTION_BEAT",
                "boundary_reason": "人物动作与运镜阶段发生变化",
                "motion": {
                    "subject_motion_state": "GESTURING_ONLY",
                    "subject_direction": "in_place",
                    "subject_displacement": "无位移",
                    "hand_action": "双手在胸前做自然讲解手势",
                    "camera_motion": "PUSH_IN",
                    "relative_motion": "镜头缓慢推近，人物站位不变",
                },
            },
        ],
    }
