"""R10 同版报告装配及授权读回，供配对 Worker 和选题端接入。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Final

from fastapi import HTTPException

from app.account_diagnosis_contract import (
    DiagnosisActionCard,
    DiagnosisEvidence,
    DiagnosisFinding,
    DiagnosisHealth,
    DiagnosisLegacyScore,
    DiagnosisModule,
    DiagnosisReferenceWork,
    DiagnosisReportDocumentV2,
    DiagnosisReportPublication,
    validate_report_document,
)
from app.account_diagnosis_job import DiagnosisReportSnapshot, get_task_report
from app.account_diagnosis_media_analysis import EvidenceScope
from app.account_diagnosis_profile import ProfileWork, Topic, WorkObservation, classify_work
from app.account_diagnosis_r10 import (
    MAX_REFERENCES,
    MIN_REFERENCES,
    ModelChoice,
    R10ActionCard,
    R10ActionPlan,
    R10CreationIntent,
    R10CreationSampleCoverage,
    R10InteractionAssessment,
    R10Reference,
    R10ReferenceCoverage,
    R10ReportVersion,
    ReferenceGap,
    ReferenceUse,
    build_cards,
    derive_issues,
)
from app.account_diagnosis_r10_source import R10CapturedWork, R10SnapshotSource
from app.account_diagnosis_scoring import DiagnosisSnapshot, diagnose, report_to_dict
from app.db_portable import BusinessConnection
from app.media_tools import MediaToolFailed, MediaToolUnavailable, MediaValidationFailed
from app.storage import StorageBackendUnavailable

_READ_ERRORS = (
    OSError,
    ValueError,
    HTTPException,
    MediaToolFailed,
    MediaToolUnavailable,
    MediaValidationFailed,
    StorageBackendUnavailable,
)
_NO_RELATED: Final = "R10_RELATED_REFERENCES_INSUFFICIENT"
_NO_AUTHORIZATION: Final = "R10_REFERENCE_AUTHORIZATION_UNVERIFIED"
_NO_TOPIC: Final = "R10_REFERENCE_TOPIC_UNVERIFIED"
_NO_OWN_SOURCE: Final = "R10_SNAPSHOT_SOURCE_UNAVAILABLE"
_OWN_SOURCE_CONFLICT: Final = "R10_SNAPSHOT_SOURCE_CONFLICT"
_INTERACTION_NO_SOURCE: Final = "R10_INTERACTION_SOURCE_UNVERIFIED"


@dataclass(frozen=True)
class R10PeerInputs:
    scope: EvidenceScope
    actor_id: str
    version: R10ReportVersion
    # 仅登记 R07 当前报告内的已拆解原帧及其来源。封面与基准帧不得登记。
    frame_sources: Mapping[str, str]
    verify_frame: Callable[[DiagnosisEvidence, DiagnosisEvidence], bool]


# 实际发起者、当前报告快照及发布证据由读回服务给出，证明由准入的同行权威层核对。
type R10ReferenceReader = Callable[
    [BusinessConnection, str, DiagnosisReportSnapshot, DiagnosisEvidence], bool
]


@dataclass(frozen=True)
class R10Delivery:
    plan: R10ActionPlan
    publication: DiagnosisReportPublication
    action_reference_refs: tuple[str, ...]


def _own_evidence(
    publication: DiagnosisReportPublication,
    scope: EvidenceScope,
    snapshot: DiagnosisSnapshot,
) -> tuple[dict[str, DiagnosisEvidence], bool]:
    report = publication.report
    canonical = report.account.canonicalAccountId
    if (
        scope.target_account_id != canonical
        or (snapshot.platform, snapshot.collected_at)
        != (report.account.platform, report.account.collectedAt)
        or snapshot.collected_at.utcoffset() is None
        or len({row.aweme_id for row in snapshot.videos}) != len(snapshot.videos)
    ):
        raise ValueError("原始快照与本报告身份、采集时间或作品不一致")
    if (
        DiagnosisLegacyScore.model_validate(report_to_dict(diagnose(snapshot)))
        != report.legacyScore
        or snapshot.account.nickname != report.account.nickname
    ):
        raise ValueError("原始快照不能重算本报告的基础评分")
    independent: dict[str, DiagnosisEvidence] = {}
    conflicts: set[str] = set()
    for grant in publication.grants:
        row = grant.evidence
        if (grant.report_id, grant.task_id, grant.owner_id, grant.target_account_id) != (
            scope.report_id,
            scope.task_id,
            scope.owner_id,
            scope.target_account_id,
        ):
            continue
        if independent.setdefault(row.evidenceId, row) != row:
            conflicts.add(row.evidenceId)
    usable = {
        row.evidenceId: row
        for row in report.evidence
        if (
            row.status == "available"
            and row.canonicalAccountId == canonical
            and row.platform == snapshot.platform
            and row.capturedAt == snapshot.collected_at
            and row.evidenceId not in conflicts
            and independent.get(row.evidenceId) == row
        )
    }
    return usable, bool(conflicts)


def capture_r10_source(
    publication: DiagnosisReportPublication,
    snapshot: DiagnosisSnapshot,
    *,
    version: R10ReportVersion,
    scope: EvidenceScope,
    actor_id: str,
) -> R10SnapshotSource:
    """只由授权采集阶段调用，并独立于待生成的 R10 报告保存结果。"""
    if version.reportId != scope.report_id:
        raise ValueError("原值留存与报告范围不一致")
    evidence, _ = _own_evidence(publication, scope, snapshot)
    anchors: dict[str, list[str]] = {}
    for ref, row in evidence.items():
        if (
            row.canonicalVideoId is not None
            and row.source == "public"
            and ("workSnapshot" in row.coveredFields)
        ):
            anchors.setdefault(row.canonicalVideoId, []).append(ref)
    return R10SnapshotSource(
        reportId=version.reportId,
        snapshotVersion=version.snapshotVersion,
        taskId=scope.task_id,
        actorId=actor_id,
        walletOwnerId=scope.owner_id,
        platform=publication.report.account.platform,
        canonicalAccountId=scope.target_account_id,
        capturedAt=snapshot.collected_at,
        works=tuple(
            R10CapturedWork(
                canonicalVideoId=work.aweme_id,
                evidenceRef=refs[0],
                title=work.title,
                publishedAt=work.created_at,
            )
            for work in sorted(snapshot.videos, key=lambda work: work.aweme_id)
            if len(refs := anchors.get(work.aweme_id, [])) == 1
        ),
    )


def _verify_own_source(
    source: R10SnapshotSource | None,
    snapshot: DiagnosisSnapshot,
    evidence: dict[str, DiagnosisEvidence],
    *,
    version: R10ReportVersion,
    scope: EvidenceScope,
    actor_id: str,
) -> tuple[tuple[R10CapturedWork, ...], str | None]:
    if source is None:
        return (), _NO_OWN_SOURCE
    if (
        source.reportId,
        source.snapshotVersion,
        source.taskId,
        source.actorId,
        source.walletOwnerId,
        source.platform,
        source.canonicalAccountId,
        source.capturedAt,
    ) != (
        version.reportId,
        version.snapshotVersion,
        scope.task_id,
        actor_id,
        scope.owner_id,
        snapshot.platform,
        scope.target_account_id,
        snapshot.collected_at,
    ):
        return (), _OWN_SOURCE_CONFLICT
    raw = {work.aweme_id: (work.title, work.created_at) for work in snapshot.videos}
    if any(
        raw.get(work.canonicalVideoId) != (work.title, work.publishedAt) for work in source.works
    ):
        return (), _OWN_SOURCE_CONFLICT
    usable = tuple(
        work
        for work in source.works
        if (entry := evidence.get(work.evidenceRef)) is not None
        and entry.source == "public"
        and "workSnapshot" in entry.coveredFields
        and entry.canonicalVideoId == work.canonicalVideoId
    )
    return usable, "R10_SNAPSHOT_SOURCE_INCOMPLETE" if len(usable) != len(raw) else None


def _authorized_frame(
    ref: str,
    work: DiagnosisReferenceWork,
    peers: R10PeerInputs,
    evidence: dict[str, DiagnosisEvidence],
) -> bool:
    row = evidence.get(ref)
    raw_ref = peers.frame_sources.get(ref)
    raw_row = evidence.get(raw_ref) if raw_ref is not None else None
    if (
        row is None
        or row.status != "available"
        or row.timeMs is None
        or row.source != "media"
        or "frame" not in row.coveredFields
        or ref not in work.evidenceRefs
        or (row.canonicalAccountId, row.canonicalVideoId)
        != (work.canonicalAccountId, work.canonicalVideoId)
        or raw_row is None
        or raw_ref not in work.evidenceRefs
        or raw_row.status != "available"
        or raw_row.source == "media"
        or raw_row.capturedAt != row.capturedAt
        or (
            raw_row.platform,
            raw_row.canonicalAccountId,
            raw_row.canonicalVideoId,
        )
        != (row.platform, work.canonicalAccountId, work.canonicalVideoId)
    ):
        return False
    try:
        return peers.verify_frame(row, raw_row) is True
    except _READ_ERRORS:
        return False


def _candidate_observations(
    work: DiagnosisReferenceWork, use: ReferenceUse
) -> list[DiagnosisFinding]:
    if use == "segment_structure":
        return work.structure
    return [hook for hook in work.hooks if hook.text.startswith("视觉钩子：")]


def _matches_topic(work: DiagnosisReferenceWork, topic: Topic, raw_ref: str) -> bool:
    # 题材相同仍须有 R07 按业务匹配且拆解所得的依据。
    if not any(
        finding.kind == "inferred"
        and raw_ref in finding.evidenceRefs
        and finding.text.startswith("题材与诊断范围相关")
        for finding in work.findings
    ):
        return False
    if not work.title:
        return False
    classified = classify_work(
        ProfileWork(
            work.canonicalVideoId, None, (WorkObservation("caption", raw_ref, caption=work.title),)
        )
    )
    return any(label.value == topic for label in classified.topics)


def _references(
    report: DiagnosisReportDocumentV2,
    peers: R10PeerInputs | None,
    version: R10ReportVersion,
    scope: EvidenceScope,
    actor_id: str,
    use: ReferenceUse,
    topic: Topic | None,
) -> tuple[list[R10Reference], list[ReferenceGap]]:
    if topic is None:
        return [], [_NO_TOPIC]
    if peers is None or (peers.scope, peers.actor_id, peers.version) != (scope, actor_id, version):
        return [], [_NO_AUTHORIZATION]
    evidence = {
        row.evidenceId: row
        for row in report.evidence
        if row.capturedAt == report.account.collectedAt
    }
    works = sorted(
        report.modules.referenceWorks.data or (),
        key=lambda work: (work.canonicalAccountId, work.canonicalVideoId),
    )
    references: list[R10Reference] = []
    used: set[str] = set()
    denied = False
    for work in works:
        if (
            work.canonicalAccountId == scope.target_account_id
            or work.canonicalVideoId in used
            or not work.adaptable
        ):
            continue
        verified: dict[str, bool] = {}
        for finding in sorted(
            _candidate_observations(work, use), key=lambda row: sorted(row.evidenceRefs)
        ):
            refs = sorted(finding.evidenceRefs)
            if finding.kind != "observed" or not refs:
                continue
            source_refs = {peers.frame_sources.get(ref) for ref in refs}
            if len(source_refs) != 1 or None in source_refs:
                continue
            raw_ref = next(iter(source_refs))
            if raw_ref is None or not _matches_topic(work, topic, raw_ref):
                continue
            slots = {
                slot
                for ref in refs
                if ref in evidence
                for slot in evidence[ref].coveredFields
                if slot in ("opening", "middle", "closing")
            }
            if (use == "opening_visual" and "opening" not in slots) or (
                use == "segment_structure" and len(slots) < 2
            ):
                continue
            for ref in refs:
                if ref not in verified:
                    verified[ref] = _authorized_frame(ref, work, peers, evidence)
            if not all(verified[ref] for ref in refs):
                denied = True
                continue
            primary = next(
                (ref for ref in refs if "opening" in evidence[ref].coveredFields), refs[0]
            )
            references.append(
                R10Reference(
                    evidenceRef=primary,
                    platform=report.account.platform,
                    canonicalAccountId=work.canonicalAccountId,
                    canonicalVideoId=work.canonicalVideoId,
                    use=use,
                    basisEvidenceRefs=refs,
                )
            )
            used.add(work.canonicalVideoId)
            break
        if len(references) == MAX_REFERENCES:
            break
    reasons: list[ReferenceGap] = []
    if len(references) < MIN_REFERENCES:
        reasons.append(_NO_RELATED)
        if denied:
            reasons.append(_NO_AUTHORIZATION)
    return references, reasons


def _plan(
    version: R10ReportVersion,
    cards: list[R10ActionCard],
    reasons: Sequence[str],
    interaction: R10InteractionAssessment,
) -> R10ActionPlan:
    missing = list(
        dict.fromkeys(
            (
                *reasons,
                *(reason for card in cards for reason in card.referenceCoverage.missingReasons),
                *(
                    reason
                    for card in cards
                    if (coverage := card.creationIntent.sampleCoverage) is not None
                    for reason in coverage.missingReasons
                ),
            )
        )
    )
    return R10ActionPlan(
        reportId=version.reportId,
        snapshotVersion=version.snapshotVersion,
        status=("partial" if missing else "available") if cards else "unavailable",
        missingReasons=missing,
        actionCards=cards,
        interactionAssessment=interaction,
    )


def _module(plan: R10ActionPlan) -> DiagnosisModule[list[DiagnosisActionCard]]:
    return DiagnosisModule[list[DiagnosisActionCard]](
        status=plan.status,
        missingReasons=plan.missingReasons,
        data=[card.legacy_projection() for card in plan.actionCards] or None,
    )


def prepare_r10(
    publication: DiagnosisReportPublication,
    snapshot: DiagnosisSnapshot | None,
    *,
    version: R10ReportVersion,
    scope: EvidenceScope,
    actor_id: str,
    own_source: R10SnapshotSource | None = None,
    peers: R10PeerInputs | None = None,
    choose_demo: ModelChoice | None = None,
    allow_complete: bool = False,
) -> R10Delivery:
    """基于锁定的采集快照与当前 R07 证据生成候选报告，交共享发布层终验。"""
    if version.reportId != scope.report_id or not actor_id.strip():
        raise ValueError("行动卡缺少同版报告或实际发起者")
    if snapshot is None:
        interaction = R10InteractionAssessment(
            status="unassessed", missingReason=_INTERACTION_NO_SOURCE
        )
        plan = _plan(version, [], [_NO_OWN_SOURCE, _INTERACTION_NO_SOURCE], interaction)
        return _project_plan(publication, plan)
    report = publication.report
    evidence, conflicting = _own_evidence(publication, scope, snapshot)
    works, source_gap = _verify_own_source(
        own_source,
        snapshot,
        evidence,
        version=version,
        scope=scope,
        actor_id=actor_id,
    )
    issues, reasons, interaction = derive_issues(
        report, evidence, works, bio_unavailable=not (snapshot.account.signature or "").strip()
    )
    if conflicting:
        reasons.append("R10_OWN_EVIDENCE_CONFLICT")
    if source_gap:
        reasons.append(source_gap)
    targets: dict[str, ReferenceUse] = {
        "interact-hook": "opening_visual",
        "topic-pool": "segment_structure",
    }
    refs: dict[str, Sequence[R10Reference]] = {}
    gaps: dict[str, Sequence[ReferenceGap]] = {}
    for issue in issues:
        if issue.priority == "P0":
            refs[issue.key], gaps[issue.key] = _references(
                report,
                peers,
                version,
                scope,
                actor_id,
                targets[issue.key],
                issue.intent.topic,
            )
    cards = build_cards(
        issues,
        refs,
        gaps,
        choose_demo=choose_demo if not reasons and not any(gaps.values()) else None,
    )
    plan = _plan(version, cards, reasons, interaction)
    health_refs = [
        ref
        for ref, row in evidence.items()
        if row.canonicalVideoId is None and "profileSnapshot" in row.coveredFields
    ]
    if (
        allow_complete
        and plan.status == "available"
        and snapshot.observed_follower_count is not None
        and not report.legacyScore.low_confidence
        and len(health_refs) == 1
    ):
        core_issues = [card.problem for card in cards[:3]]
        score = report.legacyScore
        health = DiagnosisModule[DiagnosisHealth](
            status="available",
            evidenceRefs=list(
                dict.fromkeys(
                    (*health_refs, *(ref for issue in core_issues for ref in issue.evidenceRefs))
                )
            ),
            data=DiagnosisHealth(
                developmentStage=DiagnosisFinding(
                    kind="inferred",
                    text=f"本次采集显示账号规模为{score.tier_label}，用于选择诊断对照口径。",
                    evidenceRefs=health_refs,
                ),
                coreIssues=core_issues,
            ),
        )
        publication = replace(
            publication,
            report=report.model_copy(
                update={
                    "modules": report.modules.model_copy(update={"health": health}),
                }
            ),
        )
    return _project_plan(publication, plan, allow_complete=allow_complete)


def _project_plan(
    publication: DiagnosisReportPublication, plan: R10ActionPlan, *, allow_complete: bool = False
) -> R10Delivery:
    report = publication.report
    cards = plan.actionCards
    document = report.model_dump(mode="json")
    document["modules"]["actionCards"] = _module(plan).model_dump(mode="json")
    if cards:
        document["analysisStage"] = "action_plan"
    elif report.analysisStage == "action_plan":
        stages = (
            ("reference_analysis", report.coverage.referenceAnalyzed),
            ("benchmark", report.coverage.benchmarkFound),
            ("own_analysis", report.coverage.ownAnalyzed),
        )
        document["analysisStage"] = next((stage for stage, count in stages if count), "snapshot")
    if (plan.status != "available" and report.completeness == "complete") or (
        cards and report.completeness == "basic_only"
    ):
        document["completeness"] = "partial"
    if document["completeness"] != "complete":
        document["missingReasons"] = list(
            dict.fromkeys(
                (
                    *(
                        reason
                        for reason in report.missingReasons
                        if not cards or reason != "ACTION_PLAN_UNAVAILABLE"
                    ),
                    *plan.missingReasons,
                )
            )
        )
    refs_used = tuple(sorted({ref for card in cards for ref in card.referenceEvidenceRefs}))
    if document["completeness"] == "partial" and not document["missingReasons"]:
        if allow_complete:
            try:
                complete = validate_report_document({**document, "completeness": "complete"})
            except ValueError:
                pass
            else:
                return R10Delivery(plan, replace(publication, report=complete), refs_used)
        document["missingReasons"] = ["ACCOUNT_DIAGNOSIS_COMPLETE_DELIVERY_UNAVAILABLE"]
    return R10Delivery(
        plan, replace(publication, report=validate_report_document(document)), refs_used
    )


def read_r10(
    conn: BusinessConnection,
    *,
    actor_id: str,
    requested: R10ReportVersion,
    saved: R10ActionPlan | None,
    read_reference: R10ReferenceReader | None = None,
    snapshot_id: str | None = None,
) -> R10ActionPlan | None:
    """仅消费服务端保存的 R10 增量。撤权时刷新可用数，保留历史快照。"""
    if saved is None or (saved.reportId, saved.snapshotVersion) != (
        requested.reportId,
        requested.snapshotVersion,
    ):
        return None
    try:
        current = get_task_report(conn, actor_id=actor_id, report_id=requested.reportId)
        if current.version != requested.snapshotVersion or (
            snapshot_id is not None and snapshot_id != current.snapshot_id
        ):
            return None
        report = validate_report_document(current.report)
        if report.modules.actionCards != _module(saved):
            return None
        interaction = saved.interactionAssessment
        if saved.ruleVersion == "r10-actions-v1" or interaction is None:
            return _plan(
                requested,
                [card for card in saved.actionCards if card.actionId == "profile"],
                [_NO_OWN_SOURCE, _INTERACTION_NO_SOURCE],
                R10InteractionAssessment(status="unassessed", missingReason=_INTERACTION_NO_SOURCE),
            )
        evidence = {row.evidenceId: row for row in report.evidence}
        works = {
            (report.account.platform, work.canonicalAccountId, work.canonicalVideoId): set(
                work.evidenceRefs
            )
            for work in report.modules.referenceWorks.data or ()
        }
        # 缓存仅属于本次调用者、已核快照及其证据编号；每条引用仍需重新核对归属。
        refs: dict[str, bool] = {}
        cards = []
        for card in saved.actionCards:
            visible = []
            for item in card.references:
                identity = (item.platform, item.canonicalAccountId, item.canonicalVideoId)
                work_refs = works.get(identity)
                if work_refs is None or not set(item.basisEvidenceRefs) <= work_refs:
                    continue
                for ref in item.basisEvidenceRefs:
                    row = evidence.get(ref)
                    if (
                        row is None
                        or row.status != "available"
                        or row.timeMs is None
                        or row.source != "media"
                        or "frame" not in row.coveredFields
                        or (row.platform, row.canonicalAccountId, row.canonicalVideoId) != identity
                    ):
                        break
                    if ref not in refs:
                        try:
                            refs[ref] = (
                                read_reference is not None
                                and read_reference(conn, actor_id, current, row) is True
                            )
                        except _READ_ERRORS:
                            refs[ref] = False
                    if not refs[ref]:
                        break
                else:
                    visible.append(item)
            coverage = card.referenceCoverage
            gaps: list[ReferenceGap] = (
                list(dict.fromkeys((*coverage.missingReasons, _NO_AUTHORIZATION)))
                if len(visible) < coverage.target and len(visible) < coverage.actual
                else coverage.missingReasons
            )
            cards.append(
                R10ActionCard.model_validate(
                    {
                        **card.model_dump(),
                        "creationIntent": _read_sample_hints(card, report, evidence),
                        "referenceEvidenceRefs": [item.evidenceRef for item in visible],
                        "references": visible,
                        "referenceCoverage": R10ReferenceCoverage(
                            target=coverage.target,
                            actual=len(visible),
                            missingReasons=gaps,
                        ),
                    }
                )
            )
        latest = get_task_report(conn, actor_id=actor_id, report_id=requested.reportId)
        if (latest.snapshot_id, latest.version) != (current.snapshot_id, current.version):
            return None
    except _READ_ERRORS:
        return None
    return _plan(requested, cards, saved.missingReasons, interaction)


def _read_sample_hints(
    card: R10ActionCard,
    report: DiagnosisReportDocumentV2,
    evidence: dict[str, DiagnosisEvidence],
) -> R10CreationIntent:
    intent = card.creationIntent
    if intent.sampleCoverage is None:
        return intent
    problem_refs = set(card.problem.evidenceRefs)
    hints = [
        hint
        for hint in intent.sampleHints
        if hint.evidenceRef in problem_refs
        and (row := evidence.get(hint.evidenceRef)) is not None
        and row.source == "public"
        and row.status == "available"
        and row.capturedAt == report.account.collectedAt
        and "workSnapshot" in row.coveredFields
        and (row.platform, row.canonicalAccountId)
        == (report.account.platform, report.account.canonicalAccountId)
        and (row.platform, row.canonicalAccountId, row.canonicalVideoId)
        == (hint.platform, hint.canonicalAccountId, hint.canonicalVideoId)
    ]
    return intent.model_copy(
        update={
            "sampleHints": hints,
            "sampleCoverage": R10CreationSampleCoverage.from_count(len(hints)),
        }
    )
