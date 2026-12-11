"""R11 选题建议，从同一报告内已核证的行动与作品选择创作角度。"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import Field

from app.account_diagnosis_contract import (
    DiagnosisActionCard,
    DiagnosisEvidence,
    DiagnosisEvidenceId,
    DiagnosisFinding,
    DiagnosisId,
    DiagnosisModel,
    DiagnosisModule,
    DiagnosisTopic,
)
from app.account_diagnosis_knowledge import KNOWLEDGE_RULES, Source
from app.account_diagnosis_profile import Topic

TOPIC_TARGET = 12


class TopicSampleHint(DiagnosisModel):
    platform: Literal["douyin"]
    canonicalAccountId: DiagnosisId
    canonicalVideoId: DiagnosisId
    evidenceRef: DiagnosisEvidenceId
    topic: Topic
    confidence: Literal["low"]


class TopicSampleCoverage(DiagnosisModel):
    target: Literal[5]
    actual: int = Field(ge=0, le=4, strict=True)
    missingReasons: tuple[
        Literal["R10_OWN_SAMPLE_INSUFFICIENT", "R10_SAMPLE_TOPIC_EVIDENCE_UNAVAILABLE"], ...
    ]


@dataclass(frozen=True)
class TopicAction:
    card: DiagnosisActionCard
    topic: Topic | None
    template_id: str | None
    template_version: str | None
    sample_hints: tuple[TopicSampleHint, ...] = ()
    sample_coverage: TopicSampleCoverage | None = None
    topic_evidence_refs: tuple[str, ...] | None = None
    topic_missing_reason: Literal["R10_TRIGGER_TOPIC_UNVERIFIED"] | None = None


@dataclass(frozen=True)
class TopicWork:
    """取自当前画像的题材标签及其证据，按规范账号和作品绑定。"""

    topic: Topic
    account_id: str
    video_id: str
    evidence_refs: tuple[str, ...]


@dataclass(frozen=True)
class TopicMaterial:
    """制作资料已通过发起者权限和来源核验，报告只展示类别。"""

    evidence_ref: str
    source: Source
    original_id: str


@dataclass(frozen=True)
class _Angle:
    titles: tuple[str, str, str]
    opening: str
    format: str
    duration: int
    purpose: str
    paired_source: Source | None = None


# 每个角度解决不同的拍摄问题，标题提供提问、做法或决策等不同切入点。
_ANGLES: dict[Topic, tuple[_Angle, _Angle]] = {
    Topic.BUDGET: (
        _Angle(
            ("一份自建房预算怎么读", "材料和人工费用分开核对", "看报价先找哪一栏"),
            "先展示可公开的预算清单，标出范围、时间和计价单位。",
            "清单画面＋旁白",
            35,
            "让观众学会读懂分项报价",
        ),
        _Angle(
            ("怎样比较两份自建房报价", "单价接近时还要核对什么", "报价项目如何统一口径"),
            "把两份已脱敏清单放在一起，先对齐本次要比较的一个项目。",
            "双清单对照",
            45,
            "让观众区分价格差异与计价范围差异",
            Source.PRICE_RECORD,
        ),
    ),
    Topic.CONSTRUCTION: (
        _Angle(
            ("到场怎么找到这个施工节点", "把施工节点拍清楚的顺序", "先拍全景还是直接拍细节"),
            "从当天实景定位节点，再切到有对应记录的近景。",
            "工地走拍",
            30,
            "让观众能在实景里定位要看的节点",
        ),
        _Angle(
            ("施工检查记录怎么看", "从一条检查记录回看现场", "这个节点检查完如何记录"),
            "把现场画面与同一节点的检查记录并排，点出要复核的一项。",
            "实景与记录对照",
            40,
            "让观众理解怎样复核检查过程",
        ),
    ),
    Topic.PITFALLS: (
        _Angle(
            ("签约前先核对哪一栏", "用一张清单确认施工范围", "遇到约定不清晰的条目怎么问"),
            "展示一项可核对的约定，再圈出容易漏看的范围。",
            "清单讲解",
            25,
            "把笼统的避坑提醒变成一条可操作的核对动作",
        ),
        _Angle(
            ("看不懂约定时该问什么", "把一条模糊说法问具体", "用两个问法核实同一个风险"),
            "在脱敏材料中读出一个待澄清的说法，请观众先选一种问法。",
            "问答演示",
            35,
            "示范如何把待核实的风险问清楚",
        ),
    ),
    Topic.FLOOR_PLAN: (
        _Angle(
            ("从进门到厨房怎么走", "拿一张平面图核对日常动线", "用一条路线检验户型"),
            "在已核对版本的图纸上从入口画出一条路线。",
            "图纸标注",
            30,
            "让观众沿具体路线理解日常需求",
        ),
        _Angle(
            ("两个户型方案如何取舍", "同一需求怎样比较两处布局", "选平面方案前先确定哪项需求"),
            "先讲清一个已知使用需求，再用图纸对照不同安排。",
            "图纸方案对照",
            45,
            "把方案差异对应到具体使用条件",
            Source.VISUAL,
        ),
    ),
    Topic.CASE_STUDY: (
        _Angle(
            ("一个项目从哪项需求讲起", "从可核画面讲清案例背景", "看案例先问它解决什么需求"),
            "先用已核对来源的画面交代案例需求，并标明素材性质。",
            "案例图解",
            35,
            "让观众先读懂案例的适用场景",
        ),
        _Angle(
            ("这个案例在哪一步作取舍", "用阶段对照解释一个方案决定", "案例展示中怎样看出设计选择"),
            "选一处能核对的阶段变化，说明当时要解决的具体问题。",
            "阶段画面对照",
            45,
            "解释一项真实可复核的项目决定",
            Source.VISUAL,
        ),
    ),
    Topic.RENOVATION: (
        _Angle(
            ("怎样拍清同一空间的前后变化", "从同一机位看改造取舍", "前后对比先核对哪个位置"),
            "并排展示同一位置的已核实画面，分别标注阶段。",
            "同机位前后对照",
            30,
            "用可复核的视角呈现改造变化",
            Source.REAL_MEDIA,
        ),
        _Angle(
            ("改造之前怎么说清使用问题", "从原始记录还原一次改造决定", "老房改造先确认什么需求"),
            "用实景标出原有问题，再讲对应材料记录了什么。",
            "改造过程回顾",
            40,
            "说明改造需求怎样影响过程中的选择",
        ),
    ),
    Topic.TRUST: (
        _Angle(
            ("验收时怎样公开核对过程", "带观众读一条可公开的验收记录", "验收记录应该从哪一项讲起"),
            "打开获准公开并脱敏的记录，指出本次核对范围。",
            "过程记录讲解",
            35,
            "用可核对的过程支撑可信表达",
        ),
        _Angle(
            ("记录能说明哪些项目情况", "怎样讲清过程与结果的边界", "展示工地记录前先确认哪些信息"),
            "从一条可追溯记录出发，只圈出画面和记录共同支持的部分。",
            "记录标注＋解说",
            40,
            "让观众知道公开记录能核实的范围",
        ),
    ),
    Topic.HOMECOMING: (
        _Angle(
            ("回乡建房先讨论什么", "从一次家庭讨论讲起", "为什么先谈使用需求再看方案"),
            "从有记录的一次选项讨论切入，说明参与者面对的需求。",
            "口述故事",
            35,
            "用有来源的细节交代建房故事的起点",
        ),
        _Angle(
            ("回乡建房遇到取舍怎么讲", "一个选择如何改变后续方案", "回看返乡建房时的一次决定"),
            "先亮出两个有依据的选择，再讲后来采用其中一个的条件。",
            "选择对照叙事",
            45,
            "让故事围绕可复核的选择和影响展开",
        ),
    ),
}

_MATERIAL_NAMES = {
    Source.PRICE_RECORD: "可核对的预算或报价记录",
    Source.TECHNICAL_RECORD: "与本次拍摄对应的技术记录",
    Source.REAL_MEDIA: "可核验归属的实景素材",
    Source.VISUAL: "已标明性质的图纸或画面",
    Source.CONTEXT: "可核对的情境或项目背景资料",
}


def _work_refs(work: TopicWork, by_ref: dict[str, DiagnosisEvidence]) -> list[str]:
    return [
        ref
        for ref in work.evidence_refs
        if ref in by_ref
        and by_ref[ref].canonicalAccountId == work.account_id
        and by_ref[ref].canonicalVideoId == work.video_id
    ]


def build_topics(
    *,
    account_id: str,
    actions: Sequence[TopicAction],
    works: Sequence[TopicWork],
    evidence: Sequence[DiagnosisEvidence],
    authorized_peer_frames: Collection[str] = (),
    authorized_materials: Sequence[TopicMaterial] = (),
) -> DiagnosisModule[list[DiagnosisTopic]]:
    """按行动顺序选择。许可集合由同版报告服务端实时核验后传入。"""
    by_ref = {row.evidenceId: row for row in evidence if row.status == "available"}
    missing_reasons: list[str] = []
    results: list[DiagnosisTopic] = []
    covered: set[Topic] = set()
    # 每张卡的主要建议先落位，然后补本账号与该行动都有证据支持的其他题材。
    for primary in (True, False):
        for action in actions:
            if action.card.actionId == "collect-baseline":
                if primary:
                    results.extend(_topics_from_hints(action, account_id, by_ref, covered))
                    coverage = action.sample_coverage
                    if coverage and "R10_OWN_SAMPLE_INSUFFICIENT" in coverage.missingReasons:
                        missing_reasons.append("可核题材作品未达到行动的基线样本目标。")
                    if (
                        coverage
                        and "R10_SAMPLE_TOPIC_EVIDENCE_UNAVAILABLE" in coverage.missingReasons
                    ):
                        missing_reasons.append("本次未取得可用于试拍的题材证据。")
                continue
            results.extend(
                _topics_for_action(
                    action,
                    primary=primary,
                    account_id=account_id,
                    works=works,
                    by_ref=by_ref,
                    covered=covered,
                    authorized_peer_frames=authorized_peer_frames,
                    authorized_materials=authorized_materials,
                )
            )
            if len(results) >= TOPIC_TARGET:
                return DiagnosisModule(status="available", data=results[:TOPIC_TARGET])
    reason = f"有行动和作品证据支持的不同选题共 {len(results)} 个，目标 {TOPIC_TARGET} 个。"
    missing_reasons = [reason, *dict.fromkeys(missing_reasons)]
    if not results:
        return DiagnosisModule(status="unavailable", missingReasons=missing_reasons)
    return DiagnosisModule(status="partial", data=results, missingReasons=missing_reasons)


def _topics_for_action(
    action: TopicAction,
    *,
    primary: bool,
    account_id: str,
    works: Sequence[TopicWork],
    by_ref: dict[str, DiagnosisEvidence],
    covered: set[Topic],
    authorized_peer_frames: Collection[str],
    authorized_materials: Sequence[TopicMaterial],
) -> list[DiagnosisTopic]:
    if action.card.problem.kind not in ("observed", "confirmed"):
        return []
    if action.topic is None:
        # 标题实验可从同卡已核作品各取一个题材，卡片无需先有过半作品支持的统一题材。
        if (
            primary
            or action.card.actionId != "baseline-experiment"
            or action.topic_missing_reason != "R10_TRIGGER_TOPIC_UNVERIFIED"
            or action.template_id is not None
            or action.template_version is not None
        ):
            return []
    else:
        primary_rule = KNOWLEDGE_RULES[action.topic]
        if (action.template_id, action.template_version) != (
            primary_rule.template_id,
            primary_rule.version,
        ):
            return []
    own_refs = [
        ref
        for ref in action.card.problem.evidenceRefs
        if ref in by_ref and by_ref[ref].canonicalAccountId == account_id
    ]
    if not own_refs:
        return []
    problem_videos = {by_ref[ref].canonicalVideoId for ref in own_refs}
    topic_basis: list[str] = []
    if primary and action.topic_evidence_refs is not None:
        topic_basis = [
            ref
            for ref in action.topic_evidence_refs
            if ref in by_ref
            and by_ref[ref].canonicalAccountId == account_id
            and by_ref[ref].canonicalVideoId in problem_videos
        ]
        problem_videos.intersection_update(by_ref[ref].canonicalVideoId for ref in topic_basis)
    topics = (
        (action.topic,)
        if primary and action.topic is not None
        else tuple(t for t in Topic if t != action.topic)
    )
    results: list[DiagnosisTopic] = []
    for topic in topics:
        if topic in covered:
            continue
        rule = KNOWLEDGE_RULES[topic]
        # 主模板和补充模板都须在本卡触发作品内找到题材依据。
        work_refs = [
            ref
            for work in works
            if work.topic == topic
            and work.account_id == account_id
            and work.video_id in problem_videos
            for ref in _work_refs(work, by_ref)
        ]
        if not work_refs:
            continue
        peer_refs: list[str] = []
        for work in works:
            if work.topic != topic or work.account_id == account_id:
                continue
            matching = _work_refs(work, by_ref)
            frame = next(
                (
                    ref
                    for ref in action.card.referenceEvidenceRefs
                    if ref in authorized_peer_frames
                    and ref in by_ref
                    and by_ref[ref].canonicalAccountId == work.account_id
                    and by_ref[ref].canonicalVideoId == work.video_id
                    and by_ref[ref].source == "media"
                    and by_ref[ref].timeMs is not None
                ),
                None,
            )
            if matching and frame is not None:
                peer_refs.extend([*matching, frame])
        material_bindings: dict[tuple[Source, str], set[str]] = {}
        for item in authorized_materials:
            if (
                item.source in rule.required_sources
                and item.original_id.strip()
                and item.evidence_ref in work_refs
                and by_ref[item.evidence_ref].canonicalAccountId == account_id
            ):
                material_bindings.setdefault((item.source, item.evidence_ref), set()).add(
                    item.original_id.strip()
                )
        materials: dict[Source, set[str]] = {}
        for (source, _), originals in material_bindings.items():
            # 同一证据若产生冲突的原件归属，先把这条引用从可用素材中移除。
            if len(originals) == 1:
                materials.setdefault(source, set()).update(originals)
        matched_videos = {by_ref[ref].canonicalVideoId for ref in work_refs}
        refs = list(
            dict.fromkeys(
                [
                    *own_refs,
                    *work_refs,
                    *peer_refs,
                    *(ref for ref in topic_basis if by_ref[ref].canonicalVideoId in matched_videos),
                ]
            )
        )
        for index, angle in enumerate(_ANGLES[topic], start=1):
            material_lines = []
            for source in sorted(rule.required_sources):
                required = 2 if source == angle.paired_source else 1
                available = len(materials.get(source, ()))
                if available >= required:
                    status = "已有授权"
                elif required == 1:
                    status = "缺项，请补充"
                else:
                    status = f"缺项，需 {required} 份且已有 {available} 份授权"
                material_lines.append(f"{status}：{_MATERIAL_NAMES[source]}")
            results.append(
                _render_topic(action, topic, index, refs, material_lines, uses_peer=bool(peer_refs))
            )
        covered.add(topic)
    return results


def _topics_from_hints(
    action: TopicAction,
    account_id: str,
    by_ref: dict[str, DiagnosisEvidence],
    covered: set[Topic],
) -> list[DiagnosisTopic]:
    coverage = action.sample_coverage
    if (
        coverage is None
        or not coverage.actual
        or action.card.problem.kind not in ("observed", "confirmed")
    ):
        return []
    hints = action.sample_hints
    if len(hints) != coverage.actual or len(
        {(h.platform, h.canonicalAccountId, h.canonicalVideoId) for h in hints}
    ) != len(hints):
        return []
    results: list[DiagnosisTopic] = []
    for hint in hints:
        row = by_ref.get(hint.evidenceRef)
        if (
            hint.topic in covered
            or row is None
            or hint.evidenceRef not in action.card.problem.evidenceRefs
            or row.platform != hint.platform
            or row.canonicalAccountId != account_id
            or hint.canonicalAccountId != account_id
            or row.canonicalVideoId != hint.canonicalVideoId
        ):
            continue
        rule = KNOWLEDGE_RULES[hint.topic]
        materials = [
            f"缺项，请补充：{_MATERIAL_NAMES[source]}" for source in sorted(rule.required_sources)
        ]
        results.append(
            _render_topic(action, hint.topic, 1, [hint.evidenceRef], materials, low_confidence=True)
        )
        covered.add(hint.topic)
    return results


def _render_topic(
    action: TopicAction,
    topic: Topic,
    index: int,
    refs: list[str],
    materials: list[str],
    *,
    uses_peer: bool = False,
    low_confidence: bool = False,
) -> DiagnosisTopic:
    rule = KNOWLEDGE_RULES[topic]
    angle = _ANGLES[topic][index - 1]
    basis = (
        "根据当前可核的本人作品标题提出试拍方向。"
        if low_confidence
        else f"{action.card.problem.text.rstrip('。')}。"
    )
    rationale = (
        f"{basis}"
        f"这个拍摄角度可{angle.purpose}。"
        f"适用条件：{rule.applicable_when}避免：{rule.disabled_when}{rule.risk}"
    )
    if low_confidence:
        rationale += "仅依据少量本人作品的可核标题作低置信试拍建议。"
    if uses_peer:
        rationale += "同行作品可借鉴表达方式，拍摄须另选有权素材。"
    return DiagnosisTopic(
        topicId=f"{rule.template_id}-{index}",
        actionIds=[action.card.actionId],
        titleCandidates=list(angle.titles),
        opening=angle.opening,
        format=angle.format,
        durationSeconds=angle.duration,
        materials=materials,
        evidenceRefs=refs,
        rationale=DiagnosisFinding(
            kind="inferred",
            confidence="low" if low_confidence else None,
            text=rationale,
            evidenceRefs=refs,
        ),
    )
