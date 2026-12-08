"""账号诊断 V2 的同口径相对表现与可比样本选择。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, fields, replace
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any, Literal

from .account_diagnosis_scoring import MIN_RELIABLE_SAMPLE, TREND_MATURE_DAYS, _baseline_for

RULE_VERSION = "relative-performance-v2"
RECENT_DAYS = 30
EXTENDED_DAYS = 90
TARGET_PER_SIDE = 3
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

type MetricKind = Literal["public_interactions", "interactions_per_play"]
type BaselineLimit = Literal["insufficient_works", "insufficient_accounts", "nonpositive_median"]
type SelectionLimit = Literal[
    "no_comparable_works", "insufficient_comparable_works", "nonpositive_median", "no_metric_spread"
]
type IssueReason = Literal[
    "conflicting_duplicate",
    "missing_publish_time",
    "future_publish_time",
    "immature",
    "outside_window",
    "confirmed_paid",
    "confirmed_pinned",
    "unknown_content_form",
    "unknown_follower_count",
    "missing_interactions",
    "missing_play_count",
    "nonpositive_play_count",
    "unknown_play_definition",
]


@dataclass(frozen=True, order=True)
class WorkId:
    platform: str
    canonical_account_id: str
    canonical_video_id: str


@dataclass(frozen=True)
class RelativeWork:
    id: WorkId
    published_at: datetime | None
    content_form: str | None
    follower_count: int | None = None
    digg_count: int | None = None
    comment_count: int | None = None
    collect_count: int | None = None
    share_count: int | None = None
    play_count: int | None = None
    play_definition: str | None = None
    is_paid: bool | None = None
    is_pinned: bool | None = None
    play_evidence_ref: str | None = None


@dataclass(frozen=True, order=True)
class MetricBasis:
    kind: MetricKind
    play_definition: str = ""


@dataclass(frozen=True)
class WorkIssue:
    id: WorkId
    reason: IssueReason


@dataclass(frozen=True)
class WorkPerformance:
    work: RelativeWork
    metric_value: int | float
    relative_index: float | None


@dataclass(frozen=True)
class ComparableMedian:
    platform: str
    basis: MetricBasis
    content_form: str
    follower_tier: str | None
    age_band_end_days: int | None
    oldest_published_at: datetime
    newest_published_at: datetime
    work_count: int
    account_count: int
    median: float
    unavailable_reason: BaselineLimit | None


@dataclass(frozen=True)
class PerformanceCohort:
    baseline: ComparableMedian
    works: tuple[WorkPerformance, ...]


@dataclass(frozen=True)
class OwnComparison:
    window_days: int
    recent_work_ids: tuple[WorkId, ...]
    baseline: ComparableMedian | None
    high: tuple[WorkPerformance, ...]
    low: tuple[WorkPerformance, ...]
    limitation: SelectionLimit | None
    issues: tuple[WorkIssue, ...]


@dataclass(frozen=True)
class PeerComparison:
    window_days: int
    cohorts: tuple[PerformanceCohort, ...]
    issues: tuple[WorkIssue, ...]


@dataclass(frozen=True)
class _Measurement:
    work: RelativeWork
    published_at: datetime
    value: int | float


def _utc(value: datetime | None) -> datetime | None:
    return value.astimezone(UTC) if value is not None and value.utcoffset() is not None else None


def _deduplicate(
    works: Iterable[RelativeWork], issues: list[WorkIssue]
) -> tuple[RelativeWork, ...]:
    groups: dict[tuple[str, str], list[RelativeWork]] = defaultdict(list)
    for work in works:
        groups[(work.id.platform, work.id.canonical_video_id)].append(work)

    result = []
    for key in sorted(groups):
        rows = groups[key]
        values: dict[str, Any] = {}
        for field in fields(RelativeWork):
            if field.name == "play_evidence_ref":
                continue
            observations = {getattr(row, field.name) for row in rows} - {None}
            if field.name in ("is_paid", "is_pinned") and True in observations:
                # 某次采集确认过的投放或置顶仍是排除依据。
                observations = {True}
            if len(observations) > 1:
                issues.extend(
                    WorkIssue(work_id, "conflicting_duplicate")
                    for work_id in sorted({row.id for row in rows})
                )
                break
            values[field.name] = next(iter(observations), None)
        else:
            # 播放值、分母定义和证据取自同一行。互补的残缺观测没有共同分母。
            play = min(
                rows,
                key=lambda row: (
                    row.play_count is None,
                    row.play_definition is None,
                    row.play_evidence_ref is None,
                    row.play_evidence_ref or "",
                ),
            )
            values.update(
                play_count=play.play_count,
                play_definition=play.play_definition,
                play_evidence_ref=play.play_evidence_ref if play.play_count is not None else None,
            )
            result.append(RelativeWork(**values))
    return tuple(result)


def _clock(as_of: datetime) -> datetime:
    value = _utc(as_of)
    if value is None:
        raise ValueError("采集时间必须带时区。")
    return value


def _count(value: int | None) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _normalize(work: RelativeWork) -> RelativeWork:
    content_form = (work.content_form or "").strip()
    return replace(
        work,
        published_at=_utc(work.published_at),
        content_form=content_form
        if content_form and content_form.casefold() != "unknown"
        else None,
        follower_count=_count(work.follower_count),
        digg_count=_count(work.digg_count),
        comment_count=_count(work.comment_count),
        collect_count=_count(work.collect_count),
        share_count=_count(work.share_count),
        play_count=_count(work.play_count),
        play_definition=(work.play_definition or "").strip() or None,
        is_paid=work.is_paid if type(work.is_paid) is bool else None,
        is_pinned=work.is_pinned if type(work.is_pinned) is bool else None,
        play_evidence_ref=(work.play_evidence_ref or "").strip() or None,
    )


def _prepare(works: Iterable[RelativeWork], issues: list[WorkIssue]) -> tuple[RelativeWork, ...]:
    return _deduplicate(map(_normalize, works), issues)


def _eligibility(
    work: RelativeWork, published_at: datetime | None, as_of: datetime, window_days: int
) -> IssueReason | None:
    if published_at is None:
        return "missing_publish_time"
    age = as_of - published_at
    if age < timedelta(0):
        return "future_publish_time"
    if age < timedelta(days=TREND_MATURE_DAYS):
        return "immature"
    if age > timedelta(days=window_days):
        return "outside_window"
    if work.is_paid is True:
        return "confirmed_paid"
    if work.is_pinned is True:
        return "confirmed_pinned"
    if work.content_form is None:
        return "unknown_content_form"
    return None


def _measure(
    work: RelativeWork, published_at: datetime, issues: list[WorkIssue]
) -> Iterable[tuple[MetricBasis, _Measurement]]:
    counts = (work.digg_count, work.comment_count, work.collect_count, work.share_count)
    if None in counts:
        issues.append(WorkIssue(work.id, "missing_interactions"))
        return

    # 沿用 V1 的赞评藏转定义。只有四项都确实可观测时，真实的 0 才进入比较。
    interactions = sum(value for value in counts if value is not None)
    yield MetricBasis("public_interactions"), _Measurement(work, published_at, interactions)

    play_count = work.play_count
    if play_count is None:
        issues.append(WorkIssue(work.id, "missing_play_count"))
    elif play_count == 0:
        issues.append(WorkIssue(work.id, "nonpositive_play_count"))
    elif work.play_definition is None:
        issues.append(WorkIssue(work.id, "unknown_play_definition"))
    else:
        yield (
            MetricBasis("interactions_per_play", work.play_definition),
            _Measurement(work, published_at, interactions / play_count),
        )


def _baseline(
    group: Sequence[_Measurement], basis: MetricBasis, *, tier: str | None, band: int | None
) -> ComparableMedian:
    by_account: dict[str, list[int | float]] = defaultdict(list)
    for row in group:
        by_account[row.work.id.canonical_account_id].append(row.value)

    # 先求各账号的中位数，使高产账号在同量级分桶中也只占一个账号的权重。
    center = median(median(values) for values in by_account.values())
    reason: BaselineLimit | None = None
    if len(group) < MIN_RELIABLE_SAMPLE:
        reason = "insufficient_works"
    elif tier is not None and len(by_account) < 2:
        reason = "insufficient_accounts"
    elif center <= 0:
        reason = "nonpositive_median"

    first = group[0].work
    assert first.content_form is not None
    return ComparableMedian(
        first.id.platform,
        basis,
        first.content_form,
        tier,
        band,
        min(row.published_at for row in group),
        max(row.published_at for row in group),
        len(group),
        len(by_account),
        center,
        reason,
    )


def _performance(row: _Measurement, baseline: ComparableMedian) -> WorkPerformance:
    index = row.value / baseline.median if baseline.unavailable_reason is None else None
    return WorkPerformance(row.work, row.value, index)


def _reverse_time(value: datetime) -> timedelta:
    return _EPOCH - value


def _recent_order(row: _Measurement) -> tuple[timedelta, WorkId]:
    return (_reverse_time(row.published_at), row.work.id)


def _high_order(row: _Measurement) -> tuple[int | float, timedelta, WorkId]:
    return (-row.value, *_recent_order(row))


def _low_order(row: _Measurement) -> tuple[int | float, timedelta, WorkId]:
    return (row.value, *_recent_order(row))


def _pair_count(group: Sequence[_Measurement], baseline: ComparableMedian) -> int:
    if baseline.median <= 0 or all(row.value == group[0].value for row in group):
        return 0
    return min(TARGET_PER_SIDE, len(group) // 2)


def _own_cohorts(
    groups: dict[tuple[str, MetricBasis], list[_Measurement]], as_of: datetime
) -> Iterable[tuple[int, list[_Measurement], ComparableMedian]]:
    max_span = timedelta(days=RECENT_DAYS)
    for (_, basis), rows in sorted(groups.items()):
        ordered = sorted(rows, key=_recent_order)
        recent = [row for row in ordered if as_of - row.published_at <= max_span]
        if recent:
            yield RECENT_DAYS, recent, _baseline(recent, basis, tier=None, band=None)

        # 扩至 90 天时允许跨日历边界，但组内发布时间差仍最多 30 天。
        for start, newest in enumerate(ordered):
            close = [
                row for row in ordered[start:] if newest.published_at - row.published_at <= max_span
            ]
            oldest = close[-1].published_at
            # 仍能容纳较新作品的子集不能另建分母，否则可因裁掉同组作品改变排名。
            if start and ordered[start - 1].published_at - oldest <= max_span:
                continue
            if as_of - oldest > max_span:
                yield EXTENDED_DAYS, close, _baseline(close, basis, tier=None, band=None)


def _cohort_priority(
    candidate: tuple[int, list[_Measurement], ComparableMedian],
) -> tuple[bool, int, int, int, bool, int, datetime]:
    window, group, baseline = candidate
    count = _pair_count(group, baseline)
    has_plays = baseline.basis.kind == "interactions_per_play"
    reliable_plays = has_plays and baseline.unavailable_reason is None and count > 0
    return (
        reliable_plays,
        -window if reliable_plays else 0,
        count if reliable_plays or not has_plays else -1,
        -window,
        baseline.unavailable_reason is None,
        baseline.work_count,
        baseline.newest_published_at,
    )


def select_own_works(
    works: Iterable[RelativeWork],
    *,
    platform: str,
    canonical_account_id: str,
    as_of: datetime,
) -> OwnComparison:
    """优先在可靠播放组内选高低样本，缺少可用播放组时统一使用公开互动。"""
    as_of = _clock(as_of)
    issues: list[WorkIssue] = []
    groups: dict[tuple[str, MetricBasis], list[_Measurement]] = defaultdict(list)
    recent: list[tuple[datetime, WorkId]] = []
    for work in _prepare(works, issues):
        if (work.id.platform, work.id.canonical_account_id) != (platform, canonical_account_id):
            continue
        published_at = work.published_at
        if published_at is not None and timedelta(0) <= as_of - published_at <= timedelta(
            days=RECENT_DAYS
        ):
            recent.append((published_at, work.id))
        reason = _eligibility(work, published_at, as_of, EXTENDED_DAYS)
        if reason is not None:
            issues.append(WorkIssue(work.id, reason))
            continue
        assert published_at is not None and work.content_form is not None
        for basis, row in _measure(work, published_at, issues):
            groups[(work.content_form, basis)].append(row)

    recent_ids = tuple(
        work_id for _, work_id in sorted(recent, key=lambda row: (_reverse_time(row[0]), row[1]))
    )
    ordered_issues = tuple(
        issue
        for issue in sorted(issues, key=lambda issue: (issue.id, issue.reason))
        if (issue.id.platform, issue.id.canonical_account_id) == (platform, canonical_account_id)
    )
    candidate = max(_own_cohorts(groups, as_of), key=_cohort_priority, default=None)
    if candidate is None:
        return OwnComparison(
            RECENT_DAYS, recent_ids, None, (), (), "no_comparable_works", ordered_issues
        )

    window, group, baseline = candidate
    count = _pair_count(group, baseline)
    limit: SelectionLimit | None = None
    if baseline.median <= 0:
        limit = "nonpositive_median"
    elif len(group) > 1 and all(row.value == group[0].value for row in group):
        limit = "no_metric_spread"
    elif count < TARGET_PER_SIDE:
        limit = "insufficient_comparable_works"

    high = sorted(group, key=_high_order)[:count]
    used = {row.work.id for row in high}
    low = sorted((row for row in group if row.work.id not in used), key=_low_order)[:count]
    return OwnComparison(
        window,
        recent_ids,
        baseline,
        tuple(_performance(row, baseline) for row in high),
        tuple(_performance(row, baseline) for row in low),
        limit,
        ordered_issues,
    )


def compare_peer_works(
    works: Iterable[RelativeWork], *, as_of: datetime, window_days: Literal[30, 90] = 30
) -> PeerComparison:
    """返回同平台、粉丝量级、形式、发布年龄及指标口径内的同行表现。"""
    as_of = _clock(as_of)
    if window_days not in (RECENT_DAYS, EXTENDED_DAYS):
        raise ValueError("同行比较仅支持 30 天或 90 天窗口。")
    issues: list[WorkIssue] = []
    groups: dict[tuple[str, str, str, int, MetricBasis], list[_Measurement]] = defaultdict(list)
    for work in _prepare(works, issues):
        published_at = work.published_at
        reason = _eligibility(work, published_at, as_of, window_days)
        if reason is not None:
            issues.append(WorkIssue(work.id, reason))
            continue
        followers = work.follower_count
        if followers is None:
            issues.append(WorkIssue(work.id, "unknown_follower_count"))
            continue
        assert published_at is not None and work.content_form is not None
        age = as_of - published_at
        band = next(days for days in (30, 60, 90) if age <= timedelta(days=days))
        tier = _baseline_for(followers).tier
        for basis, row in _measure(work, published_at, issues):
            groups[(work.id.platform, tier, work.content_form, band, basis)].append(row)

    cohorts = []
    for (_, tier, _, band, basis), group in sorted(groups.items()):
        baseline = _baseline(group, basis, tier=tier, band=band)
        ordered = sorted(
            group, key=_high_order if baseline.unavailable_reason is None else _recent_order
        )
        cohorts.append(
            PerformanceCohort(baseline, tuple(_performance(row, baseline) for row in ordered))
        )
    return PeerComparison(
        window_days,
        tuple(cohorts),
        tuple(sorted(issues, key=lambda issue: (issue.id, issue.reason))),
    )
