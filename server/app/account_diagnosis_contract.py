"""账号诊断 V2 报告、可验证结论与证据协议。"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Annotated, Any, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.account_diagnosis_scoring import (
    DataLevel,
    DiagnosisSnapshot,
    DimensionScore,
    Rating,
    RiskWarning,
    diagnose,
    report_to_dict,
)

DiagnosisId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
DiagnosisEvidenceId = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$")
]
NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Count = Annotated[int, Field(ge=0, strict=True)]


class DiagnosisModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class DiagnosisEvidence(DiagnosisModel):
    model_config = ConfigDict(frozen=True)

    evidenceId: DiagnosisEvidenceId
    platform: Literal["douyin"]
    canonicalAccountId: DiagnosisId
    canonicalVideoId: DiagnosisId | None = None
    source: Literal["public", "authorized", "media"]
    capturedAt: AwareDatetime
    timeMs: Count | None = None
    endTimeMs: Count | None = None
    coveredFields: tuple[DiagnosisId, ...] = ()
    status: Literal["available", "partial", "unavailable"] = "available"

    @model_validator(mode="after")
    def validate_timestamp_source(self) -> Self:
        if self.timeMs is not None and (self.source != "media" or self.canonicalVideoId is None):
            raise ValueError("时间戳必须归属已标识的视频证据")
        if self.endTimeMs is not None and (self.timeMs is None or self.endTimeMs < self.timeMs):
            raise ValueError("证据结束时间不能早于开始时间")
        return self


class DiagnosisEvidenceRefs(DiagnosisModel):
    evidenceRefs: list[DiagnosisEvidenceId] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_unique_refs(self) -> Self:
        refs = self.referenced_ids()
        if len(set(refs)) != len(refs):
            raise ValueError("同一对象的证据引用不能重复")
        return self

    def referenced_ids(self) -> list[str]:
        return self.evidenceRefs


class DiagnosisFinding(DiagnosisEvidenceRefs):
    text: NonEmptyText
    kind: Literal["confirmed", "observed", "inferred", "unknown"]
    confidence: Literal["low", "medium", "high"] | None = None

    @model_validator(mode="after")
    def validate_observation(self) -> Self:
        if self.kind in ("confirmed", "observed", "inferred") and not self.evidenceRefs:
            raise ValueError("事实观察必须提供证据，已确认信息和推断也需要依据")
        return self


class DiagnosisReportV2(DiagnosisModel):
    schemaVersion: Literal[2] = 2
    dataLevel: DataLevel
    completeness: Literal["complete", "partial", "basic_only"]
    missingReasons: list[NonEmptyText] = Field(default_factory=list)
    findings: list[DiagnosisFinding] = Field(default_factory=list)
    evidence: list[DiagnosisEvidence] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_evidence_refs(self) -> Self:
        if self.completeness != "complete" and not self.missingReasons:
            raise ValueError("未完整交付须说明缺项")
        evidence = {entry.evidenceId: entry for entry in self.evidence}
        if len(evidence) != len(self.evidence):
            raise ValueError("同一报告内证据编号不能重复")
        for holder, subject in _reference_holders(self):
            for ref in holder.referenced_ids():
                entry = evidence.get(ref)
                if entry is None:
                    raise ValueError("结论只能引用本报告内的证据")
                if entry.status == "unavailable":
                    raise ValueError("结论不能引用不可用的证据")
                if subject is not None:
                    if subject.canonicalAccountId != entry.canonicalAccountId or (
                        subject.canonicalVideoId is not None
                        and subject.canonicalVideoId != entry.canonicalVideoId
                    ):
                        raise ValueError("证据与引用的账号或作品不一致")
                if (
                    isinstance(holder, DiagnosisMetric)
                    and holder.status == "measured"
                    and entry.source != holder.metricSource
                ):
                    raise ValueError("实测指标与证据来源不一致")
        return self


DiagnosisStage = Literal[
    "snapshot", "own_analysis", "benchmark", "reference_analysis", "synthesis", "action_plan"
]


class DiagnosisAccountIdentity(DiagnosisModel):
    platform: Literal["douyin"] = "douyin"
    canonicalAccountId: DiagnosisId
    collectedAt: AwareDatetime
    nickname: str | None = None


class DiagnosisCoverage(DiagnosisModel):
    ownTarget: Count
    ownAnalyzed: Count
    benchmarkTarget: Count
    benchmarkFound: Count
    referenceTarget: Count
    referenceAnalyzed: Count

    @model_validator(mode="after")
    def validate_counts(self) -> Self:
        if (
            self.ownAnalyzed > self.ownTarget
            or self.benchmarkFound > self.benchmarkTarget
            or self.referenceAnalyzed > self.referenceTarget
        ):
            raise ValueError("已处理样本数不能超过目标数")
        return self


class DiagnosisLegacyScore(DiagnosisModel):
    rubricVersion: Literal["v1"] = "v1"
    score: Annotated[int, Field(ge=0, le=100)]
    tier: str
    tier_label: str
    rating: Rating
    sample_size: Count
    low_confidence: bool
    data_level: DataLevel
    metrics: dict[str, int | float | None]
    risks: list[RiskWarning]
    dimensions: Annotated[list[DimensionScore], Field(min_length=6, max_length=6)]


class DiagnosisSubject(DiagnosisEvidenceRefs):
    canonicalAccountId: DiagnosisId
    canonicalVideoId: DiagnosisId | None = None
    evidenceRefs: Annotated[list[DiagnosisEvidenceId], Field(min_length=1)]


class DiagnosisMetric(DiagnosisEvidenceRefs):
    value: int | float | None
    status: Literal["measured", "unknown", "not_applicable"]
    metricSource: Literal["public", "authorized"] | None = None
    missingReason: NonEmptyText | None = None

    @model_validator(mode="after")
    def validate_measurement(self) -> Self:
        if self.status == "measured":
            if self.value is None or self.metricSource is None or not self.evidenceRefs:
                raise ValueError("实测指标必须提供值、数据来源及证据")
        elif self.value is not None or self.metricSource is not None or not self.missingReason:
            raise ValueError("未知或不适用的指标须说明原因，指标值和来源留空")
        return self


class DiagnosisFunnel(DiagnosisModel):
    impressions: DiagnosisMetric
    clicks: DiagnosisMetric
    openingRetention: DiagnosisMetric
    completion: DiagnosisMetric
    interaction: DiagnosisMetric
    inquiries: DiagnosisMetric


class DiagnosisProfile(DiagnosisModel):
    business: DiagnosisFinding
    persona: DiagnosisFinding
    audience: DiagnosisFinding
    serviceArea: DiagnosisFinding
    positioning: DiagnosisFinding
    homepageSuggestion: DiagnosisFinding | None = None


class DiagnosisContentMixRow(DiagnosisEvidenceRefs):
    label: NonEmptyText
    dimension: Literal["topic", "format"]
    sampleSize: Count
    suggestedShare: Annotated[float, Field(ge=0, le=1)] | None = None
    rationale: DiagnosisFinding | None = None


class DiagnosisWork(DiagnosisSubject):
    canonicalVideoId: DiagnosisId
    title: str | None = None
    findings: list[DiagnosisFinding] = Field(default_factory=list)
    metrics: dict[DiagnosisId, DiagnosisMetric] = Field(default_factory=dict)


class DiagnosisOwnComparison(DiagnosisModel):
    high: list[DiagnosisWork]
    low: list[DiagnosisWork]


class DiagnosisBenchmarkAccount(DiagnosisSubject):
    nickname: str | None = None
    followerCount: Count | None = None
    matchReason: DiagnosisFinding


class DiagnosisReferenceWork(DiagnosisWork):
    hooks: list[DiagnosisFinding] = Field(default_factory=list)
    structure: list[DiagnosisFinding] = Field(default_factory=list)
    adaptable: list[DiagnosisFinding] = Field(default_factory=list)
    avoid: list[DiagnosisFinding] = Field(default_factory=list)


class DiagnosisContentEvaluation(DiagnosisEvidenceRefs):
    dimension: DiagnosisId
    sampleSize: Count
    status: Literal["qualitative", "rated", "unknown", "not_applicable"]
    score: Annotated[int, Field(strict=True, ge=0, le=4)] | None = None
    explanation: DiagnosisFinding

    @model_validator(mode="after")
    def validate_evaluation(self) -> Self:
        if (self.status == "rated") != (self.score is not None):
            raise ValueError("仅已标定的内容评价可输出分数")
        if self.status in ("rated", "qualitative") and (
            not self.evidenceRefs or not self.sampleSize
        ):
            raise ValueError("内容评价需要样本及证据")
        return self


class DiagnosisCommentInsight(DiagnosisEvidenceRefs):
    theme: NonEmptyText
    sampleSize: Count
    intent: str | None = None
    suggestedTopic: str | None = None


class DiagnosisActionCard(DiagnosisEvidenceRefs):
    actionId: DiagnosisId
    priority: Literal["P0", "P1", "P2"]
    problem: DiagnosisFinding
    possibleCause: DiagnosisFinding | None = None
    steps: list[NonEmptyText]
    before: str | None = None
    after: str | None = None
    acceptance: NonEmptyText
    referenceEvidenceRefs: list[DiagnosisEvidenceId] = Field(default_factory=list)

    def referenced_ids(self) -> list[str]:
        return [*self.evidenceRefs, *self.referenceEvidenceRefs]


class DiagnosisTopic(DiagnosisEvidenceRefs):
    topicId: DiagnosisId
    actionIds: list[DiagnosisId]
    titleCandidates: Annotated[list[NonEmptyText], Field(min_length=3, max_length=3)]
    opening: NonEmptyText
    format: NonEmptyText
    durationSeconds: Count | None = None
    materials: list[NonEmptyText]
    rationale: DiagnosisFinding


class DiagnosisCalendarDay(DiagnosisModel):
    day: Annotated[int, Field(ge=1, le=14, strict=True)]
    tasks: list[NonEmptyText]
    topicIds: list[DiagnosisId] = Field(default_factory=list)
    experiment: str | None = None


class DiagnosisReview(DiagnosisModel):
    score: Count | None
    recordedAt: AwareDatetime
    findings: list[DiagnosisFinding] = Field(default_factory=list)


class DiagnosisPlan(DiagnosisModel):
    calendar: list[DiagnosisCalendarDay]
    priorReview: list[DiagnosisReview]


class DiagnosisHealth(DiagnosisModel):
    developmentStage: DiagnosisFinding | None = None
    coreIssues: list[DiagnosisFinding] = Field(default_factory=list, max_length=3)


class DiagnosisModule[T](DiagnosisEvidenceRefs):
    status: Literal["available", "partial", "unavailable", "not_applicable"]
    missingReasons: list[NonEmptyText] = Field(default_factory=list)
    data: T | None = None

    @model_validator(mode="after")
    def validate_availability(self) -> Self:
        if self.status != "available" and not self.missingReasons:
            raise ValueError("模块未完整交付须说明缺项")
        if (self.status in ("available", "partial")) != (self.data is not None):
            raise ValueError("模块状态与数据可用性不一致")
        if self.status == "available" and self.missingReasons:
            raise ValueError("可用模块不能同时标为缺项")
        return self


class DiagnosisModules(DiagnosisModel):
    # 顺序对应 R01–R12；两周计划和历史复盘共用 R12，前端分别展示。
    health: DiagnosisModule[DiagnosisHealth]
    profile: DiagnosisModule[DiagnosisProfile]
    funnel: DiagnosisModule[DiagnosisFunnel]
    contentMix: DiagnosisModule[list[DiagnosisContentMixRow]]
    ownComparison: DiagnosisModule[DiagnosisOwnComparison]
    benchmarkAccounts: DiagnosisModule[list[DiagnosisBenchmarkAccount]]
    referenceWorks: DiagnosisModule[list[DiagnosisReferenceWork]]
    contentEvaluation: DiagnosisModule[list[DiagnosisContentEvaluation]]
    commentInsights: DiagnosisModule[list[DiagnosisCommentInsight]]
    actionCards: DiagnosisModule[list[DiagnosisActionCard]]
    topics: DiagnosisModule[list[DiagnosisTopic]]
    plan: DiagnosisModule[DiagnosisPlan]


def _reference_holders(
    value: object, subject: DiagnosisSubject | None = None
) -> Iterator[tuple[DiagnosisEvidenceRefs, DiagnosisSubject | None]]:
    if isinstance(value, DiagnosisSubject):
        subject = value
    if isinstance(value, DiagnosisEvidenceRefs):
        yield value, subject
    if isinstance(value, BaseModel):
        for _, child in value:
            yield from _reference_holders(child, subject)
    elif isinstance(value, list):
        for child in value:
            yield from _reference_holders(child, subject)
    elif isinstance(value, dict):
        for child in value.values():
            yield from _reference_holders(child, subject)


class DiagnosisReportDocumentV2(DiagnosisReportV2):
    account: DiagnosisAccountIdentity
    analysisStage: DiagnosisStage
    coverage: DiagnosisCoverage
    configVersion: DiagnosisId
    contentRubricVersion: DiagnosisId | None = None
    legacyScore: DiagnosisLegacyScore
    modules: DiagnosisModules

    @model_validator(mode="after")
    def validate_document(self) -> Self:
        if self.legacyScore.data_level != self.dataLevel:
            raise ValueError("基础评分的数据等级与报告不一致")
        comparison = self.modules.ownComparison.data
        if comparison is not None:
            works = [*comparison.high, *comparison.low]
            if any(work.canonicalAccountId != self.account.canonicalAccountId for work in works):
                raise ValueError("自身对比作品必须来自诊断账号")
            if len({work.canonicalVideoId for work in works}) != len(works):
                raise ValueError("自身对比作品不能重复")
        if self.modules.contentEvaluation.data and self.contentRubricVersion is None:
            raise ValueError("内容评价须记录评分量表版本")
        if self.completeness == "complete" and not all(
            module.status == "available"
            for module in (
                self.modules.health,
                self.modules.ownComparison,
                self.modules.benchmarkAccounts,
                self.modules.referenceWorks,
                self.modules.actionCards,
            )
        ):
            raise ValueError("核心模块缺项时只能交付部分或基础报告")
        return self


@dataclass(frozen=True)
class DiagnosisEvidenceGrant:
    """由服务端采集层发放的证据归属；不从分析结果或公开请求反序列化。"""

    report_id: str
    task_id: str
    owner_id: str
    target_account_id: str
    evidence: DiagnosisEvidence


def serialize_report_snapshot(
    report: DiagnosisReportDocumentV2,
    *,
    report_id: str,
    task_id: str,
    owner_id: str,
    canonical_account_id: str,
    config_version: str,
    grants: Sequence[DiagnosisEvidenceGrant],
) -> dict[str, Any]:
    """入库前核对已选证据和可信采集记录，含跨账号对标证据的授权。"""
    checked = DiagnosisReportDocumentV2.model_validate_json(report.model_dump_json())
    if checked.account.canonicalAccountId != canonical_account_id:
        raise ValueError("报告账号与已解析的诊断账号不一致")
    if checked.configVersion != config_version:
        raise ValueError("报告配置版本与诊断任务不一致")
    allowed: dict[str, DiagnosisEvidence] = {}
    for grant in grants:
        if (grant.report_id, grant.task_id, grant.owner_id, grant.target_account_id) != (
            report_id,
            task_id,
            owner_id,
            canonical_account_id,
        ):
            continue
        evidence_id = grant.evidence.evidenceId
        if evidence_id in allowed and grant.evidence != allowed[evidence_id]:
            raise ValueError("同一证据编号存在不同采集记录")
        allowed[evidence_id] = grant.evidence
    for evidence in checked.evidence:
        if evidence != allowed.get(evidence.evidenceId):
            raise ValueError("证据不是本报告的授权采集记录")
    return checked.model_dump(mode="json")


def prepare_report_snapshot(
    report: DiagnosisReportDocumentV2, grants: Sequence[DiagnosisEvidenceGrant]
) -> partial[dict[str, Any]]:
    """把可信证据交给持久化入口，由该入口提供锁定任务的身份和配置。"""
    return partial(serialize_report_snapshot, report, grants=tuple(grants))


def build_basic_report(
    snapshot: DiagnosisSnapshot,
    *,
    canonical_account_id: str,
    config_version: str,
    evidence: Sequence[DiagnosisEvidence],
) -> DiagnosisReportDocumentV2:
    """基于已采集快照计算原六维分，并明确深度分析及未采集环节的缺项。"""
    if snapshot.platform != "douyin":
        raise ValueError("目前仅支持抖音账号诊断")
    score = diagnose(snapshot)
    own_refs = [
        entry.evidenceId
        for entry in evidence
        if entry.canonicalAccountId == canonical_account_id and entry.status != "unavailable"
    ]
    awaiting_analysis = {"status": "unavailable", "missingReasons": ["尚未完成深度分析。"]}
    unknown_metric = {"status": "unknown", "value": None, "missingReason": "尚无同口径的实测数据。"}
    return DiagnosisReportDocumentV2.model_validate(
        {
            "schemaVersion": 2,
            "account": {
                "canonicalAccountId": canonical_account_id,
                "collectedAt": snapshot.collected_at,
                "nickname": snapshot.account.nickname,
            },
            "analysisStage": "snapshot",
            "configVersion": config_version,
            "dataLevel": score.data_level,
            "legacyScore": report_to_dict(score),
            "completeness": "basic_only",
            "missingReasons": ["ACCOUNT_DIAGNOSIS_DEEP_ANALYSIS_UNAVAILABLE"],
            "coverage": {
                "ownTarget": 6,
                "ownAnalyzed": 0,
                "benchmarkTarget": 5,
                "benchmarkFound": 0,
                "referenceTarget": 6,
                "referenceAnalyzed": 0,
            },
            "modules": {
                **dict.fromkeys(DiagnosisModules.model_fields, awaiting_analysis),
                "health": {
                    "status": "partial",
                    "evidenceRefs": own_refs,
                    "missingReasons": ["核心问题和发展阶段待分析。"],
                    "data": {},
                },
                "funnel": {
                    "status": "partial",
                    "missingReasons": ["缺少分环节的实测数据。"],
                    "data": dict.fromkeys(DiagnosisFunnel.model_fields, unknown_metric),
                },
                "commentInsights": {
                    "status": "unavailable",
                    "missingReasons": ["评论分析尚未开放。"],
                },
            },
            "evidence": list(evidence),
        }
    )
