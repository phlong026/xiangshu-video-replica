"""AD-07 同行作品拆解。候选、原始观测、模型观察和派生值各自取证。"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Literal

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
from app.account_diagnosis_knowledge import KNOWLEDGE_RULES, RUBRIC_VERSION
from app.account_diagnosis_media_analysis import (
    AuthorizedMedia,
    Evidence,
    EvidenceScope,
    Finding,
    MediaModel,
    PerformanceObservation,
    Transcribe,
    WorkAnalysis,
    analyze_work,
)
from app.account_diagnosis_profile import ProfileWork, WorkFormat
from app.account_diagnosis_relative_metrics import ComparableMedian, MetricBasis, WorkId
from app.external_calls import redact_text
from app.storage import StorageAdapter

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
    "text_hook": frozenset({"frame", "subtitle"}),
    "oral_hook": frozenset({"asr"}),
}
_SLOTS = ("opening", "middle", "closing")
_ASSERTION = re.compile(
    r"真实(?:案例|工地|项目|实拍)|确为|证实|证明|保证|一定|包过|承重|抗震|验收合格|"
    r"施工规范|符合规范|工期为|造价为|面积为|每平(?:方)?[\d一二三四五六七八九十百千万]"
)


@dataclass(frozen=True)
class ReferenceMedia:
    original: AuthorizedMedia
    cover: AuthorizedMedia | None = None
    profile: ProfileWork | None = None
    # 采集端须单独核准送分析的素材；公开作品链接不代表原件可送分析。
    analysis_allowed: bool = False


@dataclass(frozen=True)
class ReferenceMetric:
    name: str
    value: int | float
    evidence: Evidence
    basis: MetricBasis
    baseline: ComparableMedian | None = None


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


@dataclass(frozen=True)
class ReferenceAnalysis:
    works: tuple[ReferenceWork, ...]
    missing_reasons: tuple[str, ...]
    trusted_evidence: tuple[Evidence, ...]
    derived_metrics: tuple[ReferenceMetric, ...] = ()
    source_observations: tuple[PerformanceObservation, ...] = ()
    rule_version: str = RUBRIC_VERSION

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
            },
            "rawObservations": {
                item.evidence.evidence_id: {
                    "counts": {name: metric.value for name, metric in _raw_metrics(item).items()},
                    "playDefinition": item.play_definition,
                }
                for item in self.source_observations
            },
            "derivedMetrics": {
                item.evidence.evidence_id: {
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


def _observations(
    findings: Sequence[Finding], media: tuple[Evidence, ...], duration: int | None
) -> tuple[list[Finding], bool]:
    by_ref = {row.evidence_id: row for row in media}
    accepted = []
    refused = False
    for item in findings:
        if item.aspect in {"avoid", "transferable", "title"}:
            continue
        if (
            not set(item.refs) <= by_ref.keys()
            or item.claim is not None
            or _ASSERTION.search(item.text)
            or redact_text(item.text) != item.text
            or any(
                row.text and len(row.text.strip()) >= 8 and row.text.strip() in item.text
                for row in (by_ref[ref] for ref in item.refs)
            )
        ):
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
        accepted.append(item)
    return accepted, refused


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
) -> ReferenceWork:
    raw = _observation(work, candidate, fact, scope)
    url = f"https://www.douyin.com/video/{work.canonical_video_id}"
    missing = []
    if "conflicting_observations" in candidate.comparability_gaps:
        missing.append("REFERENCE_METRIC_OBSERVATIONS_CONFLICT")
    if media is None or not _asset_matches(media.original, work, scope):
        return ReferenceWork(
            work,
            fact.source,
            url,
            raw,
            None,
            (),
            (),
            None,
            (*missing, "REFERENCE_MEDIA_UNAUTHORIZED_OR_MISSING"),
        )
    cover = (
        media.cover
        if _asset_matches(media.cover, work, scope) and media.cover and media.cover.kind == "image"
        else None
    )
    profile = media.profile
    if profile is not None and profile.canonical_video_id != work.canonical_video_id:
        profile = None
        missing.append("REFERENCE_PROFILE_IDENTITY_MISMATCH")
    allowed = media.analysis_allowed and fact.source != CaptureSource.PRIVATE_POOL
    if not allowed:
        missing.append("REFERENCE_ANALYSIS_PERMISSION_UNAVAILABLE")
    analysis = analyze_work(
        work,
        scope=scope,
        media=replace(media.original, public_title=None),
        storage=storage,
        profile=profile,
        cover=cover,
        model=model if allowed else None,
        transcribe=transcribe if allowed else None,
    )
    inventory, frames, media_gaps = _check_media(analysis, work, scope, media.original, cover)
    missing.extend(media_gaps)
    missing.extend(reason.replace("OWN_", "REFERENCE_", 1) for reason in analysis.missing_reasons)
    findings, refused = _observations(analysis.findings, inventory, analysis.duration_ms)
    if refused:
        missing.append("REFERENCE_UNVERIFIED_OR_UNATTRIBUTED_CLAIM")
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
    usable = (
        any(timed_refs.intersection(item.refs) for item in findings)
        and analysis.confidence != "low"
    )
    report = None
    if usable:
        timed = [item for item in findings if timed_refs.intersection(item.refs)]
        basis = next((item for item in timed if item.aspect == "structure"), timed[0])
        mechanism = {
            "structure": "分段组织和信息展开顺序",
            "visual_hook": "开场画面如何带入主题",
            "text_hook": "首段文字如何提示重点",
            "story_hook": "铺垫如何推进到下一段",
        }.get(basis.aspect, "关键画面如何辅助说明")
        recommendation = f"题材与诊断范围相关，可用来对照{mechanism}。"
        recommendation_refs = [fact.evidence_ref, *basis.refs]
        refs = [fact.evidence_ref, *(row.evidence_id for row in inventory)]
        risk = next(
            (
                KNOWLEDGE_RULES[topic].risk
                for topic in candidate.matched_topics
                if topic in KNOWLEDGE_RULES
            ),
            None,
        )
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
                _finding(recommendation, recommendation_refs, kind="inferred"),
                *(
                    _finding(item.text, item.refs, kind="observed")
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
            adaptable=[
                _finding(
                    f"复盘{mechanism}，用自己的项目、画面和措辞重新设计。",
                    basis.refs,
                    kind="inferred",
                )
            ],
            avoid=[
                _finding(
                    "原台词、画面、封面设计和项目事实不得照搬。" + (risk or ""),
                    basis.refs,
                    kind="inferred",
                )
            ],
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
        analysis.reviewed,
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
) -> ReferenceWork | None:
    """单作品入口只消费当前报告已获准的规范候选。未知或别名返回缺位。"""
    _same_scope(discovery, scope, actor_id)
    candidates, _ = _trusted_candidates(discovery, scope)
    selected = candidates.get(work_id)
    if selected is None:
        return None
    return _analyze(
        work_id,
        *selected,
        scope=scope,
        storage=storage,
        media=media,
        model=model,
        transcribe=transcribe,
    )


def _comparison_metrics(
    discovery: BenchmarkDiscovery,
    scope: EvidenceScope,
    candidates: Mapping[WorkId, tuple[BenchmarkCandidate, CapturedWork]],
    raw: Mapping[WorkId, PerformanceObservation],
    formats: Mapping[WorkId, tuple[BenchmarkFormatEvidence, Evidence]],
    selected: set[WorkId],
) -> tuple[tuple[ReferenceMetric, ...], tuple[Evidence, ...]]:
    facts = []
    shortlist = []
    verified: dict[WorkId, BenchmarkFormatEvidence] = {}
    frame_records: dict[WorkId, Evidence] = {}
    format_refs = Counter(row.evidence_id for _, row in formats.values())
    for work, (item, fact) in candidates.items():
        supplied = formats.get(work)
        observation = raw[work]
        if supplied is None or observation.evidence.source != "public":
            continue
        form, row = supplied
        if (
            form.scope != discovery.collection.scope
            or form.work_id != work
            or form.observation_ref != fact.evidence_ref
            or not isinstance(form.work_format, WorkFormat)
            or form.media_evidence_ref != row.evidence_id
            or row.scope != scope
            or row.work_id != work
            or row.status != "available"
            or row.source != "media"
            or row.kind not in {"frame", "image", "cover"}
            or row.captured_at.utcoffset() is None
            or not row.asset_key
            or not row.original_sha256
            or _SHA.fullmatch(row.original_sha256) is None
            or not row.content_sha256
            or _SHA.fullmatch(row.content_sha256) is None
            or _REF.fullmatch(row.evidence_id) is None
            or format_refs[row.evidence_id] != 1
            or row.evidence_id in {raw_item.evidence.evidence_id for raw_item in raw.values()}
            or (row.kind == "frame" and (type(row.time_ms) is not int or row.time_ms < 0))
        ):
            continue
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
        verified[work] = form
        frame_records[work] = row
    comparison = compare_benchmark_works(
        BenchmarkDiscovery(
            replace(discovery.collection, works=tuple(facts)),
            replace(discovery.shortlist, candidates=tuple(shortlist)),
        ),
        verified_formats=verified,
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
) -> ReferenceAnalysis:
    """消费 AD-04 已排序候选及授信素材。深拆最多六条，组基准可保留未入选观察。"""
    _same_scope(discovery, scope, actor_id)
    candidates, missing = _trusted_candidates(discovery, scope)

    def missing_media(work: WorkId) -> bool:
        media = media_by_work.get(work)
        return media is None or not _asset_matches(media.original, work, scope)

    selected = sorted(candidates, key=missing_media)[:REFERENCE_TARGET]
    works = tuple(
        _analyze(
            work,
            *candidates[work],
            scope=scope,
            storage=storage,
            media=media_by_work.get(work),
            model=model,
            transcribe=transcribe,
        )
        for work in selected
    )
    raw = {work: _observation(work, *record, scope) for work, record in candidates.items()}
    derived, trace = _comparison_metrics(
        discovery,
        scope,
        candidates,
        raw,
        formats or {},
        {item.id for item in works if item.work is not None},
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
        missing.extend(item.missing_reasons)
    if sum(item.work is not None for item in works) < REFERENCE_TARGET:
        missing.append("REFERENCE_SAMPLE_INSUFFICIENT")

    # 只有实际使用的基准成员进入报告证据。私有观察和素材路径留在原授权域内。
    trusted: dict[str, Evidence] = {}
    for row in (
        *trace,
        *(row for item in works for row in (item.raw.evidence, *item.media)),
        *(metric.evidence for metric in derived),
    ):
        if row.evidence_id in trusted and trusted[row.evidence_id] != row:
            raise ValueError("同行证据编号对应不同采集记录。")
        trusted[row.evidence_id] = row
    return ReferenceAnalysis(
        works,
        tuple(sorted(set(missing))),
        tuple(trusted.values()),
        derived,
        tuple(item for item in raw.values() if item.evidence.evidence_id in trusted),
    )


def read_reference_image(
    image: Evidence, *, report_scope: EvidenceScope, storage: StorageAdapter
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
    data = storage.get_object(image.asset_key)
    if hashlib.sha256(data).hexdigest() != image.content_sha256:
        raise ValueError("报告截图与采集记录不一致。")
    return data
