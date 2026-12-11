"""在 M1 租约内运行 M2 阶段，投影已采集的事实和独立证据清单。"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from itertools import chain
from typing import Any, Literal, cast

from fastapi import HTTPException
from pydantic import Field

from app.account_diagnosis_basic_worker import Connection, _request_slots, _SnapshotFailed
from app.account_diagnosis_benchmark import (
    BenchmarkCollection,
    BenchmarkDiscovery,
    BenchmarkFormatEvidence,
    BenchmarkScope,
    CapturedWork,
    CaptureSource,
    compare_benchmark_works,
    discover_benchmarks,
    screen_benchmark_candidates,
)
from app.account_diagnosis_content import (
    ReferenceCallInput,
    ReferenceMedia,
    ReferenceSourceQuery,
    ReferenceSourceSnapshot,
    VerifiedReferenceAudio,
    analyze_reference_works,
)
from app.account_diagnosis_contract import (
    DiagnosisContentEvaluation,
    DiagnosisEvidence,
    DiagnosisEvidenceGrant,
    DiagnosisFinding,
    DiagnosisFrameTextProof,
    DiagnosisModel,
    DiagnosisModule,
    DiagnosisOwnComparison,
    DiagnosisOwnMediaCheckpoint,
    DiagnosisOwnMediaScope,
    DiagnosisPendingSpeechProof,
    DiagnosisReportPublication,
    _OwnMetricCheckpoint,
    _reference_holders,
    own_metric_evidence_refs,
    prepare_report_snapshot,
    validate_report_document,
)
from app.account_diagnosis_job import (
    DiagnosisLease,
    DiagnosisPhase,
    ReferenceResumeMode,
    begin_external_operation,
    checkpoint_for,
    complete_external_operation,
    finish_task,
    heartbeat_task,
    lock_lease,
    record_phase,
)
from app.account_diagnosis_knowledge import (
    RUBRIC_VERSION,
    CheckObservation,
    ContentEvidence,
    Dimension,
    RubricSample,
    Source,
)
from app.account_diagnosis_media_analysis import (
    AuthorizedMedia,
    Evidence,
    EvidenceScope,
    MediaModel,
    OwnMediaAnalysis,
    PerformanceObservation,
    Transcribe,
    WorkAnalysis,
    analyze_own_works,
    analyze_work,
)
from app.account_diagnosis_metric_provenance import OwnPerformanceProvenance
from app.account_diagnosis_profile import (
    ProfileWork,
    classify_work,
)
from app.account_diagnosis_profile_publication import (
    CollectedSegment,
    evaluate_profile_content,
    prepare_profile_publication,
)
from app.account_diagnosis_profile_store import collect_task_profile_corrections
from app.account_diagnosis_r07 import (
    fixed_reference_audio,
    fixed_reference_media,
    project_reference_stage,
    without_source_claims,
)
from app.account_diagnosis_r07_authority import (
    FixedReferenceAuthority,
    fixed_reference_authority,
    read_versioned_source_snapshot,
)
from app.account_diagnosis_relative_metrics import (
    RULE_VERSION,
    ComparableMedian,
    PeerComparison,
    PerformanceCohort,
    RelativeWork,
    WorkId,
    WorkPerformance,
)
from app.account_diagnosis_scoring import DiagnosisSnapshot
from app.billing_meter import DiagnosisRequestBudgetExhausted, diagnosis_billing_context
from app.db_portable import BusinessConnection
from app.external_calls import external_call_context
from app.storage import StorageAdapter

_PARTIAL = "ACCOUNT_DIAGNOSIS_CORE_STAGES_INCOMPLETE"
_INVALID_SEGMENTS = "ACCOUNT_DIAGNOSIS_SEGMENT_KEY_INVALID"
_RECOVERY_EVIDENCE_MISSING = "ACCOUNT_DIAGNOSIS_OWN_RECOVERY_EVIDENCE_UNAVAILABLE"
_RECOVERY_LATER_STAGES_MISSING = "ACCOUNT_DIAGNOSIS_LATER_STAGES_NOT_RECOVERED"
_MAX_FORMAT_RECEIPTS_PER_WORK = 8


class _OwnAnalysisRecovery(DiagnosisModel):
    scope: dict[str, str]
    comparison: DiagnosisModule[DiagnosisOwnComparison]
    evidence: list[DiagnosisEvidence]
    pending_findings: list[DiagnosisFinding] = Field(default_factory=list)
    content_evaluation: DiagnosisModule[list[DiagnosisContentEvaluation]] | None = None
    rubric_version: str | None = None
    media_versions: dict[str, str] = Field(default_factory=dict)
    own_authority_required: bool | None = None


@dataclass(frozen=True)
class CapturedPerformance:
    work: RelativeWork
    grant: DiagnosisEvidenceGrant


@dataclass(frozen=True)
class PairingInputs:
    """采集端输入。媒体授权、格式观察及播放观测必须已绑定任务和作品。"""

    works: tuple[CapturedPerformance, ...] = ()
    grants: tuple[DiagnosisEvidenceGrant, ...] = ()
    profiles: Mapping[WorkId, ProfileWork] = field(default_factory=dict)
    segments: tuple[CollectedSegment, ...] = ()
    media: Mapping[WorkId, AuthorizedMedia] = field(default_factory=dict)
    model: MediaModel | None = None
    transcribe: Transcribe | None = None
    # 采集端须以实际发起者当时的授权取证，以形式 Grant 的引用索引私有原始支撑帧。
    format_frames: Mapping[str, Evidence] = field(default_factory=dict)
    fixed_peer_facts: tuple[CapturedWork, ...] = ()
    reference_media: Mapping[WorkId, ReferenceMedia] = field(default_factory=dict)
    reference_model: MediaModel | None = None
    reference_transcribe: Transcribe | None = None


type CollectPairingInputs = Callable[[EvidenceScope, str, datetime], PairingInputs]


def _valid_segment_keys(inputs: PairingInputs) -> bool:
    segments = {(row.canonical_video_id, row.segment_id) for row in inputs.segments}
    observations = (
        row.segment_id
        for profile in inputs.profiles.values()
        for row in profile.observations
        if row.segment_id is not None
    )
    # 画像会去掉首尾空白，原始授权范围必须用相同的规范键定位片段。
    return len(segments) == len(inputs.segments) and all(
        key and key == key.strip() for key in chain((key for _, key in segments), observations)
    )


def _grant(scope: EvidenceScope, evidence: DiagnosisEvidence) -> DiagnosisEvidenceGrant:
    return DiagnosisEvidenceGrant(
        scope.report_id, scope.task_id, scope.owner_id, scope.target_account_id, evidence
    )


def _evidence_id(item: DiagnosisEvidence) -> WorkId:
    return WorkId(item.platform, item.canonicalAccountId, item.canonicalVideoId or "")


def _collect_grants(
    scope: EvidenceScope, grants: Sequence[DiagnosisEvidenceGrant]
) -> dict[str, DiagnosisEvidenceGrant]:
    verified: dict[str, DiagnosisEvidenceGrant] = {}
    for item in grants:
        if item != _grant(scope, item.evidence):
            raise ValueError("证据授权与诊断任务不一致")
        _remember_grant(verified, item)
    return verified


def _remember_grant(
    grants: dict[str, DiagnosisEvidenceGrant], item: DiagnosisEvidenceGrant
) -> None:
    if grants.setdefault(item.evidence.evidenceId, item) != item:
        raise ValueError("证据记录存在冲突")


def _verified_profiles(
    supplied: Mapping[WorkId, ProfileWork], grants: Mapping[str, DiagnosisEvidenceGrant]
) -> dict[WorkId, ProfileWork]:
    result = {}
    for work_id, profile in supplied.items():
        if profile.canonical_video_id != work_id.canonical_video_id:
            raise ValueError("画像作品标识与证据不一致")
        for observation in profile.observations:
            item = grants.get(observation.evidence_ref)
            if (
                item is None
                or _evidence_id(item.evidence) != work_id
                or item.evidence.status != "available"
            ):
                raise ValueError("画像观察缺少同作品的有效证据")
        result[work_id] = profile
    return result


def _own_inputs(
    inputs: PairingInputs,
    scope: EvidenceScope,
    captured: set[WorkId],
    profiles: Mapping[WorkId, ProfileWork],
    as_of: datetime,
) -> list[RelativeWork]:
    result = []
    for row in inputs.works:
        work = row.work
        evidence = row.grant.evidence
        if work.id not in captured or work.id.canonical_account_id != scope.target_account_id:
            raise ValueError("指标作品不属于已采集的诊断账号")
        if (
            row.grant != _grant(scope, evidence)
            or _evidence_id(evidence) != work.id
            or evidence.capturedAt != as_of
            or evidence.source not in ("public", "authorized")
            or evidence.status != "available"
            or evidence.inputRefs
        ):
            raise ValueError("互动观测与诊断作品或快照不一致")
        covered = set(evidence.coveredFields)
        metric_fields = {
            "likes": work.digg_count,
            "comments": work.comment_count,
            "favorites": work.collect_count,
            "shares": work.share_count,
            "plays": work.play_count,
            "playDefinition": work.play_definition,
        }
        if {key for key, value in metric_fields.items() if value is not None} != (
            covered & metric_fields.keys()
        ):
            raise ValueError("指标观测与实际覆盖字段不一致")
        observation = evidence.observation
        if observation is not None and (
            any(metric_fields[name] != value for name, value in observation.values.items())
            or (
                "plays" in observation.values and observation.playDefinition != work.play_definition
            )
        ):
            raise ValueError("指标原值与采集证据不一致")
        if work.play_evidence_ref is not None:
            if (
                work.play_evidence_ref != evidence.evidenceId
                or not {"plays", "playDefinition"} <= covered
            ):
                raise ValueError("播放数值和分母缺少同作品观测")
        elif work.play_count is not None and work.play_definition is not None:
            work = replace(work, play_count=None, play_definition=None)
        profile = profiles.get(work.id)
        forms = classify_work(profile).formats if profile is not None else ()
        form = str(forms[0].value) if len(forms) == 1 else "mixed" if forms else None
        result.append(replace(work, content_form=form))
    return result


def _media_grant(scope: EvidenceScope, record: Evidence) -> DiagnosisEvidenceGrant:
    if record.scope != scope:
        raise ValueError("媒体证据与诊断任务不一致")
    return _grant(scope, DiagnosisEvidence.model_validate(record.contract_record()))


def _format_receipts(
    refs: Sequence[str],
    grants: Mapping[str, DiagnosisEvidenceGrant],
    format_frames: Mapping[str, Evidence],
    asset: AuthorizedMedia,
    actor_id: str,
) -> tuple[Evidence, ...]:
    matching = []
    for ref in refs:
        receipt = format_frames.get(ref)
        grant = grants[ref].evidence
        if (
            receipt is None
            or receipt.authorized_actor_id != actor_id
            or grant.source != "media"
            or grant.status != "available"
            or "format" not in grant.coveredFields
            or _evidence_id(grant) != asset.work_id
            or receipt.scope != asset.scope
            or receipt.work_id != asset.work_id
            or receipt.kind != "frame"
            or receipt.source != "media"
            or receipt.status != "available"
            or "frame" not in receipt.covered_fields
            or receipt.captured_at != asset.captured_at
            or receipt.captured_at != grant.capturedAt
            or receipt.time_ms is None
            or receipt.time_ms != grant.timeMs
            or receipt.end_time_ms is not None
            or grant.endTimeMs is not None
            or receipt.time_ms < 0
            # 存储引用定位授权原件，原件摘要同时固定该对象的内容版本。
            or receipt.original_uri != asset.storage_uri
            or receipt.original_sha256 != asset.sha256
            or not receipt.asset_key
            or not receipt.content_sha256
        ):
            continue
        matching.append(receipt)
        if len(matching) == _MAX_FORMAT_RECEIPTS_PER_WORK:
            break
    return tuple(matching)


def _group_data(baseline: ComparableMedian, window_days: int) -> dict[str, Any]:
    return {
        "ruleVersion": RULE_VERSION,
        "basis": baseline.basis.kind,
        "playDefinition": baseline.basis.play_definition or None,
        "windowDays": window_days,
        "sampleSize": baseline.work_count,
        "accountCount": baseline.account_count,
        "median": baseline.median,
        "missingReason": baseline.unavailable_reason,
    }


def _own_comparison(
    own: OwnMediaAnalysis, fragment: dict[str, object], private_frame_text: set[str]
) -> dict[str, Any]:
    comparison = cast(dict[str, Any], fragment["ownComparison"])
    if private_frame_text and comparison["data"] is not None:
        for work in (*comparison["data"]["high"], *comparison["data"]["low"]):
            work["evidenceRefs"] = [
                ref for ref in work["evidenceRefs"] if ref not in private_frame_text
            ]
    selected = own.selection
    if own.metric_provenance is not None and selected.baseline is not None:
        group = _group_data(selected.baseline, selected.window_days)
        comparison["data"]["selection"] = {
            **group,
            "selectedHigh": [item.work.id.canonical_video_id for item in selected.high],
            "selectedLow": [item.work.id.canonical_video_id for item in selected.low],
            "limitation": selected.limitation,
            "evidenceRefs": list(own.baseline_evidence_refs),
        }
    return comparison


def _performance_observation(
    scope: EvidenceScope, row: CapturedPerformance
) -> PerformanceObservation:
    proof = row.grant.evidence
    return PerformanceObservation(
        Evidence(
            proof.evidenceId,
            scope,
            row.work.id,
            "performance",
            proof.source,
            proof.capturedAt,
            proof.coveredFields,
        ),
        digg_count=row.work.digg_count,
        comment_count=row.work.comment_count,
        collect_count=row.work.collect_count,
        share_count=row.work.share_count,
        play_count=row.work.play_count,
        play_definition=row.work.play_definition,
    )


def _section(data: object, reasons: Sequence[str]) -> dict[str, Any]:
    return {
        "status": "unavailable" if data is None else "partial" if reasons else "available",
        "missingReasons": list(reasons),
        "data": data,
    }


def _measured(value: int | float, evidence: DiagnosisEvidence) -> dict[str, Any]:
    return {
        "value": value,
        "status": "measured",
        "metricSource": evidence.source,
        "evidenceRefs": [evidence.evidenceId],
    }


def _unknown_metric(reason: str) -> dict[str, Any]:
    return {"value": None, "status": "unknown", "missingReason": reason}


def _benchmark_grant(scope: EvidenceScope, fact: CapturedWork) -> DiagnosisEvidenceGrant:
    fields = ("benchmarkObservation",) + tuple(
        field_name
        for field_name, value in (
            ("likes", fact.likes),
            ("comments", fact.comments),
            ("favorites", fact.collects),
            ("shares", fact.shares),
            ("plays", fact.play_count),
            ("playDefinition", fact.play_definition),
        )
        if value is not None
    )
    return _grant(
        scope,
        DiagnosisEvidence(
            evidenceId=fact.evidence_ref,
            platform="douyin",
            canonicalAccountId=fact.canonical_account_id or "",
            canonicalVideoId=fact.canonical_video_id,
            source="authorized" if fact.source == CaptureSource.PRIVATE_POOL else "public",
            capturedAt=fact.captured_at,
            coveredFields=fields,
        ),
    )


def _ranked_works(
    comparison: PeerComparison,
) -> dict[WorkId, tuple[PerformanceCohort, WorkPerformance]]:
    # 对照指标按分桶使用，优先有可靠分母的播放组，同一作品只承担一次参考位。
    result: dict[WorkId, tuple[PerformanceCohort, WorkPerformance]] = {}
    for cohort in sorted(
        comparison.cohorts,
        key=lambda row: (
            row.baseline.unavailable_reason is not None,
            row.baseline.basis.kind != "interactions_per_play",
        ),
    ):
        for performance in cohort.works:
            result.setdefault(performance.work.id, (cohort, performance))
    return result


def _peer_fragments(
    discovery: BenchmarkDiscovery,
    comparison: PeerComparison,
    trusted_media: Mapping[WorkId, tuple[AuthorizedMedia, WorkAnalysis]],
    scope: EvidenceScope,
    grants: dict[str, DiagnosisEvidenceGrant],
    benchmark_target: int,
    reference_target: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    facts = {row.evidence_ref: row for row in discovery.collection.works}
    candidates = {row.canonical_video_id: row for row in discovery.shortlist.candidates}
    ranked = _ranked_works(comparison)
    measured_accounts = {work_id.canonical_account_id for work_id in ranked}
    accounts: list[dict[str, Any]] = []
    for row in discovery.shortlist.accounts:
        if len(accounts) == benchmark_target:
            break
        if row.canonical_account_id not in measured_accounts:
            continue
        matches = [
            facts[ref]
            for ref in row.evidence_refs
            if facts[ref].canonical_account_id == row.canonical_account_id
        ]
        if not matches:
            continue
        for fact in matches:
            _remember_grant(grants, _benchmark_grant(scope, fact))
        refs = list(dict.fromkeys(fact.evidence_ref for fact in matches))
        accounts.append(
            {
                "canonicalAccountId": row.canonical_account_id,
                "nickname": matches[0].nickname,
                "followerCount": row.follower_count,
                "matchReason": {
                    "text": "候选作品命中本次行业查询条件。",
                    "kind": "observed",
                    "evidenceRefs": refs,
                },
                "evidenceRefs": refs,
            }
        )

    references: list[dict[str, Any]] = []
    group_refs: dict[str, None] = {}
    peer_ids = {row["canonicalAccountId"] for row in accounts}
    for work_id, (cohort, performance) in ranked.items():
        if len(references) == reference_target:
            break
        media_result = trusted_media.get(work_id)
        if media_result is None or work_id.canonical_account_id not in peer_ids:
            continue
        _, analysis = media_result
        valid = {
            row.evidence_id
            for row in analysis.evidence
            if row.time_ms is not None or row.kind == "image"
        }
        if not any(valid.intersection(item.refs) for item in analysis.findings):
            continue
        fact = facts[candidates[work_id.canonical_video_id].primary_ref]
        grant = _benchmark_grant(scope, fact)
        if _evidence_id(grant.evidence) != work_id:
            raise ValueError("同行观测与作品不一致")
        if cohort.baseline.basis.kind == "interactions_per_play" and (
            performance.work.play_evidence_ref != fact.evidence_ref
            or performance.work.play_definition != fact.play_definition
        ):
            raise ValueError("同行播放口径与原始观测不一致")
        _remember_grant(grants, grant)
        refs = [fact.evidence_ref]
        for record in analysis.evidence:
            _remember_grant(grants, _media_grant(scope, record))
            refs.append(record.evidence_id)
        index = performance.relative_index
        for member in cohort.works:
            constituent = facts[candidates[member.work.id.canonical_video_id].primary_ref]
            member_grant = _benchmark_grant(scope, constituent)
            if _evidence_id(member_grant.evidence) != member.work.id:
                raise ValueError("同行基准缺少同作品观测")
            _remember_grant(grants, member_grant)
            group_refs[constituent.evidence_ref] = None
        references.append(
            {
                "canonicalAccountId": work_id.canonical_account_id,
                "canonicalVideoId": work_id.canonical_video_id,
                "title": fact.title,
                "evidenceRefs": refs,
                "findings": [item.contract_record() for item in analysis.findings],
                "performance": _group_data(cohort.baseline, comparison.window_days),
                "metrics": {
                    "plays": _measured(fact.play_count, grant.evidence)
                    if fact.play_count is not None and fact.play_definition is not None
                    else _unknown_metric("未取得同次播放观测。"),
                    "selectionMetric": _measured(performance.metric_value, grant.evidence),
                    "relativeIndex": _measured(index, grant.evidence)
                    if index is not None
                    else _unknown_metric("未取得可靠的同口径比较基准。"),
                },
            }
        )
    return accounts, references, list(group_refs)


def _recovery_scope(scope: EvidenceScope, lease: DiagnosisLease, as_of: datetime) -> dict[str, str]:
    return {
        **asdict(scope),
        "actor_id": lease.actor_id,
        "config_version": lease.config_version,
        "captured_at": as_of.isoformat(),
    }


def _own_media_checkpoint(
    own: OwnMediaAnalysis, scope: EvidenceScope, lease: DiagnosisLease, as_of: datetime
) -> DiagnosisOwnMediaCheckpoint | None:
    frames: list[DiagnosisFrameTextProof] = []
    speech: list[DiagnosisPendingSpeechProof] = []
    # 从经核验的分析和原始依赖构造材料，报告只消费将公开的观察及其证据闭包。
    for item in own.results:
        records = {row.evidence_id: row for row in item.analysis.evidence}
        work = item.performance.work.id
        publish_work = item.report_usable
        for finding in item.analysis.findings:
            frame_text = finding.aspect == "ocr" and publish_work
            pending = finding.kind == "unknown"
            if not (frame_text or pending):
                continue
            refs = finding.refs
            if len(refs) != 2 or refs[0] == refs[1] or any(ref not in records for ref in refs):
                raise ValueError("自身媒体观察缺少独立的原始证据与派生记录")
            origin, derived = (records[ref] for ref in (refs if frame_text else refs[::-1]))
            original_sha = origin.original_sha256
            if (
                origin.scope != scope
                or derived.scope != scope
                or origin.work_id != work
                or derived.work_id != work
                or not original_sha
                or derived.original_sha256 != original_sha
                or derived.derived_from != origin.evidence_id
                or origin.captured_at != derived.captured_at
                or (origin.time_ms, origin.end_time_ms) != (derived.time_ms, derived.end_time_ms)
                or not origin.asset_key
                or not origin.content_sha256
                or not derived.text
            ):
                raise ValueError("自身媒体观察与原件、作品或实测时点不一致")
            source = DiagnosisEvidence.model_validate(origin.contract_record())
            observation = DiagnosisEvidence.model_validate(derived.contract_record())
            projected = DiagnosisFinding.model_validate(finding.contract_record())
            if frame_text:
                if (
                    origin.kind not in {"frame", "image"}
                    or derived.kind != "frame_text"
                    or not derived.source_record_ref
                    or derived.content_sha256 != origin.content_sha256
                ):
                    raise ValueError("画面文字缺少匹配的授权实际帧收据")
                frames.append(
                    DiagnosisFrameTextProof(
                        originalSha256=original_sha,
                        frameSha256=origin.content_sha256,
                        sourceRecordRef=derived.source_record_ref,
                        frame=source,
                        textEvidence=observation,
                        finding=projected,
                    )
                )
            else:
                if (
                    origin.kind != "audio"
                    or derived.kind != "asr"
                    or origin.stream_index is None
                    or derived.stream_index != origin.stream_index
                ):
                    raise ValueError("待核口播缺少同作品的原始音轨与转写")
                speech.append(
                    DiagnosisPendingSpeechProof(
                        placement="work" if publish_work else "top",
                        originalSha256=original_sha,
                        transcript=observation,
                        audio=source,
                        finding=projected,
                    )
                )
    if not (frames or speech):
        return None
    return DiagnosisOwnMediaCheckpoint(
        version=1,
        scope=DiagnosisOwnMediaScope.model_validate(_recovery_scope(scope, lease, as_of)),
        frameText=frames,
        pendingSpeech=speech,
    )


def _paired_publication(
    report: dict[str, Any],
    base: DiagnosisReportPublication,
    grants: Mapping[str, DiagnosisEvidenceGrant],
    proof: OwnPerformanceProvenance | None,
) -> DiagnosisReportPublication:
    report["evidence"] = [item.evidence for item in grants.values()]
    document = validate_report_document(report)
    referenced = {
        ref for holder, _ in _reference_holders(document) for ref in holder.referenced_ids()
    }
    referenced.update(row.evidenceId for row in base.report.evidence)
    if proof is not None:
        referenced.update(own_metric_evidence_refs(proof))
    report["evidence"] = [item for item in document.evidence if item.evidenceId in referenced]
    return prepare_report_snapshot(validate_report_document(report), tuple(grants.values()))


def _own_rubric_samples(
    own: OwnMediaAnalysis,
    profiles: Mapping[WorkId, ProfileWork],
    basic: DiagnosisReportPublication,
) -> dict[Dimension, list[RubricSample]]:
    if not own.results:
        return {}
    title_refs = {
        entry.evidenceId
        for entry in basic.report.evidence
        if entry.source == "public"
        and entry.status == "available"
        and "workSnapshot" in entry.coveredFields
    }
    samples: dict[Dimension, list[RubricSample]] = {dimension: [] for dimension in Dimension}
    for row in own.results:
        analysis = row.analysis
        work_id = analysis.work_id
        video_id = work_id.canonical_video_id
        checks: dict[Dimension, CheckObservation] = {}
        profile = profiles.get(work_id)
        if row.report_usable and profile and profile.observations:
            caption = profile.observations[0]
            # 首条标题来自基础采集，不用媒体正文或推断标签替代标题口径。
            if (
                caption.source == "caption"
                and caption.evidence_ref in title_refs
                and classify_work(replace(profile, observations=(caption,))).topics
            ):
                topic = CheckObservation(
                    1, True, (ContentEvidence(caption.evidence_ref, video_id, Source.TITLE),)
                )
                checks[Dimension.TOPIC] = checks[Dimension.TITLE] = topic
        if row.report_usable:
            read_refs = {
                ref
                for finding in analysis.findings
                if finding.kind == "observed" and finding.aspect == "text_hook"
                for ref in finding.refs
            }
            subtitles = tuple(
                ContentEvidence(entry.evidence_id, video_id, Source.SUBTITLE)
                for entry in analysis.evidence
                if entry.kind == "subtitle"
                and entry.status == "available"
                and entry.evidence_id in read_refs
            )
            if subtitles:
                # 实际读出的字幕仅支持可读性，未比对的准确性与对齐仍待核。
                checks[Dimension.SUBTITLE] = CheckObservation(2, True, subtitles)
        for dimension, rows in samples.items():
            check = checks.get(dimension)
            rows.append(RubricSample(video_id, (check,) if check is not None else ()))
    return samples


def _recover_own_publication(
    base: DiagnosisReportPublication,
    phase: DiagnosisPhase,
    checkpoint: dict[str, Any] | None,
    scope: EvidenceScope,
    lease: DiagnosisLease,
) -> tuple[DiagnosisReportPublication, dict[str, str]]:
    if not isinstance(checkpoint, dict):
        raise ValueError("自身分析缺少可恢复的阶段材料")
    saved = _OwnAnalysisRecovery.model_validate(checkpoint.get("ownAnalysisRecovery"))
    if saved.scope != _recovery_scope(scope, lease, base.report.account.collectedAt):
        raise ValueError("自身分析检查点不属于本次授权采集")
    if any(finding.kind != "unknown" for finding in saved.pending_findings):
        raise ValueError("待核口播不能作为已完成的自身观察恢复")
    metric_data = checkpoint.get("ownMetricEvidence") if phase.status == "succeeded" else None
    metric = _OwnMetricCheckpoint.model_validate(metric_data) if metric_data is not None else None
    records = [*saved.evidence, *(metric.rawEvidence if metric else ())]
    captured = {_evidence_id(row.evidence) for row in base.grants if row.evidence.canonicalVideoId}
    if any(
        row.canonicalAccountId != scope.target_account_id or _evidence_id(row) not in captured
        for row in records
    ):
        raise ValueError("自身分析恢复证据不属于本次采集作品")
    grants = _collect_grants(scope, (*base.grants, *(_grant(scope, row) for row in records)))
    proof = metric.provenance if metric is not None else None
    report = base.report.model_dump(mode="json")
    report["modules"]["ownComparison"] = saved.comparison.model_dump(mode="json")
    if saved.content_evaluation is not None:
        comparison = saved.comparison.data
        usable_ids = (
            {work.canonicalVideoId for work in (*comparison.high, *comparison.low)}
            if comparison
            else set()
        )
        if (
            saved.rubric_version != RUBRIC_VERSION
            or saved.content_evaluation.evidenceRefs
            or any(
                row.score is not None
                or row.explanation.evidenceRefs != row.evidenceRefs
                or any(
                    ref not in grants or grants[ref].evidence.canonicalVideoId not in usable_ids
                    for ref in row.evidenceRefs
                )
                for row in saved.content_evaluation.data or ()
            )
        ):
            raise ValueError("内容评价恢复材料必须来自本次有效的未校准作品")
        report["contentRubricVersion"] = saved.rubric_version
        report["modules"]["contentEvaluation"] = saved.content_evaluation
    report["coverage"]["ownAnalyzed"] = phase.processed
    report.update(
        analysisStage="snapshot" if phase.status == "skipped" else "own_analysis",
        completeness="partial",
        findings=[*report["findings"], *saved.pending_findings],
        ownPerformanceProvenance=proof,
        missingReasons=[*saved.comparison.missingReasons, _RECOVERY_LATER_STAGES_MISSING],
    )
    return _paired_publication(report, base, grants, proof), saved.media_versions


def _verify_reference_own(
    conn: BusinessConnection,
    lease: DiagnosisLease,
    scope: EvidenceScope,
    publication: DiagnosisReportPublication,
    authorize_own: Callable[[BusinessConnection, Mapping[WorkId, str]], None] | None,
) -> bool:
    phase, checkpoint = checkpoint_for(conn, lease=lease, phase="own_analysis")
    if phase.status not in ("succeeded", "failed", "skipped") or not isinstance(checkpoint, dict):
        raise ValueError("自身分析检查点不可用")
    saved = _OwnAnalysisRecovery.model_validate(checkpoint.get("ownAnalysisRecovery"))
    if saved.scope != _recovery_scope(scope, lease, publication.report.account.collectedAt):
        raise ValueError("自身分析检查点与任务不一致")
    # 旧检查点没有记录授权模式时不能推断它未使用权威授权。
    if saved.own_authority_required is None and not saved.media_versions:
        raise ValueError("自身媒资授权模式不可恢复")
    if saved.own_authority_required or saved.media_versions:
        versions = {
            _evidence_id(row): saved.media_versions.get(row.canonicalVideoId, "")
            for row in publication.report.evidence
            if row.source == "media"
            and row.canonicalVideoId
            and row.canonicalAccountId == scope.target_account_id
        }
        if any(not version for version in versions.values()):
            raise ValueError("自身媒资版本不可恢复")
        if authorize_own is None:
            from app.account_diagnosis_resident import _lock_authorized_media

            _lock_authorized_media(conn, lease, versions)
        else:
            authorize_own(conn, versions)
        return bool(versions)
    return False


def _finish_reference_delivery(
    connection: Connection,
    lease: DiagnosisLease,
    scope: EvidenceScope,
    delivery: dict[str, Any],
    authorize_own: Callable[[BusinessConnection, Mapping[WorkId, str]], None] | None = None,
) -> None:
    publication = prepare_report_snapshot(
        validate_report_document(delivery["report"]),
        tuple(_grant(scope, DiagnosisEvidence.model_validate(row)) for row in delivery["grants"]),
    )
    with connection() as conn:
        with conn.raw.transaction():
            own_authority_verified = _verify_reference_own(
                conn, lease, scope, publication, authorize_own
            )
            from app.account_diagnosis_r10_worker import finish_r10_peer_delivery
            from app.media_tools import MediaToolFailed, MediaToolUnavailable, MediaValidationFailed
            from app.storage import StorageBackendUnavailable

            try:
                finish_r10_peer_delivery(
                    conn,
                    lease=lease,
                    publication=publication,
                    own_authority_verified=own_authority_verified,
                    error_code=_PARTIAL,
                )
            except (
                OSError,
                HTTPException,
                StorageBackendUnavailable,
                MediaToolFailed,
                MediaToolUnavailable,
                MediaValidationFailed,
            ) as exc:
                raise ValueError("同行行动的授权或证据不可用") from exc


def resume_reference_delivery(
    connection: Connection,
    lease: DiagnosisLease,
    authorize_own: Callable[[BusinessConnection, Mapping[WorkId, str]], None] | None = None,
) -> None:
    with connection() as conn:
        job = lock_lease(conn, lease)
        phase, checkpoint = checkpoint_for(conn, lease=lease, phase="reference_analysis")
    if phase.status != "succeeded" or not checkpoint:
        raise RuntimeError("同行恢复缺少已提交阶段")
    scope = EvidenceScope(
        lease.report_id, lease.task_id, lease.wallet_owner_id, job["canonical_account_id"]
    )
    try:
        _finish_reference_delivery(
            connection, lease, scope, checkpoint["referenceDelivery"], authorize_own
        )
    except (KeyError, ValueError):
        with connection() as conn:
            finish_task(conn, lease=lease, status="PARTIAL", error_code=_RECOVERY_EVIDENCE_MISSING)


def _reference_call[T](
    connection: Connection,
    lease: DiagnosisLease,
    key: str,
    invoke: Callable[[], T],
    physical_attempt: Callable[[], None],
) -> T:
    with connection() as conn:
        heartbeat_task(conn, lease=lease)
        try:
            call = begin_external_operation(
                conn, lease=lease, phase="reference_analysis", sample_key=key
            )
        except HTTPException as exc:
            if (
                isinstance(exc.detail, dict)
                and exc.detail.get("code") == "ACCOUNT_DIAGNOSIS_BUDGET_EXHAUSTED"
            ):
                raise _SnapshotFailed("ACCOUNT_DIAGNOSIS_BUDGET_EXHAUSTED") from exc
            raise
    if call.status != "new":
        raise ValueError("同行分析调用已经受理")
    physical_requests = 0
    slots = _request_slots(connection, lease, "reference_analysis", call.key)

    @contextmanager
    def counted_slot() -> Iterator[None]:
        nonlocal physical_requests
        with slots():
            physical_requests += 1
            physical_attempt()
            yield

    try:
        with (
            external_call_context("account_diagnosis_v2", lease.task_id),
            diagnosis_billing_context(call.key, request=counted_slot),
        ):
            result = invoke()
    except DiagnosisRequestBudgetExhausted as exc:
        with connection() as conn:
            complete_external_operation(
                conn, lease=lease, key=call.key, status="failed", audit_ref=call.key
            )
        raise _SnapshotFailed("ACCOUNT_DIAGNOSIS_BUDGET_EXHAUSTED") from exc
    except Exception:
        with connection() as conn:
            complete_external_operation(
                conn, lease=lease, key=call.key, status="uncertain", audit_ref=call.key
            )
        raise
    with connection() as conn:
        complete_external_operation(
            conn,
            lease=lease,
            key=call.key,
            status="succeeded",
            result={"physicalRequests": physical_requests},
            audit_ref=call.key,
        )
    return result


def _run_fixed_reference(
    connection: Connection,
    lease: DiagnosisLease,
    scope: EvidenceScope,
    inputs: PairingInputs,
    authority: FixedReferenceAuthority,
    storage: StorageAdapter,
    discover: BenchmarkDiscovery,
    base: DiagnosisReportPublication,
    report: dict[str, Any],
    grants: dict[str, DiagnosisEvidenceGrant],
    proof: OwnPerformanceProvenance | None,
    formats: Mapping[WorkId, tuple[BenchmarkFormatEvidence, Evidence]],
    *,
    versioned: bool,
    authorize_own: Callable[[BusinessConnection, Mapping[WorkId, str]], None] | None,
) -> None:
    coverage = base.report.coverage
    accounts = report["modules"]["benchmarkAccounts"]["data"] or []
    with connection() as conn:
        if accounts:
            record_phase(conn, lease=lease, phase="benchmark", status="running", processed=0)
        record_phase(
            conn,
            lease=lease,
            phase="benchmark",
            status="succeeded" if accounts else "skipped",
            processed=len(accounts),
            target=coverage.benchmarkTarget,
            checkpoint={"discoveryNotes": list(discover.shortlist.missing_reasons)},
            error_code=None if accounts else _PARTIAL,
        )
        record_phase(conn, lease=lease, phase="reference_analysis", status="running", processed=0)

    media = {
        work: entry
        for work, entry in inputs.reference_media.items()
        if fixed_reference_media(authority, lease.actor_id, entry)
    }
    attempts = 0
    physical_requests = 0

    def record_physical() -> None:
        nonlocal physical_requests
        physical_requests += 1
        # 即使后续请求失败，也保留发出前已预约的阶段实际尝试数。
        with connection() as conn:
            record_phase(
                conn,
                lease=lease,
                phase="reference_analysis",
                status="running",
                processed=0,
                checkpoint={"physicalRequests": physical_requests},
            )

    def invoke[T](operation: str, call: Callable[[], T]) -> T:
        nonlocal attempts
        attempts += 1
        return _reference_call(connection, lease, f"{operation}:{attempts}", call, record_physical)

    model = inputs.reference_model
    transcribe = inputs.reference_transcribe
    queries: dict[ReferenceSourceQuery, ReferenceSourceSnapshot | None] = {}
    observed: dict[tuple[ReferenceSourceQuery, str], str] = {}
    conflicted_queries: set[ReferenceSourceQuery] = set()

    def source_snapshot(query: ReferenceSourceQuery) -> ReferenceSourceSnapshot | None:
        if versioned:
            view = read_versioned_source_snapshot(query)
            if view is not None and (
                observed.setdefault((query, view.revision), view.sha256) != view.sha256
            ):
                conflicted_queries.add(query)
            queries[query] = view
        elif query not in queries:
            queries[query] = authority.snapshot(query)
        return queries[query]

    def current_authority() -> FixedReferenceAuthority | None:
        return fixed_reference_authority(versioned=True) if versioned else authority

    def authorize(call: ReferenceCallInput) -> bool:
        current = current_authority()
        if current is None:
            return False
        original = current.grant(lease.actor_id, call.original)
        cover = current.grant(lease.actor_id, call.cover) if call.cover is not None else None
        return (
            call.actor_id == lease.actor_id
            and original is not None
            and (original.asset_version, original.authorization_id, original.authorization_version)
            == (call.original_version, call.authorization_id, call.authorization_version)
            and (call.operation != "asr" or original.allow_audio)
            and (
                call.cover is None
                or (
                    cover is not None
                    and (cover.asset_version, cover.authorization_id, cover.authorization_version)
                    == (
                        call.cover_version,
                        call.cover_authorization_id,
                        call.cover_authorization_version,
                    )
                )
            )
        )

    def authorize_media(original: AuthorizedMedia) -> bool:
        current = current_authority()
        return current is not None and current.grant(lease.actor_id, original) is not None

    def authorize_audio(audio: VerifiedReferenceAudio) -> bool:
        current = current_authority()
        return current is not None and fixed_reference_audio(current, audio)

    analysis = analyze_reference_works(
        discover,
        scope=scope,
        storage=storage,
        media_by_work=media,
        formats=formats,
        actor_id=lease.actor_id,
        authorize_media=authorize_media,
        authorize_call=authorize,
        authorize_audio=authorize_audio,
        load_source_receipts=source_snapshot,
        model=(
            lambda request: invoke("review" if request.review else "visual", lambda: model(request))
        )
        if model is not None
        else None,
        transcribe=(lambda pcm, seconds: invoke("asr", lambda: transcribe(pcm, seconds)))
        if transcribe is not None
        else None,
    )
    _, count, _ = analysis.phase
    report["modules"]["referenceWorks"] = analysis.module.model_dump(mode="json")
    report["coverage"]["referenceAnalyzed"] = count
    provisional_gaps = [
        reason
        for reason in report["missingReasons"]
        if reason != "REFERENCE_ANALYSIS_INSUFFICIENT" or count < coverage.referenceTarget
    ]
    report["missingReasons"] = list(dict.fromkeys((*provisional_gaps, *analysis.missing_reasons)))
    checkpoint = None
    if count:
        stage, private, actions, peer_grants = project_reference_stage(
            analysis,
            media,
            scope=scope,
            actor_id=lease.actor_id,
            storage=storage,
            authority=authority,
            queries=queries,
            versioned=versioned,
            conflicted_queries=conflicted_queries,
        )
        for grant in peer_grants:
            # 同一观察的公开格式以独立同行分析收集到的原值为准。
            grants[grant.evidence.evidenceId] = grant
        report["modules"]["referenceWorks"]["evidenceRefs"] = [
            item.evidence.evidenceId for item in peer_grants
        ]
        if actions:
            report["analysisStage"] = "action_plan"
            report["modules"]["actionCards"] = _section(actions, ["ACTION_PLAN_PARTIAL"])
        publication = _paired_publication(report, base, grants, proof)
        missing_sources = analysis.private_source_checks().keys() - private.sources.keys()
        if missing_sources:
            publication = without_source_claims(publication, missing_sources)
        delivery = {
            "report": publication.report.model_dump(mode="json"),
            "grants": [item.evidence.model_dump(mode="json") for item in publication.grants],
        }
        checkpoint = {
            "peerEvidence": stage.model_dump(mode="json"),
            "peerPrivate": private.model_dump(mode="json"),
            "referenceDelivery": delivery,
            "spend": {
                **cast(dict[str, Any], analysis.provenance_checkpoint()["spend"]),
                "physical_requests": physical_requests,
            },
        }
    with connection() as conn:
        record_phase(
            conn,
            lease=lease,
            phase="reference_analysis",
            status="succeeded" if count else "failed",
            processed=count,
            target=coverage.referenceTarget,
            checkpoint=checkpoint,
            error_code=None if count else _PARTIAL,
        )
    if checkpoint is not None:
        try:
            _finish_reference_delivery(connection, lease, scope, delivery, authorize_own)
        except ValueError:
            with connection() as conn:
                finish_task(
                    conn, lease=lease, status="PARTIAL", error_code=_RECOVERY_EVIDENCE_MISSING
                )
    else:
        report.update(analysisStage="reference_analysis")
        publication = _paired_publication(report, base, grants, proof)
        with connection() as conn:
            try:
                with conn.raw.transaction():
                    _verify_reference_own(conn, lease, scope, publication, authorize_own)
                    from app.account_diagnosis_r10_worker import finish_r10_partial

                    finish_r10_partial(
                        conn, lease=lease, publication=publication, error_code=_PARTIAL
                    )
            except ValueError:
                finish_task(
                    conn, lease=lease, status="PARTIAL", error_code=_RECOVERY_EVIDENCE_MISSING
                )


@dataclass(frozen=True)
class PairedDiagnosis:
    storage: StorageAdapter
    collect: CollectPairingInputs
    external_search_allowed: bool = False
    fixed_reference: bool = False
    versioned_reference: bool = False

    authorize_own: Callable[[BusinessConnection, Mapping[WorkId, str]], None] | None = None
    resume_own: bool = False
    search_benchmark: Callable[[BenchmarkCollection], BenchmarkCollection] | None = None

    @property
    def reference_resume_mode(self) -> ReferenceResumeMode | None:
        if not self.fixed_reference:
            return None
        return "versioned" if self.versioned_reference else "fixed"

    def _verify_own(
        self,
        conn: BusinessConnection,
        evidence: Iterable[DiagnosisEvidence],
        versions: Mapping[str, str],
    ) -> None:
        if self.authorize_own is not None:
            self.authorize_own(
                conn,
                {
                    _evidence_id(row): versions.get(row.canonicalVideoId, "")
                    for row in evidence
                    if row.source == "media" and row.canonicalVideoId
                },
            )

    def __call__(
        self,
        connection: Connection,
        lease: DiagnosisLease,
        basic: DiagnosisReportPublication,
        snapshot: DiagnosisSnapshot,
    ) -> None:
        account = basic.report.account.canonicalAccountId
        as_of = basic.report.account.collectedAt
        scope = EvidenceScope(lease.report_id, lease.task_id, lease.wallet_owner_id, account)
        with connection() as conn:
            phase, checkpoint = checkpoint_for(conn, lease=lease, phase="own_analysis")
            if phase.status in ("succeeded", "failed", "skipped"):
                # 后续阶段未提交时可能已经外呼。恢复只使用已完成且可核验的自身阶段。
                try:
                    with conn.raw.transaction():
                        base = prepare_profile_publication(
                            basic,
                            lease=lease,
                            snapshot=snapshot,
                            corrections=collect_task_profile_corrections(conn, lease=lease),
                        ).publication
                        publication, versions = _recover_own_publication(
                            base, phase, checkpoint, scope, lease
                        )
                        self._verify_own(conn, publication.report.evidence, versions)
                        from app.account_diagnosis_r10_worker import finish_r10_partial

                        finish_r10_partial(
                            conn, lease=lease, publication=publication, error_code=_PARTIAL
                        )
                except ValueError:
                    # 旧检查点只有指标组和原值时，无法验证已发布的分析观察及派生授权。
                    finish_task(
                        conn, lease=lease, status="PARTIAL", error_code=_RECOVERY_EVIDENCE_MISSING
                    )
                return
            if phase.status != "pending" and not (phase.status == "running" and self.resume_own):
                finish_task(conn, lease=lease, status="PARTIAL", error_code=_PARTIAL)
                return
            corrections = collect_task_profile_corrections(conn, lease=lease)
            if phase.status == "pending":
                record_phase(conn, lease=lease, phase="own_analysis", status="running", processed=0)

        inputs = self.collect(scope, lease.actor_id, as_of)
        authority = (
            fixed_reference_authority(versioned=self.versioned_reference)
            if self.fixed_reference
            else None
        )
        if not _valid_segment_keys(inputs):
            with connection() as conn:
                finish_task(conn, lease=lease, status="PARTIAL", error_code=_INVALID_SEGMENTS)
            return
        grants = _collect_grants(
            scope,
            (
                *basic.grants,
                *corrections.grants,
                *inputs.grants,
                *(row.grant for row in inputs.works),
            ),
        )
        profiles = _verified_profiles(inputs.profiles, grants)
        captured = {
            _evidence_id(item.evidence) for item in basic.grants if item.evidence.canonicalVideoId
        }
        profile = prepare_profile_publication(
            prepare_report_snapshot(basic.report, tuple(grants.values())),
            lease=lease,
            snapshot=snapshot,
            corrections=corrections,
            work_observations={
                key.canonical_video_id: entry.observations
                for key, entry in profiles.items()
                if key in captured
            },
            segments=inputs.segments,
        )
        profiles.update(
            {WorkId("douyin", account, entry.canonical_video_id): entry for entry in profile.works}
        )
        rows = _own_inputs(inputs, scope, captured, profiles, as_of)
        own = analyze_own_works(
            rows,
            scope=scope,
            as_of=as_of,
            storage=self.storage,
            media_by_work=inputs.media,
            profiles=profiles,
            metric_observations=(_performance_observation(scope, row) for row in inputs.works),
            model=inputs.model,
            transcribe=inputs.transcribe,
        )
        try:
            media_checkpoint = _own_media_checkpoint(own, scope, lease, as_of)
        except ValueError:
            with connection() as conn:
                finish_task(
                    conn, lease=lease, status="PARTIAL", error_code=_RECOVERY_EVIDENCE_MISSING
                )
            return
        published_frame_text = (
            {entry.textEvidence.evidenceId for entry in media_checkpoint.frameText}
            if media_checkpoint is not None
            else set()
        )
        coverage = basic.report.coverage
        proof = own.metric_provenance
        raw_evidence = own.metric_raw_evidence
        raw_refs = {row.evidence_id for row in raw_evidence}
        private_frame_text = set()
        for item in own.trusted_evidence:
            if item.work_id not in captured:
                raise ValueError("自身媒体证据不属于已采集作品")
            if item.kind == "frame_text" and item.evidence_id not in published_frame_text:
                private_frame_text.add(item.evidence_id)
                continue
            grant = _media_grant(scope, item)
            if item.evidence_id in raw_refs:
                # 同一采集编号只公开本次计算使用的原值，保留原记录的身份和作用域。
                grants[item.evidence_id] = grant
            else:
                _remember_grant(grants, grant)

        own_fragment = own.report_fragment()
        comparison = DiagnosisModule[DiagnosisOwnComparison].model_validate(
            _own_comparison(own, own_fragment, private_frame_text)
        )
        pending_findings = [
            DiagnosisFinding.model_validate(item)
            for item in cast(list[object], own_fragment.get("findings", []))
        ]
        _, content_evaluation = evaluate_profile_content(
            {ref: grant.evidence for ref, grant in grants.items()},
            account_id=account,
            video_ids={item.canonical_video_id for item in captured},
            rubric_samples=_own_rubric_samples(own, profiles, basic),
        )
        own_refs = {
            ref
            for item in (comparison, content_evaluation, *pending_findings)
            for holder, _ in _reference_holders(item)
            for ref in holder.referenced_ids()
        }
        if proof is not None:
            own_refs.update(own_metric_evidence_refs(proof))
        recovery = _OwnAnalysisRecovery(
            scope=_recovery_scope(scope, lease, as_of),
            own_authority_required=self.authorize_own is not None,
            comparison=comparison,
            evidence=[grants[ref].evidence for ref in sorted(own_refs - raw_refs)],
            pending_findings=pending_findings,
            content_evaluation=content_evaluation,
            rubric_version=RUBRIC_VERSION if content_evaluation is not None else None,
            media_versions={
                work.canonical_video_id: asset.source_version
                for work, asset in inputs.media.items()
                if self.authorize_own is not None
            },
        )
        checkpoint = {
            "ownAnalysisRecovery": recovery.model_dump(
                mode="json",
                exclude={
                    name
                    for name, value in (
                        ("pending_findings", pending_findings),
                        ("content_evaluation", content_evaluation),
                        ("rubric_version", recovery.rubric_version),
                        ("media_versions", recovery.media_versions),
                    )
                    if not value
                },
            )
        }
        if proof is not None:
            checkpoint["ownMetricEvidence"] = {
                "provenance": proof.model_dump(mode="json"),
                "rawEvidence": [row.contract_record() for row in raw_evidence],
            }
        checkpoint_sources: list[DiagnosisEvidence] = []
        if media_checkpoint is not None:
            checkpoint["ownMediaEvidence"] = media_checkpoint.model_dump(mode="json")
            checkpoint_sources.extend(entry.frame for entry in media_checkpoint.frameText)
            checkpoint_sources.extend(entry.audio for entry in media_checkpoint.pendingSpeech)
        processed = own.phase[1]
        # 可信采集阶段单独提交，发布时才能独立核对已经固定的选组依据。
        phase_status: Literal["succeeded", "failed", "skipped"] = (
            "succeeded" if processed else "failed" if own.results else "skipped"
        )
        with connection() as conn:
            try:
                self._verify_own(
                    conn, chain(recovery.evidence, checkpoint_sources), recovery.media_versions
                )
            except ValueError:
                finish_task(
                    conn, lease=lease, status="PARTIAL", error_code=_RECOVERY_EVIDENCE_MISSING
                )
                return
            record_phase(
                conn,
                lease=lease,
                phase="own_analysis",
                status=phase_status,
                processed=processed,
                target=coverage.ownTarget,
                checkpoint=checkpoint,
                error_code=None if phase_status == "succeeded" else _PARTIAL,
            )

        with connection() as conn:
            discover = discover_benchmarks(
                conn,
                scope=BenchmarkScope(lease.task_id, lease.report_id, lease.actor_id, account),
                profile=profile.labels,
                content_mix=profile.content_mix,
                external_search_allowed=self.external_search_allowed and not self.fixed_reference,
                now=as_of,
                own_video_ids={item.canonical_video_id for item in captured},
                target_follower_count=snapshot.observed_follower_count,
            )
        if self.search_benchmark is not None:
            collection = self.search_benchmark(discover.collection)
            discover = BenchmarkDiscovery(
                collection,
                screen_benchmark_candidates(
                    collection, target_follower_count=snapshot.observed_follower_count
                ),
            )
        if authority is not None:
            fixed = tuple(
                fact
                for fact in inputs.fixed_peer_facts
                if fact.captured_at == as_of
                and fact.canonical_account_id is not None
                and fact.canonical_video_id is not None
                and (
                    reference_entry := inputs.reference_media.get(
                        WorkId(fact.platform, fact.canonical_account_id, fact.canonical_video_id)
                    )
                )
                is not None
                and fixed_reference_media(authority, lease.actor_id, reference_entry)
            )
            collection = replace(discover.collection, works=(*discover.collection.works, *fixed))
            discover = BenchmarkDiscovery(
                collection,
                screen_benchmark_candidates(
                    collection, target_follower_count=snapshot.observed_follower_count
                ),
            )
        formats: dict[WorkId, BenchmarkFormatEvidence] = {}
        trusted_media: dict[WorkId, tuple[AuthorizedMedia, WorkAnalysis]] = {}
        for candidate in discover.shortlist.candidates:
            if (
                candidate.canonical_account_id is None
                or "conflicting_observations" in candidate.comparability_gaps
            ):
                continue
            work_id = WorkId("douyin", candidate.canonical_account_id, candidate.canonical_video_id)
            entry = profiles.get(work_id)
            asset = inputs.media.get(work_id)
            if entry is None or asset is None or asset.kind != "video":
                continue
            labels = classify_work(entry).formats
            if len(labels) != 1 or labels[0].value is None:
                continue
            receipts = _format_receipts(
                labels[0].evidence_refs, grants, inputs.format_frames, asset, lease.actor_id
            )
            if not receipts:
                continue
            # 先读取授权原片确认帧归属，再比较；入选报告复用这一份原始分析。
            analysis = analyze_work(
                work_id,
                scope=scope,
                media=asset,
                storage=self.storage,
                profile=entry,
                model=inputs.model if authority is None else None,
                transcribe=inputs.transcribe if authority is None else None,
                visual_only=True,
                format_receipts=receipts,
            )
            frame = analysis.format_support
            if frame is not None:
                trusted_media[work_id] = (asset, analysis)
                formats[work_id] = BenchmarkFormatEvidence(
                    discover.collection.scope,
                    work_id,
                    candidate.primary_ref,
                    frame.evidence_id,
                    labels[0].value,
                )
        peers = compare_benchmark_works(
            discover, verified_formats=formats, trusted_media=trusted_media, media_scope=scope
        )
        accounts, references, peer_evidence = _peer_fragments(
            discover,
            peers,
            trusted_media,
            scope,
            grants,
            coverage.benchmarkTarget,
            coverage.referenceTarget,
        )
        report = profile.publication.report.model_dump(mode="json")
        if content_evaluation is not None:
            report["contentRubricVersion"] = RUBRIC_VERSION
            report["modules"]["contentEvaluation"] = content_evaluation
        discovery_reasons = discover.shortlist.missing_reasons
        if (
            authority is not None
            and len(accounts) == coverage.benchmarkTarget
            and peers.coverage.comparable_accounts >= coverage.benchmarkTarget
            and peers.coverage.comparable_works >= coverage.referenceTarget
        ):
            # 搜索未启用及候选池未达扫描上限仍记入发现检查点。完整的同口径受控样本
            # 已覆盖核心对标目标时，这两项不代表报告缺项。
            discovery_reasons = tuple(
                reason
                for reason in discovery_reasons
                if reason not in {"search_disabled", "insufficient_eligible_works"}
            )
        benchmark_reasons = tuple(
            dict.fromkeys(
                (
                    *discovery_reasons,
                    *peers.coverage.shortfall_reasons,
                    *(() if accounts else ("BENCHMARK_EVIDENCE_UNAVAILABLE",)),
                )
            )
        )
        reference_reasons = (
            ("REFERENCE_ANALYSIS_INSUFFICIENT",)
            if len(references) < coverage.referenceTarget
            else ()
        )
        report["modules"].update(
            {
                "ownComparison": comparison.model_dump(mode="json"),
                "benchmarkAccounts": _section(accounts or None, benchmark_reasons),
                "referenceWorks": {
                    **_section(references or None, reference_reasons),
                    "evidenceRefs": peer_evidence,
                },
            }
        )
        report["coverage"].update(
            ownAnalyzed=own.phase[1],
            benchmarkFound=len(accounts),
            referenceAnalyzed=len(references),
        )
        report.update(
            analysisStage="synthesis",
            completeness="partial",
            findings=[*report["findings"], *pending_findings],
            ownPerformanceProvenance=proof,
            missingReasons=list(
                dict.fromkeys(
                    (
                        *own.missing_reasons,
                        *benchmark_reasons,
                        *reference_reasons,
                        "ACTION_PLAN_UNAVAILABLE",
                    )
                )
            ),
        )
        if authority is not None:
            _run_fixed_reference(
                connection,
                lease,
                scope,
                inputs,
                authority,
                self.storage,
                discover,
                basic,
                report,
                grants,
                proof,
                {
                    work: (form, frame)
                    for work, form in formats.items()
                    if (frame := trusted_media[work][1].format_support) is not None
                },
                versioned=self.versioned_reference,
                authorize_own=self.authorize_own,
            )
            return
        publication = _paired_publication(report, basic, grants, proof)
        with connection() as conn:
            try:
                self._verify_own(conn, publication.report.evidence, recovery.media_versions)
            except ValueError:
                finish_task(
                    conn, lease=lease, status="PARTIAL", error_code=_RECOVERY_EVIDENCE_MISSING
                )
                return
            phases: tuple[tuple[str, Literal["succeeded", "skipped", "failed"], int, int], ...] = (
                (
                    "benchmark",
                    "succeeded" if accounts else "skipped",
                    len(accounts),
                    coverage.benchmarkTarget,
                ),
                (
                    "reference_analysis",
                    "succeeded" if references else "skipped",
                    len(references),
                    coverage.referenceTarget,
                ),
                ("synthesis", "succeeded", 1, 1),
            )
            for name, status, actual, target in phases:
                if status != "skipped":
                    record_phase(conn, lease=lease, phase=name, status="running", processed=0)
                record_phase(
                    conn,
                    lease=lease,
                    phase=name,
                    status=status,
                    processed=actual,
                    target=target,
                    error_code=None if status == "succeeded" else _PARTIAL,
                )
            from app.account_diagnosis_r10_worker import finish_r10_partial

            finish_r10_partial(conn, lease=lease, publication=publication, error_code=_PARTIAL)
