from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.account_diagnosis_profile import (
    TAXONOMY_VERSION,
    ProfileCorrection,
    ProfileObservation,
    ProfileWork,
    Topic,
    WorkFormat,
    WorkObservation,
    classify_recent_works,
    classify_work,
    observations_from_bio,
    resolve_profile,
)

NOW = datetime(2026, 12, 8, 10, tzinfo=UTC)


def test_explicit_bio_labels_keep_public_evidence() -> None:
    observations = observations_from_bio(
        "主营：乡墅施工｜角色:施工负责人；服务范围：浙江省湖州市\n属地：上海", "bio-evidence"
    )
    result = resolve_profile(observations)
    assert result["business"].value == "villa_construction"
    assert result["persona"].value == "construction_lead"
    assert result["service_area"].value == "浙江省湖州市"
    assert all(
        label.kind == "observed" and label.evidence_refs == ("bio-evidence",)
        for label in result.values()
    )


def test_ip_location_case_location_and_topic_do_not_invent_profile() -> None:
    observations = observations_from_bio("属地：湖北｜本片工地在孝感｜返乡建房预算", "bio")
    result = resolve_profile(
        (*observations, ProfileObservation("service_area", "湖北省", "inferred", "case-frame"))
    )
    assert all(label.kind == "unknown" and label.value is None for label in result.values())


def test_observation_priority_and_tied_conflict_preserve_provenance() -> None:
    result = resolve_profile(
        (
            ProfileObservation("business", "乡墅施工", "inferred", "inference"),
            ProfileObservation("business", "乡墅施工", "public", "bio"),
            ProfileObservation("business", "乡墅设计", "authorized", "file"),
            ProfileObservation("persona", "设计师", "public", "role-1"),
            ProfileObservation("persona", "老板", "public", "role-2"),
        )
    )
    assert result["business"].value == "villa_design"
    assert result["business"].evidence_refs == ("file",)
    assert result["persona"].value is None
    assert result["persona"].missing_reason == "conflicting_evidence"
    assert result["persona"].evidence_refs == ("role-1", "role-2")


def test_user_correction_changes_next_result_and_can_explicitly_unset() -> None:
    observations = (
        ProfileObservation("business", "乡墅施工", "authorized", "source-business"),
        ProfileObservation("service_area", "湖州市", "authorized", "source-area"),
    )
    before = resolve_profile(observations)
    after = resolve_profile(
        observations,
        corrections={
            "business": ProfileCorrection("设计施工一体", "user-business"),
            "service_area": ProfileCorrection(None, "user-area"),
        },
    )
    assert before["business"].value == "villa_construction"
    assert before["service_area"].value == "湖州市"
    assert after["business"].value == "design_and_build"
    assert after["business"].kind == "confirmed"
    assert after["business"].evidence_refs == ("user-business",)
    assert after["service_area"].kind == "unknown"
    assert after["service_area"].missing_reason == "user_unset"


@pytest.mark.parametrize(
    "correction", [ProfileCorrection("老板", " "), ProfileCorrection("旁观者", "ref")]
)
def test_unsupported_correction_is_rejected(correction: ProfileCorrection) -> None:
    with pytest.raises(ValueError, match="用户纠正"):
        resolve_profile((), corrections={"persona": correction})


def test_mixed_content_keeps_topics_and_formats_separate() -> None:
    work = ProfileWork(
        "one",
        NOW,
        (
            WorkObservation("caption", "title", caption="回乡建房预算和户型"),
            WorkObservation("asr", "speech", topic=Topic.BUDGET, format=WorkFormat.EXPLAINER),
            WorkObservation("visual", "frame", format=WorkFormat.FLOOR_PLAN_WALKTHROUGH),
            WorkObservation("media_provenance", "asset", format=WorkFormat.DIGITAL_HUMAN_TALKING),
            WorkObservation("visual", "avatar-looking-real", format=WorkFormat.REAL_PERSON_TALKING),
        ),
    )
    result = classify_work(work)
    topics = {label.value: label for label in result.topics}
    assert set(topics) == {Topic.BUDGET, Topic.FLOOR_PLAN, Topic.HOMECOMING}
    assert topics[Topic.BUDGET].kind == "observed"
    assert topics[Topic.BUDGET].evidence_refs == ("title", "speech")
    assert topics[Topic.HOMECOMING].kind == "inferred"
    assert {label.value for label in result.formats} == {
        WorkFormat.EXPLAINER,
        WorkFormat.FLOOR_PLAN_WALKTHROUGH,
        WorkFormat.DIGITAL_HUMAN_TALKING,
    }


def test_same_voice_segment_conflict_is_excluded_from_routes_and_counted_once() -> None:
    mature = NOW - timedelta(days=4)
    conflict = (
        WorkObservation("media_provenance", "segment-1", format=WorkFormat.REAL_PERSON_TALKING),
        WorkObservation("media_provenance", "segment-1", format=WorkFormat.DIGITAL_HUMAN_TALKING),
    )
    works = (
        ProfileWork(
            "independent-format",
            mature,
            (*conflict, WorkObservation("asr", "speech", format=WorkFormat.EXPLAINER)),
        ),
        ProfileWork("conflict-only", mature, conflict),
        ProfileWork("no-evidence", mature),
    )
    mix = classify_recent_works(works, collected_at=NOW)
    classified = {work.canonical_video_id: work for work in mix.works}
    assert [label.value for label in classified["independent-format"].formats] == [
        WorkFormat.EXPLAINER
    ]
    assert classified["conflict-only"].formats == ()
    (pending,) = classified["conflict-only"].format_conflicts
    assert (pending.segment_key, pending.status) == ("segment-1", "review_required")
    assert [(item.ref, item.source) for item in pending.real_person_evidence] == [
        ("segment-1", "media_provenance")
    ]
    assert [(item.ref, item.source) for item in pending.digital_human_evidence] == [
        ("segment-1", "media_provenance")
    ]
    assert mix.sample_size == 3
    assert mix.format_conflict_count == 2
    assert {
        row.label: (row.work_count, row.evidence_refs)
        for row in mix.rows
        if row.dimension == "format"
    } == {
        WorkFormat.EXPLAINER: (1, ("speech",)),
        None: (2, ("segment-1",)),
    }


def test_voice_conflict_keeps_distinct_refs_and_verified_segments_keep_mixed_formats() -> None:
    real = WorkObservation(
        "media_provenance", "real-ref", format=WorkFormat.REAL_PERSON_TALKING, segment_id="first"
    )
    disputed = WorkObservation(
        "media_provenance",
        "digital-ref",
        format=WorkFormat.DIGITAL_HUMAN_TALKING,
        segment_id="first",
    )
    confirmed_real = WorkObservation(
        "media_provenance",
        "verified-real",
        format=WorkFormat.REAL_PERSON_TALKING,
        segment_id="second",
    )
    confirmed_digital = WorkObservation(
        "media_provenance",
        "verified-digital",
        format=WorkFormat.DIGITAL_HUMAN_TALKING,
        segment_id="third",
    )
    result = classify_work(
        ProfileWork("mixed", NOW, (real, disputed, confirmed_real, confirmed_digital))
    )
    assert {label.value: label.evidence_refs for label in result.formats} == {
        WorkFormat.REAL_PERSON_TALKING: ("verified-real",),
        WorkFormat.DIGITAL_HUMAN_TALKING: ("verified-digital",),
    }
    (pending,) = result.format_conflicts
    assert pending.segment_key == "first"
    assert [item.ref for item in pending.real_person_evidence] == ["real-ref"]
    assert [item.ref for item in pending.digital_human_evidence] == ["digital-ref"]


def test_distinct_voice_segment_refs_remain_mixed_without_explicit_segment_ids() -> None:
    work = ProfileWork(
        "mixed",
        NOW,
        (
            WorkObservation("media_provenance", "real-ref", format=WorkFormat.REAL_PERSON_TALKING),
            WorkObservation(
                "media_provenance", "digital-ref", format=WorkFormat.DIGITAL_HUMAN_TALKING
            ),
        ),
    )
    result = classify_work(work)
    assert {label.value for label in result.formats} == {
        WorkFormat.REAL_PERSON_TALKING,
        WorkFormat.DIGITAL_HUMAN_TALKING,
    }
    assert result.format_conflicts == ()


def test_legacy_voice_evidence_can_conflict_with_explicit_segment_for_same_ref() -> None:
    work = ProfileWork(
        "mixed-scopes",
        NOW,
        (
            WorkObservation(
                "media_provenance", "shared-ref", format=WorkFormat.REAL_PERSON_TALKING
            ),
            WorkObservation(
                "media_provenance",
                "shared-ref",
                format=WorkFormat.DIGITAL_HUMAN_TALKING,
                segment_id="clip-a",
            ),
        ),
    )
    result = classify_work(work)
    assert result.formats == ()
    (conflict,) = result.format_conflicts
    assert (conflict.segment_key, conflict.scope, conflict.evidence_refs) == (
        "clip-a",
        "segment",
        ("shared-ref",),
    )


def test_ambiguous_voice_reference_keeps_independent_segment_routing_and_counts() -> None:
    real = WorkFormat.REAL_PERSON_TALKING
    digital = WorkFormat.DIGITAL_HUMAN_TALKING
    work = ProfileWork(
        "same-reference-two-segments",
        NOW - timedelta(days=4),
        (
            WorkObservation("media_provenance", "shared-media", format=real, segment_id="clip-a"),
            WorkObservation("media_provenance", "frame-a", format=real, segment_id="clip-a"),
            WorkObservation("media_provenance", "shared-media", format=real, segment_id="clip-b"),
            WorkObservation("media_provenance", "frame-b", format=real, segment_id="clip-b"),
            WorkObservation("media_provenance", "shared-media", format=digital),
        ),
    )
    mix = classify_recent_works((work,), collected_at=NOW)
    (classified,) = mix.works
    assert tuple(label.value for label in classified.formats) == (real,)
    assert classified.formats[0].evidence_refs == ("frame-a", "frame-b")
    (review,) = classified.format_conflicts
    assert (review.scope, review.segment_key, review.reason) == (
        "evidence_ref",
        "shared-media",
        "ambiguous_segment",
    )
    assert {item.ref for item in review.real_person_evidence} == {
        "shared-media",
        "frame-a",
        "frame-b",
    }
    assert {item.ref for item in review.digital_human_evidence} == {"shared-media"}
    assert all(
        item.source == "media_provenance"
        for item in (*review.real_person_evidence, *review.digital_human_evidence)
    )
    assert mix.sample_size == mix.format_conflict_count == 1
    assert [(row.label, row.work_count) for row in mix.rows if row.dimension == "format"] == [
        (real, 1)
    ]


@pytest.mark.parametrize("reverse", [False, True], ids=["source-order", "reversed-order"])
def test_shared_voice_reference_across_formats_keeps_located_segments(reverse: bool) -> None:
    real = WorkFormat.REAL_PERSON_TALKING
    site = WorkFormat.CONSTRUCTION_FOOTAGE
    digital = WorkFormat.DIGITAL_HUMAN_TALKING
    observations = (
        WorkObservation("media_provenance", "shared-media", format=real, segment_id="clip-a"),
        WorkObservation("media_provenance", "frame-a", format=real, segment_id="clip-a"),
        WorkObservation("media_provenance", "shared-media", format=site, segment_id="clip-b"),
        WorkObservation("media_provenance", "shared-media", format=digital),
    )
    work = ProfileWork(
        "cross-format-shared",
        NOW - timedelta(days=4),
        observations[::-1] if reverse else observations,
    )
    mix = classify_recent_works((work,), collected_at=NOW)
    (classified,) = mix.works
    assert {label.value: label.evidence_refs for label in classified.formats} == {
        site: ("shared-media",),
        real: ("frame-a",),
    }
    (review,) = classified.format_conflicts
    assert (review.scope, review.segment_key, review.reason, review.status) == (
        "evidence_ref",
        "shared-media",
        "ambiguous_segment",
        "review_required",
    )
    assert {(item.ref, item.source) for item in review.real_person_evidence} == {
        ("shared-media", "media_provenance"),
        ("frame-a", "media_provenance"),
    }
    assert [(item.ref, item.source) for item in review.digital_human_evidence] == [
        ("shared-media", "media_provenance"),
    ]
    assert mix.sample_size == mix.format_conflict_count == 1
    assert {row.label: row.work_count for row in mix.rows if row.dimension == "format"} == {
        site: 1,
        real: 1,
    }


@pytest.mark.parametrize("located_voice_ref", ["shared-media", "frame-a"])
def test_multiple_formats_on_one_segment_allow_unique_binding(located_voice_ref: str) -> None:
    real = WorkFormat.REAL_PERSON_TALKING
    site = WorkFormat.CONSTRUCTION_FOOTAGE
    digital = WorkFormat.DIGITAL_HUMAN_TALKING
    located = (
        WorkObservation("media_provenance", located_voice_ref, format=real, segment_id="clip-a"),
        WorkObservation("media_provenance", "shared-media", format=site, segment_id="clip-a"),
        WorkObservation("caption", "shared-media", format=site, segment_id="untrusted-clip"),
        WorkObservation("visual", "shared-media", format=digital, segment_id="untrusted-voice"),
    )
    baseline = classify_work(ProfileWork("one", NOW, located))
    assert {label.value for label in baseline.formats} == {real, site}
    assert baseline.format_conflicts == ()

    combined = classify_work(
        ProfileWork(
            "one",
            NOW,
            (
                *located,
                WorkObservation("media_provenance", "shared-media", format=digital),
            ),
        )
    )
    assert [label.value for label in combined.formats] == [site]
    (conflict,) = combined.format_conflicts
    assert (conflict.scope, conflict.segment_key, conflict.reason) == (
        "segment",
        "clip-a",
        "conflicting_labels",
    )
    assert [item.ref for item in conflict.real_person_evidence] == [located_voice_ref]
    assert [item.ref for item in conflict.digital_human_evidence] == ["shared-media"]


def test_shared_reference_segment_ids_do_not_cross_work_boundaries() -> None:
    real = WorkFormat.REAL_PERSON_TALKING
    site = WorkFormat.CONSTRUCTION_FOOTAGE
    digital = WorkFormat.DIGITAL_HUMAN_TALKING
    mature = NOW - timedelta(days=4)
    voice_work = ProfileWork(
        "voice-work",
        mature,
        (
            WorkObservation("media_provenance", "shared-media", format=real, segment_id="clip-a"),
            WorkObservation("media_provenance", "shared-media", format=digital),
        ),
    )
    site_work = ProfileWork(
        "site-work",
        mature,
        (WorkObservation("media_provenance", "shared-media", format=site, segment_id="clip-b"),),
    )
    mix = classify_recent_works((voice_work, site_work), collected_at=NOW)
    works = {work.canonical_video_id: work for work in mix.works}
    assert works["voice-work"].formats == ()
    (conflict,) = works["voice-work"].format_conflicts
    assert (conflict.scope, conflict.segment_key, conflict.reason) == (
        "segment",
        "clip-a",
        "conflicting_labels",
    )
    assert [label.value for label in works["site-work"].formats] == [site]
    assert works["site-work"].format_conflicts == ()
    assert (mix.sample_size, mix.format_conflict_count) == (2, 1)
    assert {row.label: row.work_count for row in mix.rows if row.dimension == "format"} == {
        site: 1,
        None: 1,
    }


@pytest.mark.parametrize(
    "placeholder",
    [" \t", "  UnKnOwN  ", "未公开", "未披露", "N/A", " n / a ", "Ｎ／Ａ", "—", " -- ", "－"],
)
def test_area_placeholders_are_unknown_with_provenance(placeholder: str) -> None:
    public = observations_from_bio(f"服务范围：{placeholder}", "bio")
    authorized = ProfileObservation("service_area", placeholder, "authorized", "manifest")
    area = resolve_profile((*public, authorized))["service_area"]
    assert (area.kind, area.value) == ("unknown", None)
    assert area.missing_reason == "service_area_placeholder"
    assert [(item.ref, item.source) for item in area.evidence] == [
        ("bio", "public"),
        ("manifest", "authorized"),
    ]

    known = ProfileObservation("service_area", "  浙江省 湖州市 ", "public", "known")
    assert resolve_profile((known, authorized))["service_area"].value == "浙江省 湖州市"
    corrected = resolve_profile(
        (known,), corrections={"service_area": ProfileCorrection(placeholder, "user-edit")}
    )["service_area"]
    assert (corrected.kind, corrected.value, corrected.missing_reason) == (
        "unknown",
        None,
        "service_area_placeholder",
    )
    assert [(item.ref, item.source) for item in corrected.evidence] == [("user-edit", "user")]


def test_caption_and_blank_ref_cannot_assert_expression_or_observation() -> None:
    work = ProfileWork(
        "one",
        NOW,
        (
            WorkObservation(
                "caption", "title", format=WorkFormat.BEFORE_AFTER, caption="旧房翻新前后"
            ),
            WorkObservation("visual", "", topic=Topic.BUDGET, format=WorkFormat.BEFORE_AFTER),
        ),
    )
    result = classify_work(work)
    assert [label.value for label in result.topics] == [Topic.RENOVATION]
    assert result.formats == ()


def test_mix_deduplicates_and_counts_unknown_against_same_sample() -> None:
    mature = NOW - timedelta(hours=72)
    result = classify_recent_works(
        (
            ProfileWork("x", mature, (WorkObservation("caption", "title", caption="预算与户型"),)),
            ProfileWork(
                "x", None, (WorkObservation("visual", "frame", format=WorkFormat.CASE_SHOWCASE),)
            ),
            ProfileWork("x", mature.astimezone(timezone(timedelta(hours=8)))),
            ProfileWork("y", NOW - timedelta(days=30)),
        ),
        collected_at=NOW,
    )
    assert result.taxonomy_version == TAXONOMY_VERSION
    assert result.sample_size == 2
    assert [work.canonical_video_id for work in result.works] == ["x", "y"]
    rows = {(row.dimension, row.label): (row.work_count, row.evidence_refs) for row in result.rows}
    assert rows == {
        ("topic", Topic.BUDGET): (1, ("title",)),
        ("topic", Topic.FLOOR_PLAN): (1, ("title",)),
        ("topic", None): (1, ()),
        ("format", WorkFormat.CASE_SHOWCASE): (1, ("frame",)),
        ("format", None): (1, ()),
    }
    assert result.excluded_counts == {"duplicate": 2}


def test_work_window_rejects_immature_unknown_future_and_conflicting_times() -> None:
    works = (
        ProfileWork("too-recent", NOW - timedelta(hours=72) + timedelta(seconds=1)),
        ProfileWork("missing", None),
        ProfileWork("naive", NOW.replace(tzinfo=None)),
        ProfileWork("future", NOW + timedelta(seconds=1)),
        ProfileWork("conflict", NOW - timedelta(days=3)),
        ProfileWork("conflict", NOW - timedelta(days=4)),
        ProfileWork("older", NOW - timedelta(days=90)),
        ProfileWork("", NOW - timedelta(days=4)),
    )
    result = classify_recent_works(works, collected_at=NOW)
    assert result.sample_size == 0
    assert result.excluded_counts == {
        "immature": 1,
        "missing_published_at": 2,
        "future": 1,
        "conflicting_published_at": 1,
        "outside_window": 1,
        "missing_video_id": 1,
        "duplicate": 1,
    }
    expanded = classify_recent_works(works, collected_at=NOW, window_days=90)
    assert expanded.window_days == 90
    assert [work.canonical_video_id for work in expanded.works] == ["older"]


def test_recent_sample_capped_after_dedup_and_sorted_by_publication_time() -> None:
    works = [ProfileWork(f"v{i}", NOW - timedelta(days=3, minutes=i)) for i in range(102)]
    result = classify_recent_works(reversed([works[0], works[0], *works]), collected_at=NOW)
    assert result.sample_size == 100
    assert [item.canonical_video_id for item in result.works] == [f"v{i}" for i in range(100)]
    assert {row.work_count for row in result.rows} == {100}
    assert result.excluded_counts == {"duplicate": 2, "over_limit": 2}
