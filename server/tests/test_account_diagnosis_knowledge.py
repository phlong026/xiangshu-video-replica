from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.account_diagnosis_contract import (
    DiagnosisActionCard,
    DiagnosisEvidence,
    DiagnosisFinding,
)
from app.account_diagnosis_knowledge import (
    KNOWLEDGE_RULES,
    RUBRIC_VERSION,
    RUBRICS,
    CheckObservation,
    ClaimKind,
    ContentEvidence,
    Dimension,
    RubricSample,
    Source,
    _checklist_anchor,
    assess_claim,
    assess_template,
    evaluate_content,
)
from app.account_diagnosis_profile import Topic
from app.account_diagnosis_topics import (
    TopicAction,
    TopicMaterial,
    TopicSampleCoverage,
    TopicSampleHint,
    TopicWork,
    build_topics,
)


def ev(source: Source, *, video: str = "own-1") -> ContentEvidence:
    return ContentEvidence(f"{video}-{source}", video, source)


@pytest.mark.parametrize(
    ("topic", "sources"),
    [
        (Topic.BUDGET, (Source.PRICE_RECORD,)),
        (Topic.CONSTRUCTION, (Source.REAL_MEDIA, Source.TECHNICAL_RECORD)),
        (Topic.PITFALLS, (Source.CONTEXT,)),
        (Topic.FLOOR_PLAN, (Source.TECHNICAL_RECORD, Source.VISUAL)),
        (Topic.CASE_STUDY, (Source.CONTEXT, Source.VISUAL)),
        (Topic.RENOVATION, (Source.REAL_MEDIA, Source.CONTEXT)),
        (Topic.TRUST, (Source.REAL_MEDIA, Source.CONTEXT)),
        (Topic.HOMECOMING, (Source.CONTEXT,)),
    ],
)
def test_each_rule_is_versioned_and_requires_suitable_materials(
    topic: Topic, sources: tuple[Source, ...]
) -> None:
    assert set(KNOWLEDGE_RULES) == set(Topic)
    assert len({rule.template_id for rule in KNOWLEDGE_RULES.values()}) == 8
    rule = KNOWLEDGE_RULES[topic]
    assert rule.version == RUBRIC_VERSION
    assert all(
        (
            rule.title,
            rule.hook,
            rule.cover,
            rule.example,
            rule.applicable_when,
            rule.disabled_when,
            rule.risk,
        )
    )
    assert len(rule.structure) == 3
    assert rule.required_sources == frozenset(sources)

    evidence = tuple(ev(source) for source in sources)
    allowed = assess_template(
        topic, video_id="own-1", evidence=evidence, conflict="clear", prohibited=False
    )
    assert allowed.status == "supported"
    assert allowed.evidence_refs == tuple(item.ref for item in evidence)
    disallowed = assess_template(
        topic, video_id="own-1", evidence=evidence, conflict="clear", prohibited=True
    )
    assert disallowed.status == "discarded"
    assert disallowed.reason == "prohibited_use"
    missing = assess_template(
        topic, video_id="own-1", evidence=evidence[:-1], conflict="clear", prohibited=False
    )
    assert missing.status == "unknown"
    assert missing.reason == "missing_required_evidence"


@pytest.mark.parametrize(
    ("claim", "source"),
    [
        ("technical", Source.TECHNICAL_RECORD),
        ("price", Source.PRICE_RECORD),
        ("duration", Source.SCHEDULE_RECORD),
        ("real_case", Source.REAL_MEDIA),
    ],
)
def test_fact_requires_verified_source_and_same_work(claim: ClaimKind, source: Source) -> None:
    detached = (ev(Source.ASR), ev(Source.OCR), ev(Source.VISUAL), ev(source, video="other-work"))
    missing = assess_claim(claim, video_id="own-1", evidence=detached, conflict="clear")
    assert missing.status == "unknown"
    assert missing.reason == "missing_required_evidence"
    assert missing.evidence_refs == ("own-1-asr", "own-1-ocr", "own-1-visual")

    verified = ev(source)
    supported = assess_claim(
        claim, video_id="own-1", evidence=(*detached, verified), conflict="clear"
    )
    assert supported.status == "supported"
    assert supported.evidence_refs == (verified.ref,)


def test_conflict_requires_review_then_clearance_and_retains_discarded_evidence() -> None:
    evidence = (ev(Source.ASR), ev(Source.VISUAL), ev(Source.TECHNICAL_RECORD))
    initial = assess_claim("technical", video_id="own-1", evidence=evidence, conflict="unchecked")
    pending = assess_claim(
        "technical", video_id="own-1", evidence=evidence, conflict="needs_review"
    )
    unresolved = assess_claim(
        "technical", video_id="own-1", evidence=evidence, conflict="unresolved"
    )
    cleared = assess_claim("technical", video_id="own-1", evidence=evidence, conflict="clear")
    assert (initial.status, initial.reason) == ("unknown", "evidence_not_checked")
    assert (pending.status, pending.reason) == ("review_required", "recheck_media_evidence")
    assert (unresolved.status, unresolved.reason) == ("discarded", "conflicting_evidence")
    assert pending.evidence_refs == unresolved.evidence_refs == tuple(item.ref for item in evidence)
    assert cleared.status == "supported"


@pytest.mark.parametrize("source", [Source.RENDER, Source.AI_MEDIA])
def test_illustrations_discard_real_case_claim_but_can_support_disclosed_case_template(
    source: Source,
) -> None:
    media = (ev(Source.VISUAL), ev(source))
    alleged_real = assess_claim(
        "real_case", video_id="own-1", evidence=(*media, ev(Source.REAL_MEDIA)), conflict="clear"
    )
    assert (alleged_real.status, alleged_real.reason) == ("discarded", "prohibited_use")
    disclosed = assess_template(
        Topic.CASE_STUDY,
        video_id="own-1",
        evidence=(*media, ev(Source.CONTEXT)),
        conflict="clear",
        prohibited=False,
    )
    assert disclosed.status == "supported"


@pytest.mark.parametrize("met", [0, 1, 2, 3, 4])
def test_zero_to_four_anchors_require_every_check(met: int) -> None:
    checks = {i: i <= met for i in range(1, 5)}
    assert _checklist_anchor(checks) == met
    del checks[1]
    assert _checklist_anchor(checks) is None


def test_complete_rating_reports_qualitative_levels_for_uncalibrated_rubric() -> None:
    title = ev(Source.TITLE)
    visual = ev(Source.VISUAL)

    def sample(met: bool) -> RubricSample:
        return RubricSample(
            "own-1",
            (
                CheckObservation(1, met, (title,)),
                CheckObservation(2, met, (title,)),
                CheckObservation(3, met, (title,)),
                CheckObservation(4, met, (title, visual)),
            ),
        )

    assert set(RUBRICS) == set(Dimension)
    full = evaluate_content(Dimension.TITLE, [sample(True)])
    weak = evaluate_content(Dimension.TITLE, [sample(False)])
    assert full.level == "充分"
    assert weak.level == "未呈现"
    assert full.score is weak.score is None
    assert full.status == weak.status == "qualitative"
    assert full.evidence_refs == (title.ref, visual.ref)
    assert full.complete_count == full.applicable_count == full.sample_size == 1
    assert full.rubric_version == RUBRIC_VERSION


def test_missing_and_cross_work_checks_are_null_and_do_not_increase_coverage() -> None:
    missing = evaluate_content(Dimension.TITLE, ())
    only_foreign = RubricSample(
        "own-1", (CheckObservation(1, True, (ev(Source.TITLE, video="foreign"),)),)
    )
    unknown = evaluate_content(Dimension.TITLE, [only_foreign])
    # 标题和正文一致性须有同作品正文证据，标题自身不足以核对。
    local = ev(Source.TITLE)
    partial = evaluate_content(
        Dimension.TITLE,
        [
            RubricSample(
                "own-1",
                (
                    CheckObservation(1, True, (local,)),
                    CheckObservation(2, True, (local,)),
                    CheckObservation(3, True, (local,)),
                    CheckObservation(4, True, (local, ev(Source.ASR, video="foreign"))),
                ),
            ),
        ],
    )
    assert missing.status == unknown.status == "unknown"
    assert missing.missing_reason == "no_samples"
    assert unknown.missing_reason == "no_check_evidence"
    assert unknown.evidence_refs == ()
    assert partial.status == "qualitative"
    assert partial.missing_reason == "incomplete_check_evidence"
    assert partial.evidence_refs == (local.ref,)
    assert partial.complete_count == 0
    assert missing.score is unknown.score is partial.score is None


def test_evidenced_not_applicable_excludes_sample_from_content_denominator() -> None:
    still = RubricSample("still", not_applicable_evidence=(ev(Source.AUDIO, video="still"),))
    audio = ev(Source.AUDIO)
    spoken = RubricSample(
        "own-1",
        (
            CheckObservation(1, True, (audio,)),
            CheckObservation(2, True, (audio,)),
            CheckObservation(3, False, (audio,)),
            CheckObservation(4, True, (audio,)),
        ),
    )
    unavailable = evaluate_content(Dimension.DELIVERY, [still])
    result = evaluate_content(Dimension.DELIVERY, [still, spoken])
    assert unavailable.status == "not_applicable"
    assert unavailable.score is None
    assert result.status == "qualitative"
    assert result.level == "较充分"
    assert (result.sample_size, result.applicable_count, result.complete_count) == (2, 1, 1)


def test_conflicting_assessments_are_not_counted_as_complete_or_zero() -> None:
    visual = ev(Source.VISUAL)
    sample = RubricSample(
        "own-1",
        (
            CheckObservation(1, True, (visual,)),
            CheckObservation(1, False, (visual,)),
        ),
    )
    result = evaluate_content(Dimension.VISUAL, [sample])
    assert (result.status, result.missing_reason, result.score) == (
        "unknown",
        "conflicting_check_evidence",
        None,
    )
    assert result.complete_count == 0
    assert result.evidence_refs == (visual.ref,)


@pytest.mark.parametrize("dimension", list(Dimension))
def test_partial_rubric_keeps_conflict_and_missing_check_references(dimension: Dimension) -> None:
    first, second = "own-1", "complete"
    rubric = RUBRICS[dimension]
    source = min(rubric.sources)
    valid = ContentEvidence("check-1", first, source)
    yes = ContentEvidence("claim-present", first, source)
    no = ContentEvidence("claim-absent", first, source)
    unrelated = ContentEvidence("cross-work", second, source)
    partial = RubricSample(
        first,
        (
            CheckObservation(1, True, (valid,)),
            CheckObservation(2, True, (yes, unrelated)),
            CheckObservation(2, False, (no,)),
        ),
    )
    complete_evidence = (ev(source, video=second),)
    if rubric.comparison_sources:
        complete_evidence += (ev(min(rubric.comparison_sources), video=second),)
    complete = RubricSample(
        second,
        (
            CheckObservation(1, False, complete_evidence),
            CheckObservation(2, False, complete_evidence),
            CheckObservation(3, False, complete_evidence),
            CheckObservation(4, False, complete_evidence),
        ),
    )
    result = evaluate_content(dimension, [partial, complete])
    assert result.missing_reason == "conflicting_check_evidence"
    assert result.status == "qualitative"
    assert (result.sample_size, result.applicable_count, result.complete_count, result.score) == (
        2,
        2,
        1,
        None,
    )
    assert "cross-work" not in result.evidence_refs
    assert [(item.canonical_video_id, item.check, item.reason) for item in result.issues] == [
        (first, 2, "conflicting_check_evidence"),
        (first, 3, "missing_check_evidence"),
        (first, 4, "missing_check_evidence"),
    ]
    conflict = result.issues[0]
    assert (conflict.met_refs, conflict.unmet_refs) == (("claim-present",), ("claim-absent",))
    assert not result.issues[1].context_refs
    assert not result.issues[2].context_refs
    final = evaluate_content(dimension, [complete])
    assert (final.level, final.complete_count, final.score, final.issues) == ("未呈现", 1, None, ())


def test_applicability_conflict_and_normal_exemption_keep_distinct_context() -> None:
    context = ev(Source.CONTEXT)
    visual = ev(Source.VISUAL)
    disputed = RubricSample("own-1", (CheckObservation(1, True, (visual,)),), (context,))
    exempt = RubricSample("brand", not_applicable_evidence=(ev(Source.CONTEXT, video="brand"),))
    result = evaluate_content(Dimension.CALL_TO_ACTION, [disputed, exempt])
    assert (result.status, result.missing_reason, result.score) == (
        "unknown",
        "conflicting_applicability",
        None,
    )
    assert (result.sample_size, result.applicable_count, result.complete_count) == (2, 1, 0)
    (conflict, *missing) = result.issues
    assert (
        conflict.canonical_video_id,
        conflict.check,
        conflict.met_refs,
        conflict.context_refs,
    ) == (
        "own-1",
        1,
        (visual.ref,),
        (context.ref,),
    )
    assert [(item.check, item.reason) for item in missing] == [
        (2, "missing_check_evidence"),
        (3, "missing_check_evidence"),
        (4, "missing_check_evidence"),
    ]
    assert "brand-context" in result.evidence_refs
    assert all(item.canonical_video_id == "own-1" for item in result.issues)


def test_missing_comparison_keeps_only_same_work_context() -> None:
    title = ev(Source.TITLE)
    verdict = evaluate_content(
        Dimension.TITLE,
        [
            RubricSample(
                "own-1", (CheckObservation(4, True, (title, ev(Source.OCR, video="foreign"))),)
            )
        ],
    )
    assert (verdict.status, verdict.missing_reason, verdict.score) == (
        "unknown",
        "no_check_evidence",
        None,
    )
    assert verdict.evidence_refs == (title.ref,)
    assert [(item.check, item.reason, item.context_refs) for item in verdict.issues] == [
        (1, "missing_check_evidence", ()),
        (2, "missing_check_evidence", ()),
        (3, "missing_check_evidence", ()),
        (4, "missing_check_evidence", (title.ref,)),
    ]


def test_duplicate_rubric_sample_is_rejected() -> None:
    with pytest.raises(ValueError, match="唯一作品标识"):
        evaluate_content(Dimension.VISUAL, [RubricSample("same"), RubricSample("same")])


TOPIC_EVIDENCE_DATE = datetime(2026, 11, 22, 12, tzinfo=UTC)


def _topic_action(
    topic: Topic,
    action_id: str,
    *,
    problem_ref: str = "own-problem",
    peer_refs: list[str] | None = None,
) -> TopicAction:
    rule = KNOWLEDGE_RULES[topic]
    return TopicAction(
        card=DiagnosisActionCard(
            actionId=action_id,
            priority="P0",
            problem=DiagnosisFinding(
                kind="observed", text="证据样本内已观察的问题", evidenceRefs=[problem_ref]
            ),
            steps=["核对并试拍"],
            acceptance="核对试拍记录",
            referenceEvidenceRefs=peer_refs or [],
        ),
        topic=topic,
        template_id=rule.template_id,
        template_version=rule.version,
    )


def _topic_evidence(
    ref: str, account: str, video: str, *, media: bool = False
) -> DiagnosisEvidence:
    return DiagnosisEvidence(
        evidenceId=ref,
        platform="douyin",
        canonicalAccountId=account,
        canonicalVideoId=video,
        capturedAt=TOPIC_EVIDENCE_DATE,
        source="media" if media else "authorized",
        timeMs=1000 if media else None,
    )


def test_topics_cap_at_twelve_and_keep_action_order() -> None:
    actions = [
        _topic_action(topic, f"action-{i}", problem_ref=f"own-{i}") for i, topic in enumerate(Topic)
    ]
    works = [TopicWork(topic, "own", f"video-{i}", (f"own-{i}",)) for i, topic in enumerate(Topic)]
    rows = [
        _topic_evidence("own-problem", "own", "video-problem"),
        *(_topic_evidence(f"own-{i}", "own", f"video-{i}") for i, _ in enumerate(Topic)),
    ]

    module = build_topics(account_id="own", actions=actions, works=works, evidence=rows)

    assert module.status == "available"
    assert module.missingReasons == []
    assert module.data is not None
    assert len({topic.topicId for topic in module.data}) == len(module.data) == 12
    assert len({title for topic in module.data for title in topic.titleCandidates}) == 36
    for i, topic in enumerate(module.data):
        assert topic.actionIds == [f"action-{i // 2}"]
        assert topic.evidenceRefs == [f"own-{i // 2}"]
        assert topic.rationale.evidenceRefs == topic.evidenceRefs
        assert topic.rationale.kind == "inferred"
        assert topic.opening and topic.format and topic.durationSeconds
        assert all("缺项" in material for material in topic.materials)


def test_topics_keep_actual_count_and_do_not_repeat_a_theme_across_cards() -> None:
    actions = [
        _topic_action(Topic.BUDGET, "topic-pool", peer_refs=["peer-frame"]),
        _topic_action(Topic.BUDGET, "cadence"),
    ]
    works = [
        TopicWork(Topic.BUDGET, "own", "own-video", ("own-budget",)),
        TopicWork(Topic.BUDGET, "peer", "peer-video", ("peer-topic",)),
    ]
    rows = [
        _topic_evidence("own-problem", "own", "own-video"),
        _topic_evidence("own-budget", "own", "own-video"),
        _topic_evidence("peer-topic", "peer", "peer-video"),
        _topic_evidence("peer-frame", "peer", "peer-video", media=True),
    ]

    module = build_topics(
        account_id="own",
        actions=actions,
        works=works,
        evidence=rows,
        authorized_peer_frames={"peer-frame"},
        authorized_materials=[
            TopicMaterial("own-budget", Source.PRICE_RECORD, "own-quote"),
            TopicMaterial("peer-topic", Source.PRICE_RECORD, "peer-quote"),
        ],
    )

    assert module.status == "partial"
    assert module.missingReasons == ["有行动和作品证据支持的不同选题共 2 个，目标 12 个。"]
    assert module.data is not None
    for topic in module.data:
        assert topic.actionIds == ["topic-pool"]
        assert topic.evidenceRefs == ["own-problem", "own-budget", "peer-topic", "peer-frame"]
    assert module.data[0].materials == ["已有授权：可核对的预算或报价记录"]
    assert module.data[1].materials == ["缺项，需 2 份且已有 1 份授权：可核对的预算或报价记录"]


@pytest.mark.parametrize("has_primary", [True, False])
def test_single_baseline_action_can_support_twelve_grounded_topics(has_primary: bool) -> None:
    # R10 主创作意图只携带一个题材，其他题材必须仍有该行动的作品证据。
    seed = _topic_action(Topic.BUDGET, "baseline-experiment")
    works = [TopicWork(topic, "own", f"video-{i}", (f"own-{i}",)) for i, topic in enumerate(Topic)]
    evidence = [_topic_evidence(f"own-{i}", "own", f"video-{i}") for i, _ in enumerate(Topic)]
    problem = DiagnosisFinding(
        kind="observed",
        text="已取得用于试拍的标题样本",
        evidenceRefs=[row.evidenceId for row in evidence[:6]],
    )
    action = TopicAction(
        seed.card.model_copy(update={"problem": problem}),
        seed.topic if has_primary else None,
        seed.template_id if has_primary else None,
        seed.template_version if has_primary else None,
        topic_evidence_refs=(evidence[0].evidenceId,) if has_primary else (),
        topic_missing_reason=None if has_primary else "R10_TRIGGER_TOPIC_UNVERIFIED",
    )

    module = build_topics(account_id="own", actions=[action], works=works, evidence=evidence)

    assert module.status == "available"
    assert module.data is not None
    assert len(module.data) == 12
    assert all(topic.actionIds == ["baseline-experiment"] for topic in module.data)
    assert all("own-6" not in topic.evidenceRefs for topic in module.data)


def test_current_primary_topic_requires_the_explicit_same_action_witness() -> None:
    seed = _topic_action(Topic.BUDGET, "topic-pool", problem_ref="budget")
    module = build_topics(
        account_id="own",
        actions=[
            TopicAction(
                seed.card,
                seed.topic,
                seed.template_id,
                seed.template_version,
                topic_evidence_refs=("outside-trigger",),
            )
        ],
        works=[TopicWork(Topic.BUDGET, "own", "recent", ("budget",))],
        evidence=[
            _topic_evidence("budget", "own", "recent"),
            _topic_evidence("outside-trigger", "own", "old"),
        ],
    )
    assert module.status == "unavailable"


def test_topics_drop_revoked_unbound_and_cross_work_sources() -> None:
    action = _topic_action(Topic.PITFALLS, "topic-pool", peer_refs=["peer-frame", "other-work"])
    rows = [
        _topic_evidence("own-problem", "own", "own-video"),
        _topic_evidence("peer-topic", "peer", "peer-video"),
        _topic_evidence("peer-frame", "peer", "peer-video", media=True),
        _topic_evidence("other-work", "peer", "different-video", media=True),
        _topic_evidence("unbound-frame", "peer", "peer-video", media=True),
    ]
    params = {
        "account_id": "own",
        "actions": [action],
        "works": [TopicWork(Topic.PITFALLS, "peer", "peer-video", ("peer-topic",))],
        "evidence": rows,
    }

    module = build_topics(**params, authorized_peer_frames={"other-work", "unbound-frame"})

    assert module.status == "unavailable"
    assert module.data is None
    assert module.missingReasons == ["有行动和作品证据支持的不同选题共 0 个，目标 12 个。"]


def test_topics_require_current_template_and_own_problem_evidence() -> None:
    action = _topic_action(Topic.PITFALLS, "topic-pool", problem_ref="peer-problem")
    rows = [
        _topic_evidence("peer-problem", "peer", "peer-video"),
        _topic_evidence("own-topic", "own", "own-video"),
    ]
    module = build_topics(
        account_id="own",
        actions=[action, TopicAction(action.card, Topic.PITFALLS, "villa-pitfalls", "old")],
        works=[TopicWork(Topic.PITFALLS, "own", "own-video", ("own-topic",))],
        evidence=rows,
    )

    assert module.status == "unavailable"


def test_topics_drop_primary_template_whose_works_do_not_support_this_action() -> None:
    action = _topic_action(Topic.RENOVATION, "topic-pool", problem_ref="budget")
    module = build_topics(
        account_id="own",
        actions=[action],
        works=[
            TopicWork(Topic.BUDGET, "own", "recent", ("budget",)),
            TopicWork(Topic.RENOVATION, "own", "old", ("renovation",)),
        ],
        evidence=[
            _topic_evidence("budget", "own", "recent"),
            _topic_evidence("renovation", "own", "old"),
        ],
    )
    assert [topic.topicId for topic in module.data or []] == ["villa-budget-1", "villa-budget-2"]
    assert all(topic.evidenceRefs == ["budget"] for topic in module.data or [])


def test_budget_brief_keeps_individual_quote_constraint() -> None:
    module = build_topics(
        account_id="own",
        actions=[_topic_action(Topic.BUDGET, "topic-pool", problem_ref="budget")],
        works=[TopicWork(Topic.BUDGET, "own", "recent", ("budget",))],
        evidence=[_topic_evidence("budget", "own", "recent")],
    )
    assert module.data
    assert all(KNOWLEDGE_RULES[Topic.BUDGET].risk in topic.rationale.text for topic in module.data)


@pytest.mark.parametrize("distinct", [False, True])
def test_budget_comparison_counts_authorized_originals_not_evidence_aliases(
    distinct: bool,
) -> None:
    module = build_topics(
        account_id="own",
        actions=[_topic_action(Topic.BUDGET, "topic-pool", problem_ref="budget")],
        works=[TopicWork(Topic.BUDGET, "own", "recent", ("budget", "quote-a", "quote-alias", "b"))],
        evidence=[
            _topic_evidence(ref, "own", "recent")
            for ref in ("budget", "quote-a", "quote-alias", "b")
        ],
        authorized_materials=[
            TopicMaterial(ref, Source.PRICE_RECORD, "one-quote")
            for ref in ("quote-a", "quote-alias", "quote-a")
        ]
        + ([TopicMaterial("b", Source.PRICE_RECORD, "second-quote")] if distinct else []),
    )
    assert module.data
    expected = (
        "已有授权：可核对的预算或报价记录"
        if distinct
        else "缺项，需 2 份且已有 1 份授权：可核对的预算或报价记录"
    )
    assert module.data[1].materials == [expected]


@pytest.mark.parametrize("withheld", [False, True])
def test_sparse_topics_use_only_the_current_hints_for_this_action(withheld: bool) -> None:
    seed = _topic_action(Topic.BUDGET, "collect-baseline", problem_ref="own-budget")
    action = TopicAction(
        seed.card,
        None,
        None,
        None,
        sample_hints=(
            TopicSampleHint(
                platform="douyin",
                canonicalAccountId="own",
                canonicalVideoId="other" if withheld else "recent",
                evidenceRef="own-budget",
                topic=Topic.BUDGET,
                confidence="low",
            ),
        ),
        sample_coverage=TopicSampleCoverage(
            target=5, actual=1, missingReasons=("R10_OWN_SAMPLE_INSUFFICIENT",)
        ),
    )
    module = build_topics(
        account_id="own",
        actions=[action],
        works=[TopicWork(Topic.RENOVATION, "own", "old", ("unrelated",))],
        evidence=[
            _topic_evidence("own-budget", "own", "recent"),
            _topic_evidence("unrelated", "own", "old"),
        ],
    )
    assert module.status == ("unavailable" if withheld else "partial")
    assert "目标 12 个" in module.missingReasons[0]
    if withheld:
        assert module.data is None
    else:
        (topic,) = module.data or []
        assert topic.actionIds == ["collect-baseline"]
        assert topic.evidenceRefs == ["own-budget"]
        assert topic.rationale.confidence == "low"
        assert "低置信试拍" in topic.rationale.text
