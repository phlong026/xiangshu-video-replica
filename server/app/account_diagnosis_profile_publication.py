"""将画像与内容评价绑定到采集清单，使用正式账号诊断报告发布载体。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from app.account_diagnosis_contract import (
    DiagnosisContentEvaluation,
    DiagnosisEvidence,
    DiagnosisEvidenceGrant,
    DiagnosisFinding,
    DiagnosisModule,
    DiagnosisReportPublication,
    prepare_report_snapshot,
    validate_report_document,
)
from app.account_diagnosis_job import DiagnosisLease
from app.account_diagnosis_knowledge import (
    RUBRIC_VERSION,
    ContentEvaluation,
    Dimension,
    RubricSample,
    Source,
    evaluate_content,
)
from app.account_diagnosis_profile import (
    ContentMix,
    Label,
    ProfileField,
    ProfileWork,
    WorkObservation,
    classify_recent_works,
    observations_from_bio,
    profile_label_name,
    resolve_profile,
)
from app.account_diagnosis_profile_store import TaskProfileCorrections
from app.account_diagnosis_scoring import DiagnosisSnapshot

_PROFILE_REASONS = {
    "service_area_placeholder": "用户或资料未披露服务地域。",
    "user_unset": "用户已明确清除此项。",
    "conflicting_evidence": "来源之间存在冲突，待复核。",
    "unrecognized_user_label": "已保留用户输入，暂无法归入当前画像标签。",
}
_AUTHORIZED_RECORDS = {Source.TECHNICAL_RECORD, Source.PRICE_RECORD, Source.SCHEDULE_RECORD}


@dataclass(frozen=True)
class CollectedSegment:
    """由媒体采集器确定的时间范围，与模型给出的标签分开传递。"""

    canonical_video_id: str
    segment_id: str
    start_ms: int
    end_ms: int


@dataclass(frozen=True)
class ProfilePublication:
    publication: DiagnosisReportPublication
    labels: Mapping[ProfileField, Label[str]]
    works: tuple[ProfileWork, ...]
    content_mix: ContentMix
    evaluations: tuple[ContentEvaluation, ...]


def _grant_index(
    grants: Sequence[DiagnosisEvidenceGrant], lease: DiagnosisLease, canonical_account_id: str
) -> dict[str, DiagnosisEvidence]:
    identity = (lease.report_id, lease.task_id, lease.wallet_owner_id, canonical_account_id)
    by_id: dict[str, DiagnosisEvidence] = {}
    for grant in grants:
        if (grant.report_id, grant.task_id, grant.owner_id, grant.target_account_id) != identity:
            continue
        entry = grant.evidence
        if by_id.setdefault(entry.evidenceId, entry) != entry:
            raise ValueError("同一证据编号存在不同采集记录")
    return by_id


def _require_own_evidence(
    entries: Mapping[str, DiagnosisEvidence],
    ref: str,
    *,
    account_id: str,
    video_id: str | None,
    sources: tuple[Literal["public", "authorized", "media"], ...],
) -> DiagnosisEvidence:
    entry = entries.get(ref)
    if (
        entry is None
        or entry.platform != "douyin"
        or entry.canonicalAccountId != account_id
        or entry.canonicalVideoId != video_id
        or entry.source not in sources
        or entry.status == "unavailable"
    ):
        raise ValueError("画像或评价证据与报告授权的账号、作品或来源不一致")
    return entry


def evaluate_profile_content(
    entries: Mapping[str, DiagnosisEvidence],
    *,
    account_id: str,
    video_ids: set[str],
    rubric_samples: Mapping[Dimension, Sequence[RubricSample]],
) -> tuple[tuple[ContentEvaluation, ...], DiagnosisModule[list[DiagnosisContentEvaluation]] | None]:
    """定性显示与证据校验共用同一份量表，按已授权的本次作品范围发布。"""
    evaluations = []
    for dimension, samples in rubric_samples.items():
        for sample in samples:
            if sample.canonical_video_id not in video_ids:
                raise ValueError("评价样本超出本次采集快照")
            evidence = (
                *sample.not_applicable_evidence,
                *(item for check in sample.checks for item in check.evidence),
            )
            for item in evidence:
                if item.canonical_video_id != sample.canonical_video_id:
                    raise ValueError("评价证据与作品不一致")
                sources: tuple[Literal["public", "authorized", "media"], ...]
                if item.source == Source.TITLE:
                    sources = ("public",)
                elif item.source in _AUTHORIZED_RECORDS:
                    sources = ("authorized",)
                elif item.source == Source.CONTEXT:
                    sources = ("public", "authorized")
                else:
                    sources = ("media",)
                _require_own_evidence(
                    entries,
                    item.ref,
                    account_id=account_id,
                    video_id=sample.canonical_video_id,
                    sources=sources,
                )
        evaluations.append(evaluate_content(dimension, samples))

    if not evaluations:
        return (), None

    reasons: dict[str, None] = {}
    for evaluation in evaluations:
        reason = evaluation.missing_reason
        if reason and evaluation.status != "not_applicable":
            reasons[reason] = None
        if reason in {"conflicting_applicability", "conflicting_check_evidence"}:
            reasons.update(dict.fromkeys(issue.reason for issue in evaluation.issues))
    levels = {"unknown": "证据不足", "not_applicable": "此项不适用", "qualitative": "定性评价"}
    module = DiagnosisModule[list[DiagnosisContentEvaluation]].model_validate(
        {
            "status": "partial" if reasons else "available",
            "missingReasons": list(reasons),
            "data": [
                {
                    "dimension": item.dimension,
                    "status": item.status,
                    "score": item.score,
                    "sampleSize": item.sample_size,
                    "evidenceRefs": item.evidence_refs,
                    "explanation": DiagnosisFinding(
                        kind="observed"
                        if item.status == "qualitative" and item.evidence_refs
                        else "unknown",
                        text=(
                            f"{item.level or levels[item.status]}，"
                            f"适用 {item.applicable_count} 条，"
                            f"完整核验 {item.complete_count} 条。"
                        ),
                        evidenceRefs=list(item.evidence_refs),
                    ),
                }
                for item in evaluations
            ],
        }
    )
    return tuple(evaluations), module


def prepare_profile_publication(
    base: DiagnosisReportPublication,
    *,
    lease: DiagnosisLease,
    snapshot: DiagnosisSnapshot,
    corrections: TaskProfileCorrections,
    work_observations: Mapping[str, Sequence[WorkObservation]] | None = None,
    segments: Sequence[CollectedSegment] = (),
    rubric_samples: Mapping[Dimension, Sequence[RubricSample]] | None = None,
) -> ProfilePublication:
    account_id = base.report.account.canonicalAccountId
    if (
        snapshot.platform != base.report.account.platform
        or snapshot.collected_at != base.report.account.collectedAt
        or lease.config_version != base.report.configVersion
    ):
        raise ValueError("画像采集快照与当前报告不一致")
    if rubric_samples and base.report.analysisStage == "snapshot":
        raise ValueError("基础快照阶段尚未执行内容评价")

    grants = (*base.grants, *corrections.grants)
    entries = _grant_index(grants, lease, account_id)
    selected = {item.evidenceId: item for item in base.report.evidence}
    if any(entry != entries.get(ref) for ref, entry in selected.items()):
        raise ValueError("报告中的证据与本次授权采集记录不一致")
    captured = [
        item
        for item in entries.values()
        if (
            item.platform == snapshot.platform
            and item.canonicalAccountId == account_id
            and item.capturedAt == snapshot.collected_at
            and item.source == "public"
            and item.status != "unavailable"
        )
    ]
    profile_ref = next(
        (
            entry.evidenceId
            for entry in captured
            if (entry.canonicalVideoId is None and "profileSnapshot" in entry.coveredFields)
        ),
        None,
    )
    labels = resolve_profile(
        observations_from_bio(snapshot.account.signature or "", profile_ref) if profile_ref else ()
    )
    labels.update(corrections.labels)
    for field, label in labels.items():
        for ref in label.evidence_refs:
            sources: tuple[Literal["public", "authorized", "media"], ...] = (
                ("authorized",) if field in corrections.labels else ("public",)
            )
            entry = _require_own_evidence(
                entries, ref, account_id=account_id, video_id=None, sources=sources
            )
            if field in corrections.labels and not {"profileCorrection", field}.issubset(
                entry.coveredFields
            ):
                raise ValueError("用户纠正证据未覆盖该画像字段")
            selected[ref] = entry

    video_ids = {work.aweme_id for work in snapshot.videos}
    if len(video_ids) != base.report.legacyScore.sample_size:
        raise ValueError("基础报告样本数与去重作品数不一致")
    work_refs = {
        item.canonicalVideoId: item for item in captured if "workSnapshot" in item.coveredFields
    }
    observations = work_observations or {}
    if observations.keys() - video_ids:
        raise ValueError("作品标签超出本次采集快照")
    segment_map: dict[tuple[str, str], CollectedSegment] = {}
    for segment in segments:
        segment_key = (segment.canonical_video_id, segment.segment_id)
        if (
            segment_key in segment_map
            or segment.canonical_video_id not in video_ids
            or not segment.segment_id.strip()
            or not 0 <= segment.start_ms <= segment.end_ms
        ):
            raise ValueError("作品片段采集范围无效或重复")
        segment_map[segment_key] = segment
    for video_id, items in observations.items():
        for observation in items:
            entry = _require_own_evidence(
                entries,
                observation.evidence_ref,
                account_id=account_id,
                video_id=video_id,
                sources=("public",) if observation.source == "caption" else ("media",),
            )
            if observation.segment_id:
                segment_scope = segment_map.get((video_id, observation.segment_id))
                if (
                    segment_scope is None
                    or entry.timeMs is None
                    or entry.timeMs < segment_scope.start_ms
                    or (entry.endTimeMs if entry.endTimeMs is not None else entry.timeMs)
                    > segment_scope.end_ms
                ):
                    raise ValueError("作品证据超出独立采集的片段范围")
            if observation.source == "media_provenance" and entry.timeMs is None:
                raise ValueError("媒体来源证据缺少作品时间位置")

    works = []
    for work in snapshot.videos:
        work_ref = work_refs.get(work.aweme_id)
        caption = (
            (WorkObservation("caption", work_ref.evidenceId, caption=work.title),)
            if work_ref
            else ()
        )
        works.append(
            ProfileWork(
                work.aweme_id, work.created_at, (*caption, *observations.get(work.aweme_id, ()))
            )
        )
    mix = classify_recent_works(works, collected_at=snapshot.collected_at)

    evaluations, content_evaluation = evaluate_profile_content(
        entries, account_id=account_id, video_ids=video_ids, rubric_samples=rubric_samples or {}
    )

    raw = base.report.model_dump(mode="json")
    modules = raw["modules"]
    original_profile = modules["profile"]["data"] or {
        "audience": {"kind": "unknown", "text": "缺少目标客群证据。"},
        "positioning": {"kind": "unknown", "text": "缺少内容定位证据。"},
    }
    profile_data = dict(original_profile)
    for field, key in (
        ("business", "business"),
        ("persona", "persona"),
        ("service_area", "serviceArea"),
    ):
        label = labels[field]
        profile_data[key] = DiagnosisFinding(
            kind=label.kind,
            text=profile_label_name(field, label.value)
            if label.value is not None
            else _PROFILE_REASONS.get(label.missing_reason or "", "缺少可核实依据。"),
            evidenceRefs=list(label.evidence_refs),
        )
    profile_partial = any(
        (item.kind if isinstance(item, DiagnosisFinding) else item["kind"]) == "unknown"
        for item in profile_data.values()
        if item is not None
    )
    modules["profile"] = {
        "status": "partial" if profile_partial else "available",
        "missingReasons": ["部分画像字段待补充或复核。"] if profile_partial else [],
        "data": profile_data,
    }

    conflicts = [
        (work.canonical_video_id, conflict)
        for work in mix.works
        for conflict in work.format_conflicts
    ]
    for video_id, conflict in conflicts:
        description = (
            "的口播引用无法唯一定位到片段，待复核。"
            if conflict.reason == "ambiguous_segment"
            else "的口播片段来源存在冲突，待复核。"
        )
        raw["findings"].append(
            DiagnosisFinding(
                kind="unknown",
                text=f"作品 {video_id} {description}",
                evidenceRefs=list(conflict.evidence_refs),
            )
        )
        selected.update((ref, entries[ref]) for ref in conflict.evidence_refs)
    mix_partial = any(row.label is None for row in mix.rows) or bool(conflicts)
    modules["contentMix"] = {
        "status": ("partial" if mix_partial else "available") if mix.sample_size else "unavailable",
        "missingReasons": (["部分作品表达或题材缺少证据或待复核。"] if mix_partial else [])
        if mix.sample_size
        else ["没有符合时间窗的成熟作品。"],
        "data": [
            {
                "label": row.label or "未知",
                "dimension": row.dimension,
                "sampleSize": row.work_count,
                "evidenceRefs": row.evidence_refs,
            }
            for row in mix.rows
        ]
        if mix.sample_size
        else None,
    }
    selected.update((ref, entries[ref]) for row in mix.rows for ref in row.evidence_refs)
    mix_refs = [
        work_refs[work.canonical_video_id].evidenceId
        for work in mix.works
        if work.canonical_video_id in work_refs
    ]
    if mix_refs:
        raw["findings"].append(
            DiagnosisFinding(
                kind="observed",
                text=f"近 {mix.window_days} 天统计覆盖 {mix.sample_size} 条去重成熟作品。",
                evidenceRefs=mix_refs,
            )
        )
        selected.update((ref, entries[ref]) for ref in mix_refs)

    if content_evaluation is not None:
        raw["contentRubricVersion"] = RUBRIC_VERSION
        modules["contentEvaluation"] = content_evaluation
        selected.update((ref, entries[ref]) for item in evaluations for ref in item.evidence_refs)

    raw["evidence"] = list(selected.values())
    return ProfilePublication(
        prepare_report_snapshot(validate_report_document(raw), grants),
        labels,
        tuple(works),
        mix,
        evaluations,
    )
