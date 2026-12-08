from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.account_diagnosis_relative_metrics import (
    MetricBasis,
    OwnComparison,
    RelativeWork,
    WorkId,
    WorkPerformance,
    compare_peer_works,
    select_own_works,
)

AS_OF = datetime(2026, 12, 8, 12, tzinfo=UTC)


def _work(index: int, value: int, *, days: int = 7, **overrides: object) -> RelativeWork:
    work = RelativeWork(
        WorkId("douyin", "own", f"v{index:02d}"),
        AS_OF - timedelta(days=days),
        "talking",
        follower_count=10_000,
        digg_count=value,
        comment_count=0,
        collect_count=0,
        share_count=0,
    )
    return replace(work, **overrides)


def _select(works: list[RelativeWork]) -> OwnComparison:
    return select_own_works(works, platform="douyin", canonical_account_id="own", as_of=AS_OF)


def _ids(works: tuple[WorkPerformance, ...]) -> list[str]:
    return [row.work.id.canonical_video_id for row in works]


def test_recent_public_cohort_has_three_high_three_low_and_six_unique_ids() -> None:
    works = [
        _work(i, i, days=3 + i, comment_count=2, collect_count=3, share_count=4) for i in range(6)
    ]
    works += [_work(i, i * 1000, days=40 + i) for i in range(6, 12)]
    result = _select(works)

    assert result.window_days == 30
    assert result.limitation is None
    assert result.baseline is not None
    assert result.baseline.basis == MetricBasis("public_interactions")
    assert result.baseline.work_count == 6
    assert result.baseline.median == 11.5
    assert _ids(result.high) == ["v05", "v04", "v03"]
    assert _ids(result.low) == ["v00", "v01", "v02"]
    assert len(set(_ids(result.high + result.low))) == 6
    assert result.high[0].metric_value == 14
    assert result.high[0].relative_index == pytest.approx(14 / 11.5)


def test_play_based_ranking_uses_complete_interactions_and_positive_plays() -> None:
    works = [
        _work(
            i,
            10 * i - 3,
            comment_count=1,
            collect_count=1,
            share_count=1,
            play_count=100 * i * i,
            play_definition="authorized_plays_v1",
        )
        for i in range(1, 7)
    ]
    works += [
        _work(7, 10000, play_count=0, play_definition="authorized_plays_v1"),
        _work(8, 10000, play_count=1000),
        _work(9, 10000, play_count=1000, play_definition="authorized_plays_v1", collect_count=None),
    ]
    result = _select(works)

    assert result.baseline is not None
    assert result.baseline.basis == MetricBasis("interactions_per_play", "authorized_plays_v1")
    assert result.baseline.work_count == 6
    assert result.baseline.median == pytest.approx((0.1 / 3 + 0.1 / 4) / 2)
    assert _ids(result.high) == ["v01", "v02", "v03"]
    assert _ids(result.low) == ["v06", "v05", "v04"]
    assert result.high[0].metric_value == pytest.approx(0.1)
    assert {issue.id.canonical_video_id: issue.reason for issue in result.issues} == {
        "v07": "nonpositive_play_count",
        "v08": "unknown_play_definition",
        "v09": "missing_interactions",
    }


def test_play_definitions_do_not_mix_and_public_fallback_is_uniform() -> None:
    works = [
        _work(i, i + 1, play_count=1000, play_definition="valid_plays" if i < 3 else "starts")
        for i in range(6)
    ]
    result = _select(works)

    assert result.baseline is not None
    assert result.baseline.basis == MetricBasis("public_interactions")
    assert result.baseline.median == 3.5
    assert _ids(result.high) == ["v05", "v04", "v03"]
    assert _ids(result.low) == ["v00", "v01", "v02"]


def test_reliable_play_cohort_beats_larger_public_cohort() -> None:
    plays = [
        _work(i, i, play_count=10 * i * i, play_definition="valid-plays-v1") for i in range(1, 7)
    ]
    partial = _select([*plays[:5], _work(6, 6)])
    assert partial.baseline is not None
    assert partial.baseline.basis == MetricBasis("interactions_per_play", "valid-plays-v1")
    assert partial.baseline.work_count == 5
    assert partial.baseline.unavailable_reason is None
    assert partial.baseline.median == pytest.approx(1 / 30)
    assert partial.window_days == 30
    assert partial.limitation == "insufficient_comparable_works"
    assert _ids(partial.high) == ["v01", "v02"]
    assert _ids(partial.low) == ["v05", "v04"]
    assert set(_ids(partial.high)).isdisjoint(_ids(partial.low))
    assert partial.high[0].relative_index == pytest.approx(3)
    assert [(issue.id.canonical_video_id, issue.reason) for issue in partial.issues] == [
        ("v06", "missing_play_count"),
    ]

    full = _select(plays)
    assert full.baseline is not None and full.baseline.basis == partial.baseline.basis
    assert full.baseline.work_count == 6 and full.limitation is None
    assert _ids(full.high) == ["v01", "v02", "v03"]
    assert _ids(full.low) == ["v06", "v05", "v04"]


def test_recent_reliable_play_cohort_does_not_expand_to_fill_pairs() -> None:
    works = [
        _work(i, i, days=22 + i, play_count=10 * i * i, play_definition="valid-plays-v1")
        for i in range(1, 6)
    ]
    older = _work(6, 60, days=31, play_count=100, play_definition="valid-plays-v1")

    recent = _select([*works, older])
    assert recent.window_days == 30
    assert recent.baseline is not None and recent.baseline.work_count == 5
    assert recent.limitation == "insufficient_comparable_works"
    assert _ids(recent.high) == ["v01", "v02"]
    assert _ids(recent.low) == ["v05", "v04"]

    # 近期不足五条同口径播放时，允许补到 90 天内与其相近的作品。
    expanded = _select([*works[:4], older, _work(7, 70), _work(8, 80)])
    assert expanded.window_days == 90
    assert expanded.baseline is not None
    assert expanded.baseline.basis == MetricBasis("interactions_per_play", "valid-plays-v1")
    assert expanded.baseline.work_count == 5
    assert _ids(expanded.high) == ["v06", "v01"]


def test_own_falls_back_to_public_when_play_rates_have_no_spread() -> None:
    works = [_work(i, i, play_count=i * 10, play_definition="valid-plays-v1") for i in range(1, 7)]
    result = _select(works)
    assert result.baseline is not None
    assert result.baseline.basis == MetricBasis("public_interactions")
    assert _ids(result.high) == ["v06", "v05", "v04"]
    assert _ids(result.low) == ["v01", "v02", "v03"]


def test_extended_window_can_join_nearby_works_across_day_30() -> None:
    works = [_work(i, i + 10, days=day) for i, day in enumerate((25, 26, 27, 30, 31, 32))]
    works += [_work(6, 10000, days=70), _work(7, 10000, days=90)]
    result = _select(works)

    assert result.window_days == 90
    assert result.baseline is not None
    assert result.baseline.oldest_published_at == AS_OF - timedelta(days=32)
    assert result.baseline.newest_published_at == AS_OF - timedelta(days=25)
    assert [work_id.canonical_video_id for work_id in result.recent_work_ids] == [
        "v00",
        "v01",
        "v02",
        "v03",
    ]
    assert _ids(result.high + result.low) == ["v05", "v04", "v03", "v00", "v01", "v02"]


def test_publication_boundaries_and_recent_inventory() -> None:
    reference = [_work(i, i + 1, days=3 + i) for i in range(6)]
    works = [
        *reference,
        _work(6, 10000, published_at=AS_OF - timedelta(hours=72) + timedelta(microseconds=1)),
        _work(7, 10000, published_at=AS_OF + timedelta(microseconds=1)),
        _work(8, 10000, published_at=None),
        _work(9, 10000, published_at=AS_OF.replace(tzinfo=None)),
        _work(10, 10000, published_at=AS_OF - timedelta(days=90, microseconds=1)),
        _work(11, 10000, published_at=AS_OF),
    ]
    result = _select(works)

    assert len(result.high + result.low) == 6
    assert _ids(result.low)[0] == "v00"
    assert [work_id.canonical_video_id for work_id in result.recent_work_ids[:3]] == [
        "v11",
        "v06",
        "v00",
    ]
    reasons = {issue.id.canonical_video_id: issue.reason for issue in result.issues}
    assert {key: reasons[key] for key in ("v06", "v07", "v08", "v09", "v10", "v11")} == {
        "v06": "immature",
        "v07": "future_publish_time",
        "v08": "missing_publish_time",
        "v09": "missing_publish_time",
        "v10": "outside_window",
        "v11": "immature",
    }


def test_own_comparison_is_scoped_and_keeps_unknown_promotion_and_followers() -> None:
    works = [_work(i, i + 1, follower_count=None) for i in range(6)]
    works += [
        _work(6, 10000, is_paid=True),
        _work(7, 10000, is_pinned=True),
        _work(8, 10000, content_form=None),
        _work(9, 10000, content_form="site_visit"),
        _work(10, 10000, id=WorkId("wechat", "own", "v10")),
        _work(11, 10000, id=WorkId("douyin", "other", "v11")),
        _work(12, 10000, content_form="unknown"),
    ]
    result = _select(works)

    assert result.baseline is not None
    assert result.baseline.follower_tier is None
    assert result.baseline.content_form == "talking"
    assert result.high[0].work.is_paid is None
    assert result.high[0].work.is_pinned is None
    assert _ids(result.high) == ["v05", "v04", "v03"]
    assert {issue.reason for issue in result.issues} >= {
        "confirmed_paid",
        "confirmed_pinned",
        "unknown_content_form",
    }
    assert len(result.recent_work_ids) == 11


def test_duplicates_do_not_expand_coverage_or_depend_on_input_order() -> None:
    works = [_work(i, i + 1) for i in range(6)]
    duplicate = replace(
        works[0], published_at=(AS_OF - timedelta(days=7)).astimezone(timezone(timedelta(hours=8)))
    )
    works += [duplicate, replace(works[1], share_count=None), replace(works[0], digg_count=True)]
    works += [
        _work(6, 1000),
        _work(6, 12000),
        _work(7, 1000),
        _work(7, 1000, is_paid=True),
        _work(8, 5000),
        _work(8, 5000, id=WorkId("douyin", "other", "v08")),
    ]
    result = _select(works)

    assert result == _select(list(reversed(works)))
    assert result.baseline is not None
    assert result.baseline.work_count == 6
    assert result.baseline.median == 3.5
    assert result.low[1].work.share_count == 0
    assert len(result.recent_work_ids) == 7
    assert {(issue.id.canonical_video_id, issue.reason) for issue in result.issues} >= {
        ("v06", "conflicting_duplicate"),
        ("v07", "confirmed_paid"),
        ("v08", "conflicting_duplicate"),
    }


def test_extended_window_does_not_remove_eligible_works_to_make_a_positive_median() -> None:
    works = [_work(i, 0, days=25 + i) for i in range(4)]
    works += [_work(4, 5000, days=31), _work(5, 6000, days=32)]
    result = _select(works)

    assert result.high == result.low == ()
    assert result.limitation == "nonpositive_median"


@pytest.mark.parametrize(("size", "pairs"), [(0, 0), (1, 0), (2, 1), (3, 1), (4, 2), (5, 2)])
def test_small_samples_reduce_both_sides_and_suppress_unreliable_indices(
    size: int, pairs: int
) -> None:
    result = _select([_work(i, i + 1) for i in range(size)])

    assert len(result.high) == len(result.low) == pairs
    assert len(set(_ids(result.high + result.low))) == pairs * 2
    if pairs:
        assert result.high[0].metric_value == size
        assert result.low[0].metric_value == 1
    if size == 0:
        assert result.baseline is None
        assert result.limitation == "no_comparable_works"
    else:
        assert result.baseline is not None
        assert result.baseline.work_count == size
        assert result.limitation == "insufficient_comparable_works"
        assert (result.baseline.unavailable_reason is None) == (size == 5)
        assert all(
            (row.relative_index is not None) == (size == 5) for row in result.high + result.low
        )


def test_true_zero_is_rankable_when_median_positive_but_missing_fields_are_not() -> None:
    works = [_work(i, i) for i in range(6)]
    works += [
        _work(6, 99999, share_count=None),
        _work(7, 99999, comment_count=-1),
        _work(8, 99999, collect_count=True),
    ]
    result = _select(works)

    assert result.baseline is not None
    assert result.baseline.work_count == 6
    assert result.low[0].metric_value == result.low[0].relative_index == 0
    assert [
        issue.id.canonical_video_id
        for issue in result.issues
        if issue.reason == "missing_interactions"
    ] == ["v06", "v07", "v08"]


def test_zero_median_and_no_spread_never_create_high_low_groups() -> None:
    zero = _select([_work(i, 0 if i < 5 else 1000) for i in range(6)])
    equal = _select([_work(i, 5) for i in range(6)])

    assert zero.baseline is not None and equal.baseline is not None
    assert zero.baseline.median == 0
    assert zero.baseline.unavailable_reason == zero.limitation == "nonpositive_median"
    assert equal.baseline.unavailable_reason is None
    assert equal.limitation == "no_metric_spread"
    assert zero.high == zero.low == equal.high == equal.low == ()


def test_ties_use_newest_then_canonical_id_with_high_low_unique() -> None:
    works = [_work(i, 1 if i == 0 else 10, days=6 if i in (3, 5) else 7) for i in range(6)]
    result = _select(works)

    assert result == _select(list(reversed(works)))
    assert _ids(result.high) == ["v03", "v05", "v01"]
    assert _ids(result.low) == ["v00", "v02", "v04"]


def _peer(
    platform: str, account: str, video: int, metric: int, **overrides: object
) -> RelativeWork:
    return _work(video, metric, id=WorkId(platform, account, f"v{video:02d}"), **overrides)


def test_split_play_observations_do_not_add_work_to_own_or_peer_play_cohorts() -> None:
    definition = "valid-plays-v1"
    works = [_work(i, i, play_count=10 * i * i, play_definition=definition) for i in range(1, 6)]
    works += [_work(6, 6, play_count=360), _work(6, 6, play_definition=definition)]

    peers = [
        replace(
            work, id=replace(work.id, canonical_account_id=f"peer-{work.id.canonical_video_id}")
        )
        for work in works
    ]
    result = compare_peer_works(peers, as_of=AS_OF)
    play, public = result.cohorts
    assert play.baseline.basis == MetricBasis("interactions_per_play", definition)
    assert (play.baseline.work_count, play.baseline.account_count) == (5, 5)
    assert play.baseline.median == pytest.approx(1 / 30)
    assert _ids(play.works) == ["v01", "v02", "v03", "v04", "v05"]
    assert play.works[0].relative_index == pytest.approx(3)
    assert public.baseline.work_count == 6 and public.baseline.median == 3.5
    assert public.works[0].work.play_count == 360
    assert public.works[0].work.play_definition is None
    assert [(issue.id.canonical_video_id, issue.reason) for issue in result.issues] == [
        ("v06", "unknown_play_definition"),
    ]

    own = _select(works)
    assert own.baseline is not None and own.baseline.basis == play.baseline.basis
    assert own.baseline.work_count == 5 and own.baseline.median == play.baseline.median
    assert _ids(own.high) == ["v01", "v02"]
    assert _ids(own.low) == ["v05", "v04"]
    assert own.high[0].relative_index == play.works[0].relative_index
    assert own == _select(list(reversed(works)))


def test_play_evidence_is_kept_only_with_the_matching_observation() -> None:
    definition = "valid-plays-v1"
    works = [
        _work(i, i - 1, play_count=100, play_definition=definition, play_evidence_ref=f"ev-{i}")
        for i in range(1, 7)
    ]
    # 无证明的完整观测仍可供内部计算，重复行的残缺观测不能替它补证明。
    works[1] = replace(works[1], play_evidence_ref=None)
    works += [
        replace(works[0], play_definition=None, play_evidence_ref="0-incomplete"),
        replace(works[1], play_count=None, play_evidence_ref="0-definition-only"),
        replace(works[2], play_evidence_ref="0-identical-observation"),
        _work(7, 7, play_count=100, play_definition=definition, play_evidence_ref="ev-7"),
        _work(7, 7, play_count=101, play_definition=definition, play_evidence_ref="ev-7b"),
        _work(8, 8, play_count=100, play_definition=definition, play_evidence_ref="ev-8"),
        _work(8, 8, play_count=100, play_definition="starts-v1", play_evidence_ref="ev-8b"),
        _work(9, 9, play_count=100, play_definition=definition, collect_count=None),
    ]
    own = _select(works)
    assert own.baseline is not None and own.baseline.work_count == 6
    assert own == _select(list(reversed(works)))
    observed = {row.work.id.canonical_video_id: row for row in own.high + own.low}
    assert observed["v01"].metric_value == observed["v01"].relative_index == 0
    assert observed["v01"].work.play_evidence_ref == "ev-1"
    assert observed["v02"].work.play_evidence_ref is None
    assert observed["v03"].work.play_evidence_ref == "0-identical-observation"
    assert [(issue.id.canonical_video_id, issue.reason) for issue in own.issues] == [
        ("v07", "conflicting_duplicate"),
        ("v08", "conflicting_duplicate"),
        ("v09", "missing_interactions"),
    ]

    peers = [
        replace(
            work, id=replace(work.id, canonical_account_id=f"peer-{work.id.canonical_video_id}")
        )
        for work in works
    ]
    peer = compare_peer_works(peers, as_of=AS_OF)
    assert peer == compare_peer_works(reversed(peers), as_of=AS_OF)
    play, public = peer.cohorts
    assert play.baseline.work_count == public.baseline.work_count == 6
    assert play.baseline.median == own.baseline.median
    for row in play.works:
        source = observed[row.work.id.canonical_video_id]
        assert row.work.play_evidence_ref == source.work.play_evidence_ref
        assert row.relative_index == source.relative_index


def test_peer_baseline_gives_each_account_one_weight() -> None:
    works = [_peer("douyin", "a", i, 1000) for i in range(8)]
    works += [_peer("douyin", "b", 8, 10), _peer("douyin", "c", 9, 20)]
    result = compare_peer_works(works, as_of=AS_OF)

    assert result == compare_peer_works(reversed(works), as_of=AS_OF)
    (cohort,) = result.cohorts
    assert (cohort.baseline.work_count, cohort.baseline.account_count) == (10, 3)
    assert cohort.baseline.follower_tier == "B"
    assert cohort.baseline.median == 20
    assert cohort.baseline.unavailable_reason is None
    assert _ids(cohort.works) == [f"v{i:02d}" for i in (*range(8), 9, 8)]
    assert cohort.works[0].relative_index == 50
    assert cohort.works[-1].relative_index == 0.5


def test_peer_buckets_isolate_platform_age_form_follower_tier_and_play_definition() -> None:
    works = [
        _peer("douyin", f"a{i}", i, 10, play_count=100, play_definition="valid_plays")
        for i in range(5)
    ]
    works += [
        _peer("wechat", "a0", 0, 777),
        _peer("douyin", "late", 5, 777, days=31),
        _peer("douyin", "last", 6, 777, days=90),
        _peer("douyin", "format", 7, 777, content_form="site_visit"),
        _peer("douyin", "small", 8, 777, follower_count=9999),
        _peer("douyin", "large", 9, 777, follower_count=100_000),
        _peer("douyin", "largest", 10, 777, follower_count=1_000_000),
        _peer("douyin", "zero", 11, 0, follower_count=0),
        _peer("douyin", "unknown", 12, 777, follower_count=None),
        _peer("douyin", "invalid", 13, 777, follower_count=-1),
        _peer("douyin", "starts", 14, 4, play_count=1000, play_definition="starts"),
    ]
    result = compare_peer_works(works, as_of=AS_OF, window_days=90)
    baselines = {
        (b.platform, b.follower_tier, b.content_form, b.age_band_end_days, b.basis): b
        for b in (cohort.baseline for cohort in result.cohorts)
    }
    public = MetricBasis("public_interactions")
    normal = baselines[("douyin", "B", "talking", 30, public)]
    valid = baselines[
        ("douyin", "B", "talking", 30, MetricBasis("interactions_per_play", "valid_plays"))
    ]
    starts = baselines[
        ("douyin", "B", "talking", 30, MetricBasis("interactions_per_play", "starts"))
    ]

    assert (normal.work_count, normal.median) == (6, 10)
    assert valid.work_count == 5 and valid.median == pytest.approx(0.1)
    assert starts.work_count == 1 and starts.unavailable_reason == "insufficient_works"
    assert baselines[("wechat", "B", "talking", 30, public)].work_count == 1
    assert baselines[("douyin", "B", "talking", 60, public)].work_count == 1
    assert baselines[("douyin", "B", "talking", 90, public)].work_count == 1
    assert baselines[("douyin", "B", "site_visit", 30, public)].work_count == 1
    assert baselines[("douyin", "C", "talking", 30, public)].work_count == 2
    assert baselines[("douyin", "A", "talking", 30, public)].work_count == 1
    assert baselines[("douyin", "S", "talking", 30, public)].work_count == 1
    assert [
        issue.id.canonical_account_id
        for issue in result.issues
        if issue.reason == "unknown_follower_count"
    ] == ["invalid", "unknown"]


@pytest.mark.parametrize(
    ("accounts", "value", "reason"),
    [
        (5, 0, "nonpositive_median"),
        (1, 10, "insufficient_accounts"),
        (4, 10, "insufficient_works"),
    ],
)
def test_peer_unavailable_index_is_null_and_order_is_inventory_only(
    accounts: int, value: int, reason: str
) -> None:
    size = 4 if accounts == 4 else 5
    works = [
        _peer(
            "douyin",
            f"peer-{i % accounts}",
            i,
            value + size - i if value else int(i == 0),
            days=10 - i,
        )
        for i in range(size)
    ]
    (group,) = compare_peer_works(works, as_of=AS_OF).cohorts

    assert group.baseline.unavailable_reason == reason
    assert all(row.relative_index is None for row in group.works)
    assert _ids(group.works) == [f"v{i:02d}" for i in reversed(range(size))]


def test_peer_conflicting_owners_for_a_platform_video_are_excluded() -> None:
    works = [
        _peer("douyin", "a", 1, 100),
        _peer("douyin", "b", 1, 100),
        _peer("wechat", "a", 1, 100),
    ]
    result = compare_peer_works(works, as_of=AS_OF)

    assert [group.baseline.platform for group in result.cohorts] == ["wechat"]
    assert [
        issue.id.canonical_account_id
        for issue in result.issues
        if issue.reason == "conflicting_duplicate"
    ] == ["a", "b"]


def test_naive_snapshot_clock_is_rejected() -> None:
    with pytest.raises(ValueError, match="采集时间必须带时区"):
        compare_peer_works([], as_of=AS_OF.replace(tzinfo=None))
