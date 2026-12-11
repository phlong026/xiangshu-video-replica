"""同行报告的私有阶段清单及可读证据闭包。"""

from __future__ import annotations

import math
from collections import defaultdict
from fractions import Fraction
from statistics import median
from typing import Annotated, Literal, cast

from pydantic import AwareDatetime, Field, StringConstraints

from app.account_diagnosis_contract import (
    Count,
    DiagnosisEvidence,
    DiagnosisEvidenceId,
    DiagnosisId,
    DiagnosisMetricObservation,
    DiagnosisModel,
    DiagnosisPeerBaseline,
    DiagnosisPeerEvidence,
    DiagnosisPeerMetricProof,
    DiagnosisReferenceWork,
    DiagnosisReportDocumentV2,
    MetricField,
    NonEmptyText,
    PeerMetricName,
    _reference_holders,
    validate_report_document,
)
from app.account_diagnosis_scoring import MIN_RELIABLE_SAMPLE

Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
PeerRole = Literal["frame", "cover", "group_format", "raw_observation", "derived_metric"]
WorkIdentity = tuple[str, str | None]
_INTERACTIONS: tuple[MetricField, ...] = ("likes", "comments", "favorites", "shares")


class _Asset(DiagnosisModel):
    assetId: DiagnosisId
    storageUri: NonEmptyText
    sha256: Sha256
    byteLength: Annotated[int, Field(strict=True, gt=0)]


class _Authorization(DiagnosisModel):
    status: Literal["authorized"]
    authorizationId: DiagnosisId
    actorId: DiagnosisId


class _PresentationTimestamp(DiagnosisModel):
    value: Count
    timeBase: Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{0,11}/[1-9][0-9]{0,11}$")]


class DiagnosisPeerFrameBinding(DiagnosisModel):
    role: Literal["peer"]
    purpose: Literal["frame", "cover", "group_format"]
    platform: Literal["douyin"]
    canonicalAccountId: DiagnosisId
    canonicalVideoId: DiagnosisId
    sourceObservationRef: DiagnosisEvidenceId
    capturedAt: AwareDatetime
    timeMs: Count | None
    pts: _PresentationTimestamp | None
    authorization: _Authorization
    originalAsset: _Asset
    pngAsset: _Asset


class _PeerWork(DiagnosisModel):
    source: DiagnosisId
    sourceUrl: NonEmptyText | None
    frameRefs: dict[DiagnosisId, DiagnosisEvidenceId]
    coverRef: DiagnosisEvidenceId | None
    missingReasons: list[NonEmptyText]
    reviewed: bool


class _RawObservation(DiagnosisModel):
    counts: dict[MetricField, Count | None]
    playDefinition: DiagnosisId | None
    platform: Literal["douyin"] | None = None
    canonicalAccountId: DiagnosisId | None = None
    canonicalVideoId: DiagnosisId | None = None
    capturedAt: AwareDatetime | None = None
    source: Literal["public", "authorized"] | None = None

    def public(self) -> DiagnosisMetricObservation | None:
        values = {name: value for name, value in self.counts.items() if value is not None}
        return (
            DiagnosisMetricObservation(values=values, playDefinition=self.playDefinition)
            if values
            else None
        )


class _Basis(DiagnosisModel):
    kind: Literal["interactions_per_play", "public_interactions"]
    play_definition: str


class _PeerMedian(DiagnosisModel):
    platform: Literal["douyin"]
    basis: _Basis
    content_form: DiagnosisId
    follower_tier: DiagnosisId | None
    age_band_end_days: Count | None
    oldest_published_at: AwareDatetime
    newest_published_at: AwareDatetime
    work_count: Count
    account_count: Count
    median: Annotated[float, Field(ge=0)]
    unavailable_reason: str | None

    def public(self) -> DiagnosisPeerBaseline:
        return DiagnosisPeerBaseline(
            median=self.median,
            sampleSize=self.work_count,
            accountCount=self.account_count,
            contentForm=self.content_form,
            followerTier=self.follower_tier,
            ageBandEndDays=self.age_band_end_days,
            oldestPublishedAt=self.oldest_published_at,
            newestPublishedAt=self.newest_published_at,
        )


class _DerivedMetric(DiagnosisModel):
    inputRefs: Annotated[list[DiagnosisEvidenceId], Field(min_length=2)]
    basis: _Basis
    baseline: _PeerMedian | None
    name: PeerMetricName | None = None
    value: int | float | None = None


class DiagnosisPeerEvidenceCheckpoint(DiagnosisModel):
    version: Literal[1]
    taskId: DiagnosisId
    reportId: DiagnosisId
    actorId: DiagnosisId
    walletOwnerId: DiagnosisId
    canonicalAccountId: DiagnosisId
    platform: Literal["douyin"]
    works: dict[DiagnosisEvidenceId, _PeerWork]
    rawObservations: dict[DiagnosisEvidenceId, _RawObservation]
    derivedMetrics: dict[DiagnosisEvidenceId, _DerivedMetric]
    frameBindings: dict[DiagnosisEvidenceId, DiagnosisPeerFrameBinding]
    actionReferenceRefs: list[DiagnosisEvidenceId]


def _identity(row: DiagnosisEvidence) -> WorkIdentity:
    return row.canonicalAccountId, row.canonicalVideoId


def _replace_evidence(
    row: DiagnosisEvidence,
    provenance: DiagnosisPeerEvidence,
    *,
    observation: DiagnosisMetricObservation | None = None,
    inputs: tuple[str, ...] = (),
) -> DiagnosisEvidence:
    if (
        (row.peerProvenance is not None and row.peerProvenance != provenance)
        or (row.observation is not None and row.observation != observation)
        or (row.inputRefs and set(row.inputRefs) != set(inputs))
    ):
        raise ValueError("公开同行证据与授权阶段的原始记录或依赖不一致")
    return row.model_copy(
        update={"peerProvenance": provenance, "observation": observation, "inputRefs": inputs}
    )


def _metric_value(raw: _RawObservation, basis: _Basis) -> int | float:
    likes, comments, favorites, shares = (raw.counts.get(name) for name in _INTERACTIONS)
    if likes is None or comments is None or favorites is None or shares is None:
        raise ValueError("同行指标缺少同次公开互动原值")
    interactions = likes + comments + favorites + shares
    if basis.kind == "public_interactions" and not basis.play_definition:
        return interactions
    plays = raw.counts.get("plays")
    if (
        basis.kind != "interactions_per_play"
        or not plays
        or raw.playDefinition != basis.play_definition
    ):
        raise ValueError("同行比率须使用同次授权播放分母")
    return interactions / plays


def _derived_proof(
    report_row: DiagnosisEvidence,
    metric: _DerivedMetric,
    stage: DiagnosisPeerEvidenceCheckpoint,
    evidence: dict[str, DiagnosisEvidence],
) -> tuple[DiagnosisPeerMetricProof, int | float]:
    observed: dict[WorkIdentity, int | float] = {}
    framed: dict[WorkIdentity, str] = {}
    inputs = set(metric.inputRefs)
    if len(inputs) != len(metric.inputRefs):
        raise ValueError("同行派生证据不能重复引用")
    for ref in inputs:
        entry = evidence.get(ref)
        if entry is None or entry.capturedAt != report_row.capturedAt:
            raise ValueError("同行派生指标须保留同次完整的原始来源证据")
        identity = _identity(entry)
        if ref in stage.rawObservations and identity not in observed:
            observed[identity] = _metric_value(stage.rawObservations[ref], metric.basis)
        elif ref in stage.frameBindings and identity not in framed:
            framed[identity] = stage.frameBindings[ref].sourceObservationRef
        else:
            raise ValueError("同行派生指标的来源不能重复或跨出授权组")
    own_identity = _identity(report_row)
    if (
        own_identity not in observed
        or observed.keys() != framed.keys()
        or set(framed.values()) != inputs.intersection(stage.rawObservations)
    ):
        raise ValueError("同行基准的每件作品须持有同次来源观测和已核验媒资")
    value = observed[own_identity]
    rate = metric.basis.kind == "interactions_per_play"
    group = metric.baseline
    name: PeerMetricName
    if group is None:
        if len(observed) != 1:
            raise ValueError("单作品同行指标只能引用该作品的观测和媒资")
        name = "interactionsPerPlay" if rate else "publicInteractions"
    else:
        by_account: dict[str, list[int | float]] = defaultdict(list)
        for (account, _), number in observed.items():
            by_account[account].append(number)
        center = median(median(values) for values in by_account.values())
        if (
            group.basis != metric.basis
            or group.platform != stage.platform
            or group.unavailable_reason is not None
            or not group.oldest_published_at <= group.newest_published_at <= report_row.capturedAt
            or group.work_count != len(observed)
            or group.account_count != len(by_account)
            or len(observed) < MIN_RELIABLE_SAMPLE
            or len(by_account) < 2
            or center <= 0
            or not math.isclose(center, group.median, rel_tol=1e-12)
        ):
            raise ValueError("同行相对指标不能用本次完整可比组重算")
        value /= center
        name = "relativePlayIndex" if rate else "relativeInteractionIndex"
    return DiagnosisPeerMetricProof(
        metric=name,
        basis=metric.basis.kind,
        playDefinition=metric.basis.play_definition or None,
        baseline=group.public() if group is not None else None,
    ), value


def bind_peer_evidence_publication(
    report: DiagnosisReportDocumentV2,
    *,
    checkpoint: object,
    task_id: str,
    report_id: str,
    actor_id: str | None,
    owner_id: str,
) -> DiagnosisReportDocumentV2:
    if not isinstance(checkpoint, dict) or type(checkpoint.get("version")) is not int:
        raise ValueError("同行证据缺少同次阶段的可信采集清单")
    stage = DiagnosisPeerEvidenceCheckpoint.model_validate(checkpoint)
    if (
        stage.taskId,
        stage.reportId,
        stage.actorId,
        stage.walletOwnerId,
        stage.canonicalAccountId,
        stage.platform,
    ) != (
        task_id,
        report_id,
        actor_id,
        owner_id,
        report.account.canonicalAccountId,
        report.account.platform,
    ):
        raise ValueError("同行证据清单与本次任务或授权主体不一致")

    evidence = {row.evidenceId: row for row in report.evidence}
    by_work: dict[WorkIdentity, DiagnosisReferenceWork] = {
        (work.canonicalAccountId, work.canonicalVideoId): work
        for work in report.modules.referenceWorks.data or []
    }
    roles: dict[str, PeerRole] = {}
    bindings: dict[str, DiagnosisEvidence] = {}
    published: set[WorkIdentity] = set()
    for ref, work_record in stage.works.items():
        source = evidence.get(ref)
        if source is None or (work := by_work.get(_identity(source))) is None:
            continue
        if _identity(source) in published or ref not in stage.rawObservations:
            raise ValueError("发布的同行作品须有唯一可信来源观测")
        published.add(_identity(source))
        work_refs = {
            ref for holder, _ in _reference_holders(work) for ref in holder.referenced_ids()
        }
        role_refs: tuple[tuple[PeerRole, list[str]], ...] = (
            ("frame", list(work_record.frameRefs.values())),
            ("cover", [work_record.coverRef] if work_record.coverRef else []),
        )
        for role, refs in role_refs:
            for image_ref in refs:
                frame = stage.frameBindings.get(image_ref)
                if frame is None or image_ref not in work_refs or frame.sourceObservationRef != ref:
                    raise ValueError("同行作品须保留同版已授权的原始帧")
                if roles.setdefault(image_ref, role) != role:
                    raise ValueError("同行图像不能声明多个不同的证据角色")
        roles[ref] = "raw_observation"
    if set(by_work) != published:
        raise ValueError("同行作品与实际阶段结果不一致")
    selected_actions = {
        ref for card in report.modules.actionCards.data or [] for ref in card.referenceEvidenceRefs
    }
    approved_actions = set(stage.actionReferenceRefs)
    if (
        not selected_actions.issubset(approved_actions)
        or len(approved_actions) != len(stage.actionReferenceRefs)
        or any(roles.get(ref) != "frame" for ref in approved_actions)
    ):
        raise ValueError("行动卡参考须引用同版实际同行作品帧")

    used_inputs = {ref for metric in stage.derivedMetrics.values() for ref in metric.inputRefs}
    for ref in used_inputs:
        if ref in stage.rawObservations:
            roles.setdefault(ref, "raw_observation")
        elif ref in stage.frameBindings:
            roles.setdefault(ref, "group_format")
        else:
            raise ValueError("同行指标引用无法对应阶段原值或已验证图像")
    for ref, role in roles.items():
        row = evidence.get(ref)
        if (
            row is None
            or row.canonicalAccountId == stage.canonicalAccountId
            or not row.canonicalVideoId
        ):
            raise ValueError("同行报告缺少实际授权的作品证据")
        if role == "raw_observation":
            if row.status != "available" or row.source == "media":
                raise ValueError("同行原值须来自可用的平台观测")
            raw = stage.rawObservations[ref]
            raw_scope = (
                raw.platform,
                raw.canonicalAccountId,
                raw.canonicalVideoId,
                raw.capturedAt,
                raw.source,
            )
            if any(item is not None for item in raw_scope) and raw_scope != (
                row.platform,
                *_identity(row),
                row.capturedAt,
                row.source,
            ):
                raise ValueError("同行公开原值与可信作品、作者、观测时点或来源不一致")
            bindings[ref] = _replace_evidence(
                row,
                DiagnosisPeerEvidence(role=role),
                observation=raw.public(),
            )
            continue
        frame = stage.frameBindings[ref]
        origin = evidence.get(frame.sourceObservationRef)
        if (
            row.source != "media"
            or row.status != "available"
            or frame.purpose != role
            or (row.platform, *_identity(row), row.capturedAt, row.timeMs)
            != (
                frame.platform,
                frame.canonicalAccountId,
                frame.canonicalVideoId,
                frame.capturedAt,
                frame.timeMs,
            )
            or frame.authorization.actorId != stage.actorId
            or (frame.pts is None and frame.timeMs is not None)
            or (
                frame.pts is not None
                and round(frame.pts.value * Fraction(frame.pts.timeBase) * 1000) != frame.timeMs
            )
            or ((role == "cover") != (frame.pts is None))
            or origin is None
            or (origin.capturedAt, _identity(origin)) != (row.capturedAt, _identity(row))
            or roles.get(frame.sourceObservationRef) != "raw_observation"
        ):
            raise ValueError("同行图像与可信原件、实际帧时点或授权身份不一致")
        bindings[ref] = _replace_evidence(
            row, DiagnosisPeerEvidence(role=role, hasSnapshotPng=True)
        )

    for ref, derived in stage.derivedMetrics.items():
        row = evidence.get(ref)
        if row is None or ref in bindings or row.canonicalAccountId == stage.canonicalAccountId:
            raise ValueError("报告缺少本次可信同行派生证据")
        proof, expected = _derived_proof(row, derived, stage, evidence)
        if (derived.name is not None or derived.value is not None) and (
            derived.name != proof.metric
            or derived.value is None
            or not math.isclose(derived.value, expected, rel_tol=1e-12)
        ):
            raise ValueError("同行阶段的派生结果不能从原始观测重算")
        consumer = by_work.get(_identity(row))
        metric = consumer.metrics.get(proof.metric) if consumer is not None else None
        if (
            metric is None
            or metric.status != "measured"
            or metric.value is None
            or not math.isclose(metric.value, expected, rel_tol=1e-12)
            or metric.evidenceRefs != [ref]
            or proof.metric not in row.coveredFields
        ):
            raise ValueError("同行指标的可读实测值和引用与独立观测不一致")
        bindings[ref] = _replace_evidence(
            row,
            DiagnosisPeerEvidence(role="derived_metric", metric=proof),
            inputs=tuple(derived.inputRefs),
        )

    for work in by_work.values():
        for name, metric in work.metrics.items():
            if metric.status != "measured":
                continue
            for ref in metric.evidenceRefs:
                row = bindings.get(ref)
                if row is None or row.peerProvenance is None:
                    raise ValueError("同行作品实测值缺少本次可追溯的来源")
                if row.peerProvenance.metric is not None:
                    if row.peerProvenance.metric.metric != name:
                        raise ValueError("同行派生证据不能为其他指标提供依据")
                elif (
                    row.observation is None
                    or row.observation.values.get(cast(MetricField, name)) != metric.value
                ):
                    raise ValueError("同行作品实测值缺少本次可追溯的来源")
    if any(
        row.evidenceId not in bindings
        and (
            row.peerProvenance
            or (
                row.canonicalAccountId != stage.canonicalAccountId
                and (row.observation or row.inputRefs)
            )
        )
        for row in evidence.values()
    ):
        raise ValueError("报告包含未通过本次同行阶段校验的证据")

    enriched = report.model_copy(
        update={"evidence": [bindings.get(ref, row) for ref, row in evidence.items()]}
    )
    return validate_report_document(enriched.model_dump(mode="json"))
