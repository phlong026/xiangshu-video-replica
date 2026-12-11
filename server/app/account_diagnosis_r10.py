"""R10 行动规则。使用任务快照和独立原值构造事实，沿用 V1 行动方向。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from itertools import pairwise
from math import ceil
from typing import Annotated, Final, Literal, Self

from pydantic import AwareDatetime, Field, model_validator

from app.account_diagnosis_actions import _TITLE_SIMILAR_WARN, Priority, _avg_pairwise_similarity
from app.account_diagnosis_contract import (
    Count,
    DiagnosisActionCard,
    DiagnosisEvidence,
    DiagnosisEvidenceId,
    DiagnosisFinding,
    DiagnosisId,
    DiagnosisModel,
    DiagnosisReportDocumentV2,
    MetricField,
    NonEmptyText,
)
from app.account_diagnosis_knowledge import KNOWLEDGE_RULES
from app.account_diagnosis_profile import ProfileWork, Topic, WorkObservation, classify_work
from app.account_diagnosis_r10_source import R10CapturedWork
from app.account_diagnosis_r10_source import R10ReportVersion as R10ReportVersion
from app.account_diagnosis_scoring import (
    MIN_RELIABLE_SAMPLE,
    TREND_MATURE_DAYS,
)

RULE_VERSION: Final = "r10-actions-v2"
MIN_REFERENCES: Final = 3
MAX_REFERENCES = 4
TITLE_WINDOW_DAYS = 30
TITLE_MAX_SAMPLE = 12
TITLE_MATURITY_HOURS = 0
COMMENT_TARGET = 4
type ReferenceUse = Literal["opening_visual", "segment_structure"]
type ReferenceGap = Literal[
    "R10_RELATED_REFERENCES_INSUFFICIENT",
    "R10_REFERENCE_AUTHORIZATION_UNVERIFIED",
    "R10_REFERENCE_TOPIC_UNVERIFIED",
]
type ModelChoice = Callable[[Mapping[str, tuple[str, ...]]], object]
type InteractionGap = Literal[
    "R10_INTERACTION_NO_COMPARABLE_GROUP",
    "R10_INTERACTION_EVIDENCE_UNVERIFIED",
    "R10_INTERACTION_SOURCE_UNVERIFIED",
    "R10_INTERACTION_ZERO_LIKES",
]
type TopicEvidence = tuple[Topic | None, tuple[str, ...]]
type CreationSampleGap = Literal[
    "R10_OWN_SAMPLE_INSUFFICIENT", "R10_SAMPLE_TOPIC_EVIDENCE_UNAVAILABLE"
]


class R10MetricBaseline(DiagnosisModel):
    capturedAt: AwareDatetime
    metric: Literal["title_bigram_similarity", "comments_per_like"]
    unit: Literal["percent"] = "percent"
    value: Annotated[float, Field(ge=0)]
    sampleSize: Count
    windowDays: Annotated[int, Field(strict=True, ge=1)]
    maturityHours: Count
    evidenceRefs: list[DiagnosisEvidenceId]
    contentForm: DiagnosisId | None = None
    # 互动对照使用相同的作品年龄分布，以微秒保留原始时间精度。
    sampleAgesUs: list[Count] = Field(default_factory=list)


class R10InteractionAssessment(DiagnosisModel):
    status: Literal["triggered", "checked", "unassessed"]
    missingReason: InteractionGap | None = None
    baseline: R10MetricBaseline | None = None

    @model_validator(mode="after")
    def validate_state(self) -> Self:
        unassessed = self.status == "unassessed"
        if unassessed != (self.missingReason is not None) or unassessed != (self.baseline is None):
            raise ValueError("互动评估状态须携带实测基线或缺项")
        return self


class R10AcceptanceMetric(DiagnosisModel):
    metric: DiagnosisId
    operator: Literal["gte", "lt"]
    target: Annotated[float, Field(ge=0)]
    unit: Literal["percent", "works", "checks"]
    minSamples: Annotated[int, Field(strict=True, ge=1)]
    basis: NonEmptyText
    baseline: R10MetricBaseline | None = None


class R10SampleHint(DiagnosisModel):
    platform: Literal["douyin"]
    canonicalAccountId: DiagnosisId
    canonicalVideoId: DiagnosisId
    evidenceRef: DiagnosisEvidenceId
    topic: Topic
    confidence: Literal["low"] = "low"


class R10CreationSampleCoverage(DiagnosisModel):
    target: Literal[5] = 5
    actual: Annotated[Count, Field(le=4)]
    missingReasons: list[CreationSampleGap]

    @classmethod
    def from_count(cls, count: int) -> R10CreationSampleCoverage:
        missing: list[CreationSampleGap] = ["R10_OWN_SAMPLE_INSUFFICIENT"]
        if not count:
            missing.append("R10_SAMPLE_TOPIC_EVIDENCE_UNAVAILABLE")
        return cls(actual=count, missingReasons=missing)


class R10CreationIntent(DiagnosisModel):
    kind: Literal["short_video", "publishing_plan", "profile_edit", "baseline_collection"]
    brief: NonEmptyText
    topic: Topic | None = None
    templateId: DiagnosisId | None = None
    templateVersion: DiagnosisId | None = None
    topicEvidenceRefs: list[DiagnosisEvidenceId] = Field(default_factory=list)
    topicMissingReason: Literal["R10_TRIGGER_TOPIC_UNVERIFIED"] | None = None
    sampleHints: list[R10SampleHint] = Field(default_factory=list, max_length=4)
    sampleCoverage: R10CreationSampleCoverage | None = None

    @model_validator(mode="after")
    def validate_sample_coverage(self) -> Self:
        if self.sampleCoverage is None:
            if self.sampleHints:
                raise ValueError("少样本创作提示须携带实数及缺项")
            return self
        count = len(self.sampleHints)
        if (
            self.kind != "baseline_collection"
            or self.sampleCoverage != R10CreationSampleCoverage.from_count(count)
            or len({hint.canonicalVideoId for hint in self.sampleHints}) != count
            or len({hint.evidenceRef for hint in self.sampleHints}) != count
        ):
            raise ValueError("少样本创作提示与覆盖不一致")
        return self


class R10Reference(DiagnosisModel):
    evidenceRef: DiagnosisEvidenceId
    platform: Literal["douyin"]
    canonicalAccountId: DiagnosisId
    canonicalVideoId: DiagnosisId
    use: ReferenceUse
    basisEvidenceRefs: Annotated[list[DiagnosisEvidenceId], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_basis(self) -> Self:
        if self.evidenceRef not in self.basisEvidenceRefs or len(
            set(self.basisEvidenceRefs)
        ) != len(self.basisEvidenceRefs):
            raise ValueError("参考主帧须属于独立的观察证据")
        return self


class R10ReferenceCoverage(DiagnosisModel):
    target: Literal[0, 3]
    actual: Annotated[Count, Field(le=MAX_REFERENCES)]
    missingReasons: list[ReferenceGap]


class R10ActionCard(DiagnosisActionCard):
    selfChecks: list[NonEmptyText]
    exampleKind: Literal["demonstration"] = "demonstration"
    testWindowDays: Annotated[int, Field(strict=True, ge=1)]
    acceptanceMetric: R10AcceptanceMetric
    creationIntent: R10CreationIntent
    referenceCoverage: R10ReferenceCoverage
    references: list[R10Reference]

    @model_validator(mode="after")
    def validate_r10(self) -> Self:
        refs = self.referenceCoverage
        works = {(item.platform, item.canonicalVideoId) for item in self.references}
        if (
            self.problem.kind != "observed"
            or self.possibleCause is not None
            and self.possibleCause.kind != "inferred"
            or not self.before
            or not self.after
            or not self.steps
            or refs.actual != len(self.references)
            or refs.actual != len(works)
            or self.referenceEvidenceRefs != [item.evidenceRef for item in self.references]
            or refs.target != (MIN_REFERENCES if self.priority == "P0" else 0)
            or refs.target == 0
            and refs.actual != 0
            or bool(refs.missingReasons) != (refs.actual < refs.target)
            or (
                self.creationIntent.sampleCoverage is not None
                and (
                    self.actionId != "collect-baseline"
                    or not {hint.evidenceRef for hint in self.creationIntent.sampleHints}
                    <= set(self.problem.evidenceRefs)
                )
            )
        ):
            raise ValueError("行动卡事实、演示或参考覆盖不一致")
        return self

    def legacy_projection(self) -> DiagnosisActionCard:
        return DiagnosisActionCard.model_validate(
            self.model_dump(include=set(DiagnosisActionCard.model_fields))
        )


class R10ActionPlan(R10ReportVersion):
    ruleVersion: Literal["r10-actions-v1", "r10-actions-v2"] = RULE_VERSION
    status: Literal["available", "partial", "unavailable"]
    missingReasons: list[NonEmptyText]
    actionCards: list[R10ActionCard]
    interactionAssessment: R10InteractionAssessment | None = None

    @model_validator(mode="after")
    def validate_plan(self) -> Self:
        ids = {card.actionId for card in self.actionCards}
        if (
            len(ids) != len(self.actionCards)
            or bool(self.actionCards) != (self.status != "unavailable")
            or bool(self.missingReasons) != (self.status != "available")
        ):
            raise ValueError("行动阶段实数与状态不一致")
        return self


@dataclass(frozen=True)
class _Issue:
    key: str
    priority: Priority
    severity: int
    impact: int
    confidence: int
    cost: int
    problem: str
    refs: tuple[str, ...]
    cause: str | None
    self_checks: tuple[str, ...]
    steps: tuple[str, ...]
    examples: tuple[tuple[str, str, str], ...]
    window_days: int
    acceptance: R10AcceptanceMetric
    intent: R10CreationIntent

    def rank(self) -> tuple[str, int, int, int, int, str]:
        return self.priority, -self.severity, -self.impact, -self.confidence, self.cost, self.key


def _intent(
    kind: Literal["short_video", "publishing_plan", "profile_edit", "baseline_collection"],
    brief: str,
    topic_evidence: TopicEvidence | None = None,
) -> R10CreationIntent:
    topic, refs = topic_evidence or (None, ())
    rule = KNOWLEDGE_RULES[topic] if topic is not None else None
    return R10CreationIntent(
        kind=kind,
        brief=brief,
        topic=topic,
        templateId=rule.template_id if rule else None,
        templateVersion=rule.version if rule else None,
        topicEvidenceRefs=list(refs),
        topicMissingReason=(
            "R10_TRIGGER_TOPIC_UNVERIFIED" if topic_evidence is not None and topic is None else None
        ),
    )


def _work_topics(row: R10CapturedWork) -> tuple[Topic, ...]:
    tags = classify_work(
        ProfileWork(
            row.canonicalVideoId,
            row.publishedAt,
            (WorkObservation("caption", row.evidenceRef, caption=row.title),),
        )
    )
    return tuple(sorted(tag.value for tag in tags.topics if tag.value is not None))


def _top_topic(rows: Sequence[R10CapturedWork]) -> TopicEvidence:
    support: dict[Topic, set[str]] = defaultdict(set)
    for row in rows:
        for topic in _work_topics(row):
            support[topic].add(row.evidenceRef)
    best = min(support, key=lambda topic: (-len(support[topic]), topic.value), default=None)
    if best is None or len(support[best]) * 2 <= len(rows):
        return None, ()
    refs = support[best]
    if any(len(other) == len(refs) and other != refs for other in support.values()):
        return None, ()
    return best, tuple(sorted(refs))


def _title_review_window(
    sample: Sequence[R10CapturedWork], captured_at: AwareDatetime
) -> tuple[int, str]:
    dates = sorted({row.publishedAt for row in sample if row.publishedAt is not None})
    if len(dates) >= MIN_RELIABLE_SAMPLE:
        interval = max(later - earlier for earlier, later in pairwise(dates))
        if captured_at - dates[-1] <= interval:
            # 给首条等候和其余 N−1 条各留一个已见间隔，按完整昼夜向上取整。
            duration = len(sample) * interval + timedelta(hours=TITLE_MATURITY_HOURS)
            days = ceil(duration / timedelta(days=1))
            return (
                days,
                f"按本卡已核最长发布间隔预留首条及后续档期，预计 {days} 天。"
                f"登记满 {days} 天仍未齐样时仅检查进度，沿用原排期。",
            )
    return (
        TITLE_WINDOW_DAYS,
        f"发布节奏待核，登记满 {TITLE_WINDOW_DAYS} 天只检查进度，按实际常规档期继续。",
    )


def _title_issue(sample: Sequence[R10CapturedWork], captured_at: AwareDatetime) -> _Issue:
    similarity = _avg_pairwise_similarity([row.title.strip() for row in sample])
    repeating = similarity >= _TITLE_SIMILAR_WARN
    topic_evidence = _top_topic(sample)
    topic, _ = topic_evidence
    rule = KNOWLEDGE_RULES[topic] if topic is not None else None
    after = rule.title if rule else "同一个选择，在哪种情况下适合方案 A？"
    topic_step = (
        f"涉及本题材时先核对适用条件。{rule.applicable_when}"
        if rule
        else "从本卡样本中选可核实的问题，各自用现有素材拟题。"
    )
    size = len(sample)
    window_days, schedule = _title_review_window(sample, captured_at)
    refs = tuple(row.evidenceRef for row in sample)
    collect = f"第 {size} 条试验作品发布时开始复核。"
    sampling = (
        f"每次从采集时点回看 {TITLE_WINDOW_DAYS} 天，含起止时刻。"
        "排除超窗作品和同项目中未按试验规则发布的作品，按规范 ID 去重，"
        f"取本批最近 {size} 条已发布的试验标题。发布即可入样。"
    )
    continue_trial = (
        "近窗样本不足时留空。后续符合条件的作品按原排期和同一试验标题规则发布并加入同一批，"
        "每次发布后复核，直至近窗齐样。原排期持续无法凑齐时保留缺项。"
    )
    return _Issue(
        "topic-pool" if repeating else "baseline-experiment",
        "P0" if repeating else "P1",
        2 if similarity >= 0.65 else 1,
        3 if repeating else 2,
        2,
        2,
        f"近 {TITLE_WINDOW_DAYS} 天取最近 {size} 条有标题的作品，"
        f"标题二字片段平均相似度为 {similarity:.1%}。",
        refs,
        "反复使用同一标题骨架可能弱化不同作品的看点，需逐条对看片头和标题。" if repeating else None,
        ("自查实际内容是否也重复，核对系列编号对识别的作用。",),
        (
            "登记一次试验，首条使用下一个常规发布档。",
            f"先为 {size} 条待发作品分别写下一个读者问题，仅用它替换原标题表达。",
            "保持视频内容、片头、封面及发布安排。"
            "逐条记录规范作品 ID、原标题、实际发布标题和发布时间。",
            topic_step,
            f"{schedule}{collect}",
            sampling,
            continue_trial,
        ),
        (
            ("question", "日常分享 第 N 期", after),
            ("decision", "又一条过程记录", f"先看这项取舍｜{after}"),
        ),
        window_days,
        R10AcceptanceMetric(
            metric="title_bigram_similarity",
            operator="lt",
            target=_TITLE_SIMILAR_WARN * 100,
            unit="percent",
            minSamples=size,
            basis=(
                f"{schedule}{collect}{sampling}{continue_trial}"
                "按逐对二字片段相似度取均值，衡量标题表达本身。"
                "样本齐全时用阈值验收，与同口径历史基线比较百分点。"
            ),
            baseline=R10MetricBaseline(
                capturedAt=captured_at,
                metric="title_bigram_similarity",
                value=similarity * 100,
                sampleSize=size,
                windowDays=TITLE_WINDOW_DAYS,
                maturityHours=TITLE_MATURITY_HOURS,
                evidenceRefs=list(refs),
            ),
        ),
        _intent("short_video", "围绕一个具体受众问题改写标题，保留视频其他内容。", topic_evidence),
    )


def _interaction_issue(
    report: DiagnosisReportDocumentV2,
    evidence: Mapping[str, DiagnosisEvidence],
    works: Sequence[R10CapturedWork],
) -> tuple[_Issue | None, R10InteractionAssessment]:
    proof = report.ownPerformanceProvenance
    if not proof or len(proof.members) < MIN_RELIABLE_SAMPLE:
        return None, _unassessed("R10_INTERACTION_NO_COMPARABLE_GROUP")
    if (proof.platform, proof.canonicalAccountId, proof.capturedAt) != (
        report.account.platform,
        report.account.canonicalAccountId,
        report.account.collectedAt,
    ):
        return None, _unassessed("R10_INTERACTION_EVIDENCE_UNVERIFIED")
    by_work = {row.canonicalVideoId: row for row in works}
    sample: list[R10CapturedWork] = []
    ages: list[int] = []
    refs: set[str] = set()
    for row in proof.members:
        work = by_work.get(row.canonicalVideoId)
        age = proof.capturedAt - row.publishedAt
        if (
            work is None
            or work.publishedAt != row.publishedAt
            or not timedelta(days=TREND_MATURE_DAYS) <= age <= timedelta(days=proof.windowDays)
        ):
            return None, _unassessed("R10_INTERACTION_SOURCE_UNVERIFIED")
        sample.append(work)
        ages.append(age // timedelta(microseconds=1))
        values: dict[MetricField, int] = {"likes": row.likes.value, "comments": row.comments.value}
        proof_refs: dict[MetricField, str] = {
            "likes": row.likes.evidenceRef,
            "comments": row.comments.evidenceRef,
        }
        for field, value in values.items():
            ref = proof_refs[field]
            record = evidence.get(ref)
            if (
                record is None
                or record.source != "public"
                or record.canonicalVideoId != row.canonicalVideoId
                or (record.platform, record.canonicalAccountId, record.capturedAt)
                != (proof.platform, proof.canonicalAccountId, proof.capturedAt)
                or record.observation is None
                or record.observation.values.get(field) != value
            ):
                return None, _unassessed("R10_INTERACTION_EVIDENCE_UNVERIFIED")
            refs.add(ref)
    likes = sum(row.likes.value for row in proof.members)
    if not likes:
        return None, _unassessed("R10_INTERACTION_ZERO_LIKES")
    ratio = sum(row.comments.value for row in proof.members) / likes * 100
    size = len(sample)
    maturity = TREND_MATURE_DAYS * 24
    baseline = R10MetricBaseline(
        capturedAt=proof.capturedAt,
        metric="comments_per_like",
        value=ratio,
        sampleSize=size,
        windowDays=proof.windowDays,
        maturityHours=maturity,
        contentForm=proof.contentForm,
        evidenceRefs=sorted(refs),
        sampleAgesUs=sorted(ages),
    )
    if ratio >= COMMENT_TARGET:
        return None, R10InteractionAssessment(status="checked", baseline=baseline)
    topic_evidence = _top_topic(sample)
    topic, _ = topic_evidence
    prompt = KNOWLEDGE_RULES[topic].title if topic is not None else "这两种做法先核对哪一步"
    issue = _Issue(
        "interact-hook",
        "P0",
        2 if ratio < 2 else 1,
        3,
        3,
        1,
        f"近 {proof.windowDays} 天的 {len(proof.members)} 条同组可比作品，"
        f"公开评论合计占点赞合计 {ratio:.2f}%。",
        tuple(sorted(refs)),
        "观众可能缺少可以直接回答的具体问题，需用单变量试拍检验。",
        ("自查原片是否已有具体问题，以及回复安排是否稳定。",),
        (
            f"选 {size} 条同形式新作，仅把第一句改成一个观众能据现有画面回答的问题。",
            "保留原画面、标题、结尾、发布节奏和回复安排，逐条记录开场改动。",
            f"按原有年龄分布安排发布，第 {proof.windowDays} 天一次留存各作的公开赞、评。",
        ),
        (
            ("choice", "今天介绍一个做法。", f"先问你一个问题：{prompt}？"),
            ("question", "先放一段过程。", f"看这段画面时，你会怎么回答「{prompt}」？"),
        ),
        proof.windowDays,
        R10AcceptanceMetric(
            metric="comments_per_like",
            operator="gte",
            target=COMMENT_TARGET,
            unit="percent",
            minSamples=size,
            basis=(
                f"第 {proof.windowDays} 天一次采集，取同窗口且发布满 {maturity} 小时的 "
                f"{size} 条同形式试验作品。"
                "使用公开评论合计除以公开点赞合计，单位为百分比，赞合计为零时留空。"
                "阈值用于达标判断，复盘另按作品年龄整小时匹配分布后比较百分点；"
                "样本或年龄不可比时，复盘差值留空。"
            ),
            baseline=baseline,
        ),
        _intent(
            "short_video", "仅改开场第一句，使用既有画面引出一个可回答的问题。", topic_evidence
        ),
    )
    return issue, R10InteractionAssessment(status="triggered", baseline=baseline)


def _unassessed(reason: InteractionGap) -> R10InteractionAssessment:
    return R10InteractionAssessment(status="unassessed", missingReason=reason)


def _cadence_issue(
    published: Sequence[R10CapturedWork], captured_at: AwareDatetime
) -> _Issue | None:
    if not published:
        return None
    work = published[0]
    assert work.publishedAt is not None
    days = (captured_at - work.publishedAt).days
    if days <= 7:
        return None
    return _Issue(
        "cadence",
        "P1",
        2 if days >= 14 else 1,
        2,
        3,
        2,
        f"本次采集样本内最新一条可核作品的发布时间距采集已有 {days} 天。",
        (work.evidenceRef,),
        "备稿或审稿环节可能没有形成缓冲，需对照本周制作记录。",
        ("自查最近 2 周未完成的稿件卡在哪一步。",),
        (
            "选定本周 3 个可以用现有素材制作的短题目，指定各自的素材和经手人。",
            "为拟发布的 3 条登记日期，每条保留一份轻量备用素材。",
            "第 7 天对照作品公开时间核对发布数。",
        ),
        (("slots", "剪完再临时约时间。", "本周固定三个发布日，每个日期提前一天准备素材。"),),
        7,
        R10AcceptanceMetric(
            metric="published_works",
            operator="gte",
            target=3,
            unit="works",
            minSamples=1,
            basis="执行后连续 7 天，以该账号公开作品的规范 ID 去重计数。",
        ),
        _intent("publishing_plan", "为一周的三个发布日准备题目、责任人和可用素材。"),
    )


def _profile_issue(bio_unavailable: bool, ref: str | None) -> _Issue | None:
    if not ref or not bio_unavailable:
        return None
    return _Issue(
        "profile",
        "P2",
        1,
        1,
        2,
        1,
        "本次公开快照未取得可用的主页简介。",
        (ref,),
        None,
        ("自查公开页面的简介是否已填写、可访问且适用于当前业务。",),
        (
            "用一句话写明服务对象和能解决的具体问题。",
            "补一条可验证的服务或作品信息和一个公开反馈入口。",
            "用公开页面核对三项内容是否可见。",
        ),
        (
            (
                "about",
                "分享我的日常。",
                "给准备做空间规划的家庭，分享方案取舍；欢迎留言想比较的环节。",
            ),
        ),
        7,
        R10AcceptanceMetric(
            metric="bio_checklist",
            operator="gte",
            target=3,
            unit="checks",
            minSamples=1,
            basis="在 7 天内核对一次公开简介：服务对象、可验证的内容范围、反馈入口各记一项。",
        ),
        _intent("profile_edit", "整理服务对象、内容范围和公开反馈入口。"),
    )


def _collect_baseline_issue(
    rows: Sequence[R10CapturedWork], report: DiagnosisReportDocumentV2
) -> _Issue:
    hints = [
        R10SampleHint(
            platform=report.account.platform,
            canonicalAccountId=report.account.canonicalAccountId,
            canonicalVideoId=row.canonicalVideoId,
            evidenceRef=row.evidenceRef,
            topic=topics[0],
        )
        for row in rows
        if (topics := _work_topics(row))
    ]
    return _Issue(
        "collect-baseline",
        "P2",
        1,
        1,
        2,
        1,
        f"本报告仅有 {len(rows)} 条近 30 天的有效标题，暂不足以判断标题重复趋势。",
        tuple(row.evidenceRef for row in rows),
        None,
        ("自查作品是否公开可读，发布时是否留存日期、标题及作品标识。",),
        (
            "先登记本报告已有作品的公开标题与日期。",
            "未来 14 天为新作逐条记录标题和发布时间，满 72 小时补记可用公开赞、评。",
            "累计 5 条后再按同窗口复核。",
        ),
        (("log", "口头回忆发布情况。", "逐条登记日期、标题、作品链接和满 72 小时后的公开赞评。"),),
        14,
        R10AcceptanceMetric(
            metric="logged_baseline_works",
            operator="gte",
            target=5,
            unit="works",
            minSamples=5,
            basis="14 天内整理的、发布在最近 30 天的有效公开作品，按规范 ID 去重，缺赞评留空。",
        ),
        R10CreationIntent(
            kind="baseline_collection",
            brief="补齐标题、日期和公开互动。可按已核题材试做少量选题并继续收集基线。",
            sampleHints=hints,
            sampleCoverage=R10CreationSampleCoverage.from_count(len(hints)),
        ),
    )


def derive_issues(
    report: DiagnosisReportDocumentV2,
    evidence: Mapping[str, DiagnosisEvidence],
    works: Sequence[R10CapturedWork],
    *,
    bio_unavailable: bool = False,
) -> tuple[list[_Issue], list[str], R10InteractionAssessment]:
    """依据同版授权且已独立匹配的证据计算行动。"""
    captured_at = report.account.collectedAt
    profile_refs = [
        ref
        for ref, row in evidence.items()
        if row.source == "public"
        and row.canonicalVideoId is None
        and "profileSnapshot" in row.coveredFields
    ]
    profile_ref = profile_refs[0] if len(profile_refs) == 1 else None
    published = sorted(
        (row for row in works if row.publishedAt is not None and row.publishedAt <= captured_at),
        key=lambda item: (
            captured_at - (item.publishedAt or captured_at),
            item.canonicalVideoId,
        ),
    )
    rows = [
        row
        for row in published
        if row.title.strip()
        and row.publishedAt is not None
        and captured_at - row.publishedAt <= timedelta(days=TITLE_WINDOW_DAYS)
    ][:TITLE_MAX_SAMPLE]
    interaction, assessment = _interaction_issue(report, evidence, works)
    title = _title_issue(rows, captured_at) if len(rows) >= MIN_RELIABLE_SAMPLE else None
    issues = [
        issue
        for issue in (
            interaction,
            title,
            _cadence_issue(published, captured_at),
            _profile_issue(bio_unavailable, profile_ref),
        )
        if issue is not None
    ]
    missing = [] if len(rows) >= MIN_RELIABLE_SAMPLE else ["R10_OWN_SAMPLE_INSUFFICIENT"]
    if assessment.missingReason:
        missing.append(assessment.missingReason)
    if 0 < len(rows) < MIN_RELIABLE_SAMPLE:
        issues.append(_collect_baseline_issue(rows, report))
    if not issues:
        missing.append("R10_OWN_EVIDENCE_UNAVAILABLE")
    return sorted(issues, key=_Issue.rank), missing, assessment


def build_cards(
    issues: Sequence[_Issue],
    references: Mapping[str, Sequence[R10Reference]],
    missing_references: Mapping[str, Sequence[ReferenceGap]],
    *,
    choose_demo: ModelChoice | None = None,
) -> list[R10ActionCard]:
    """润色层只可选择预先核过的演示，避免回包把假设或例子升级成事实。"""
    choices = {
        item.key: tuple(key for key, _, _ in item.examples)
        for item in issues
        if len(item.examples) > 1
    }
    selected: dict[str, str] = {}
    if choose_demo and choices:
        try:
            raw = choose_demo(choices.copy())
        except Exception:
            raw = None
        if (
            type(raw) is dict
            and raw
            and all(
                type(key) is str and type(value) is str and value in choices.get(key, ())
                for key, value in raw.items()
            )
        ):
            selected = raw

    result = []
    for item in issues:
        _, before, after = next(
            (example for example in item.examples if example[0] == selected.get(item.key)),
            item.examples[0],
        )
        works = list(references.get(item.key, ()))
        target: Literal[0, 3] = MIN_REFERENCES if item.priority == "P0" else 0
        goal = "至少" if item.acceptance.operator == "gte" else "低于"
        unit = {"percent": "%", "checks": " 项", "works": " 条"}[item.acceptance.unit]
        result.append(
            R10ActionCard(
                actionId=item.key,
                priority=item.priority,
                problem=DiagnosisFinding(
                    kind="observed", text=item.problem, evidenceRefs=list(item.refs)
                ),
                possibleCause=DiagnosisFinding(
                    kind="inferred",
                    text=item.cause,
                    confidence="low",
                    evidenceRefs=list(item.refs),
                )
                if item.cause
                else None,
                selfChecks=list(item.self_checks),
                steps=list(item.steps),
                before=f"演示 · {before}",
                after=f"演示 · {after}",
                acceptance=(
                    f"{item.acceptance.basis} 目标{goal} {item.acceptance.target:g}{unit}。"
                ),
                testWindowDays=item.window_days,
                acceptanceMetric=item.acceptance,
                creationIntent=item.intent,
                referenceEvidenceRefs=[work.evidenceRef for work in works],
                referenceCoverage=R10ReferenceCoverage(
                    target=target,
                    actual=len(works),
                    missingReasons=list(missing_references.get(item.key, ())),
                ),
                references=works,
            )
        )
    return result
