"""账号诊断 V2 报告、可验证结论与证据协议。"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal, Self, cast, final

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.account_diagnosis_metric_provenance import OwnPerformanceProvenance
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
MetricField = Literal["likes", "comments", "favorites", "shares", "plays"]
_OWN_RAW_METRICS: tuple[MetricField, ...] = ("likes", "comments", "favorites", "shares", "plays")
_OWN_DERIVED_METRICS = ("selectionMetric", "relativeIndex")


class DiagnosisModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class DiagnosisMetricObservation(DiagnosisModel):
    values: Annotated[dict[MetricField, Count], Field(min_length=1)]
    playDefinition: DiagnosisId | None = None

    @model_validator(mode="after")
    def validate_play_definition(self) -> Self:
        if ("plays" in self.values) != (self.playDefinition is not None):
            raise ValueError("播放值须携带同次观测的分母定义")
        return self


class DiagnosisPeerBaseline(DiagnosisModel):
    median: Annotated[float, Field(ge=0)]
    sampleSize: Count
    accountCount: Count
    contentForm: DiagnosisId
    followerTier: DiagnosisId | None
    ageBandEndDays: Count | None
    oldestPublishedAt: AwareDatetime
    newestPublishedAt: AwareDatetime


PeerMetricName = Literal[
    "publicInteractions", "interactionsPerPlay", "relativeInteractionIndex", "relativePlayIndex"
]


class DiagnosisPeerMetricProof(DiagnosisModel):
    ruleVersion: Literal["relative-performance-v2"] = "relative-performance-v2"
    metric: PeerMetricName
    basis: Literal["public_interactions", "interactions_per_play"]
    playDefinition: DiagnosisId | None
    baseline: DiagnosisPeerBaseline | None


class DiagnosisPeerEvidence(DiagnosisModel):
    version: Literal[1] = 1
    role: Literal["frame", "cover", "group_format", "raw_observation", "derived_metric"]
    hasSnapshotPng: bool = Field(
        default=False, description="当前快照有 PNG 绑定，读取时仍须通过实时授权及完整性校验。"
    )
    metric: DiagnosisPeerMetricProof | None = None

    @model_validator(mode="after")
    def validate_png_role(self) -> Self:
        if self.hasSnapshotPng and self.role not in ("frame", "cover", "group_format"):
            raise ValueError("只有已绑定的同行图像证据可提供 PNG")
        if (self.metric is not None) != (self.role == "derived_metric"):
            raise ValueError("同行派生证据须提供同口径计算依据")
        return self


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
    observation: DiagnosisMetricObservation | None = None
    inputRefs: tuple[DiagnosisEvidenceId, ...] = ()
    peerProvenance: DiagnosisPeerEvidence | None = None

    @model_validator(mode="after")
    def validate_timestamp_source(self) -> Self:
        if self.timeMs is not None and (self.source != "media" or self.canonicalVideoId is None):
            raise ValueError("时间戳必须归属已标识的视频证据")
        if self.endTimeMs is not None and (self.timeMs is None or self.endTimeMs < self.timeMs):
            raise ValueError("证据结束时间不能早于开始时间")
        if self.observation is not None or self.inputRefs:
            if (
                self.source == "media"
                or self.canonicalVideoId is None
                or self.status != "available"
            ):
                raise ValueError("实测指标证据须归属可用的作品观测")
        if self.observation is not None and (
            self.inputRefs
            or not set(self.observation.values).issubset(self.coveredFields)
            or (
                self.observation.playDefinition is not None
                and "playDefinition" not in self.coveredFields
            )
        ):
            raise ValueError("原始指标值和分母定义须来自本证据的覆盖字段")
        if len(set(self.inputRefs)) != len(self.inputRefs) or self.evidenceId in self.inputRefs:
            raise ValueError("派生指标不能重复引用或引用自身")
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
_STAGE_ORDER: tuple[DiagnosisStage, ...] = (
    "snapshot",
    "own_analysis",
    "benchmark",
    "reference_analysis",
    "synthesis",
    "action_plan",
)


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


class DiagnosisPerformanceGroup(DiagnosisModel):
    ruleVersion: DiagnosisId
    basis: Literal["public_interactions", "interactions_per_play"]
    playDefinition: DiagnosisId | None = None
    windowDays: Literal[30, 90]
    sampleSize: Count
    accountCount: Count
    median: Annotated[float, Field(ge=0)]
    missingReason: NonEmptyText | None = None

    @model_validator(mode="after")
    def validate_basis(self) -> Self:
        if (self.basis == "interactions_per_play") != (self.playDefinition is not None):
            raise ValueError("播放口径必须包含明确分母定义")
        return self


class DiagnosisOwnSelection(DiagnosisPerformanceGroup, DiagnosisEvidenceRefs):
    selectedHigh: list[DiagnosisId]
    selectedLow: list[DiagnosisId]
    limitation: NonEmptyText | None = None

    @model_validator(mode="after")
    def validate_selection(self) -> Self:
        selected = [*self.selectedHigh, *self.selectedLow]
        if len(set(selected)) != len(selected) or len(selected) > self.sampleSize:
            raise ValueError("高低样本必须互异且属于实际可比组")
        return self


class DiagnosisOwnComparison(DiagnosisModel):
    high: list[DiagnosisWork]
    low: list[DiagnosisWork]
    selection: DiagnosisOwnSelection | None = None

    @model_validator(mode="after")
    def validate_selected_works(self) -> Self:
        if self.selection is not None and (
            {work.canonicalVideoId for work in self.high} - set(self.selection.selectedHigh)
            or {work.canonicalVideoId for work in self.low} - set(self.selection.selectedLow)
        ):
            raise ValueError("已分析作品必须属于实际选样结果")
        return self


class DiagnosisBenchmarkAccount(DiagnosisSubject):
    nickname: str | None = None
    followerCount: Count | None = None
    matchReason: DiagnosisFinding


class DiagnosisReferenceWork(DiagnosisWork):
    performance: DiagnosisPerformanceGroup | None = None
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
    ownPerformanceProvenance: OwnPerformanceProvenance | None = Field(
        default=None, description="自身实测指标的重算依据。历史或无充分依据的报告为 null。"
    )

    @model_validator(mode="after")
    def validate_document(self) -> Self:
        if self.legacyScore.data_level != self.dataLevel:
            raise ValueError("基础评分的数据等级与报告不一致")
        comparison = self.modules.ownComparison.data
        works = [*comparison.high, *comparison.low] if comparison is not None else []
        peers = self.modules.benchmarkAccounts.data or []
        references = self.modules.referenceWorks.data or []
        cards = self.modules.actionCards.data or []
        if any(work.canonicalAccountId != self.account.canonicalAccountId for work in works):
            raise ValueError("自身对比作品必须来自诊断账号")
        if len({work.canonicalVideoId for work in works}) != len(works):
            raise ValueError("自身对比作品不能重复")
        peer_accounts = {peer.canonicalAccountId for peer in peers}
        if len(peer_accounts) != len(peers) or self.account.canonicalAccountId in peer_accounts:
            raise ValueError("同行对标账号必须去重并排除诊断账号")
        if len({work.canonicalVideoId for work in references}) != len(references):
            raise ValueError("同行参考作品不能重复")
        if self.account.canonicalAccountId in {work.canonicalAccountId for work in references}:
            raise ValueError("同行参考作品不能来自诊断账号")
        if len({card.actionId for card in cards}) != len(cards):
            raise ValueError("行动卡不能重复")
        if (
            self.coverage.ownAnalyzed,
            self.coverage.benchmarkFound,
            self.coverage.referenceAnalyzed,
        ) != (len(works), len(peers), len(references)) or len(works) > self.legacyScore.sample_size:
            raise ValueError("报告覆盖数量与实际有效样本不一致")
        if self.modules.contentEvaluation.data and self.contentRubricVersion is None:
            raise ValueError("内容评价须记录评分量表版本")
        if self.modules.health.data is None:
            raise ValueError("基础报告须提供健康诊断")
        if self.completeness == "basic_only" and (
            self.analysisStage != "snapshot" or works or peers or references or cards
        ):
            raise ValueError("基础报告不能声明已交付深度分析")
        if self.completeness == "complete":
            self._validate_complete(works, peers, references, cards)
        return self

    def _validate_complete(
        self,
        works: list[DiagnosisWork],
        peers: list[DiagnosisBenchmarkAccount],
        references: list[DiagnosisReferenceWork],
        cards: list[DiagnosisActionCard],
    ) -> None:
        if self.analysisStage != "action_plan" or not all(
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
        comparison = self.modules.ownComparison.data
        if not (
            comparison and comparison.high and comparison.low and peers and references and cards
        ):
            raise ValueError("完整报告须提供自身高低对比、同行对标、参考拆解和行动卡")
        coverage = self.coverage
        if (coverage.ownTarget, coverage.benchmarkTarget, coverage.referenceTarget) != (
            len(works),
            len(peers),
            len(references),
        ):
            raise ValueError("完整报告的核心样本须达到采样目标")
        evidence = {entry.evidenceId: entry for entry in self.evidence}
        if not any(
            evidence[ref].canonicalAccountId == self.account.canonicalAccountId
            for ref in self.modules.health.evidenceRefs
        ):
            raise ValueError("完整报告的基础诊断须有本账号证据")

        def has_media_findings(findings: Sequence[DiagnosisFinding]) -> bool:
            return any(
                evidence[ref].source == "media" and evidence[ref].timeMs is not None
                for finding in findings
                if finding.kind == "observed"
                for ref in finding.evidenceRefs
            )

        if any(not has_media_findings(work.findings) for work in works):
            raise ValueError("自身分析须包含绑定作品时间戳的事实观察")
        if any(peer.matchReason.kind == "unknown" for peer in peers):
            raise ValueError("完整报告须说明有效的同行匹配依据")
        peer_accounts = {peer.canonicalAccountId for peer in peers}
        ref_ids: set[str] = set()
        for work in references:
            if work.canonicalAccountId not in peer_accounts or not has_media_findings(
                [*work.findings, *work.hooks, *work.structure]
            ):
                raise ValueError("同行参考须来自已对标账号，并有绑定作品时间戳的拆解")
            for holder, _ in _reference_holders(work):
                ref_ids.update(holder.referenced_ids())
        for card in cards:
            if (
                card.problem.kind not in ("observed", "confirmed")
                or not any(
                    evidence[ref].canonicalAccountId == self.account.canonicalAccountId
                    for ref in card.problem.evidenceRefs
                )
                or not card.steps
                or not (card.before and card.before.strip() and card.after and card.after.strip())
            ):
                raise ValueError("行动卡须有本账号问题证据、步骤和前后示例")
            if (card.priority == "P0" and not card.referenceEvidenceRefs) or (
                set(card.referenceEvidenceRefs) - ref_ids
            ):
                raise ValueError("行动卡参考须引用已验证的同行参考作品")


def validate_report_document(raw: object) -> DiagnosisReportDocumentV2:
    """GET 和写入边界使用同一个显式版本的报告契约。"""
    if not isinstance(raw, dict) or type(raw.get("schemaVersion")) is not int:
        raise ValueError("报告版本不可用")
    return DiagnosisReportDocumentV2.model_validate(raw)


def validate_report_delivery(
    report: DiagnosisReportDocumentV2,
    *,
    phases: Mapping[str, tuple[str, int, int | None]],
) -> None:
    """在锁定任务时将可读报告的有效内容与同一次写入的进度对齐。"""
    status, processed, _ = phases.get("snapshot", ("pending", 0, None))
    if status != "succeeded" or processed != report.legacyScore.sample_size:
        raise ValueError("基础报告样本数与采集阶段不一致")
    reported_index = _STAGE_ORDER.index(report.analysisStage)
    if phases.get(report.analysisStage, ("pending", 0, None))[0] in {"pending", "skipped"}:
        raise ValueError("报告分析阶段与任务实际进度不一致")
    coverage = report.coverage
    counts: tuple[tuple[DiagnosisStage, int, int | None], ...] = (
        ("own_analysis", coverage.ownAnalyzed, coverage.ownTarget),
        ("benchmark", coverage.benchmarkFound, coverage.benchmarkTarget),
        ("reference_analysis", coverage.referenceAnalyzed, coverage.referenceTarget),
        ("action_plan", len(report.modules.actionCards.data or []), None),
    )
    for name, count, goal in counts:
        phase_status, actual, target = phases.get(name, ("pending", 0, None))
        if count and (
            phase_status in {"pending", "skipped"}
            or _STAGE_ORDER.index(name) > reported_index
            or count > actual
        ):
            raise ValueError("报告有效内容与任务实际进度不一致")
        if report.completeness == "complete" and (
            phase_status != "succeeded"
            or count != actual
            or count != target
            or (goal is not None and goal != target)
        ):
            raise ValueError("完整报告有效样本与任务阶段目标不一致")


@dataclass(frozen=True)
class DiagnosisEvidenceGrant:
    """由服务端采集层发放的证据归属；不从分析结果或公开请求反序列化。"""

    report_id: str
    task_id: str
    owner_id: str
    target_account_id: str
    evidence: DiagnosisEvidence


_SHA256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class DiagnosisOwnMediaScope(DiagnosisModel):
    task_id: DiagnosisId
    report_id: DiagnosisId
    actor_id: DiagnosisId
    owner_id: DiagnosisId
    target_account_id: DiagnosisId
    config_version: DiagnosisId
    captured_at: AwareDatetime


class DiagnosisFrameTextProof(DiagnosisModel):
    originalSha256: _SHA256
    frameSha256: _SHA256
    sourceRecordRef: DiagnosisEvidenceId
    frame: DiagnosisEvidence
    textEvidence: DiagnosisEvidence
    finding: DiagnosisFinding


class DiagnosisPendingSpeechProof(DiagnosisModel):
    placement: Literal["top", "work"]
    originalSha256: _SHA256
    transcript: DiagnosisEvidence
    audio: DiagnosisEvidence
    finding: DiagnosisFinding


class DiagnosisOwnMediaCheckpoint(DiagnosisModel):
    """独立媒体阶段的原件版本、证据和观察；只用于锁内发布。"""

    version: Annotated[int, Field(strict=True, ge=1, le=1)]
    scope: DiagnosisOwnMediaScope
    frameText: list[DiagnosisFrameTextProof]
    pendingSpeech: list[DiagnosisPendingSpeechProof]


type _OwnFindingKey = tuple[str | None, str, str, str | None, tuple[str, ...]]


def _own_finding_key(video: str | None, finding: DiagnosisFinding) -> _OwnFindingKey:
    return (
        video,
        finding.text,
        finding.kind,
        finding.confidence,
        tuple(sorted(finding.evidenceRefs)),
    )


def _validate_own_media_publication(
    report: DiagnosisReportDocumentV2,
    checkpoint: object | None,
    *,
    report_id: str,
    task_id: str,
    owner_id: str,
    actor_id: str | None,
) -> None:
    account = report.account
    evidence = {row.evidenceId: row for row in report.evidence}
    frame_text_ids = {
        row.evidenceId
        for row in evidence.values()
        if row.canonicalAccountId == account.canonicalAccountId and "frameText" in row.coveredFields
    }
    transcript_ids = {
        row.evidenceId
        for row in evidence.values()
        if row.canonicalAccountId == account.canonicalAccountId
        and "transcript" in row.coveredFields
    }
    comparison = report.modules.ownComparison.data
    published: list[tuple[str | None, DiagnosisFinding]] = [
        (None, finding) for finding in report.findings
    ]
    if comparison is not None:
        published.extend(
            (work.canonicalVideoId, finding)
            for work in (*comparison.high, *comparison.low)
            for finding in work.findings
        )
    frame_findings = Counter(
        _own_finding_key(video, finding)
        for video, finding in published
        if finding.text.startswith("画面文字：")
        or frame_text_ids.intersection(finding.evidenceRefs)
    )
    pending_findings = Counter(
        _own_finding_key(video, finding)
        for video, finding in published
        if finding.text.startswith("口播声称（内容待核）")
        or transcript_ids.intersection(finding.evidenceRefs)
    )
    if checkpoint is None and not (frame_text_ids or frame_findings or pending_findings):
        return
    if not isinstance(checkpoint, dict):
        raise ValueError("自身媒体文字和待核口播缺少已提交的独立阶段依据")
    stage = DiagnosisOwnMediaCheckpoint.model_validate(checkpoint)
    scope = stage.scope
    if (
        scope.report_id,
        scope.task_id,
        scope.owner_id,
        scope.actor_id,
        scope.target_account_id,
        scope.config_version,
        scope.captured_at,
    ) != (
        report_id,
        task_id,
        owner_id,
        actor_id,
        account.canonicalAccountId,
        report.configVersion,
        account.collectedAt,
    ):
        raise ValueError("自身媒体证明与锁定任务或授权主体不一致")

    def verify_pair(first: DiagnosisEvidence, second: DiagnosisEvidence) -> tuple[str, ...]:
        for row in (first, second):
            if (
                evidence.get(row.evidenceId) != row
                or row.source != "media"
                or row.status != "available"
                or row.platform != account.platform
                or row.canonicalAccountId != account.canonicalAccountId
                or row.canonicalVideoId is None
            ):
                raise ValueError("自身媒体证明的原证据与报告不一致或不可读")
        if (
            first.canonicalVideoId,
            first.capturedAt,
            first.timeMs,
            first.endTimeMs,
        ) != (
            second.canonicalVideoId,
            second.capturedAt,
            second.timeMs,
            second.endTimeMs,
        ) or first.evidenceId == second.evidenceId:
            raise ValueError("自身媒体证据须属于同一作品和实际时点")
        return tuple(sorted((first.evidenceId, second.evidenceId)))

    expected_text_ids: set[str] = set()
    expected_frames: Counter[_OwnFindingKey] = Counter()
    for entry in stage.frameText:
        frame, text = entry.frame, entry.textEvidence
        refs = verify_pair(frame, text)
        key = _own_finding_key(text.canonicalVideoId, entry.finding)
        actual_frame = ("frame" in frame.coveredFields and frame.timeMs is not None) or (
            "image" in frame.coveredFields and frame.timeMs is None
        )
        if (
            text.evidenceId in expected_text_ids
            or text.coveredFields != ("frameText",)
            or not actual_frame
            or frame.endTimeMs is not None
            or entry.finding.kind != "observed"
            or key[-1] != refs
        ):
            raise ValueError("画面文字必须绑定同作品可读的实际原帧和观察引用")
        expected_text_ids.add(text.evidenceId)
        expected_frames[key] += 1
    if frame_text_ids != expected_text_ids or frame_findings != expected_frames:
        raise ValueError("画面文字及原帧引用与独立阶段的实际观察不一致")

    expected_pending: Counter[_OwnFindingKey] = Counter()
    for pending in stage.pendingSpeech:
        transcript, audio = pending.transcript, pending.audio
        refs = verify_pair(transcript, audio)
        work = transcript.canonicalVideoId if pending.placement == "work" else None
        key = _own_finding_key(work, pending.finding)
        if (
            transcript.coveredFields != ("transcript",)
            or audio.coveredFields != ("audio",)
            or audio.timeMs is None
            or audio.endTimeMs is None
            or audio.endTimeMs <= audio.timeMs
            or pending.finding.kind != "unknown"
            or pending.finding.confidence != "low"
            or key[-1] != refs
            or key in expected_pending
        ):
            raise ValueError("待核口播必须引用同作品同一时段的实际转写和音轨")
        expected_pending[key] += 1
    if pending_findings != expected_pending:
        raise ValueError("待核原话及音轨引用与独立阶段的实际作品不一致")


def _validate_action_reference_frames(report: DiagnosisReportDocumentV2) -> None:
    cards = report.modules.actionCards.data or []
    references = {ref for card in cards for ref in card.referenceEvidenceRefs}
    if not references:
        return
    frames = {
        (row.evidenceId, row.canonicalAccountId, row.canonicalVideoId)
        for row in report.evidence
        if row.source == "media" and row.status == "available" and row.timeMs is not None
    }
    eligible = {
        ref
        for work in report.modules.referenceWorks.data or []
        for holder, _ in _reference_holders(work)
        for ref in holder.referenced_ids()
        if (ref, work.canonicalAccountId, work.canonicalVideoId) in frames
    }
    if not references.issubset(eligible):
        raise ValueError("行动卡参考须绑定本报告中已验证的同行作品帧")


def own_metric_evidence_refs(proof: OwnPerformanceProvenance) -> set[str]:
    return {
        *(value.evidenceRef for member in proof.members for value in member.raw_values().values()),
        *(output.evidenceRef for output in proof.outputs),
    }


class _OwnMetricCheckpoint(DiagnosisModel):
    provenance: OwnPerformanceProvenance
    rawEvidence: list[DiagnosisEvidence]


def _validate_own_metric_publication(
    report: DiagnosisReportDocumentV2, own_metric_checkpoint: object | None
) -> None:
    proof = report.ownPerformanceProvenance
    comparison = report.modules.ownComparison.data
    selection = comparison.selection if comparison is not None else None
    works = [*comparison.high, *comparison.low] if comparison is not None else []
    evidenced_works = {
        work.canonicalVideoId: work
        for work in works
        if any(
            (metric := work.metrics.get(name)) is not None and metric.status == "measured"
            for name in _OWN_DERIVED_METRICS
        )
    }
    enriched_refs = {
        row.evidenceId
        for row in report.evidence
        if row.peerProvenance is None and (row.observation is not None or row.inputRefs)
    }
    if proof is None and selection is None and not evidenced_works and not enriched_refs:
        if own_metric_checkpoint is not None:
            raise ValueError("报告缺少阶段已确认的自身实测指标")
        return
    if proof is None or not isinstance(own_metric_checkpoint, dict) or comparison is None:
        raise ValueError("实测自身派生指标须有独立的完整选组和观测依据")

    stage = _OwnMetricCheckpoint.model_validate(own_metric_checkpoint)
    if proof != stage.provenance or (
        proof.platform,
        proof.canonicalAccountId,
        proof.capturedAt,
    ) != (report.account.platform, report.account.canonicalAccountId, report.account.collectedAt):
        raise ValueError("自身实测指标与本次阶段的完整选组不一致")

    evidence = {row.evidenceId: row for row in report.evidence}
    stage_raw = {row.evidenceId: row for row in stage.rawEvidence}
    raw_values: dict[str, dict[str, int]] = {}
    for member in proof.members:
        for name, raw_value in member.raw_values().items():
            ref = raw_value.evidenceRef
            row = evidence.get(ref)
            if (
                row is None
                or row.observation is None
                or stage_raw.get(ref) != row
                or (
                    row.platform,
                    row.canonicalAccountId,
                    row.canonicalVideoId,
                    row.capturedAt,
                )
                != (
                    proof.platform,
                    proof.canonicalAccountId,
                    member.canonicalVideoId,
                    proof.capturedAt,
                )
            ):
                raise ValueError("组成员证据与本次可信作品观测不一致")
            if row.observation.values.get(cast(MetricField, name)) != raw_value.value or (
                name == "plays" and row.observation.playDefinition != proof.playDefinition
            ):
                raise ValueError("组成员指标原值或播放定义与采集不一致")
            raw_values.setdefault(ref, {})[name] = raw_value.value
    raw_refs = set(raw_values)
    if len(stage_raw) != len(stage.rawEvidence) or raw_refs != stage_raw.keys():
        raise ValueError("可信选组必须记录全部且仅记录参与计算的原始证据")
    for ref, values in raw_values.items():
        observation = evidence[ref].observation
        if observation is None or observation.values != values:
            raise ValueError("报告只能读取参与计算的原始观测字段")

    if selection is None or (
        selection.ruleVersion,
        selection.basis,
        selection.playDefinition,
        selection.windowDays,
        selection.sampleSize,
        selection.accountCount,
        selection.median,
        set(selection.evidenceRefs),
    ) != (
        proof.ruleVersion,
        proof.basis,
        proof.playDefinition,
        proof.windowDays,
        len(proof.members),
        1,
        proof.median,
        raw_refs,
    ):
        raise ValueError("自身对比报告的统计口径与重算依据不一致")
    if set(evidenced_works) != {output.canonicalVideoId for output in proof.outputs} or (
        enriched_refs != own_metric_evidence_refs(proof)
    ):
        raise ValueError("实测作品及其原始与派生引用须与本次选组证据一致")

    members = {member.canonicalVideoId: member for member in proof.members}
    source = (
        "authorized" if any(evidence[ref].source == "authorized" for ref in raw_refs) else "public"
    )
    for output in proof.outputs:
        work = evidenced_works[output.canonicalVideoId]
        row = evidence.get(output.evidenceRef)
        expected_values = {
            "selectionMetric": output.selectionMetric,
            "relativeIndex": output.relativeIndex,
        }
        if row is None or (
            row.platform,
            row.canonicalAccountId,
            row.canonicalVideoId,
            row.capturedAt,
            row.source,
            set(row.inputRefs),
            set(row.coveredFields),
        ) != (
            proof.platform,
            proof.canonicalAccountId,
            work.canonicalVideoId,
            proof.capturedAt,
            source,
            raw_refs,
            {name for name, value in expected_values.items() if value is not None},
        ):
            raise ValueError("派生指标须引用同账号同次观测的完整选组")
        for name, value in expected_values.items():
            metric = work.metrics.get(name)
            if value is None:
                if metric is not None and metric.status == "measured":
                    raise ValueError("无法估计的相对指数不能作为实测指标")
            elif metric is None or (metric.status, metric.value, metric.evidenceRefs) != (
                "measured",
                value,
                [output.evidenceRef],
            ):
                raise ValueError("报告实测指标与可重算的值或来源不一致")

        member_values = members[work.canonicalVideoId].raw_values()
        for name in _OWN_RAW_METRICS:
            metric = work.metrics.get(name)
            if metric is None or metric.status != "measured":
                continue
            raw = member_values.get(name)
            if raw is None or (metric.value, metric.evidenceRefs) != (
                raw.value,
                [raw.evidenceRef],
            ):
                raise ValueError("作品的实测原值须与同次选组观测一致")


def serialize_report_snapshot(
    report: DiagnosisReportDocumentV2,
    *,
    report_id: str,
    task_id: str,
    owner_id: str,
    canonical_account_id: str,
    config_version: str,
    grants: Sequence[DiagnosisEvidenceGrant],
    own_metric_checkpoint: object | None = None,
    actor_id: str | None = None,
    own_media_checkpoint: object | None = None,
    peer_evidence_checkpoint: object | None = None,
) -> dict[str, Any]:
    """入库前核对已选证据和可信采集记录，含跨账号对标证据的授权。"""
    checked = validate_report_document(report.model_dump(mode="json"))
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
    _validate_action_reference_frames(checked)
    if peer_evidence_checkpoint is not None or any(row.peerProvenance for row in checked.evidence):
        from app.account_diagnosis_peer_evidence import bind_peer_evidence_publication

        checked = bind_peer_evidence_publication(
            checked,
            checkpoint=peer_evidence_checkpoint,
            task_id=task_id,
            report_id=report_id,
            actor_id=actor_id,
            owner_id=owner_id,
        )
    _validate_own_metric_publication(checked, own_metric_checkpoint)
    _validate_own_media_publication(
        checked,
        own_media_checkpoint,
        report_id=report_id,
        task_id=task_id,
        owner_id=owner_id,
        actor_id=actor_id,
    )
    return checked.model_dump(mode="json")


@final
@dataclass(frozen=True)
class DiagnosisReportPublication:
    report: DiagnosisReportDocumentV2
    grants: tuple[DiagnosisEvidenceGrant, ...]


def prepare_report_snapshot(
    report: DiagnosisReportDocumentV2, grants: Sequence[DiagnosisEvidenceGrant]
) -> DiagnosisReportPublication:
    """锁内用任务身份和这份独立采集清单重验报告。"""
    return DiagnosisReportPublication(report, tuple(grants))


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
