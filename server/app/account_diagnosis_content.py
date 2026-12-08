"""AD-07 同行作品拆解。候选、原始观测、模型观察和派生值各自取证。"""

from __future__ import annotations

import hashlib
import io
import json
import re
import tempfile
from base64 import urlsafe_b64encode
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from fractions import Fraction
from pathlib import Path
from typing import Literal

from PIL import Image

from app.account_diagnosis_benchmark import (
    BenchmarkCandidate,
    BenchmarkDiscovery,
    BenchmarkFormatEvidence,
    CapturedWork,
    CaptureSource,
    compare_benchmark_works,
)
from app.account_diagnosis_contract import (
    DiagnosisEvidence,
    DiagnosisEvidenceGrant,
    DiagnosisFinding,
    DiagnosisMetric,
    DiagnosisModule,
    DiagnosisReferenceWork,
)
from app.account_diagnosis_knowledge import (
    KNOWLEDGE_RULES,
    RUBRIC_VERSION,
    ContentEvidence,
    Source,
    assess_claim,
)
from app.account_diagnosis_media import (
    _tool,
    probe_video,
    read_exact_frames,
    read_frames,
    video_input,
)
from app.account_diagnosis_media_analysis import (
    MAX_MEDIA_BYTES,
    AuthorizedMedia,
    Evidence,
    EvidenceScope,
    Finding,
    MediaModel,
    ModelMedia,
    PerformanceObservation,
    Transcribe,
    WorkAnalysis,
    _read_picture,
    analyze_work,
)
from app.account_diagnosis_profile import ProfileWork, WorkFormat
from app.account_diagnosis_reference_compat import reference_source_bytes as _source_bytes
from app.account_diagnosis_reference_compat import resolve_reference_findings as _resolve_findings
from app.account_diagnosis_relative_metrics import ComparableMedian, MetricBasis, WorkId
from app.asr import AsrProviderError, TranscriptResult
from app.external_calls import redact_text
from app.media_tools import MediaToolFailed, MediaToolUnavailable, MediaValidationFailed
from app.storage import StorageAdapter, StorageBackendUnavailable, storage_object_ref_from_uri

REFERENCE_TARGET = 6
_ACCOUNT = re.compile(r"[A-Za-z0-9_-]{20,120}")
_VIDEO = re.compile(r"[1-9][0-9]{0,31}")
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}")
_SHA = re.compile(r"[a-f0-9]{64}")
_PLAY_DEFINITION = "douyin_search_aweme_play_count_v1"
_COUNTS = (
    ("likes", "likes"),
    ("comments", "comments"),
    ("favorites", "collects"),
    ("shares", "shares"),
)
_HOOKS = {
    "visual_hook": "视觉钩子",
    "text_hook": "文字钩子",
    "oral_hook": "口播钩子",
    "story_hook": "剧情钩子",
}
_OPENING_KINDS = {
    "visual_hook": frozenset({"frame"}),
    "text_hook": frozenset({"subtitle"}),
    "oral_hook": frozenset({"asr"}),
}
_SLOTS = ("opening", "middle", "closing")
_IMAGE_BYTES_LIMIT = 2 * 1024 * 1024
_READ_ERRORS = (OSError, StorageBackendUnavailable, ValueError)

# 只发布与媒体表现相关的受限句式。模型的 aspect 或缺省 claim 不能授权其他断言。
_VISUAL_TERM = r"(?:背景|画面切换|色彩对比|构图对比|局部特写|近景|远景|全景)"
_COLOR = r"(?:红|蓝|绿|白|黑|灰|黄|橙|紫|暖|冷)色"
_AI_DESCRIPTION = "这里是 AI 示意，并非实拍"
_RENDER_DESCRIPTION = "这里是渲染示意，并非实拍"
_OBSERVATION_PATTERNS = {
    "visual_hook": (
        r"(?:开头|开场)(?:先)?(?:展示|呈现|切到|使用)"
        rf"(?:一块|一处)?(?:{_COLOR})?{_VISUAL_TERM}"
    ),
    "text_hook": (
        r"(?:开头|首段)?字幕(?:用于)?(?:引入|提示|标记|概括)"
        r"(?:第一段画面|本段画面|主题|重点|要点)"
    ),
    "oral_hook": r"(?:开头|开场)口播(?:以)?(?:简短的)?(?:介绍|提问|主题提示)(?:切入|开场)?",
    "story_hook": (
        rf"先(?:出现|展示)(?:单一画面|{_VISUAL_TERM})[，,]"
        r"(?:随后|然后)(?:推进到下一段|切换画面)"
    ),
    "structure": r"(?:用|以)(?:不同颜色|画面切换|镜头变化|色彩对比)(?:划分|连接)(?:前后段落|段落)",
    "cover": r"封面(?:使用|采用|包含)(?:留白|单色背景|对比色|局部特写|近景|远景)",
    "scene": rf"(?:观察到|出现|发生)画面切换|(?:开场|开头)画面(?:左侧|右侧|中间)出现{_COLOR}色块",
}
_REVIEW_MEDIA_ERRORS = (
    *_READ_ERRORS,
    MediaToolUnavailable,
    MediaToolFailed,
    MediaValidationFailed,
    Image.DecompressionBombError,
)

type MediaAuthorization = Callable[[AuthorizedMedia], bool]


@dataclass(frozen=True)
class ReferenceCallInput:
    operation: Literal["asr", "visual", "review"]
    actor_id: str
    original: AuthorizedMedia
    authorization_id: str | None
    cover: AuthorizedMedia | None = None
    cover_authorization_id: str | None = None
    evidence: tuple[Evidence, ...] = ()
    frame_proofs: tuple[VerifiedReferenceFrame, ...] = ()
    audio_sha256: str | None = None
    audio_duration_s: float | None = None
    original_version: str | None = None
    authorization_version: str | None = None
    cover_version: str | None = None
    cover_authorization_version: str | None = None
    audio_proofs: tuple[VerifiedReferenceAudio, ...] = ()


@dataclass(frozen=True)
class ReferenceSourceReceipt:
    receipt_id: str
    original: AuthorizedMedia
    authorization_id: str
    source_version: str
    kind: Literal["ai", "render", "real", "mixed", "unknown"]
    authorization_version: str
    whole_asset: bool = False
    start_pts: int | None = None
    end_pts: int | None = None
    time_base: str | None = None


type CallAuthorization = Callable[[ReferenceCallInput], bool]
type SourceAuthorization = Callable[[ReferenceSourceReceipt], bool]


@dataclass(frozen=True)
class ReferenceSourceQuery:
    actor_id: str
    original: AuthorizedMedia
    original_version: str
    authorization_id: str
    authorization_version: str
    # 证据编号、原生 PTS、时基。查询范围包含最早至最晚实际引用帧。
    frame_points: tuple[tuple[str, int, str], ...]


@dataclass(frozen=True)
class ReferenceSourceSnapshot:
    revision: str
    sha256: str
    receipts: tuple[ReferenceSourceReceipt, ...]


type SourceLoader = Callable[[ReferenceSourceQuery], ReferenceSourceSnapshot | None]


@dataclass(frozen=True)
class ReferenceSourceProof:
    evidence: Evidence
    receipt: ReferenceSourceReceipt
    query: ReferenceSourceQuery
    revision: str | None
    snapshot_sha256: str | None


@dataclass(frozen=True)
class ReferenceMedia:
    original: AuthorizedMedia
    cover: AuthorizedMedia | None = None
    profile: ProfileWork | None = None
    # 采集端须单独核准送分析的素材；公开作品链接不代表原件可送分析。
    analysis_allowed: bool = False
    authorization_id: str | None = None
    cover_authorization_id: str | None = None
    original_version: str | None = None
    authorization_version: str | None = None
    cover_version: str | None = None
    cover_authorization_version: str | None = None
    source_receipts: tuple[ReferenceSourceReceipt, ...] = ()


@dataclass(frozen=True)
class ReferenceMetric:
    name: str
    value: int | float
    evidence: Evidence
    basis: MetricBasis
    baseline: ComparableMedian | None = None


@dataclass(frozen=True)
class VerifiedReferenceFrame:
    """服务端快照取证，媒体定位仅进入私有持久化。"""

    original: AuthorizedMedia
    frame: Evidence
    source_observation_id: str
    original_size: int
    png_size: int
    pts: int
    time_base: str
    authorization_id: str | None = None
    original_version: str | None = None
    authorization_version: str | None = None
    role: Literal["peer_reference_frame"] = "peer_reference_frame"
    duration_ms: int | None = None


@dataclass(frozen=True)
class VerifiedReferenceAudio:
    actor_id: str
    original: AuthorizedMedia
    segment: Evidence
    storage_uri: str
    size: int
    stream_index: int | None
    source_observation_id: str
    original_version: str | None
    authorization_id: str | None
    authorization_version: str | None


type AudioAuthorization = Callable[[VerifiedReferenceAudio], bool]


@dataclass
class ReferenceSpend:
    attempt_limit: int
    attempted: int = 0
    model_calls: int = 0
    asr_calls: int = 0


@dataclass(frozen=True)
class ReferenceWork:
    id: WorkId
    origin: CaptureSource
    source_url: str
    raw: PerformanceObservation
    work: DiagnosisReferenceWork | None
    media: tuple[Evidence, ...]
    frames: tuple[Evidence, ...]
    cover: Evidence | None
    missing_reasons: tuple[str, ...]
    reviewed: bool = False
    frame_proofs: tuple[VerifiedReferenceFrame, ...] = ()
    source_proofs: tuple[ReferenceSourceProof, ...] = ()
    delivery_excluded: bool = False
    asset_versions: tuple[str | None, ...] = ()
    audio_proofs: tuple[VerifiedReferenceAudio, ...] = ()


@dataclass(frozen=True)
class ReferenceAnalysis:
    works: tuple[ReferenceWork, ...]
    missing_reasons: tuple[str, ...]
    trusted_evidence: tuple[Evidence, ...]
    derived_metrics: tuple[ReferenceMetric, ...] = ()
    source_observations: tuple[PerformanceObservation, ...] = ()
    rule_version: str = RUBRIC_VERSION
    frame_proofs: tuple[VerifiedReferenceFrame, ...] = ()
    comparison_rejections: tuple[tuple[str, str], ...] = ()
    spend: ReferenceSpend | None = None

    @property
    def phase(self) -> tuple[Literal["skipped", "failed", "succeeded"], int, int]:
        count = sum(item.work is not None for item in self.works)
        return (
            "succeeded" if count else "failed" if self.works else "skipped",
            count,
            REFERENCE_TARGET,
        )

    @property
    def module(self) -> DiagnosisModule[list[DiagnosisReferenceWork]]:
        data = [item.work for item in self.works if item.work is not None]
        return DiagnosisModule[list[DiagnosisReferenceWork]](
            status=("partial" if self.missing_reasons else "available") if data else "unavailable",
            missingReasons=list(self.missing_reasons),
            data=data or None,
        )

    def report_fragment(self) -> dict[str, object]:
        status, count, target = self.phase
        return {
            "analysisStage": "reference_analysis" if status != "skipped" else None,
            "coverage": {"referenceAnalyzed": count, "referenceTarget": target},
            "missingReasons": list(self.missing_reasons),
            "referenceWorks": self.module.model_dump(mode="json"),
            "evidence": [item.contract_record() for item in self.trusted_evidence],
        }

    def provenance_checkpoint(self) -> dict[str, object]:
        """给任务检查点保留原始值及派生组回链，省略私有正文和存储位置。"""
        return {
            "spend": asdict(self.spend) if self.spend else None,
            "comparisonRejections": dict(self.comparison_rejections),
            "deliveryRejections": {
                item.raw.evidence.evidence_id: list(item.missing_reasons)
                for item in self.works
                if item.delivery_excluded
            },
            "works": {
                item.raw.evidence.evidence_id: {
                    "source": item.origin.value,
                    "sourceUrl": item.source_url,
                    "frameRefs": {
                        frame.covered_fields[1]: frame.evidence_id for frame in item.frames
                    },
                    "coverRef": item.cover.evidence_id if item.cover else None,
                    "missingReasons": list(item.missing_reasons),
                    "reviewed": item.reviewed,
                }
                for item in self.works
                if not item.delivery_excluded
            },
            "rawObservations": {
                item.evidence.evidence_id: {
                    "platform": item.evidence.work_id.platform,
                    "canonicalAccountId": item.evidence.work_id.canonical_account_id,
                    "canonicalVideoId": item.evidence.work_id.canonical_video_id,
                    "capturedAt": item.evidence.captured_at.isoformat(),
                    "source": item.evidence.source,
                    "counts": {name: metric.value for name, metric in _raw_metrics(item).items()},
                    "playDefinition": item.play_definition,
                }
                for item in self.source_observations
            },
            "derivedMetrics": {
                item.evidence.evidence_id: {
                    "name": item.name,
                    "value": item.value,
                    "inputRefs": list(item.evidence.input_refs),
                    "basis": asdict(item.basis),
                    "baseline": {
                        **asdict(item.baseline),
                        "oldest_published_at": item.baseline.oldest_published_at.isoformat(),
                        "newest_published_at": item.baseline.newest_published_at.isoformat(),
                    }
                    if item.baseline
                    else None,
                }
                for item in self.derived_metrics
            },
        }

    def private_frame_bindings(self) -> dict[str, dict[str, object]]:
        """给共享发布阶段的私有 frameBindings；面向客户的报告不携带资产定位。"""
        presented = {
            frame.evidence_id
            for item in self.works
            if item.work is not None
            for frame in item.frames
        }
        baseline = {ref for metric in self.derived_metrics for ref in metric.evidence.input_refs}
        return {
            row.evidence_id: {
                "role": "frame" if row.evidence_id in presented else "group_format",
                "platform": row.work_id.platform,
                "canonicalAccountId": row.work_id.canonical_account_id,
                "canonicalVideoId": row.work_id.canonical_video_id,
                "sourceObservationId": proof.source_observation_id,
                "authorizationId": proof.authorization_id,
                "originalVersion": proof.original_version,
                "authorizationVersion": proof.authorization_version,
                "originalAssetId": proof.original.storage_uri,
                "frameAssetId": row.asset_key,
                "originalSha256": proof.original.sha256,
                "originalSize": proof.original_size,
                "timeMs": row.time_ms,
                "pts": {"value": proof.pts, "timeBase": proof.time_base},
                "capturedAt": row.captured_at.isoformat(),
                "pngSha256": row.content_sha256,
                "pngSize": proof.png_size,
            }
            for proof in self.frame_proofs
            for row in (proof.frame,)
            if row.evidence_id in presented or row.evidence_id in baseline
        }

    def private_source_bindings(self) -> dict[str, ReferenceSourceReceipt]:
        """已发表来源说明对应的私有来源收据，不暴露授权资产定位。"""
        return {ref: proof.receipt for ref, proof in self.private_source_checks().items()}

    def private_source_checks(self) -> dict[str, ReferenceSourceProof]:
        return {
            proof.evidence.evidence_id: proof for item in self.works for proof in item.source_proofs
        }

    def private_audio_bindings(self) -> dict[str, VerifiedReferenceAudio]:
        """父音段以自身证据编号索引，转写以 derived_from 回链。"""
        return {
            proof.segment.evidence_id: proof for item in self.works for proof in item.audio_proofs
        }

    def private_asr_parents(self) -> dict[str, str]:
        return {
            row.evidence_id: row.derived_from
            for item in self.works
            for row in item.media
            if row.kind == "asr" and row.derived_from is not None
        }

    def grants(self) -> tuple[DiagnosisEvidenceGrant, ...]:
        return tuple(
            DiagnosisEvidenceGrant(
                row.scope.report_id,
                row.scope.task_id,
                row.scope.owner_id,
                row.scope.target_account_id,
                DiagnosisEvidence.model_validate(row.contract_record()),
            )
            for row in self.trusted_evidence
        )

    def action_reference_refs(self, work_ids: Sequence[WorkId]) -> list[str]:
        """只绑定行动规则选中的有效作品，每条取一项可复核的实际截图。"""
        usable = {
            item.id: frame.evidence_id
            for item in self.works
            if item.work is not None and item.work.adaptable and item.frames
            for frame in reversed(item.frames)
            if frame.evidence_id in item.work.adaptable[0].evidenceRefs
        }
        return [usable[work] for work in dict.fromkeys(work_ids) if work in usable][:4]


def _same_scope(discovery: BenchmarkDiscovery, scope: EvidenceScope, actor_id: str | None) -> None:
    captured = discovery.collection.scope
    if (
        captured.task_id,
        captured.report_id,
        captured.owner_id,
        captured.target_account_id,
    ) != (scope.task_id, scope.report_id, actor_id or scope.owner_id, scope.target_account_id):
        raise ValueError("同行来源不属于该任务及报告授权范围。")
    if discovery.collection.captured_at.utcoffset() is None:
        raise ValueError("同行采集时点缺少时区。")


def _count(value: int | None) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _trusted_candidates(
    discovery: BenchmarkDiscovery, scope: EvidenceScope
) -> tuple[dict[WorkId, tuple[BenchmarkCandidate, CapturedWork]], list[str]]:
    collection = discovery.collection
    authors: dict[str, set[str]] = {}
    refs = Counter(row.evidence_ref for row in collection.works)
    primary = {row.evidence_ref: row for row in collection.works}
    for row in collection.works:
        if row.platform == "douyin" and row.canonical_video_id and row.canonical_account_id:
            authors.setdefault(row.canonical_video_id, set()).add(row.canonical_account_id)
    candidates: dict[WorkId, tuple[BenchmarkCandidate, CapturedWork]] = {}
    missing = []
    for item in discovery.shortlist.candidates:
        fact = primary.get(item.primary_ref)
        account, video = item.canonical_account_id, item.canonical_video_id
        if (
            fact is None
            or refs[item.primary_ref] != 1
            or _REF.fullmatch(item.primary_ref) is None
            or item.primary_ref not in item.evidence_refs
            or not isinstance(fact.source, CaptureSource)
            or fact.source not in item.sources
            or fact.captured_at.utcoffset() is None
            or fact.captured_at != collection.captured_at
            or fact.platform != "douyin"
            or account is None
            or _ACCOUNT.fullmatch(account) is None
            or _VIDEO.fullmatch(video) is None
            or (fact.canonical_account_id, fact.canonical_video_id) != (account, video)
            or authors.get(video) != {account}
            or account == scope.target_account_id
            or video in collection.plan.own_video_ids
            or not item.business_terms
        ):
            missing.append("REFERENCE_SOURCE_OR_IDENTITY_UNVERIFIED")
            continue
        candidates.setdefault(WorkId("douyin", account, video), (item, fact))
    return candidates, missing


def _observation(
    work: WorkId, item: BenchmarkCandidate, fact: CapturedWork, scope: EvidenceScope
) -> PerformanceObservation:
    # 一次观察同时携带计数、分母定义和采集时点。缺项保持为空。
    counts = {
        name: _count(getattr(fact, attr))
        if "conflicting_observations" not in item.comparability_gaps
        else None
        for name, attr in _COUNTS
    }
    play = (
        _count(fact.play_count)
        if fact.source == CaptureSource.SEARCH
        and fact.play_definition == _PLAY_DEFINITION
        and "conflicting_observations" not in item.comparability_gaps
        else None
    )
    fields = (
        "rawObservation",
        f"source:{fact.source.value}",
        *(key for key, value in counts.items() if value is not None),
    )
    if play is not None:
        fields += ("plays", "playDefinition")
    return PerformanceObservation(
        Evidence(
            fact.evidence_ref,
            scope,
            work,
            "performance",
            "authorized" if fact.source == CaptureSource.PRIVATE_POOL else "public",
            fact.captured_at,
            fields,
        ),
        digg_count=counts["likes"],
        comment_count=counts["comments"],
        collect_count=counts["favorites"],
        share_count=counts["shares"],
        play_count=play,
        play_definition=fact.play_definition if play is not None else None,
    )


def _asset_matches(asset: AuthorizedMedia | None, work: WorkId, scope: EvidenceScope) -> bool:
    return (
        asset is not None
        and asset.scope == scope
        and asset.work_id == work
        and asset.captured_at.utcoffset() is not None
        and _SHA.fullmatch(asset.sha256) is not None
    )


def _frame_asset_matches(row: Evidence, original: AuthorizedMedia) -> bool:
    if (
        row.kind != "frame"
        or row.source != "media"
        or row.status != "available"
        or row.scope != original.scope
        or row.work_id != original.work_id
        or row.original_uri != original.storage_uri
        or row.original_sha256 != original.sha256
        or row.captured_at != original.captured_at
        or type(row.time_ms) is not int
        or row.end_time_ms is not None
        or row.derived_from is not None
        or not row.content_sha256
        or not row.asset_key
    ):
        return False
    key = _captured_asset_key(row, original, "png")
    return key is not None and (row.asset_key == key or row.asset_key.endswith(f"/{key}"))


def _captured_asset_key(row: Evidence, original: AuthorizedMedia, extension: str) -> str | None:
    # 定位和证据编号都须绑定 AD-06 实际采集的原件、时段与内容。
    stream = getattr(row, "stream_index", None)
    identity = (
        original.scope,
        original.work_id,
        original.sha256,
        original.captured_at.isoformat(),
        row.kind,
        row.time_ms,
        row.end_time_ms,
        row.covered_fields,
        row.content_sha256,
        row.derived_from,
        *((stream,) if stream is not None else ()),
    )
    digest = hashlib.sha256(repr(identity).encode()).digest()
    namespace = hashlib.sha256(repr(original.scope).encode()).hexdigest()[:32]
    object_id = urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return (
        f"diagnosis/{namespace}/{object_id}.{extension}"
        if row.evidence_id == f"media:{digest.hex()}"
        else None
    )


def _original_frame_pts(
    path: Path, stream_index: int, needed: set[int]
) -> tuple[dict[int, int], str]:
    raw, _ = _tool(
        "ffprobe",
        [
            "-v",
            "error",
            *video_input(path),
            "-select_streams",
            str(stream_index),
            "-show_entries",
            "format=start_time:stream=time_base:frame=pts",
            "-of",
            "json",
            str(path),
        ],
    )
    facts = json.loads(raw)
    try:
        time_base = Fraction(facts["streams"][0]["time_base"])
        start = facts["format"].get("start_time", "0")
        origin = Fraction(start if start != "N/A" else "0")
        if time_base <= 0:
            raise ValueError
        points = [
            (round((row["pts"] * time_base - origin) * 1000), row["pts"])
            for row in facts["frames"]
            if type(row.get("pts")) is int
        ]
    except (IndexError, KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise ValueError("原始帧的 PTS 或时基不可校验。") from exc
    # 毫秒只是查找键，同一毫秒有多帧时不能用它推断哪一条是原始 PTS。
    counts = Counter(time for time, _ in points if time in needed)
    return (
        {time: point for time, point in points if counts[time] == 1},
        f"{time_base.numerator}/{time_base.denominator}",
    )


def _verified_frame_payloads(
    original: AuthorizedMedia,
    frames: Sequence[Evidence],
    *,
    scope: EvidenceScope,
    source_observation_id: str,
    storage: StorageAdapter,
    authorize_media: MediaAuthorization | None,
    authorization_id: str | None,
    original_version: str | None = None,
    authorization_version: str | None = None,
) -> tuple[tuple[tuple[VerifiedReferenceFrame, bytes], ...], str | None]:
    if (
        not _asset_matches(original, original.work_id, scope)
        or original.kind != "video"
        or (authorize_media is not None and not authorize_media(original))
    ):
        return (), "REFERENCE_FORMAT_AUTHORIZATION_UNAVAILABLE"
    try:
        data = _source_bytes(original, storage)
        with tempfile.TemporaryDirectory(prefix="diagnosis-frame-proof-") as directory:
            path = Path(directory) / "source"
            path.write_bytes(data)
            tracks = probe_video(path)
            decoded: dict[tuple[str, int | None], bytes] = {
                (frame.slot, frame.time_ms): frame.image for frame in read_frames(path, tracks)
            }
            requested = frozenset(
                row.time_ms
                for row in frames
                if row.covered_fields == ("frame", "format_support") and row.time_ms is not None
            )
            decoded.update(
                (("format_support", frame.time_ms), frame.image)
                for frame in read_exact_frames(path, tracks, requested)
            )
            native_pts, time_base = _original_frame_pts(
                path, tracks.stream_index, {time for _, time in decoded if time is not None}
            )
    except _REVIEW_MEDIA_ERRORS:
        return (), "REFERENCE_FORMAT_ORIGINAL_UNAVAILABLE"

    verified = []
    failure = None
    for row in frames:
        if not _frame_asset_matches(row, original) or len(row.covered_fields) != 2:
            failure = "REFERENCE_FORMAT_BINDING_INVALID"
            continue
        expected = decoded.get((row.covered_fields[1], row.time_ms))
        pts = native_pts.get(row.time_ms) if row.time_ms is not None else None
        if expected is None or pts is None:
            failure = "REFERENCE_FORMAT_BINDING_INVALID"
            continue
        try:
            stored = read_reference_image(
                row, report_scope=scope, storage=storage, expected_size=len(expected)
            )
        except _READ_ERRORS:
            failure = "REFERENCE_FORMAT_FRAME_MISSING_OR_CHANGED"
            continue
        if stored != expected:
            failure = "REFERENCE_FORMAT_FRAME_MISSING_OR_CHANGED"
            continue
        verified.append(
            (
                VerifiedReferenceFrame(
                    original,
                    row,
                    source_observation_id,
                    len(data),
                    len(stored),
                    pts,
                    time_base,
                    authorization_id,
                    original_version,
                    authorization_version,
                    duration_ms=tracks.duration_ms,
                ),
                stored,
            )
        )
    return tuple(verified), failure


def verify_reference_frame(
    original: AuthorizedMedia,
    frame: Evidence,
    *,
    scope: EvidenceScope,
    storage: StorageAdapter,
    source_observation_id: str,
    authorize_media: MediaAuthorization | None = None,
    authorization_id: str | None = None,
    original_version: str | None = None,
    authorization_version: str | None = None,
) -> VerifiedReferenceFrame:
    """从当前报告授权原件验证已采集的同行原帧，期间不重建存储对象。"""
    rows, reason = _verified_frame_payloads(
        original,
        (frame,),
        scope=scope,
        source_observation_id=source_observation_id,
        storage=storage,
        authorize_media=authorize_media,
        authorization_id=authorization_id,
        original_version=original_version,
        authorization_version=authorization_version,
    )
    if not rows:
        raise ValueError(reason)
    return rows[0][0]


def read_verified_reference_frame(
    proof: VerifiedReferenceFrame,
    *,
    scope: EvidenceScope,
    storage: StorageAdapter,
    authorize_media: MediaAuthorization,
) -> bytes:
    """供已核对实际发起者与快照的私有读回重新验证当次授权、原件和帧。"""
    rows, reason = _verified_frame_payloads(
        proof.original,
        (proof.frame,),
        scope=scope,
        source_observation_id=proof.source_observation_id,
        storage=storage,
        authorize_media=authorize_media,
        authorization_id=proof.authorization_id,
        original_version=proof.original_version,
        authorization_version=proof.authorization_version,
    )
    if not rows or rows[0][0] != proof:
        raise ValueError(reason or "REFERENCE_FORMAT_BINDING_INVALID")
    return rows[0][1]


def _check_media(
    analysis: WorkAnalysis,
    work: WorkId,
    scope: EvidenceScope,
    original: AuthorizedMedia,
    cover: AuthorizedMedia | None,
) -> tuple[tuple[Evidence, ...], tuple[Evidence, ...], list[str]]:
    duration = analysis.duration_ms
    if analysis.work_id != work or (
        duration is not None and (type(duration) is not int or duration <= 0)
    ):
        return (), (), ["REFERENCE_MEDIA_IDENTITY_OR_TIME_MISMATCH"]
    valid: dict[str, Evidence] = {}
    frames: dict[str, Evidence] = {}
    missing: list[str] = []
    refs = Counter(row.evidence_id for row in analysis.evidence)
    for row in analysis.evidence:
        asset = cover if row.kind == "cover" else original
        time = row.time_ms
        if (
            refs[row.evidence_id] != 1
            or _REF.fullmatch(row.evidence_id) is None
            or row.scope != scope
            or row.work_id != work
            or row.source != "media"
            or row.status != "available"
            or asset is None
            or (row.original_sha256, row.original_uri, row.captured_at)
            != (asset.sha256, asset.storage_uri, asset.captured_at)
            or (
                time is not None
                and (type(time) is not int or duration is None or not 0 <= time < duration)
            )
            or (
                row.end_time_ms is not None
                and (
                    type(row.end_time_ms) is not int
                    or time is None
                    or duration is None
                    or not time <= row.end_time_ms <= duration
                )
            )
        ):
            missing.append("REFERENCE_MEDIA_IDENTITY_OR_TIME_MISMATCH")
            continue
        if row.kind in {"frame", "cover", "image"} and (
            not row.asset_key
            or not row.content_sha256
            or _SHA.fullmatch(row.content_sha256) is None
        ):
            missing.append("REFERENCE_MEDIA_ASSET_UNAVAILABLE")
            continue
        if row.kind == "frame":
            if (
                time is None
                or duration is None
                or original.kind != "video"
                or row.end_time_ms is not None
            ):
                missing.append("REFERENCE_MEDIA_IDENTITY_OR_TIME_MISMATCH")
                continue
            slot = "opening"
            if duration >= 1000:
                if time >= round(duration * 0.8):
                    slot = "closing"
                elif time >= round(duration * 0.45):
                    slot = "middle"
                elif time >= duration / 3:
                    missing.append("REFERENCE_FRAME_SLOT_MISMATCH")
                    continue
            if (
                row.covered_fields != ("frame", slot)
                or slot in frames
                or any(
                    previous.content_sha256 == row.content_sha256 for previous in frames.values()
                )
            ):
                missing.append("REFERENCE_FRAME_SLOT_MISMATCH")
                continue
            frames[slot] = row
        elif row.kind in {"cover", "image"} and time is not None:
            missing.append("REFERENCE_MEDIA_IDENTITY_OR_TIME_MISMATCH")
            continue
        valid[row.evidence_id] = row
    audio_refs = {ref for ref, row in valid.items() if row.kind == "audio"}
    invalid_asr = [
        ref
        for ref, row in valid.items()
        if row.kind == "asr" and row.derived_from not in audio_refs
    ]
    if invalid_asr:
        missing.append("REFERENCE_MEDIA_IDENTITY_OR_TIME_MISMATCH")
        for ref in invalid_asr:
            del valid[ref]
    return tuple(valid.values()), tuple(frames[slot] for slot in _SLOTS if slot in frames), missing


def _finding(
    text: str, refs: Sequence[str], *, kind: Literal["confirmed", "observed", "inferred"]
) -> DiagnosisFinding:
    return DiagnosisFinding(text=text, evidenceRefs=list(refs), kind=kind)


def _reference_advice(
    aspect: str, refs: Sequence[str], raw_ref: str, candidate: BenchmarkCandidate
) -> tuple[DiagnosisFinding, DiagnosisFinding, DiagnosisFinding]:
    mechanism = {
        "structure": "分段组织和信息展开顺序",
        "visual_hook": "开场画面如何带入主题",
        "text_hook": "首段文字如何提示重点",
        "story_hook": "铺垫如何推进到下一段",
    }.get(aspect, "关键画面如何辅助说明")
    risk = next(
        (
            KNOWLEDGE_RULES[topic].risk
            for topic in candidate.matched_topics
            if topic in KNOWLEDGE_RULES
        ),
        None,
    )
    return (
        _finding(f"题材与诊断范围相关，可用来对照{mechanism}。", [raw_ref, *refs], kind="inferred"),
        _finding(f"复盘{mechanism}，用自己的项目、画面和措辞重新设计。", refs, kind="inferred"),
        _finding(
            "原台词、画面、封面设计和项目事实不得照搬。" + (risk or ""), refs, kind="inferred"
        ),
    )


def _raw_metrics(raw: PerformanceObservation) -> dict[str, DiagnosisMetric]:
    result = {}
    source: Literal["public", "authorized"] = (
        "authorized" if raw.evidence.source == "authorized" else "public"
    )
    for name, value in (
        ("likes", raw.digg_count),
        ("comments", raw.comment_count),
        ("favorites", raw.collect_count),
        ("shares", raw.share_count),
        ("plays", raw.play_count),
    ):
        result[name] = (
            DiagnosisMetric(
                value=value,
                status="measured",
                metricSource=source,
                evidenceRefs=[raw.evidence.evidence_id],
            )
            if value is not None
            else DiagnosisMetric(
                value=None,
                status="unknown",
                missingReason="REFERENCE_METRIC_OBSERVATION_UNAVAILABLE",
            )
        )
    return result


def _unique_source_proofs(
    proofs: Iterable[ReferenceSourceProof],
) -> tuple[dict[str, ReferenceSourceProof], set[str]]:
    unique: dict[str, ReferenceSourceProof] = {}
    conflicts: set[str] = set()
    for proof in proofs:
        ref = proof.evidence.evidence_id
        if unique.setdefault(ref, proof) != proof:
            conflicts.add(ref)
    for ref in conflicts:
        del unique[ref]
    return unique, conflicts


def _observations(
    findings: Sequence[Finding],
    media: tuple[Evidence, ...],
    duration: int | None,
    payloads: tuple[tuple[VerifiedReferenceFrame, bytes], ...],
    source_check: Callable[[str, Sequence[VerifiedReferenceFrame]], ReferenceSourceProof | None],
) -> tuple[list[Finding], bool, dict[str, ReferenceSourceProof]]:
    by_ref = {row.evidence_id: row for row in media}
    frame_payloads = {proof.frame.evidence_id: (proof, data) for proof, data in payloads}
    frame_ids = tuple(row.evidence_id for row in media if row.kind == "frame")
    accepted = []
    source_proofs = []
    refused = False
    for item in findings:
        if item.aspect in {"avoid", "transferable", "title"}:
            continue
        if not set(item.refs) <= by_ref.keys():
            refused = True
            continue
        rows = tuple(by_ref[ref] for ref in item.refs)
        if item.claim is not None:
            gate = assess_claim(
                item.claim,
                video_id=rows[0].work_id.canonical_video_id,
                evidence=(
                    ContentEvidence(row.evidence_id, row.work_id.canonical_video_id, Source.VISUAL)
                    for row in rows
                ),
                conflict="clear",
            )
            if gate.status != "supported":
                refused = True
                continue
        text = item.text.rstrip("。！.! ")
        if item.aspect == "scene" and text in {_AI_DESCRIPTION, _RENDER_DESCRIPTION}:
            proofs = [frame_payloads[ref][0] for ref in item.refs if ref in frame_payloads]
            kind = "ai" if text == _AI_DESCRIPTION else "render"
            proof = source_check(kind, proofs) if len(proofs) == len(item.refs) else None
            if proof is None:
                refused = True
                continue
            cid = proof.evidence.evidence_id
            source_proofs.append(proof)
            accepted.append(item.model_copy(update={"refs": (*item.refs, cid)}))
            continue
        if item.aspect == "scene" and _color_transition(text, item.refs, frame_payloads):
            accepted.append(item)
            continue
        if not re.fullmatch(_OBSERVATION_PATTERNS.get(item.aspect, r"(?!)"), text):
            refused = True
            continue
        opening_kinds = _OPENING_KINDS.get(item.aspect)
        if opening_kinds and not any(
            row.kind in opening_kinds
            and row.time_ms is not None
            and duration is not None
            and row.time_ms < duration / 3
            for row in (by_ref[ref] for ref in item.refs)
        ):
            refused = True
            continue
        if item.aspect in {"story_hook", "structure"} or (
            item.aspect == "scene" and "画面切换" in text
        ):
            if len(frame_ids) < 2 or not set(item.refs).intersection(frame_ids):
                refused = True
                continue
            item = item.model_copy(update={"refs": tuple(dict.fromkeys((*item.refs, *frame_ids)))})
        if item.aspect == "scene" and not any(row.kind == "frame" for row in rows):
            refused = True
            continue
        if item.aspect == "cover" and not any(row.kind == "cover" for row in rows):
            refused = True
            continue
        accepted.append(item)
    used_sources, conflicts = _unique_source_proofs(source_proofs)
    return (
        [item for item in accepted if conflicts.isdisjoint(item.refs)],
        refused or bool(conflicts),
        used_sources,
    )


_TRANSITION = re.compile(
    r"(?:开头|开场|一开始)(?:画面|的)?(?:是|为|呈现|使用|用)([红绿蓝])色(?:的)?背景[，,；;]"
    r"(?:到了)?(?:中段|中间)(?:画面|的背景|背景)?(?:变为|变成|换成|切换成|转为|呈现|是|为)"
    r"([红绿蓝])色(?:的)?(?:背景)?"
    r"|(?:开头|开场)(?:的)?背景(?:是|为)([红绿蓝])色[，,；;]"
    r"(?:到了)?(?:中段|中间)(?:背景)?(?:变为|变成|换成|切换成|转为|是|为)([红绿蓝])色"
)


def _color_transition(
    text: str,
    refs: Sequence[str],
    payloads: Mapping[str, tuple[VerifiedReferenceFrame, bytes]],
) -> bool:
    match = _TRANSITION.fullmatch(text)
    if match is None or len(refs) != 2 or not all(ref in payloads for ref in refs):
        return False
    colors = tuple(color for color in match.groups() if color)
    if colors[0] == colors[1]:
        return False
    for slot, ref, color in zip(("opening", "middle"), refs, colors, strict=True):
        proof, png = payloads[ref]
        if proof.frame.covered_fields != ("frame", slot):
            return False
        channel = "红绿蓝".index(color)
        with Image.open(io.BytesIO(png)) as image:
            pixels = image.convert("RGB").resize((5, 5))
            channels = [band.tobytes() for band in pixels.split()]
            if (
                sum(
                    rgb[channel] >= max(value for i, value in enumerate(rgb) if i != channel) + 30
                    for rgb in zip(*channels, strict=True)
                )
                < 16
            ):
                return False
    return True


def _source_for_frames(
    kind: str,
    frames: Sequence[VerifiedReferenceFrame],
    receipts: Sequence[ReferenceSourceReceipt],
) -> ReferenceSourceReceipt | None:
    if not frames or len({frame.time_base for frame in frames}) != 1:
        return None
    start, end = min(frame.pts for frame in frames), max(frame.pts for frame in frames)
    time_base = frames[0].time_base
    covers = []
    for receipt in receipts:
        if receipt.whole_asset:
            touches, contains = True, True
        elif (
            receipt.time_base == time_base
            and receipt.start_pts is not None
            and receipt.end_pts is not None
        ):
            touches = receipt.start_pts <= end and receipt.end_pts > start
            contains = receipt.start_pts <= start and end < receipt.end_pts
        else:
            return None
        if touches and receipt.kind != kind:
            return None
        if contains and receipt.kind == kind:
            covers.append(receipt)
    return min(covers, key=lambda receipt: receipt.receipt_id) if covers else None


def _authorized_source_receipts(
    query: ReferenceSourceQuery,
    receipts: Sequence[ReferenceSourceReceipt],
    validate_source_receipt: SourceAuthorization | None,
) -> tuple[ReferenceSourceReceipt, ...]:
    return tuple(
        receipt
        for receipt in receipts
        if receipt.original == query.original
        and receipt.authorization_id == query.authorization_id
        and receipt.source_version == query.original_version
        and receipt.authorization_version == query.authorization_version
        and _REF.fullmatch(receipt.receipt_id) is not None
        and receipt.source_version.strip()
        and (
            (
                receipt.whole_asset
                and receipt.start_pts is None
                and receipt.end_pts is None
                and receipt.time_base is None
            )
            or (
                not receipt.whole_asset
                and type(receipt.start_pts) is int
                and type(receipt.end_pts) is int
                and receipt.start_pts < receipt.end_pts
                and bool(receipt.time_base)
            )
        )
        and (validate_source_receipt is None or validate_source_receipt(receipt))
    )


def _check_source(
    kind: str,
    frames: Sequence[VerifiedReferenceFrame],
    media: ReferenceMedia,
    actor_id: str,
    validate_source_receipt: SourceAuthorization | None,
    load_source_receipts: SourceLoader | None,
    *,
    source_reads: dict[ReferenceSourceQuery, list[ReferenceSourceSnapshot]] | None = None,
) -> ReferenceSourceProof | None:
    if (
        not frames
        or not media.authorization_id
        or not media.original_version
        or not media.authorization_version
    ):
        return None
    query = ReferenceSourceQuery(
        actor_id,
        media.original,
        media.original_version,
        media.authorization_id,
        media.authorization_version,
        tuple(sorted((frame.frame.evidence_id, frame.pts, frame.time_base) for frame in frames)),
    )
    snapshot = None
    if load_source_receipts is not None:
        reads = source_reads.setdefault(query, []) if source_reads is not None else None
        try:
            snapshot = load_source_receipts(query)
        except _READ_ERRORS:
            return None
        if snapshot is None or not snapshot.revision.strip() or not _SHA.fullmatch(snapshot.sha256):
            return None
        # 有效快照即使否决当前说明，也给出本次权威读取的版本。
        if reads is not None:
            reads.append(snapshot)
        receipts = _authorized_source_receipts(query, snapshot.receipts, None)
    elif validate_source_receipt is not None:
        # 受控兼容调用以本次传入的完整集合为准，交付时也重新归纳冲突。
        receipts = _authorized_source_receipts(
            query, media.source_receipts, validate_source_receipt
        )
    else:
        return None
    receipt = _source_for_frames(kind, frames, receipts)
    if receipt is None:
        return None
    original = receipt.original
    fingerprint = repr((receipt, original.storage_uri, query.frame_points))
    evidence = Evidence(
        "reference:source:" + hashlib.sha256(fingerprint.encode()).hexdigest(),
        original.scope,
        original.work_id,
        "performance",
        "authorized",
        original.captured_at,
        ("mediaProvenance", receipt.kind),
        original_sha256=original.sha256,
        original_uri=original.storage_uri,
        input_refs=tuple(ref for ref, _, _ in query.frame_points),
    )
    return ReferenceSourceProof(
        evidence,
        receipt,
        query,
        snapshot.revision if snapshot else None,
        snapshot.sha256 if snapshot else None,
    )


def _media_blocker(
    work: WorkId,
    scope: EvidenceScope,
    media: ReferenceMedia | None,
    authorize_media: MediaAuthorization | None,
) -> str | None:
    if media is None or not _asset_matches(media.original, work, scope):
        return "REFERENCE_MEDIA_UNAUTHORIZED_OR_MISSING"
    if not media.analysis_allowed or (
        authorize_media is not None and not authorize_media(media.original)
    ):
        return "REFERENCE_ANALYSIS_PERMISSION_UNAVAILABLE"
    return None


def _unavailable_work(
    raw: PerformanceObservation,
    fact: CapturedWork,
    *missing: str,
) -> ReferenceWork:
    work = raw.evidence.work_id
    return ReferenceWork(
        work,
        fact.source,
        f"https://www.douyin.com/video/{work.canonical_video_id}",
        raw,
        None,
        (),
        (),
        None,
        missing,
    )


def _check_cover_bytes(row: Evidence, cover: AuthorizedMedia, storage: StorageAdapter) -> bytes:
    if (
        cover.kind != "image"
        or row.work_id != cover.work_id
        or row.scope != cover.scope
        or row.captured_at != cover.captured_at
        or row.original_sha256 != cover.sha256
        or row.original_uri != cover.storage_uri
        or row.time_ms is not None
    ):
        raise ValueError("封面与已授权原件不一致。")
    with tempfile.TemporaryDirectory(prefix="diagnosis-cover-proof-") as directory:
        path = Path(directory) / "source"
        path.write_bytes(_source_bytes(cover, storage))
        expected = _read_picture(path)
    actual = read_reference_image(
        row, report_scope=cover.scope, storage=storage, expected_size=len(expected)
    )
    if actual != expected:
        raise ValueError("封面与已授权原件不一致。")
    return actual


def _asset_versions(media: ReferenceMedia) -> tuple[str | None, ...]:
    return (
        media.authorization_id,
        media.authorization_version,
        media.original_version,
        media.cover_authorization_id,
        media.cover_authorization_version,
        media.cover_version,
    )


def _audio_proofs(
    inventory: tuple[Evidence, ...],
    media: ReferenceMedia,
    actor_id: str,
    raw_ref: str,
    sent_lengths: Mapping[str, int],
    storage: StorageAdapter,
) -> tuple[VerifiedReferenceAudio, ...]:
    proofs = []
    for row in inventory:
        digest = row.content_sha256
        if row.kind != "audio" or digest is None or digest not in sent_lengths or not row.asset_key:
            continue
        key = _captured_asset_key(row, media.original, "m4a")
        if key is None:
            continue
        try:
            obj = storage.head_object(key)
        except _READ_ERRORS:
            continue
        if obj is not None and (obj.key, obj.provider, obj.bucket) == (
            row.asset_key,
            storage.provider,
            storage.bucket,
        ):
            proofs.append(
                VerifiedReferenceAudio(
                    actor_id,
                    media.original,
                    row,
                    obj.uri,
                    sent_lengths[digest],
                    getattr(row, "stream_index", None),
                    raw_ref,
                    media.original_version,
                    media.authorization_id,
                    media.authorization_version,
                )
            )
    return tuple(proofs)


def _check_audio_bytes(proof: VerifiedReferenceAudio, storage: StorageAdapter) -> None:
    row = proof.segment
    ref = storage_object_ref_from_uri(proof.storage_uri)
    key = _captured_asset_key(row, proof.original, "m4a")
    if (
        row.kind != "audio"
        or not row.asset_key
        or ref.key != row.asset_key
        or (ref.provider, ref.bucket) != (storage.provider, storage.bucket)
        or row.scope != proof.original.scope
        or row.work_id != proof.original.work_id
        or row.original_uri != proof.original.storage_uri
        or row.original_sha256 != proof.original.sha256
        or row.captured_at != proof.original.captured_at
        or row.status != "available"
        or type(row.time_ms) is not int
        or type(row.end_time_ms) is not int
        or not 0 <= row.time_ms < row.end_time_ms
        or getattr(row, "stream_index", None) != proof.stream_index
        or key is None
        or not 0 < proof.size <= MAX_MEDIA_BYTES
    ):
        raise ValueError("父音段不属于本次采集。")
    obj = storage.head_object(key)
    if obj is None or (obj.key, obj.uri, obj.size) != (
        row.asset_key,
        proof.storage_uri,
        proof.size,
    ):
        raise ValueError("父音段已失效或长度不符。")
    digest = hashlib.sha256()
    received = 0
    for chunk in storage.iter_object(row.asset_key, end=proof.size - 1):
        received += len(chunk)
        if received > proof.size:
            raise ValueError("父音段长度不符。")
        digest.update(chunk)
    if received != proof.size or digest.hexdigest() != row.content_sha256:
        raise ValueError("父音段与采集摘要不一致。")


def _transcript_matches(row: Evidence, proof: VerifiedReferenceAudio) -> bool:
    parent = proof.segment
    return (
        row.scope == parent.scope
        and row.work_id == parent.work_id
        and row.original_uri == parent.original_uri
        and row.original_sha256 == parent.original_sha256
        and row.captured_at == parent.captured_at
        and row.status == "available"
        and type(row.time_ms) is int
        and type(row.end_time_ms) is int
        and (row.time_ms, row.end_time_ms) == (parent.time_ms, parent.end_time_ms)
        and 0 <= row.time_ms < row.end_time_ms
        and getattr(row, "stream_index", None) == proof.stream_index
        and row.text is not None
        and hashlib.sha256(row.text.encode()).hexdigest() == row.content_sha256
    )


def _filter_audio(
    inventory: tuple[Evidence, ...],
    proofs: tuple[VerifiedReferenceAudio, ...],
    storage: StorageAdapter,
    authorize_audio: AudioAuthorization | None,
) -> tuple[tuple[Evidence, ...], tuple[VerifiedReferenceAudio, ...]]:
    valid: dict[str, VerifiedReferenceAudio] = {}
    for proof in proofs:
        try:
            if authorize_audio is not None and not authorize_audio(proof):
                continue
            _check_audio_bytes(proof, storage)
        except _READ_ERRORS:
            continue
        valid[proof.segment.evidence_id] = proof
    return (
        tuple(
            row
            for row in inventory
            if (row.kind != "audio" or row.evidence_id in valid)
            and (
                row.kind != "asr"
                or (
                    row.derived_from is not None
                    and row.derived_from in valid
                    and _transcript_matches(row, valid[row.derived_from])
                )
            )
        ),
        tuple(valid.values()),
    )


def verify_reference_audio(
    proof: VerifiedReferenceAudio,
    *,
    scope: EvidenceScope,
    actor_id: str,
    storage: StorageAdapter,
    authorize_media: MediaAuthorization,
    authorize_audio: AudioAuthorization,
) -> None:
    """供服务端同版复查使用。当前许可须包含本次父音段和原件版本。"""
    if (
        proof.actor_id != actor_id
        or proof.original.scope != scope
        or not authorize_media(proof.original)
        or not authorize_audio(proof)
    ):
        raise PermissionError("当前发起者无权使用父音段。")
    _source_bytes(proof.original, storage)
    _check_audio_bytes(proof, storage)


def _check_model_inputs(
    request: ModelMedia,
    media: ReferenceMedia,
    cover: AuthorizedMedia | None,
    storage: StorageAdapter,
    raw_ref: str,
) -> tuple[tuple[VerifiedReferenceFrame, ...], AuthorizedMedia | None]:
    original = media.original
    frames = tuple(row for row in request.evidence if row.kind == "frame")
    images: dict[str, bytes] = {}
    proofs: tuple[VerifiedReferenceFrame, ...] = ()
    if frames:
        checked, gap = _verified_frame_payloads(
            original,
            frames,
            scope=original.scope,
            source_observation_id=raw_ref,
            storage=storage,
            authorize_media=None,
            authorization_id=media.authorization_id,
            original_version=media.original_version,
            authorization_version=media.authorization_version,
        )
        if gap or len(checked) != len(frames):
            raise ValueError("模型输入的原始帧不可用。")
        proofs = tuple(proof for proof, _ in checked)
        images.update((proof.frame.evidence_id, png) for proof, png in checked)
    else:
        _source_bytes(original, storage)
    used_cover = None
    for row in request.evidence:
        asset = cover if row.kind == "cover" else original
        if (
            asset is None
            or row.scope != original.scope
            or row.work_id != original.work_id
            or row.original_uri != asset.storage_uri
            or row.original_sha256 != asset.sha256
            or row.captured_at != asset.captured_at
            or row.status != "available"
        ):
            raise ValueError("模型输入来源与授权原件不一致。")
        if row.kind == "cover":
            images[row.evidence_id] = _check_cover_bytes(row, asset, storage)
            used_cover = asset
        elif row.kind == "image":
            # 单图拆解沿用同源图片核验，仍不得升级为时间帧或行动引用。
            images[row.evidence_id] = _check_cover_bytes(replace(row, kind="cover"), asset, storage)
        elif (
            row.text is not None
            and hashlib.sha256(row.text.encode()).hexdigest() != row.content_sha256
        ):
            raise ValueError("模型输入的文字与采集摘要不一致。")
    if images != request.images:
        raise ValueError("模型接收的图像与已采集字节不一致。")
    return proofs, used_cover


def _exclude_delivery(item: ReferenceWork, reason: str) -> ReferenceWork:
    return replace(
        item,
        work=None,
        frames=(),
        media=(),
        cover=None,
        frame_proofs=(),
        source_proofs=(),
        audio_proofs=(),
        missing_reasons=tuple(dict.fromkeys((*item.missing_reasons, reason))),
        delivery_excluded=True,
    )


def _analyze(
    work: WorkId,
    candidate: BenchmarkCandidate,
    fact: CapturedWork,
    *,
    scope: EvidenceScope,
    storage: StorageAdapter,
    media: ReferenceMedia | None,
    model: MediaModel | None,
    transcribe: Transcribe | None,
    authorize_media: MediaAuthorization | None,
    actor_id: str,
    authorize_call: CallAuthorization | None,
    validate_source_receipt: SourceAuthorization | None,
    load_source_receipts: SourceLoader | None,
    authorize_audio: AudioAuthorization | None,
    spend: ReferenceSpend | None = None,
) -> ReferenceWork:
    raw = _observation(work, candidate, fact, scope)
    url = f"https://www.douyin.com/video/{work.canonical_video_id}"
    missing = []
    if "conflicting_observations" in candidate.comparability_gaps:
        missing.append("REFERENCE_METRIC_OBSERVATIONS_CONFLICT")
    blocker = _media_blocker(work, scope, media, authorize_media)
    if blocker or media is None:
        return _unavailable_work(
            raw, fact, *missing, blocker or "REFERENCE_MEDIA_UNAUTHORIZED_OR_MISSING"
        )
    if spend is not None:
        if spend.attempted >= spend.attempt_limit:
            return _unavailable_work(raw, fact, *missing, "REFERENCE_ANALYSIS_BUDGET_EXHAUSTED")
        spend.attempted += 1
    cover = (
        media.cover
        if _asset_matches(media.cover, work, scope)
        and media.cover
        and media.cover.kind == "image"
        and (authorize_media is None or authorize_media(media.cover))
        else None
    )
    profile = media.profile
    if profile is not None and profile.canonical_video_id != work.canonical_video_id:
        profile = None
        missing.append("REFERENCE_PROFILE_IDENTITY_MISMATCH")
    allowed = fact.source != CaptureSource.PRIVATE_POOL
    if not allowed:
        missing.append("REFERENCE_ANALYSIS_PERMISSION_UNAVAILABLE")

    blocked: list[str] = []
    sent_lengths: dict[str, int] = {}
    audio_proofs: tuple[VerifiedReferenceAudio, ...] = ()

    def check_authority(inputs: ReferenceCallInput) -> None:
        if (
            authorize_media is not None
            and (
                not authorize_media(inputs.original)
                or (inputs.cover is not None and not authorize_media(inputs.cover))
            )
        ) or (authorize_call is not None and not authorize_call(inputs)):
            raise PermissionError("当前发起者已无权使用本次分析输入。")

    def metered_model(request: ModelMedia) -> object:
        nonlocal audio_proofs
        assert model is not None
        operation: Literal["review", "visual"] = "review" if request.review else "visual"
        try:
            if blocked or (
                authorize_media is not None
                and (
                    not authorize_media(media.original)
                    or (
                        cover is not None
                        and any(row.kind == "cover" for row in request.evidence)
                        and not authorize_media(cover)
                    )
                )
            ):
                raise PermissionError("当前发起者已无权使用本次分析输入。")
            evidence, audio_proofs = _filter_audio(
                request.evidence, audio_proofs, storage, authorize_audio
            )
            if evidence != request.evidence:
                missing.append("REFERENCE_ASR_PARENT_AUDIO_UNAVAILABLE")
                request = replace(request, evidence=evidence)
            if not evidence:
                raise ValueError("本次媒体分析输入不可用。")
            proofs, used_cover = _check_model_inputs(
                request, media, cover, storage, fact.evidence_ref
            )
            check_authority(
                ReferenceCallInput(
                    operation,
                    actor_id,
                    media.original,
                    media.authorization_id,
                    used_cover,
                    media.cover_authorization_id if used_cover else None,
                    request.evidence,
                    proofs,
                    original_version=media.original_version,
                    authorization_version=media.authorization_version,
                    cover_version=media.cover_version if used_cover else None,
                    cover_authorization_version=media.cover_authorization_version
                    if used_cover
                    else None,
                    audio_proofs=tuple(
                        proof
                        for proof in audio_proofs
                        if proof.segment.evidence_id in {row.derived_from for row in evidence}
                    ),
                )
            )
        except _REVIEW_MEDIA_ERRORS as exc:
            code = (
                "AUTHORIZATION_UNAVAILABLE"
                if isinstance(exc, PermissionError)
                else "INPUT_UNAVAILABLE"
            )
            blocked.append(f"REFERENCE_{operation.upper()}_{code}")
            raise ValueError("本次媒体分析输入不可用。") from exc
        if spend is not None:
            spend.model_calls += 1
        return model(request)

    def metered_asr(data: bytes, seconds: float) -> TranscriptResult:
        assert transcribe is not None
        digest = hashlib.sha256(data).hexdigest()
        try:
            if blocked or (authorize_media is not None and not authorize_media(media.original)):
                raise PermissionError("当前发起者已无权使用本次分析输入。")
            _source_bytes(media.original, storage)
            check_authority(
                ReferenceCallInput(
                    "asr",
                    actor_id,
                    media.original,
                    media.authorization_id,
                    audio_sha256=digest,
                    audio_duration_s=seconds,
                    original_version=media.original_version,
                    authorization_version=media.authorization_version,
                )
            )
        except _READ_ERRORS as exc:
            code = (
                "AUTHORIZATION_UNAVAILABLE"
                if isinstance(exc, PermissionError)
                else "INPUT_UNAVAILABLE"
            )
            blocked.append(f"REFERENCE_ASR_{code}")
            raise AsrProviderError("本次音轨分析输入不可用。") from exc
        if spend is not None:
            spend.asr_calls += 1
        sent_lengths[digest] = len(data)
        return transcribe(data, seconds)

    analysis = analyze_work(
        work,
        scope=scope,
        media=replace(media.original, public_title=None),
        storage=storage,
        profile=profile,
        cover=cover,
        model=None,
        transcribe=metered_asr if transcribe is not None and allowed else None,
    )
    if blocked:
        return _exclude_delivery(
            _unavailable_work(raw, fact, *missing, *blocked), "REFERENCE_DELIVERY_INPUT_UNAVAILABLE"
        )
    inventory, frames, media_gaps = _check_media(analysis, work, scope, media.original, cover)
    missing.extend(media_gaps)
    run_model = model is not None and allowed
    missing.extend(
        reason.replace("OWN_", "REFERENCE_", 1)
        for reason in analysis.missing_reasons
        if not run_model
        or reason not in {"OWN_MEDIA_MODEL_UNAVAILABLE", "OWN_MEDIA_OBSERVATIONS_UNAVAILABLE"}
    )
    payloads: tuple[tuple[VerifiedReferenceFrame, bytes], ...] = ()
    if frames:
        payloads, frame_gap = _verified_frame_payloads(
            media.original,
            frames,
            scope=scope,
            source_observation_id=fact.evidence_ref,
            storage=storage,
            authorize_media=authorize_media,
            authorization_id=media.authorization_id,
            original_version=media.original_version,
            authorization_version=media.authorization_version,
        )
        if frame_gap:
            missing.append(frame_gap)
        frames = tuple(proof.frame for proof, _ in payloads)
        verified_refs = {row.evidence_id for row in frames}
        inventory = tuple(
            row for row in inventory if row.kind != "frame" or row.evidence_id in verified_refs
        )
    audio_proofs = _audio_proofs(
        inventory, media, actor_id, fact.evidence_ref, sent_lengths, storage
    )
    observed: tuple[Finding, ...] = analysis.findings
    confidence, reviewed = analysis.confidence, analysis.reviewed
    if run_model:
        images = {proof.frame.evidence_id: png for proof, png in payloads}
        model_gaps: list[str] = []
        try:
            for row in inventory:
                if row.kind in {"cover", "image"}:
                    asset = cover if row.kind == "cover" else media.original
                    if asset is None or (
                        authorize_media is not None and not authorize_media(asset)
                    ):
                        raise PermissionError("当前发起者已无权使用本次分析输入。")
                    images[row.evidence_id] = _check_cover_bytes(
                        replace(row, kind="cover"), asset, storage
                    )
        except _REVIEW_MEDIA_ERRORS as exc:
            blocked.append(
                "REFERENCE_VISUAL_AUTHORIZATION_UNAVAILABLE"
                if isinstance(exc, PermissionError)
                else "REFERENCE_VISUAL_INPUT_UNAVAILABLE"
            )
        if not blocked:
            observed, confidence, reviewed = _resolve_findings(
                analysis.route, inventory, images, metered_model, model_gaps
            )
        if blocked:
            return _exclude_delivery(
                _unavailable_work(raw, fact, *missing, *blocked),
                "REFERENCE_DELIVERY_INPUT_UNAVAILABLE",
            )
        missing.extend(reason.replace("OWN_", "REFERENCE_", 1) for reason in model_gaps)
        if not observed:
            missing.append("REFERENCE_MEDIA_OBSERVATIONS_UNAVAILABLE")
    clean_inventory, audio_proofs = _filter_audio(inventory, audio_proofs, storage, authorize_audio)
    if clean_inventory != inventory:
        missing.append("REFERENCE_ASR_PARENT_AUDIO_UNAVAILABLE")
    inventory = clean_inventory
    findings, refused, used_sources = _observations(
        observed,
        inventory,
        analysis.duration_ms,
        payloads,
        lambda kind, proofs: _check_source(
            kind, proofs, media, actor_id, validate_source_receipt, load_source_receipts
        ),
    )
    inventory += tuple(proof.evidence for proof in used_sources.values())
    if refused:
        missing.append("REFERENCE_UNVERIFIED_OR_UNATTRIBUTED_CLAIM")
        if any(
            item.aspect == "scene"
            and item.text.rstrip("。！.! ") in {_AI_DESCRIPTION, _RENDER_DESCRIPTION}
            and not any(
                checked.text == item.text and used_sources.keys() & set(checked.refs)
                for checked in findings
            )
            for item in observed
        ):
            missing.append("REFERENCE_SOURCE_PROVENANCE_UNVERIFIED")
    if len(frames) < len(_SLOTS):
        missing.append("REFERENCE_REPRESENTATIVE_FRAMES_INSUFFICIENT")
    cover_evidence = next((row for row in inventory if row.kind == "cover"), None)
    if not cover_evidence or not any(item.aspect == "cover" for item in findings):
        missing.append("REFERENCE_COVER_OBSERVATION_UNAVAILABLE")
    for aspect in _HOOKS.keys() - {item.aspect for item in findings}:
        missing.append(f"REFERENCE_{aspect.upper()}_UNAVAILABLE")
    if not any(item.aspect == "structure" for item in findings):
        missing.append("REFERENCE_STRUCTURE_UNAVAILABLE")
    metrics = _raw_metrics(raw)
    if any(metrics[name].status != "measured" for name, _ in _COUNTS):
        missing.append("REFERENCE_PUBLIC_INTERACTIONS_INCOMPLETE")

    # 冲突或只有封面时，保留来源和帧，作品不占据有效参考数。
    timed_refs = {row.evidence_id for row in frames}
    usable = any(timed_refs.intersection(item.refs) for item in findings) and confidence != "low"
    report = None
    if usable:
        timed = [item for item in findings if timed_refs.intersection(item.refs)]
        actionable = [item for item in timed if not used_sources.keys() & set(item.refs)]
        recommendations: list[DiagnosisFinding] = []
        adaptable: list[DiagnosisFinding] = []
        avoid: list[DiagnosisFinding] = []
        if actionable:
            basis = next((item for item in actionable if item.aspect == "structure"), actionable[0])
            recommendation, adaptation, limitation = _reference_advice(
                basis.aspect, basis.refs, fact.evidence_ref, candidate
            )
            recommendations.append(recommendation)
            adaptable.append(adaptation)
            avoid.append(limitation)
        refs = [fact.evidence_ref, *(row.evidence_id for row in inventory)]
        title = (
            redact_text(fact.title)[:300].strip()
            if fact.source != CaptureSource.PRIVATE_POOL
            else None
        )
        report = DiagnosisReferenceWork(
            canonicalAccountId=work.canonical_account_id,
            canonicalVideoId=work.canonical_video_id,
            title=title or None,
            evidenceRefs=refs,
            metrics=metrics,
            findings=[
                _finding(f"原作品链接 {url}", [fact.evidence_ref], kind="confirmed"),
                *recommendations,
                *(
                    _finding(
                        item.text,
                        item.refs,
                        kind="confirmed" if used_sources.keys() & set(item.refs) else "observed",
                    )
                    for item in findings
                    if item.aspect not in {*_HOOKS, "structure"}
                ),
            ],
            hooks=[
                _finding(f"{_HOOKS[item.aspect]}：{item.text}", item.refs, kind="observed")
                for item in findings
                if item.aspect in _HOOKS
            ],
            structure=[
                _finding(item.text, item.refs, kind="observed")
                for item in findings
                if item.aspect == "structure"
            ],
            adaptable=adaptable,
            avoid=avoid,
        )
    else:
        missing.append("REFERENCE_TIMED_OBSERVATIONS_UNAVAILABLE")
    return ReferenceWork(
        work,
        fact.source,
        url,
        raw,
        report,
        inventory,
        frames,
        cover_evidence,
        tuple(sorted(set(missing))),
        reviewed,
        tuple(proof for proof, _ in payloads),
        tuple(used_sources.values()),
        asset_versions=_asset_versions(media),
        audio_proofs=audio_proofs,
    )


def analyze_reference_work(
    discovery: BenchmarkDiscovery,
    work_id: WorkId,
    *,
    scope: EvidenceScope,
    storage: StorageAdapter,
    media: ReferenceMedia | None,
    model: MediaModel | None = None,
    transcribe: Transcribe | None = None,
    actor_id: str | None = None,
    authorize_media: MediaAuthorization | None = None,
    authorize_call: CallAuthorization | None = None,
    validate_source_receipt: SourceAuthorization | None = None,
    load_source_receipts: SourceLoader | None = None,
    authorize_audio: AudioAuthorization | None = None,
) -> ReferenceWork | None:
    """单作品入口只消费当前报告已获准的规范候选。未知或别名返回缺位。"""
    _same_scope(discovery, scope, actor_id)
    candidates, _ = _trusted_candidates(discovery, scope)
    selected = candidates.get(work_id)
    if selected is None:
        return None
    result = _analyze(
        work_id,
        *selected,
        scope=scope,
        storage=storage,
        media=media,
        model=model,
        transcribe=transcribe,
        authorize_media=authorize_media,
        actor_id=actor_id or scope.owner_id,
        authorize_call=authorize_call,
        validate_source_receipt=validate_source_receipt,
        load_source_receipts=load_source_receipts,
        authorize_audio=authorize_audio,
    )
    return _recheck_delivery(
        result,
        selected[0],
        media,
        storage,
        authorize_media,
        validate_source_receipt,
        load_source_receipts,
        actor_id or scope.owner_id,
        authorize_audio,
    )


def _verify_formats(
    discovery: BenchmarkDiscovery,
    scope: EvidenceScope,
    candidates: Mapping[WorkId, tuple[BenchmarkCandidate, CapturedWork]],
    raw: Mapping[WorkId, PerformanceObservation],
    formats: Mapping[WorkId, tuple[BenchmarkFormatEvidence, Evidence]],
    media_by_work: Mapping[WorkId, ReferenceMedia],
    storage: StorageAdapter,
    authorize_media: MediaAuthorization | None,
) -> tuple[dict[WorkId, tuple[BenchmarkFormatEvidence, VerifiedReferenceFrame]], dict[str, str]]:
    verified = {}
    rejected = {}
    format_refs = Counter(row.evidence_id for _, row in formats.values())
    raw_refs = {observation.evidence.evidence_id for observation in raw.values()}
    for work, (_, fact) in candidates.items():
        supplied = formats.get(work)
        if supplied is None or raw[work].evidence.source != "public":
            continue
        form, row = supplied
        if (
            form.scope != discovery.collection.scope
            or form.work_id != work
            or form.observation_ref != fact.evidence_ref
            or not isinstance(form.work_format, WorkFormat)
            or form.media_evidence_ref != row.evidence_id
            or format_refs[row.evidence_id] != 1
            or row.evidence_id in raw_refs
        ):
            rejected[fact.evidence_ref] = "REFERENCE_FORMAT_BINDING_INVALID"
            continue
        media = media_by_work.get(work)
        if (
            media is None
            or not media.analysis_allowed
            or not _asset_matches(media.original, work, scope)
        ):
            rejected[fact.evidence_ref] = "REFERENCE_FORMAT_AUTHORIZATION_UNAVAILABLE"
            continue
        rows, gap = _verified_frame_payloads(
            media.original,
            (row,),
            scope=scope,
            source_observation_id=fact.evidence_ref,
            storage=storage,
            authorize_media=authorize_media,
            authorization_id=media.authorization_id,
            original_version=media.original_version,
            authorization_version=media.authorization_version,
        )
        if not rows:
            rejected[fact.evidence_ref] = gap or "REFERENCE_FORMAT_BINDING_INVALID"
            continue
        verified[work] = (form, rows[0][0])
    return verified, rejected


def _comparison_metrics(
    discovery: BenchmarkDiscovery,
    scope: EvidenceScope,
    candidates: Mapping[WorkId, tuple[BenchmarkCandidate, CapturedWork]],
    raw: Mapping[WorkId, PerformanceObservation],
    formats: Mapping[WorkId, tuple[BenchmarkFormatEvidence, VerifiedReferenceFrame]],
    selected: set[WorkId],
) -> tuple[tuple[ReferenceMetric, ...], tuple[Evidence, ...]]:
    facts = []
    shortlist = []
    frame_records = {work: proof.frame for work, (_, proof) in formats.items()}
    for work in formats:
        item, fact = candidates[work]
        observation = raw[work]
        # AD-05 接收的是这条完整观测的规范化投影，不取候选其他搜索命中的值。
        facts.append(
            replace(
                fact,
                likes=observation.digg_count,
                comments=observation.comment_count,
                collects=observation.collect_count,
                shares=observation.share_count,
                play_count=observation.play_count,
                play_definition=observation.play_definition,
            )
        )
        shortlist.append(item)
    comparison = compare_benchmark_works(
        BenchmarkDiscovery(
            replace(discovery.collection, works=tuple(facts)),
            replace(discovery.shortlist, candidates=tuple(shortlist)),
        ),
        verified_formats={work: form for work, (form, _) in formats.items()},
        trusted_media={
            work: (
                proof.original,
                WorkAnalysis(
                    work,
                    "visual",
                    (form.work_format,),
                    (),
                    (proof.frame,),
                    (),
                    (),
                    "low",
                    proof.duration_ms,
                ),
            )
            for work, (form, proof) in formats.items()
        },
        media_scope=scope,
    )
    derived = []
    retained: dict[str, Evidence] = {}
    for cohort in comparison.cohorts:
        baseline = cohort.baseline
        rate = baseline.basis.kind == "interactions_per_play"
        group_inputs = tuple(
            row
            for member in cohort.works
            for row in (raw[member.work.id].evidence, frame_records[member.work.id])
        )
        for result in cohort.works:
            work = result.work.id
            if work not in selected:
                continue
            own_inputs = (raw[work].evidence, frame_records[work])
            calculations: list[
                tuple[str, int | float, tuple[Evidence, ...], ComparableMedian | None]
            ] = [
                (
                    "interactionsPerPlay" if rate else "publicInteractions",
                    result.metric_value,
                    own_inputs,
                    None,
                )
            ]
            if result.relative_index is not None:
                calculations.append(
                    (
                        "relativePlayIndex" if rate else "relativeInteractionIndex",
                        result.relative_index,
                        group_inputs,
                        baseline,
                    )
                )
            for name, value, inputs, group in calculations:
                refs = tuple(row.evidence_id for row in inputs)
                fingerprint = repr((scope, work, name, value, baseline.basis, group, refs))
                evidence = Evidence(
                    "reference:derived:" + hashlib.sha256(fingerprint.encode()).hexdigest(),
                    scope,
                    work,
                    "performance",
                    "public",
                    discovery.collection.captured_at,
                    (name, "derived"),
                    input_refs=refs,
                )
                retained.update((row.evidence_id, row) for row in inputs)
                derived.append(ReferenceMetric(name, value, evidence, baseline.basis, group))
    return tuple(derived), tuple(retained.values())


def _recheck_comparison_inputs(
    formats: dict[WorkId, tuple[BenchmarkFormatEvidence, VerifiedReferenceFrame]],
    rejected: dict[str, str],
    media_by_work: Mapping[WorkId, ReferenceMedia],
    storage: StorageAdapter,
    scope: EvidenceScope,
    authorize_media: MediaAuthorization | None,
) -> None:
    # 深拆可能跨越撤权或删除；重查已核对的字节，避免新增对象重新纳入先前失效的候选。
    for work, (_, proof) in tuple(formats.items()):
        reason = None
        current = media_by_work.get(work)
        if (
            current is None
            or not current.analysis_allowed
            or current.original != proof.original
            or current.original_version != proof.original_version
            or current.authorization_id != proof.authorization_id
            or current.authorization_version != proof.authorization_version
            or (authorize_media is not None and not authorize_media(proof.original))
        ):
            reason = "REFERENCE_FORMAT_AUTHORIZATION_UNAVAILABLE"
        else:
            try:
                if len(_source_bytes(proof.original, storage)) != proof.original_size:
                    raise ValueError("比较原件大小与取证结果不一致。")
            except _READ_ERRORS:
                reason = "REFERENCE_FORMAT_ORIGINAL_UNAVAILABLE"
            else:
                try:
                    read_reference_image(
                        proof.frame,
                        report_scope=scope,
                        storage=storage,
                        expected_size=proof.png_size,
                    )
                except _READ_ERRORS:
                    reason = "REFERENCE_FORMAT_FRAME_MISSING_OR_CHANGED"
        if reason:
            rejected[proof.source_observation_id] = reason
            del formats[work]


def _independent_visual_basis(
    findings: Sequence[DiagnosisFinding],
    hooks: Sequence[DiagnosisFinding],
    structure: Sequence[DiagnosisFinding],
    frames: Mapping[str, VerifiedReferenceFrame],
) -> tuple[str, list[str]] | None:
    for aspect, observations in (
        ("structure", structure),
        (
            "visual_hook",
            [hook for hook in hooks if hook.text.startswith(f"{_HOOKS['visual_hook']}：")],
        ),
        (
            "story_hook",
            [hook for hook in hooks if hook.text.startswith(f"{_HOOKS['story_hook']}：")],
        ),
        ("scene", findings),
    ):
        for observation in observations:
            if (
                observation.kind == "observed"
                and observation.evidenceRefs
                and set(observation.evidenceRefs) <= frames.keys()
            ):
                return aspect, observation.evidenceRefs
    return None


def _recheck_delivery(
    item: ReferenceWork,
    candidate: BenchmarkCandidate,
    media: ReferenceMedia | None,
    storage: StorageAdapter,
    authorize_media: MediaAuthorization | None,
    validate_source_receipt: SourceAuthorization | None,
    load_source_receipts: SourceLoader | None,
    actor_id: str,
    authorize_audio: AudioAuthorization | None,
) -> ReferenceWork:
    if not item.media:
        return item
    scope = item.raw.evidence.scope
    if media is None or _media_blocker(item.id, scope, media, authorize_media):
        return _exclude_delivery(item, "REFERENCE_DELIVERY_AUTHORIZATION_UNAVAILABLE")
    if item.asset_versions != _asset_versions(media) or any(
        row.original_uri != media.original.storage_uri
        or row.original_sha256 != media.original.sha256
        or row.captured_at != media.original.captured_at
        for row in item.media
        if row.kind != "cover"
    ):
        return _exclude_delivery(item, "REFERENCE_DELIVERY_SOURCE_UNAVAILABLE")
    if item.cover is not None and (
        media.cover is None or (authorize_media is not None and not authorize_media(media.cover))
    ):
        return _exclude_delivery(item, "REFERENCE_DELIVERY_AUTHORIZATION_UNAVAILABLE")
    try:
        _source_bytes(media.original, storage)
    except _READ_ERRORS:
        return _exclude_delivery(item, "REFERENCE_DELIVERY_ORIGINAL_UNAVAILABLE")
    try:
        for proof in item.frame_proofs:
            read_reference_image(
                proof.frame, report_scope=scope, storage=storage, expected_size=proof.png_size
            )
        if item.cover is not None and media.cover is not None:
            _check_cover_bytes(item.cover, media.cover, storage)
    except _REVIEW_MEDIA_ERRORS:
        return _exclude_delivery(item, "REFERENCE_DELIVERY_FRAME_UNAVAILABLE")
    inventory, audio_proofs = _filter_audio(item.media, item.audio_proofs, storage, authorize_audio)
    missing = set(item.missing_reasons)
    if inventory != item.media:
        missing.add("REFERENCE_ASR_PARENT_AUDIO_UNAVAILABLE")
    frames = {proof.frame.evidence_id: proof for proof in item.frame_proofs}
    source_refs = {proof.evidence.evidence_id for proof in item.source_proofs}

    def recheck_sources(
        current_media: ReferenceMedia,
    ) -> tuple[
        dict[str, ReferenceSourceProof], dict[ReferenceSourceQuery, list[ReferenceSourceSnapshot]]
    ]:
        sources: dict[str, ReferenceSourceProof] = {}
        reads: dict[ReferenceSourceQuery, list[ReferenceSourceSnapshot]] = {}
        for previous in item.source_proofs:
            refs = previous.evidence.input_refs
            if not refs or not all(ref in frames for ref in refs):
                if load_source_receipts is not None:
                    reads.setdefault(previous.query, [])
                continue
            current = _check_source(
                previous.receipt.kind,
                [frames[ref] for ref in refs],
                current_media,
                actor_id,
                validate_source_receipt,
                load_source_receipts,
                source_reads=reads,
            )
            if current is not None:
                sources[previous.evidence.evidence_id] = current
        return sources, reads

    sources, source_reads = recheck_sources(media)
    revisions = {read.revision for reads in source_reads.values() for read in reads}
    if len(revisions) > 1 and len(source_reads) > 1 and sources.keys() == source_refs:
        # 首轮只换版、没有拒绝。整轮重读一次并替换，不把上一轮的成功读取混入。
        sources, source_reads = recheck_sources(media)
        revisions = {read.revision for reads in source_reads.values() for read in reads}
    if sources.keys() != source_refs:
        missing.add("REFERENCE_SOURCE_PROVENANCE_UNVERIFIED")
    # 摘要按查询范围校验。跨范围只对齐原件与许可下的权威版本。
    if len(revisions) > 1 or any(
        len({read.sha256 for read in reads}) > 1 for reads in source_reads.values()
    ):
        missing.update(
            {"REFERENCE_SOURCE_PROVENANCE_CONFLICT", "REFERENCE_SOURCE_PROVENANCE_UNVERIFIED"}
        )
        sources.clear()
    elif any(not reads for reads in source_reads.values()):
        missing.add("REFERENCE_SOURCE_SNAPSHOT_UNAVAILABLE")
        sources.clear()
    elif sources and source_reads:
        # 同版其他范围读到的否决收据也参与归纳，只复验已经单独获准的说明。
        receipts = tuple(
            receipt
            for query, reads in source_reads.items()
            for read in reads
            for receipt in _authorized_source_receipts(query, read.receipts, None)
        )
        for old, source_proof in tuple(sources.items()):
            if (
                _source_for_frames(
                    source_proof.receipt.kind,
                    [frames[ref] for ref in source_proof.evidence.input_refs],
                    receipts,
                )
                is None
            ):
                del sources[old]
                missing.add("REFERENCE_SOURCE_PROVENANCE_UNVERIFIED")

    current_by_ref, conflicts = _unique_source_proofs(sources.values())
    if conflicts:
        missing.update(
            {"REFERENCE_SOURCE_PROVENANCE_CONFLICT", "REFERENCE_SOURCE_PROVENANCE_UNVERIFIED"}
        )
        sources = {
            old: proof
            for old, proof in sources.items()
            if proof.evidence.evidence_id in current_by_ref
        }
    inventory = tuple(row for row in inventory if row.evidence_id not in source_refs) + tuple(
        proof.evidence for proof in current_by_ref.values()
    )
    current_sources = tuple(current_by_ref.values())
    if inventory == item.media and current_sources == item.source_proofs:
        return item
    report = item.work
    if report is not None:
        evidence_refs = list(
            dict.fromkeys([item.raw.evidence.evidence_id, *(row.evidence_id for row in inventory)])
        )
        available = set(evidence_refs)
        unavailable_sources = source_refs - sources.keys()

        def keep(findings: list[DiagnosisFinding]) -> list[DiagnosisFinding]:
            result = []
            for finding in findings:
                if not unavailable_sources.isdisjoint(finding.evidenceRefs):
                    continue
                refs = list(
                    dict.fromkeys(
                        sources[ref].evidence.evidence_id if ref in sources else ref
                        for ref in finding.evidenceRefs
                    )
                )
                if set(refs) <= available:
                    result.append(finding.model_copy(update={"evidenceRefs": refs}))
            return result

        findings = keep(report.findings)
        hooks = keep(report.hooks)
        structure = keep(report.structure)
        adaptable = keep(report.adaptable)
        avoid = keep(report.avoid)
        if report.adaptable and not adaptable:
            findings = [finding for finding in findings if finding.kind != "inferred"]
            basis = _independent_visual_basis(findings, hooks, structure, frames)
            if basis is None:
                missing.add("REFERENCE_ACTION_BASIS_UNAVAILABLE")
            else:
                recommendation, adaptation, limitation = _reference_advice(
                    *basis, item.raw.evidence.evidence_id, candidate
                )
                findings.insert(1, recommendation)
                adaptable = [adaptation]
                avoid = [limitation]
        if not any(hook.text.startswith("口播钩子：") for hook in hooks):
            missing.add("REFERENCE_ORAL_HOOK_UNAVAILABLE")
        if not structure:
            missing.add("REFERENCE_STRUCTURE_UNAVAILABLE")
        if any(
            finding.kind in {"observed", "confirmed"} and frames.keys() & set(finding.evidenceRefs)
            for finding in (*findings, *hooks, *structure)
        ):
            report = DiagnosisReferenceWork.model_validate(
                report.model_copy(
                    update={
                        "evidenceRefs": evidence_refs,
                        "findings": findings,
                        "hooks": hooks,
                        "structure": structure,
                        "adaptable": adaptable,
                        "avoid": avoid,
                    }
                ).model_dump(mode="json")
            )
        else:
            report = None
            missing.add("REFERENCE_TIMED_OBSERVATIONS_UNAVAILABLE")
    return replace(
        item,
        work=report,
        media=inventory,
        audio_proofs=audio_proofs,
        source_proofs=current_sources,
        missing_reasons=tuple(sorted(missing)),
    )


def analyze_reference_works(
    discovery: BenchmarkDiscovery,
    *,
    scope: EvidenceScope,
    storage: StorageAdapter,
    media_by_work: Mapping[WorkId, ReferenceMedia],
    model: MediaModel | None = None,
    transcribe: Transcribe | None = None,
    formats: Mapping[WorkId, tuple[BenchmarkFormatEvidence, Evidence]] | None = None,
    actor_id: str | None = None,
    authorize_media: MediaAuthorization | None = None,
    analysis_attempt_limit: int = REFERENCE_TARGET,
    authorize_call: CallAuthorization | None = None,
    validate_source_receipt: SourceAuthorization | None = None,
    load_source_receipts: SourceLoader | None = None,
    authorize_audio: AudioAuthorization | None = None,
) -> ReferenceAnalysis:
    """在当次授权与已批成本内按顺序补位，基准保留未入选的可信观察。"""
    _same_scope(discovery, scope, actor_id)
    if type(analysis_attempt_limit) is not int or not 0 <= analysis_attempt_limit <= max(
        REFERENCE_TARGET, discovery.collection.config.candidate_limit
    ):
        raise ValueError("参考分析预算超出候选上限。")
    candidates, missing = _trusted_candidates(discovery, scope)
    raw = {work: _observation(work, *record, scope) for work, record in candidates.items()}
    # 深拆会生成新帧。必须先核对当次比较提交的既有对象，避免重新生成掩盖已删除的证据。
    verified_formats, comparison_rejections = _verify_formats(
        discovery,
        scope,
        candidates,
        raw,
        formats or {},
        media_by_work,
        storage,
        authorize_media,
    )
    spend = ReferenceSpend(analysis_attempt_limit)
    works: list[ReferenceWork] = []
    selected: set[WorkId] = set()

    def refresh_delivery() -> set[WorkId]:
        _recheck_comparison_inputs(
            verified_formats, comparison_rejections, media_by_work, storage, scope, authorize_media
        )
        works[:] = [
            _recheck_delivery(
                item,
                candidates[item.id][0],
                media_by_work.get(item.id),
                storage,
                authorize_media,
                validate_source_receipt,
                load_source_receipts,
                actor_id or scope.owner_id,
                authorize_audio,
            )
            for item in works
        ]
        return {item.id for item in works if item.work is not None}

    for work, candidate in candidates.items():
        item = _analyze(
            work,
            *candidate,
            scope=scope,
            storage=storage,
            media=media_by_work.get(work),
            model=model,
            transcribe=transcribe,
            authorize_media=authorize_media,
            actor_id=actor_id or scope.owner_id,
            authorize_call=authorize_call,
            validate_source_receipt=validate_source_receipt,
            load_source_receipts=load_source_receipts,
            authorize_audio=authorize_audio,
            spend=spend,
        )
        works.append(item)
        if item.work is not None:
            selected.add(work)
            if len(selected) == REFERENCE_TARGET:
                selected = refresh_delivery()
                if len(selected) == REFERENCE_TARGET:
                    break
    else:
        selected = refresh_delivery()

    excluded = {item.id for item in works if item.delivery_excluded}
    for work in excluded & verified_formats.keys():
        _, proof = verified_formats.pop(work)
        comparison_rejections[proof.source_observation_id] = "REFERENCE_FORMAT_DELIVERY_UNAVAILABLE"
    derived, trace = _comparison_metrics(
        discovery,
        scope,
        candidates,
        raw,
        verified_formats,
        selected,
    )
    derived_by_work: dict[WorkId, dict[str, DiagnosisMetric]] = {}
    for metric in derived:
        derived_by_work.setdefault(metric.evidence.work_id, {})[metric.name] = DiagnosisMetric(
            value=metric.value,
            status="measured",
            metricSource="public",
            evidenceRefs=[metric.evidence.evidence_id],
        )
    for item in works:
        if item.work is not None:
            item.work.metrics.update(derived_by_work.get(item.id, {}))
        if item.work is not None or item.delivery_excluded or len(selected) < REFERENCE_TARGET:
            missing.extend(item.missing_reasons)
    if len(selected) < REFERENCE_TARGET:
        if "REFERENCE_ANALYSIS_BUDGET_EXHAUSTED" not in missing:
            missing.append("REFERENCE_CANDIDATES_EXHAUSTED")
        missing.append("REFERENCE_SAMPLE_INSUFFICIENT")
    missing.extend(comparison_rejections.values())

    # 只有实际使用的基准成员进入报告证据。私有观察和素材路径留在原授权域内。
    trusted: dict[str, Evidence] = {}
    for row in (
        *trace,
        *(
            item.evidence
            for item in raw.values()
            if item.evidence.evidence_id in comparison_rejections
            and item.evidence.work_id not in excluded
        ),
        *(
            row
            for item in works
            if not item.delivery_excluded
            for row in (item.raw.evidence, *item.media)
        ),
        *(metric.evidence for metric in derived),
    ):
        if row.evidence_id in trusted and trusted[row.evidence_id] != row:
            raise ValueError("同行证据编号对应不同采集记录。")
        trusted[row.evidence_id] = row
    frame_proofs = {
        proof.frame.evidence_id: proof
        for proof in (
            *(proof for _, proof in verified_formats.values()),
            *(proof for item in works for proof in item.frame_proofs),
        )
        if proof.frame.evidence_id in trusted
    }
    return ReferenceAnalysis(
        tuple(works),
        tuple(sorted(set(missing))),
        tuple(trusted.values()),
        derived,
        tuple(item for item in raw.values() if item.evidence.evidence_id in trusted),
        frame_proofs=tuple(frame_proofs.values()),
        comparison_rejections=tuple(comparison_rejections.items()),
        spend=spend,
    )


def read_reference_image(
    image: Evidence,
    *,
    report_scope: EvidenceScope,
    storage: StorageAdapter,
    expected_size: int | None = None,
) -> bytes:
    """由已鉴权的报告证据服务使用，校验采集归属和实际私有图片内容。"""
    if (
        image.scope != report_scope
        or image.source != "media"
        or image.status != "available"
        or image.kind not in {"frame", "cover"}
        or not image.asset_key
        or not image.content_sha256
    ):
        raise PermissionError("报告截图证据不可读取。")
    stored = storage.head_object(image.asset_key)
    if stored is None:
        raise FileNotFoundError("报告截图不可用。")
    if not 0 < stored.size <= _IMAGE_BYTES_LIMIT or (
        expected_size is not None and stored.size != expected_size
    ):
        raise ValueError("报告截图与采集记录不一致。")
    data = bytearray()
    for chunk in storage.iter_object(image.asset_key, end=stored.size - 1):
        data.extend(chunk)
        if len(data) > stored.size:
            raise ValueError("报告截图与采集记录不一致。")
    if len(data) != stored.size or hashlib.sha256(data).hexdigest() != image.content_sha256:
        raise ValueError("报告截图与采集记录不一致。")
    return bytes(data)
