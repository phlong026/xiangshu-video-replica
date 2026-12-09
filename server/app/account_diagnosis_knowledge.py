"""V2 乡墅内容知识、事实门控和独立评价，只消费已归属到作品的证据。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from statistics import median_low
from types import MappingProxyType
from typing import Literal

from app.account_diagnosis_profile import Topic

RUBRIC_VERSION = "industry-content-v1"


class Source(StrEnum):
    """记录类来源由调用方核对范围、归属和值，避免把作品自述升级为事实依据。"""

    TITLE = "title"
    COVER = "cover"
    ASR = "asr"
    AUDIO = "audio"
    OCR = "ocr"
    SUBTITLE = "subtitle"
    VISUAL = "visual"
    CONTEXT = "context"
    TECHNICAL_RECORD = "technical_record"
    PRICE_RECORD = "price_record"
    SCHEDULE_RECORD = "schedule_record"
    REAL_MEDIA = "real_media"
    RENDER = "render"
    AI_MEDIA = "ai_media"


@dataclass(frozen=True)
class ContentEvidence:
    ref: str
    canonical_video_id: str
    source: Source


def _for_work(video_id: str, evidence: Iterable[ContentEvidence]) -> tuple[ContentEvidence, ...]:
    if not video_id.strip():
        raise ValueError("内容评价缺少作品标识")
    return tuple(
        item for item in evidence if item.canonical_video_id == video_id and item.ref.strip()
    )


def _refs(evidence: Iterable[ContentEvidence]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(item.ref for item in evidence))


@dataclass(frozen=True)
class KnowledgeRule:
    template_id: str
    title: str
    hook: str
    cover: str
    structure: tuple[str, ...]
    example: str
    required_sources: frozenset[Source]
    applicable_when: str
    disabled_when: str
    risk: str
    version: str = RUBRIC_VERSION


# 各类结构是首轮运营假设，来源字段描述采用模板前应核对的素材。
KNOWLEDGE_RULES: Mapping[Topic, KnowledgeRule] = MappingProxyType(
    {
        Topic.BUDGET: KnowledgeRule(
            "villa-budget",
            "一份自建房预算拆哪些项",
            "先给可核对的费用清单",
            "标明项目范围和报价时间",
            ("计价条件", "分项清单", "浮动因素"),
            "以材料和人工两项示范如何核对清单。",
            frozenset({Source.PRICE_RECORD}),
            "有范围、时间、单位和可核对条目的预算资料。",
            "报价缺来源、范围、时间或单位，或使用虚假低价承诺。",
            "个案报价不可外推到其他项目。",
        ),
        Topic.CONSTRUCTION: KnowledgeRule(
            "villa-construction",
            "到场检查这个节点看哪里",
            "先给可辨识的节点特写",
            "标出节点位置",
            ("施工现场", "当前节点", "自查与限制"),
            "对照现场记录说明本项目验收时看了哪些位置。",
            frozenset({Source.REAL_MEDIA, Source.TECHNICAL_RECORD}),
            "有可定位的施工节点、实景和技术记录。",
            "施工条件不明、工艺或工期未经核验、示意冒充工地。",
            "施工结论的适用条件按资料原样标明。",
        ),
        Topic.PITFALLS: KnowledgeRule(
            "villa-pitfalls",
            "签约前先核对的三项",
            "展示一处容易漏看的条目",
            "标出核对清单",
            ("可见风险", "风险证据", "现场核对方法"),
            "从示例合同中定位需要双方先写清的项目范围。",
            frozenset({Source.CONTEXT}),
            "有可逐项复核的材料和具体风险情境。",
            "虚构事故、恐吓、把单一案例说成通例或给出无来源断言。",
            "风险使用可验证的表现来描述。",
        ),
        Topic.FLOOR_PLAN: KnowledgeRule(
            "villa-floor-plan",
            "这张户型图怎么走",
            "沿主要动线指一遍",
            "给出可辨图纸和方向",
            ("地块与使用需求", "动线", "方案取舍"),
            "在图上标出进门到厨房的路径并说明取舍。",
            frozenset({Source.TECHNICAL_RECORD, Source.VISUAL}),
            "图纸版本、场地和家庭需求明确。",
            "图纸与现场冲突、未核实尺寸或对适用性作绝对承诺。",
            "方案图与施工结果应有明确标记。",
        ),
        Topic.CASE_STUDY: KnowledgeRule(
            "villa-case-study",
            "这套案例如何取舍",
            "先给来源已核对的画面",
            "标明实景、渲染或 AI 示意",
            ("案例需求", "决策过程", "呈现结果与取舍"),
            "有明确来源时用项目阶段对照图说明方案改动。",
            frozenset({Source.VISUAL, Source.CONTEXT}),
            "画面归属可核验且真实、渲染或 AI 性质已经标注。",
            "冒用案例或将效果图、AI 画面冒充真实完工。",
            "真实结果另需可核验的原始实景证据。",
        ),
        Topic.RENOVATION: KnowledgeRule(
            "villa-renovation",
            "同一空间改造前后变了什么",
            "先并列匹配的前后画面",
            "标出同一空间和阶段",
            ("原有问题", "改造过程", "同一空间的变化"),
            "用同一空间的前后素材观察入口动线变化。",
            frozenset({Source.REAL_MEDIA, Source.CONTEXT}),
            "原始前后素材可核实为同一位置且阶段明确。",
            "跨项目、跨位置对比，或将效果图冒充改造后实景。",
            "光线和视角差异须标注以便复核。",
        ),
        Topic.TRUST: KnowledgeRule(
            "villa-trust",
            "工地验收当天我们核对什么",
            "展示可追溯的过程",
            "标注记录来源和阶段",
            ("公开承诺", "可追证过程", "结果与边界"),
            "用获准公开的验收记录解释本次检查范围。",
            frozenset({Source.REAL_MEDIA, Source.CONTEXT}),
            "有获准公开并可核实的真实过程记录。",
            "伪造口碑、披露隐私、作未经核实的保证。",
            "事先隐去与说明无关的个人识别信息。",
        ),
        Topic.HOMECOMING: KnowledgeRule(
            "villa-homecoming",
            "回乡建房先讨论了哪个取舍",
            "用有依据的选择引出故事",
            "标明主体和素材性质",
            ("人物与背景", "关键选择", "变化与取舍"),
            "从一个有依据的家庭讨论切入，说明方案怎样变化。",
            frozenset({Source.CONTEXT}),
            "有背景材料，或演绎性质已明确标注。",
            "虚构真实身份、经历、成果或未经授权披露隐私。",
            "演绎和真实经历须按来源标注。",
        ),
    }
)


type ConflictStatus = Literal["unchecked", "clear", "needs_review", "unresolved"]
type GateStatus = Literal["supported", "unknown", "review_required", "discarded"]


@dataclass(frozen=True)
class GateResult:
    status: GateStatus
    evidence_refs: tuple[str, ...]
    reason: str | None = None


def _evidence_gate(
    evidence: tuple[ContentEvidence, ...],
    required: frozenset[Source],
    conflict: ConflictStatus,
    *,
    prohibited: bool,
) -> GateResult:
    refs = _refs(evidence)
    if conflict == "unresolved" or prohibited:
        reason = "conflicting_evidence" if conflict == "unresolved" else "prohibited_use"
        return GateResult("discarded", refs, reason)
    if conflict == "needs_review":
        return GateResult("review_required", refs, "recheck_media_evidence")
    if conflict != "clear":
        return GateResult("unknown", refs, "evidence_not_checked")
    if not required.issubset(item.source for item in evidence):
        return GateResult("unknown", refs, "missing_required_evidence")
    return GateResult("supported", refs)


def assess_template(
    topic: Topic,
    *,
    video_id: str,
    evidence: Iterable[ContentEvidence],
    conflict: ConflictStatus,
    prohibited: bool,
) -> GateResult:
    """调用方按模板禁用条件核对素材，待复核和证据不足时保留缺项。"""
    rule = KNOWLEDGE_RULES[topic]
    return _evidence_gate(
        _for_work(video_id, evidence), rule.required_sources, conflict, prohibited=prohibited
    )


type ClaimKind = Literal["technical", "price", "duration", "real_case"]
_CLAIM_SOURCES: dict[ClaimKind, frozenset[Source]] = {
    "technical": frozenset({Source.TECHNICAL_RECORD}),
    "price": frozenset({Source.PRICE_RECORD}),
    "duration": frozenset({Source.SCHEDULE_RECORD}),
    "real_case": frozenset({Source.REAL_MEDIA}),
}


def assess_claim(
    claim: ClaimKind,
    *,
    video_id: str,
    evidence: Iterable[ContentEvidence],
    conflict: ConflictStatus,
) -> GateResult:
    """只接收已逐项对照该断言的来源，调用方负责冲突复验与逐段证据归属。"""
    evidence = _for_work(video_id, evidence)
    illustrative = any(item.source in {Source.AI_MEDIA, Source.RENDER} for item in evidence)
    result = _evidence_gate(
        evidence, _CLAIM_SOURCES[claim], conflict, prohibited=claim == "real_case" and illustrative
    )
    if result.status != "supported":
        return result
    return GateResult(
        "supported", _refs(item for item in evidence if item.source in _CLAIM_SOURCES[claim])
    )


class Dimension(StrEnum):
    TOPIC = "topic"
    COVER = "cover"
    TITLE = "title"
    HOOK = "hook"
    DELIVERY = "delivery"
    VISUAL = "visual"
    EDITING = "editing"
    SUBTITLE = "subtitle"
    CREDIBILITY = "credibility"
    CALL_TO_ACTION = "call_to_action"


@dataclass(frozen=True)
class Rubric:
    checks: tuple[str, str, str, str]
    sources: frozenset[Source]
    exemption_sources: frozenset[Source] = frozenset()
    comparison_sources: frozenset[Source] = frozenset()


RUBRICS: Mapping[Dimension, Rubric] = MappingProxyType(
    {
        Dimension.TOPIC: Rubric(
            ("主题可辨", "有具体问题", "范围清晰", "正文兑现主题"),
            frozenset({Source.TITLE, Source.ASR, Source.OCR, Source.VISUAL}),
        ),
        Dimension.COVER: Rubric(
            ("主体可辨", "关键信息可读", "信息层次清楚", "与正文主题相符"),
            frozenset({Source.COVER}),
            comparison_sources=frozenset({Source.ASR, Source.OCR, Source.VISUAL}),
        ),
        Dimension.TITLE: Rubric(
            ("说清主题", "给出具体对象", "边界用词明确", "与正文一致"),
            frozenset({Source.TITLE}),
            comparison_sources=frozenset({Source.ASR, Source.OCR, Source.VISUAL}),
        ),
        Dimension.HOOK: Rubric(
            ("开场主体可辨", "开场提出具体问题或看点", "关键信息及时出现", "后文回应开场"),
            frozenset({Source.ASR, Source.OCR, Source.VISUAL}),
        ),
        Dimension.DELIVERY: Rubric(
            ("人声可辨", "表达清楚", "语速停顿利于理解", "口播结构连贯"),
            frozenset({Source.AUDIO, Source.ASR}),
            frozenset({Source.AUDIO}),
        ),
        Dimension.VISUAL: Rubric(
            ("主要画面可辨", "画面与主题相关", "关键细节看得清楚", "画面支持口播或文字"),
            frozenset({Source.VISUAL}),
        ),
        Dimension.EDITING: Rubric(
            ("段落有顺序", "衔接能理解", "重点停留足够", "结尾完成本片叙事"),
            frozenset({Source.VISUAL, Source.AUDIO}),
        ),
        Dimension.SUBTITLE: Rubric(
            ("关键内容有文字辅助", "字幕清晰可读", "重点信息表达准确", "字幕与口播或画面对齐"),
            frozenset({Source.SUBTITLE, Source.OCR, Source.VISUAL}),
            frozenset({Source.VISUAL, Source.AUDIO}),
        ),
        Dimension.CREDIBILITY: Rubric(
            ("标明素材性质", "关键断言有来源", "标明适用范围", "文字与证据一致"),
            frozenset(
                {
                    Source.VISUAL,
                    Source.OCR,
                    Source.TECHNICAL_RECORD,
                    Source.PRICE_RECORD,
                    Source.SCHEDULE_RECORD,
                    Source.REAL_MEDIA,
                    Source.RENDER,
                    Source.AI_MEDIA,
                }
            ),
        ),
        Dimension.CALL_TO_ACTION: Rubric(
            (
                "引导动作明确",
                "动作与当前主题相符",
                "说明提交或自查所需信息",
                "避免不实承诺与披露隐私",
            ),
            frozenset({Source.ASR, Source.OCR, Source.VISUAL}),
            frozenset({Source.CONTEXT}),
        ),
    }
)


@dataclass(frozen=True)
class CheckObservation:
    check: Literal[1, 2, 3, 4]
    met: bool
    evidence: tuple[ContentEvidence, ...]


@dataclass(frozen=True)
class RubricSample:
    canonical_video_id: str
    checks: tuple[CheckObservation, ...] = ()
    not_applicable_evidence: tuple[ContentEvidence, ...] = ()


@dataclass(frozen=True)
class RubricIssue:
    canonical_video_id: str
    check: int
    reason: Literal[
        "missing_check_evidence", "conflicting_check_evidence", "conflicting_applicability"
    ]
    met_refs: tuple[str, ...] = ()
    unmet_refs: tuple[str, ...] = ()
    context_refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class ContentEvaluation:
    dimension: Dimension
    status: Literal["qualitative", "unknown", "not_applicable"]
    level: str | None
    sample_size: int
    applicable_count: int
    complete_count: int
    evidence_refs: tuple[str, ...]
    missing_reason: str | None
    rubric_version: str = RUBRIC_VERSION
    score: None = None
    issues: tuple[RubricIssue, ...] = ()


def _checklist_anchor(checks: Mapping[int, bool]) -> int | None:
    # 0 分须四项均有依据地判为未满足，缺查一项就不能当零分。
    return sum(checks.values()) if set(checks) == {1, 2, 3, 4} else None


def evaluate_content(dimension: Dimension, samples: Iterable[RubricSample]) -> ContentEvaluation:
    """人工校准完成前只返回定性等级和证据覆盖。"""
    rubric = RUBRICS[dimension]
    seen: set[str] = set()
    anchors: list[int] = []
    evidence: list[ContentEvidence] = []
    issues: list[RubricIssue] = []
    applicable_count = 0
    assessed = False
    for sample in samples:
        video_id = sample.canonical_video_id
        if not video_id.strip() or video_id in seen:
            raise ValueError("内容评价的样本必须有唯一作品标识")
        seen.add(video_id)
        exemptions = [
            item
            for item in _for_work(video_id, sample.not_applicable_evidence)
            if item.source in rubric.exemption_sources
        ]
        checks: dict[int, dict[bool, list[ContentEvidence]]] = defaultdict(dict)
        partial_context: dict[int, list[ContentEvidence]] = defaultdict(list)
        for check in sample.checks:
            if (
                type(check.met) is not bool
                or type(check.check) is not int
                or check.check not in (1, 2, 3, 4)
            ):
                raise ValueError("内容评价的检查项或判断结论无效")
            following = _for_work(video_id, check.evidence)
            supporting = [item for item in following if item.source in rubric.sources]
            comparison = rubric.comparison_sources if check.check == 4 else frozenset()
            comparing = [item for item in following if item.source in comparison]
            evidence.extend((*supporting, *comparing))
            if supporting and (not comparison or comparing):
                checks[check.check].setdefault(check.met, []).extend((*supporting, *comparing))
            else:
                partial_context[check.check].extend((*supporting, *comparing))
        evidence.extend(exemptions)
        if exemptions and not checks:
            continue
        applicable_count += 1
        resolved = {}
        for index in (1, 2, 3, 4):
            sides = checks.get(index, {})
            context_refs = _refs(partial_context[index])
            if not sides:
                issues.append(
                    RubricIssue(
                        video_id, index, "missing_check_evidence", context_refs=context_refs
                    )
                )
                continue
            met_refs = _refs(sides.get(True, ()))
            unmet_refs = _refs(sides.get(False, ()))
            if exemptions:
                issues.append(
                    RubricIssue(
                        video_id,
                        index,
                        "conflicting_applicability",
                        met_refs,
                        unmet_refs,
                        _refs(exemptions),
                    )
                )
            if len(sides) == 2:
                issues.append(
                    RubricIssue(
                        video_id,
                        index,
                        "conflicting_check_evidence",
                        met_refs,
                        unmet_refs,
                        context_refs,
                    )
                )
            else:
                resolved[index] = next(iter(sides))
        if exemptions:
            # 适用性冲突影响整份样本，复核前不能用其中的局部结果分级。
            continue
        assessed |= bool(resolved)
        if (anchor := _checklist_anchor(resolved)) is not None:
            anchors.append(anchor)

    refs = _refs(evidence)
    review_reasons = {issue.reason for issue in issues}
    review_reason = next(
        (
            reason
            for reason in ("conflicting_check_evidence", "conflicting_applicability")
            if reason in review_reasons
        ),
        None,
    )
    if seen and not applicable_count:
        return ContentEvaluation(
            dimension, "not_applicable", None, len(seen), 0, 0, refs, "no_applicable_samples"
        )
    if not assessed:
        reason = review_reason or ("no_check_evidence" if seen else "no_samples")
        return ContentEvaluation(
            dimension,
            "unknown",
            None,
            len(seen),
            applicable_count,
            0,
            refs,
            reason,
            issues=tuple(issues),
        )
    if len(anchors) < applicable_count:
        return ContentEvaluation(
            dimension,
            "qualitative",
            "证据部分覆盖",
            len(seen),
            applicable_count,
            len(anchors),
            refs,
            review_reason or "incomplete_check_evidence",
            issues=tuple(issues),
        )
    level = ("未呈现", "较弱", "部分具备", "较充分", "充分")[median_low(anchors)]
    return ContentEvaluation(
        dimension, "qualitative", level, len(seen), applicable_count, len(anchors), refs, None
    )
