"""账号诊断 V2 抖音同行发现，供已授权的诊断任务内部调用。"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from itertools import islice
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from app.account_diagnosis_profile import (
    ContentMix,
    Label,
    ProfileField,
    ProfileWork,
    Topic,
    WorkFormat,
    WorkObservation,
    classify_work,
)
from app.account_diagnosis_relative_metrics import (
    PeerComparison,
    RelativeWork,
    WorkId,
    compare_peer_works,
)
from app.billing_meter import DiagnosisRequestBudgetExhausted
from app.db_portable import BusinessConnection
from app.viral_content_state import customer_visible_sql
from app.viral_store import customer_accessible_viral_sql
from app.viral_tikhub import (
    DOUYIN_PUBLISH_TIME,
    PLATFORM_DOUYIN,
    SearchPhysicalAttempt,
    SearchRequestBudget,
    ViralSourceClient,
    ViralSourceError,
    ViralSourceUnavailable,
    ViralVideo,
    account_diagnosis_client_from_settings,
    account_diagnosis_disabled,
    is_irrelevant_viral_video,
    search_failure_reason,
    strip_highlight,
)

if TYPE_CHECKING:
    from app.account_diagnosis_media_analysis import AuthorizedMedia, EvidenceScope, WorkAnalysis


RULE_VERSION = "douyin-benchmark-v3"
_VIDEO_ID = re.compile(r"[1-9][0-9]{0,31}")
_ACCOUNT_ID = re.compile(r"[A-Za-z0-9_-]{20,120}")
_INDUSTRY_TERMS = ("乡墅", "自建房", "农村建房", "回乡建房", "返乡建房", "乡村别墅", "农村别墅")
_OLD_HOUSE_TERMS = ("农村旧房", "乡村旧房", "农村老房", "乡村老房")
_BUSINESS: dict[str, tuple[str, tuple[str, ...]]] = {
    "villa_design": ("乡墅设计", ("设计", "图纸", "户型", "动线")),
    "villa_construction": ("自建房施工", ("施工", "工地", "地基", "工程验收")),
    "design_and_build": ("乡墅设计施工", ("设计", "施工", "地基", "工地")),
    "renovation": ("农村旧房改造", ("改造", "翻新", "修缮")),
    "building_materials": ("自建房建材", ("建材", "材料", "钢筋", "板材", "混凝土")),
}
_TOPIC_SEARCH = {
    Topic.BUDGET: "造价",
    Topic.CONSTRUCTION: "施工工艺",
    Topic.PITFALLS: "避坑",
    Topic.FLOOR_PLAN: "户型",
    Topic.CASE_STUDY: "完工案例",
    Topic.RENOVATION: "翻新",
    Topic.TRUST: "工程验收",
    Topic.HOMECOMING: "回乡建房",
}
_PERSONA_SEARCH = {
    "owner": "工程交付",
    "designer": "设计师",
    "construction_lead": "工地现场",
    "official_account": "项目案例",
    "homeowner": "业主经验",
}
_FORMAT_SEARCH = {
    WorkFormat.REAL_PERSON_TALKING: "真人讲解",
    WorkFormat.CONSTRUCTION_FOOTAGE: "工地实拍",
    WorkFormat.CASE_SHOWCASE: "案例展示",
    WorkFormat.FLOOR_PLAN_WALKTHROUGH: "户型讲解",
    WorkFormat.BEFORE_AFTER: "改造前后",
    WorkFormat.EXPLAINER: "知识讲解",
    WorkFormat.STORY: "建房故事",
}
# 服务范围标签可以包含详细地址，只发预置地名。
_REGIONS = frozenset(
    "北京 天津 河北 山西 内蒙古 辽宁 吉林 黑龙江 上海 江苏 浙江 安徽 福建 江西 山东 "
    "河南 湖北 湖南 广东 广西 海南 重庆 四川 贵州 云南 西藏 陕西 甘肃 青海 宁夏 新疆".split()
)
_IRRELEVANT_TERMS = ("游戏攻略", "游戏解说", "手游", "信用卡代办", "影视剪辑", "商品推广")


class CaptureSource(StrEnum):
    SEARCH = "external_search"
    PUBLIC_POOL = "public_pool"
    PRIVATE_POOL = "private_pool"


@dataclass(frozen=True)
class BenchmarkScope:
    """来自已认证任务，owner_id 必须是任务发起者而非钱包归属人。"""

    task_id: str
    report_id: str
    owner_id: str
    target_account_id: str

    def __post_init__(self) -> None:
        if not self.task_id.strip() or not self.report_id.strip() or not self.owner_id.strip():
            raise ValueError("同行采集必须绑定诊断任务、报告和发起者。")
        if _ACCOUNT_ID.fullmatch(self.target_account_id) is None:
            raise ValueError("同行采集需要已解析的抖音目标账号标识。")


@dataclass(frozen=True)
class BenchmarkConfig:
    candidate_limit: int = 30
    account_target: int = 5
    keyword_limit: int = 6
    search_request_limit: int = 6
    pool_scan_limit: int = 180
    works_per_account: int = 3
    activity_days: int = 90
    search_observation_limit: int = 120

    def __post_init__(self) -> None:
        if not (
            1 <= self.candidate_limit <= 100
            and 1 <= self.account_target <= 100
            and 4 <= self.keyword_limit <= 6
            and 0 <= self.search_request_limit <= 6
            and 1 <= self.pool_scan_limit <= 500
            and 1 <= self.works_per_account <= 100
            and 1 <= self.activity_days <= 180
            and 0 <= self.search_observation_limit <= 500
        ):
            raise ValueError("同行发现配置超出允许范围。")


@dataclass(frozen=True)
class QueryPlan:
    keywords: tuple[str, ...]
    business: str | None
    region: str | None
    topics: tuple[Topic, ...]
    own_video_ids: frozenset[str]


def build_benchmark_queries(
    profile: Mapping[ProfileField, Label[str]],
    content_mix: ContentMix,
    *,
    keyword_limit: int = 6,
    own_video_ids: Collection[str] = (),
) -> QueryPlan:
    business = profile.get("business", Label("unknown")).value
    persona = profile.get("persona", Label("unknown")).value
    region = profile.get("service_area", Label("unknown")).value
    region = region if region in _REGIONS else None
    rows = sorted(content_mix.rows, key=lambda row: (-row.work_count, row.label or ""))
    topics = tuple(
        row.label
        for row in rows
        if row.dimension == "topic" and row.work_count > 0 and isinstance(row.label, Topic)
    )
    formats = tuple(
        _FORMAT_SEARCH[row.label]
        for row in rows
        if row.dimension == "format"
        and row.work_count > 0
        and isinstance(row.label, WorkFormat)
        and row.label in _FORMAT_SEARCH
    )
    business = business if business in _BUSINESS else None
    keywords: list[str] = []
    if business or topics or formats or region:
        stem = _BUSINESS[business][0] if business else "乡墅"
        keywords.append(stem)
        if region:
            keywords.append(f"{region}{stem}")
        keywords.extend(f"{stem} {_TOPIC_SEARCH[topic]}" for topic in topics)
        keywords.extend(f"{stem} {form}" for form in formats)
        if persona in _PERSONA_SEARCH:
            keywords.append(f"{stem} {_PERSONA_SEARCH[persona]}")
        keywords.extend(f"{stem} {suffix}" for suffix in ("案例", "造价", "避坑", "工地"))
    return QueryPlan(
        tuple(dict.fromkeys(keywords))[:keyword_limit],
        business,
        region,
        topics,
        frozenset(own_video_ids).union(item.canonical_video_id for item in content_mix.works),
    )


@dataclass(frozen=True)
class CapturedWork:
    evidence_ref: str
    source: CaptureSource
    captured_at: datetime
    platform: str
    canonical_video_id: str | None
    canonical_account_id: str | None
    keyword: str | None
    title: str
    tags: tuple[str, ...]
    nickname: str | None
    published_at: datetime | None
    duration_ms: int | None
    follower_count: int | None
    likes: int | None
    comments: int | None
    shares: int | None
    collects: int | None
    play_count: int | None
    play_definition: str | None

    @property
    def canonical_url(self) -> str | None:
        if self.platform == PLATFORM_DOUYIN and self.canonical_video_id is not None:
            return f"https://www.douyin.com/video/{self.canonical_video_id}"
        return None


@dataclass(frozen=True)
class SearchAttempt:
    keyword: str
    status: Literal["succeeded", "partial", "failed", "skipped"]
    work_rows: int
    reason: str | None = None
    more_available: bool | None = None
    physical_attempts: tuple[SearchPhysicalAttempt, ...] = ()
    retained_rows: int = 0
    invalid_work_rows: int = 0
    capture_limited: bool = False

    @property
    def physical_requests(self) -> int:
        return len(self.physical_attempts)


@dataclass(frozen=True)
class BenchmarkCollection:
    """筛选前记录的私有采集事实，报告引用从这些记录取证。"""

    scope: BenchmarkScope
    captured_at: datetime
    plan: QueryPlan
    config: BenchmarkConfig
    works: tuple[CapturedWork, ...]
    search_status: Literal["disabled", "no_keywords", "unavailable", "partial", "available"]
    search_reason: str | None
    search_attempts: tuple[SearchAttempt, ...]
    pool_status: Literal["read", "empty", "no_keywords"]
    pool_scan_truncated: bool
    rule_version: str = RULE_VERSION
    search_accounts: Mapping[str, frozenset[str]] = field(default_factory=dict)
    truncated_metric_conflicts: frozenset[tuple[str, str]] = field(default_factory=frozenset)

    @property
    def physical_search_requests(self) -> int:
        return sum(attempt.physical_requests for attempt in self.search_attempts)


def _number(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _publish_time(value: object) -> datetime | None:
    epoch = _number(value)
    if not epoch:
        return None
    try:
        return datetime.fromtimestamp(epoch, UTC)
    except (OSError, OverflowError, ValueError):
        return None


def _canonical_search_account(video: ViralVideo) -> str | None:
    author_id = video.native.get("_douyin_author_sec_uid")
    return author_id if isinstance(author_id, str) and _ACCOUNT_ID.fullmatch(author_id) else None


type _Measurements = tuple[
    datetime | None,
    int | None,
    int | None,
    int | None,
    int | None,
    int | None,
    int | None,
    str | None,
]


def _video_measurements(video: ViralVideo, source: CaptureSource) -> _Measurements:
    plays = _number(video.native.get("_douyin_play_count"))
    return (
        _publish_time(video.published_at),
        _number(video.native.get("_douyin_author_follower_count")),
        _number(video.likes),
        _number(video.comments),
        _number(video.collects),
        _number(video.shares),
        plays,
        "douyin_search_aweme_play_count_v1"
        if source == CaptureSource.SEARCH and plays is not None
        else None,
    )


def _capture(
    video: ViralVideo, *, source: CaptureSource, as_of: datetime, keyword: str | None = None
) -> CapturedWork:
    published_at, followers, likes, comments, collects, shares, plays, definition = (
        _video_measurements(video, source)
    )
    return CapturedWork(
        evidence_ref=f"ad04.{uuid4().hex}",
        source=source,
        captured_at=as_of,
        platform=video.platform,
        canonical_video_id=video.video_id if _VIDEO_ID.fullmatch(video.video_id) else None,
        canonical_account_id=_canonical_search_account(video),
        keyword=keyword,
        title=strip_highlight(video.title),
        tags=tuple(video.tags),
        nickname=video.author or None,
        published_at=published_at,
        duration_ms=_number(video.duration_ms) or None,
        follower_count=followers,
        likes=likes,
        comments=comments,
        shares=shares,
        collects=collects,
        play_count=plays,
        play_definition=definition,
    )


def _pool_tags(value: str) -> list[str]:
    try:
        tags = json.loads(value)
    except (TypeError, ValueError):
        return []
    return [tag for tag in tags if isinstance(tag, str)] if isinstance(tags, list) else []


def _read_pool(
    conn: BusinessConnection, *, owner_id: str, captured_at: datetime, limit: int
) -> tuple[tuple[CapturedWork, ...], bool]:
    # 只在发起者已能读取的范围内搜标题和标签，使用钱包的身份会扩大私有池。
    rows = conn.execute(
        "SELECT v.platform, v.video_id, v.title, v.author, v.duration_ms, "
        "v.likes, v.comments, v.shares, v.collects, v.published_at, v.tags_json, "
        f"{customer_visible_sql('v')} AS public_pool "
        "FROM viral_videos v WHERE v.platform=%s "
        f"AND {customer_accessible_viral_sql('v')} "
        "AND EXISTS (SELECT 1 FROM unnest(%s::text[]) AS search(term) "
        "WHERE strpos(concat_ws(' ', v.title, v.tags_json), search.term)>0) "
        "ORDER BY v.published_at DESC NULLS LAST, v.video_id LIMIT %s",
        (PLATFORM_DOUYIN, owner_id, [*_INDUSTRY_TERMS, *_OLD_HOUSE_TERMS], limit + 1),
    ).fetchall()
    facts = []
    for row in rows[:limit]:
        # 现有库未采集规范作者标识和播放口径，不能用昵称或扩展字段反推。
        video = ViralVideo(
            platform=row["platform"],
            video_id=row["video_id"],
            category="",
            title=row["title"] or "",
            author=row["author"] or "",
            author_avatar=None,
            verified=False,
            cover_url=None,
            duration_ms=row["duration_ms"],
            likes=row["likes"],
            comments=row["comments"],
            shares=row["shares"],
            collects=row["collects"],
            published_at=row["published_at"],
            published_display=None,
            like_display=None,
            tags=_pool_tags(row["tags_json"]),
        )
        source = CaptureSource.PUBLIC_POOL if row["public_pool"] else CaptureSource.PRIVATE_POOL
        facts.append(_capture(video, source=source, as_of=captured_at))
    return tuple(facts), len(rows) > limit


def _search_keywords(
    client: ViralSourceClient,
    plan: QueryPlan,
    config: BenchmarkConfig,
    captured_at: datetime,
    *,
    target_account_id: str,
    pool: tuple[CapturedWork, ...],
) -> tuple[
    list[CapturedWork],
    list[SearchAttempt],
    Mapping[str, frozenset[str]],
    frozenset[tuple[str, str]],
    bool,
]:
    works: list[CapturedWork] = []
    attempts: list[SearchAttempt] = []
    authors: dict[str, set[str]] = defaultdict(set)
    visible_video_ids = {
        item.canonical_video_id for item in pool if item.canonical_video_id is not None
    }
    truncated_conflicts: frozenset[tuple[str, str]] = frozenset()
    budget = SearchRequestBudget(config.search_request_limit)
    task_exhausted = False
    for keyword in plan.keywords:
        capture_remaining = config.search_observation_limit - len(works)
        if capture_remaining == 0 or budget.remaining == 0 or task_exhausted:
            skipped_reason = (
                "search_capture_limit" if capture_remaining == 0 else "search_budget_exhausted"
            )
            attempts.append(SearchAttempt(keyword, "skipped", 0, skipped_reason))
            continue
        used_before = budget.used
        try:
            page = client.douyin_search_page(
                keyword=keyword,
                publish_time=DOUYIN_PUBLISH_TIME["half_year"],
                include_diagnosis_facts=True,
                search_budget=budget,
            )
        except DiagnosisRequestBudgetExhausted:
            task_exhausted = True
            physical = tuple(budget.attempts[used_before:])
            attempts.append(
                SearchAttempt(
                    keyword,
                    "failed" if physical else "skipped",
                    0,
                    "search_budget_exhausted",
                    physical_attempts=physical,
                )
            )
            continue
        except (ViralSourceError, TimeoutError) as exc:
            attempts.append(
                SearchAttempt(
                    keyword,
                    "failed",
                    0,
                    search_failure_reason(exc),
                    physical_attempts=tuple(budget.attempts[used_before:]),
                )
            )
            continue
        retained = page.videos[:capture_remaining]
        visible_video_ids.update(
            video.video_id
            for video in retained
            if video.platform == PLATFORM_DOUYIN and _VIDEO_ID.fullmatch(video.video_id)
        )
        # 保留两个不同账号即可识别归属冲突，目标账号始终保留。
        for video in page.videos:
            if video.platform != PLATFORM_DOUYIN or video.video_id not in visible_video_ids:
                continue
            if (author := _canonical_search_account(video)) is not None:
                known = authors[video.video_id]
                if len(known) < 2 or author == target_account_id:
                    known.add(author)
        works.extend(
            _capture(video, source=CaptureSource.SEARCH, as_of=captured_at, keyword=keyword)
            for video in retained
        )
        limited = len(retained) < len(page.videos)
        if limited:
            truncated_conflicts = _truncated_conflicts(
                (*works, *pool), islice(page.videos, len(retained), None)
            )
        status: Literal["succeeded", "partial", "failed"] = "succeeded"
        reason: str | None = None
        if page.invalid_work_rows:
            reason = "search_unparseable_work_rows"
            status = "partial" if retained else "failed"
        elif limited:
            status, reason = "partial", "search_capture_limit"
        elif not page.videos:
            reason = "search_empty_page"
        attempts.append(
            SearchAttempt(
                keyword,
                status,
                len(page.videos),
                reason,
                page.has_more,
                tuple(budget.attempts[used_before:]),
                len(retained),
                page.invalid_work_rows,
                limited,
            )
        )
    return (
        works,
        attempts,
        {video_id: frozenset(ids) for video_id, ids in authors.items()},
        truncated_conflicts,
        task_exhausted,
    )


def collect_benchmark_inputs(
    conn: BusinessConnection,
    *,
    scope: BenchmarkScope,
    profile: Mapping[ProfileField, Label[str]],
    content_mix: ContentMix,
    external_search_allowed: bool,
    config: BenchmarkConfig = BenchmarkConfig(),
    now: datetime | None = None,
    own_video_ids: Collection[str] = (),
) -> BenchmarkCollection:
    """采集层从平台传输和授权池读取，筛选、报告和公开请求均不负责构造这些事实。"""
    captured_at = now if now is not None else datetime.now(UTC)
    if captured_at.utcoffset() is None:
        raise ValueError("同行采集时间必须带时区。")
    captured_at = captured_at.astimezone(UTC)
    plan = build_benchmark_queries(
        profile, content_mix, keyword_limit=config.keyword_limit, own_video_ids=own_video_ids
    )
    search_status: Literal["disabled", "no_keywords", "unavailable", "partial", "available"]
    search_reason = None
    client: ViralSourceClient | None = None
    if not external_search_allowed or account_diagnosis_disabled():
        search_status, search_reason = "disabled", "search_disabled"
    elif not plan.keywords:
        search_status, search_reason = "no_keywords", "profile_keywords_unavailable"
    elif not config.search_request_limit:
        search_status, search_reason = "disabled", "search_budget_exhausted"
    elif not config.search_observation_limit:
        search_status, search_reason = "disabled", "search_capture_limit"
    else:
        search_status = "unavailable"
        try:
            client = account_diagnosis_client_from_settings(conn)
        except ViralSourceUnavailable:
            search_reason = "source_configuration_unavailable"

    pool, truncated = (
        _read_pool(
            conn, owner_id=scope.owner_id, captured_at=captured_at, limit=config.pool_scan_limit
        )
        if plan.keywords
        else ((), False)
    )
    collection = BenchmarkCollection(
        scope=scope,
        captured_at=captured_at,
        plan=plan,
        config=config,
        works=pool,
        search_status=search_status,
        search_reason=search_reason,
        search_attempts=(),
        pool_status="read" if pool else "empty" if plan.keywords else "no_keywords",
        pool_scan_truncated=truncated,
    )
    return search_benchmark_collection(collection, client) if client is not None else collection


def search_benchmark_collection(
    collection: BenchmarkCollection, client: ViralSourceClient
) -> BenchmarkCollection:
    """在授权池已读完毕后，用原物理调用上限采集粗筛候选。"""
    works, attempts, search_accounts, truncated_conflicts, task_exhausted = _search_keywords(
        client,
        collection.plan,
        collection.config,
        collection.captured_at,
        target_account_id=collection.scope.target_account_id,
        pool=collection.works,
    )
    statuses = {attempt.status for attempt in attempts}
    status: Literal["available", "partial", "unavailable"]
    if statuses == {"succeeded"}:
        status, reason = "available", None
    elif statuses & {"succeeded", "partial"}:
        status, reason = "partial", "search_incomplete"
    else:
        status, reason = "unavailable", "search_requests_failed"
    if task_exhausted:
        reason = "search_budget_exhausted"
    return replace(
        collection,
        works=(*works, *collection.works),
        search_status=status,
        search_reason=reason,
        search_attempts=tuple(attempts),
        search_accounts=search_accounts,
        truncated_metric_conflicts=truncated_conflicts,
    )


@dataclass(frozen=True)
class BenchmarkCandidate:
    canonical_video_id: str
    canonical_account_id: str | None
    primary_ref: str
    evidence_refs: tuple[str, ...]
    sources: tuple[CaptureSource, ...]
    hit_keywords: tuple[str, ...]
    business_terms: tuple[str, ...]
    matched_topics: tuple[Topic, ...]
    region_mentioned: str | None
    comparability_gaps: tuple[str, ...]
    metric_conflict_refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class RejectedObservation:
    evidence_ref: str
    reason: str
    identity_issue: str | None = None


@dataclass(frozen=True)
class BenchmarkAccount:
    canonical_account_id: str
    work_ids: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    follower_count: int | None
    follower_evidence_ref: str | None
    size_band: Literal["partner", "growth", "other", "unknown"]


@dataclass(frozen=True)
class SourceCoverage:
    source: CaptureSource
    captured_rows: int
    eligible_works: int
    eligible_accounts: int
    shortlisted_works: int
    shortlisted_accounts: int
    shortfall_reasons: tuple[str, ...]


@dataclass(frozen=True)
class BenchmarkShortlist:
    candidates: tuple[BenchmarkCandidate, ...]
    accounts: tuple[BenchmarkAccount, ...]
    rejections: tuple[RejectedObservation, ...]
    source_mode: Literal["external_only", "library_only", "combined", "none"]
    works_target: int
    accounts_target: int
    missing_reasons: tuple[str, ...]
    source_coverage: tuple[SourceCoverage, ...]

    @property
    def works_found(self) -> int:
        return len(self.candidates)

    @property
    def accounts_found(self) -> int:
        return len(self.accounts)


def _match(work: CapturedWork, collection: BenchmarkCollection) -> BenchmarkCandidate | str:
    video_id = work.canonical_video_id
    plan = collection.plan
    if work.platform != PLATFORM_DOUYIN:
        return "different_platform"
    if video_id is None:
        return "invalid_video_id"
    text = " ".join((work.title, *work.tags))
    if is_irrelevant_viral_video(text) or any(term in text for term in _IRRELEVANT_TERMS):
        return "irrelevant_content"
    anchors: tuple[str, ...] = _INDUSTRY_TERMS
    if plan.business in (None, "renovation"):
        anchors = (*anchors, *_OLD_HOUSE_TERMS)
    industry_terms = tuple(term for term in anchors if term in text)
    business_terms = (
        tuple(term for term in _BUSINESS[plan.business][1] if term in text) if plan.business else ()
    )
    if not industry_terms or (plan.business and not business_terms):
        return "unrelated_business"
    if work.published_at is None:
        return "unknown_publish_time"
    age = collection.captured_at - work.published_at
    if age < timedelta(0):
        return "future_publish_time"
    if age > timedelta(days=collection.config.activity_days):
        return "inactive_work"
    if all(
        value is None
        for value in (work.likes, work.comments, work.collects, work.shares, work.play_count)
    ):
        return "no_comparable_metrics"

    observed = classify_work(
        ProfileWork(
            video_id,
            work.published_at,
            (WorkObservation("caption", work.evidence_ref, caption=text),),
        )
    )
    observed_topics = frozenset(label.value for label in observed.topics)
    hit_keywords = (
        (work.keyword,)
        if work.keyword
        else tuple(
            keyword for keyword in plan.keywords if all(term in text for term in keyword.split())
        )
        or industry_terms
    )
    gaps = ["content_format_unverified"]
    if work.canonical_account_id is None:
        gaps.append("unknown_account_id")
    if work.follower_count is None:
        gaps.append("unknown_follower_count")
    if None in (work.likes, work.comments, work.collects, work.shares):
        gaps.append("incomplete_public_interactions")
    return BenchmarkCandidate(
        video_id,
        work.canonical_account_id,
        work.evidence_ref,
        (work.evidence_ref,),
        (work.source,),
        hit_keywords,
        business_terms or industry_terms,
        tuple(topic for topic in plan.topics if topic in observed_topics),
        plan.region if plan.region and plan.region in text else None,
        tuple(gaps),
    )


def _size_band(
    follower_count: int | None, target_follower_count: int | None
) -> Literal["partner", "growth", "other", "unknown"]:
    if follower_count is None or not target_follower_count or target_follower_count < 0:
        return "unknown"
    if target_follower_count <= follower_count <= 3 * target_follower_count:
        return "partner"
    if 5 * target_follower_count <= follower_count <= 10 * target_follower_count:
        return "growth"
    return "other"


def _interactions(work: CapturedWork) -> tuple[int | None, int | None, int | None, int | None]:
    return work.likes, work.comments, work.collects, work.shares


def _observation_key(
    item: BenchmarkCandidate, work: CapturedWork
) -> tuple[bool, bool, bool, int, bool, datetime, str, str, str, str]:
    interactions = _interactions(work)
    complete = None not in interactions
    playable = bool(work.play_count and work.play_definition)
    return (
        work.canonical_account_id is not None,
        complete and work.follower_count is not None,
        complete and playable,
        sum(count is not None for count in interactions),
        work.follower_count is not None,
        work.captured_at,
        work.source,
        work.keyword or "",
        work.title,
        item.primary_ref,
    )


def _work_measurements(work: CapturedWork) -> _Measurements:
    return (
        work.published_at,
        work.follower_count,
        *_interactions(work),
        work.play_count,
        work.play_definition,
    )


def _measurement_disagrees(seen: list[datetime | int | str | None], row: _Measurements) -> bool:
    for index, value in enumerate(row):
        if seen[index] is None:
            seen[index] = value
        elif value is not None and seen[index] != value:
            return True
    return False


def _conflicting_observations(works: list[CapturedWork]) -> bool:
    if not works:
        return False
    seen = list(_work_measurements(works[0]))
    return any(_measurement_disagrees(seen, _work_measurements(work)) for work in works[1:])


def _truncated_conflicts(
    retained: Iterable[CapturedWork], overflow: Iterable[ViralVideo]
) -> frozenset[tuple[str, str]]:
    # 每个实际留存身份最多维护一组已知字段。额外行只留下冲突标记，不生成观测或引用。
    known: dict[tuple[str, str], list[datetime | int | str | None]] = {}
    conflicts: set[tuple[str, str]] = set()
    for work in retained:
        if (
            work.platform != PLATFORM_DOUYIN
            or work.canonical_video_id is None
            or work.canonical_account_id is None
        ):
            continue
        identity = (work.canonical_video_id, work.canonical_account_id)
        row = _work_measurements(work)
        if identity not in known:
            known[identity] = list(row)
        elif identity not in conflicts and _measurement_disagrees(known[identity], row):
            conflicts.add(identity)
    truncated: set[tuple[str, str]] = set()
    for video in overflow:
        if (
            video.platform != PLATFORM_DOUYIN
            or (author := _canonical_search_account(video)) is None
        ):
            continue
        identity = (video.video_id, author)
        if (
            identity in known
            and identity not in conflicts
            and identity not in truncated
            and _measurement_disagrees(
                known[identity], _video_measurements(video, CaptureSource.SEARCH)
            )
        ):
            truncated.add(identity)
    return frozenset(truncated)


def _source_coverage(
    collection: BenchmarkCollection,
    eligible: list[BenchmarkCandidate],
    candidates: list[BenchmarkCandidate],
    rejections: list[RejectedObservation],
) -> tuple[SourceCoverage, ...]:
    output = []
    for source in CaptureSource:
        observed_refs = {work.evidence_ref for work in collection.works if work.source == source}
        matched = [item for item in eligible if source in item.sources]
        selected = [item for item in candidates if source in item.sources]
        shortlisted_ids = {item.canonical_video_id for item in selected}
        selected_refs = {ref for item in selected for ref in item.evidence_refs}
        reasons = {
            entry.reason
            for entry in rejections
            if entry.evidence_ref in observed_refs and entry.evidence_ref not in selected_refs
        }
        # 限额拦下的是未采集的行，不能将其当作业务拒绝或已浏览过的作品。
        if source == CaptureSource.SEARCH:
            reasons.update(
                attempt.reason
                for attempt in collection.search_attempts
                if attempt.reason is not None and attempt.reason != "search_empty_page"
            )
            if any(attempt.capture_limited for attempt in collection.search_attempts):
                reasons.add("search_capture_limit")
            if collection.search_reason:
                reasons.add(collection.search_reason)
            if any(attempt.reason == "search_empty_page" for attempt in collection.search_attempts):
                reasons.add("search_empty_page")
            if any(attempt.more_available for attempt in collection.search_attempts):
                reasons.add("first_page_only")
        elif collection.pool_scan_truncated:
            reasons.add("library_scan_limited")
        output.append(
            SourceCoverage(
                source,
                len(observed_refs),
                len({item.canonical_video_id for item in matched}),
                len({item.canonical_account_id for item in matched if item.canonical_account_id}),
                len(shortlisted_ids),
                len({item.canonical_account_id for item in selected if item.canonical_account_id}),
                tuple(sorted(reasons)),
            )
        )
    return tuple(output)


def screen_benchmark_candidates(
    collection: BenchmarkCollection, *, target_follower_count: int | None = None
) -> BenchmarkShortlist:
    """结构化粗筛按业务依据和多样性取样，热度与媒体精筛由后续阶段负责。"""
    groups: dict[str, list[BenchmarkCandidate]] = defaultdict(list)
    observed_accounts: dict[tuple[str, str], set[str]] = defaultdict(set)
    retained_observations: dict[tuple[str, str, str | None], list[CapturedWork]] = defaultdict(list)
    rejections: list[RejectedObservation] = []
    facts = {fact.evidence_ref: fact for fact in collection.works}
    for video_id, parsed_accounts in collection.search_accounts.items():
        observed_accounts[PLATFORM_DOUYIN, video_id].update(parsed_accounts)
    for work in collection.works:
        if work.canonical_video_id is not None:
            video_key = (work.platform, work.canonical_video_id)
            retained_observations[*video_key, work.canonical_account_id].append(work)
            if work.canonical_account_id is not None:
                observed_accounts[video_key].add(work.canonical_account_id)
    for work in sorted(collection.works, key=lambda entry: entry.evidence_ref):
        if work.platform == PLATFORM_DOUYIN and work.canonical_video_id is not None:
            owners = observed_accounts[work.platform, work.canonical_video_id]
            conflict = len(owners) > 1
            if collection.scope.target_account_id in owners or (
                work.canonical_video_id in collection.plan.own_video_ids
            ):
                issue = (
                    "conflicting_account_id"
                    if conflict
                    else "unknown_account_id"
                    if work.canonical_account_id is None
                    else None
                )
                rejections.append(RejectedObservation(work.evidence_ref, "own_work", issue))
                continue
            if conflict:
                rejections.append(
                    RejectedObservation(
                        work.evidence_ref,
                        "conflicting_account_id",
                        "unknown_account_id" if work.canonical_account_id is None else None,
                    )
                )
                continue
        match = _match(work, collection)
        if isinstance(match, str):
            rejections.append(RejectedObservation(work.evidence_ref, match))
        else:
            groups[match.canonical_video_id].append(match)

    def priority(item: BenchmarkCandidate) -> tuple[int, bool, int, int, int, bool, datetime, str]:
        fact = facts[item.primary_ref]
        size_band = _size_band(fact.follower_count, target_follower_count)
        return (
            len(item.matched_topics),
            item.region_mentioned is not None,
            len(item.business_terms),
            {"partner": 2, "growth": 1, "other": 0, "unknown": 0}[size_band],
            -len(item.comparability_gaps),
            fact.source == CaptureSource.SEARCH,
            fact.published_at or collection.captured_at,
            item.canonical_video_id,
        )

    unique = []
    for group in groups.values():
        ordered = sorted(
            group, key=lambda item: _observation_key(item, facts[item.primary_ref]), reverse=True
        )
        primary = ordered[0]
        # 无法确认作者的副本不能作为已确认账号的证据引用。
        same_identity = [
            item for item in ordered if item.canonical_account_id == primary.canonical_account_id
        ]
        observations = retained_observations[
            PLATFORM_DOUYIN, primary.canonical_video_id, primary.canonical_account_id
        ]
        metric_conflict_refs = (
            tuple(sorted(item.evidence_ref for item in observations))
            if (primary.canonical_video_id, primary.canonical_account_id)
            in collection.truncated_metric_conflicts
            or _conflicting_observations(observations)
            else ()
        )
        unique.append(
            replace(
                primary,
                evidence_refs=tuple(item.primary_ref for item in same_identity),
                sources=tuple(
                    dict.fromkeys(source for item in same_identity for source in item.sources)
                ),
                hit_keywords=tuple(
                    dict.fromkeys(word for item in same_identity for word in item.hit_keywords)
                ),
                comparability_gaps=(
                    (*primary.comparability_gaps, "conflicting_observations")
                    if metric_conflict_refs
                    else primary.comparability_gaps
                ),
                metric_conflict_refs=metric_conflict_refs,
            )
        )
        rejections.extend(
            RejectedObservation(
                item.primary_ref,
                "duplicate_work",
                "unknown_account_id" if item.canonical_account_id is None else None,
            )
            for item in ordered
            if item != primary
        )

    by_account: dict[tuple[bool, str], list[BenchmarkCandidate]] = defaultdict(list)
    for item in sorted(unique, key=priority, reverse=True):
        by_account[
            item.canonical_account_id is None, item.canonical_account_id or item.canonical_video_id
        ].append(item)
    candidates: list[BenchmarkCandidate] = []
    for rank in range(max(map(len, by_account.values()), default=0)):
        # 每轮仍优先覆盖不同账号，有限名额按匹配依据而非账号 ID 排序。
        diverse_groups = sorted(
            (key for key in by_account if rank < len(by_account[key])),
            key=lambda key: (not key[0], priority(by_account[key][rank])),
            reverse=True,
        )
        for key in diverse_groups:
            account_works = by_account[key]
            item = account_works[rank]
            if rank >= collection.config.works_per_account:
                rejections.extend(
                    RejectedObservation(ref, "account_work_limit") for ref in item.evidence_refs
                )
            elif len(candidates) >= collection.config.candidate_limit:
                rejections.extend(
                    RejectedObservation(ref, "candidate_limit") for ref in item.evidence_refs
                )
            else:
                candidates.append(item)

    account_candidates: dict[str, list[BenchmarkCandidate]] = defaultdict(list)
    for item in candidates:
        if item.canonical_account_id is not None:
            account_candidates[item.canonical_account_id].append(item)
    accounts = []
    for account_id, items in account_candidates.items():
        refs = tuple(ref for item in items for ref in item.evidence_refs)
        follower_fact = next(
            (facts[ref] for ref in refs if facts[ref].follower_count is not None), None
        )
        followers = follower_fact.follower_count if follower_fact else None
        accounts.append(
            BenchmarkAccount(
                account_id,
                tuple(item.canonical_video_id for item in items),
                refs,
                followers,
                follower_fact.evidence_ref if follower_fact else None,
                _size_band(followers, target_follower_count),
            )
        )

    sources = {source for item in candidates for source in item.sources}
    source_mode: Literal["external_only", "library_only", "combined", "none"] = "none"
    if sources:
        if CaptureSource.SEARCH not in sources:
            source_mode = "library_only"
        else:
            source_mode = "external_only" if len(sources) == 1 else "combined"
    reasons = []
    if collection.search_reason:
        reasons.append(collection.search_reason)
    coverage = _source_coverage(
        collection, [item for group in groups.values() for item in group], candidates, rejections
    )
    external, *library = coverage
    if (
        collection.search_status in ("partial", "available")
        and not external.eligible_works
        and "search_capture_limit" not in external.shortfall_reasons
    ):
        reasons.append("no_eligible_external_works")
    if collection.pool_scan_truncated:
        reasons.append("library_scan_limited")
    if collection.pool_status != "no_keywords" and not any(item.eligible_works for item in library):
        reasons.append("no_eligible_library_works")
    if len(unique) < collection.config.candidate_limit:
        reasons.append("insufficient_eligible_works")
    if len(candidates) < collection.config.candidate_limit and any(
        item.reason == "account_work_limit" for item in rejections
    ):
        reasons.append("account_work_limit")
    if len(accounts) < collection.config.account_target:
        reasons.append("insufficient_identified_accounts")
    if any(item.canonical_account_id is None for item in candidates):
        reasons.append("candidate_accounts_unverified")
    return BenchmarkShortlist(
        tuple(candidates),
        tuple(accounts),
        tuple(rejections),
        source_mode,
        collection.config.candidate_limit,
        collection.config.account_target,
        tuple(reasons),
        coverage,
    )


@dataclass(frozen=True)
class BenchmarkDiscovery:
    collection: BenchmarkCollection
    shortlist: BenchmarkShortlist


def discover_benchmarks(
    conn: BusinessConnection,
    *,
    scope: BenchmarkScope,
    profile: Mapping[ProfileField, Label[str]],
    content_mix: ContentMix,
    external_search_allowed: bool,
    config: BenchmarkConfig = BenchmarkConfig(),
    now: datetime | None = None,
    own_video_ids: Collection[str] = (),
    target_follower_count: int | None = None,
) -> BenchmarkDiscovery:
    collection = collect_benchmark_inputs(
        conn,
        scope=scope,
        profile=profile,
        content_mix=content_mix,
        external_search_allowed=external_search_allowed,
        config=config,
        now=now,
        own_video_ids=own_video_ids,
    )
    return BenchmarkDiscovery(
        collection,
        screen_benchmark_candidates(collection, target_follower_count=target_follower_count),
    )


@dataclass(frozen=True)
class BenchmarkFormatEvidence:
    """形式由同一任务的媒体采集侧确认，并绑定同行候选使用的那条观察。"""

    scope: BenchmarkScope
    work_id: WorkId
    observation_ref: str
    media_evidence_ref: str
    work_format: WorkFormat


def _matches_authorized_frame(
    form: BenchmarkFormatEvidence,
    scope: BenchmarkScope,
    work_id: WorkId,
    fact: CapturedWork,
    media_result: tuple[AuthorizedMedia, WorkAnalysis] | None,
    media_scope: EvidenceScope | None,
) -> bool:
    if (
        media_result is None
        or form.scope != scope
        or form.work_id != work_id
        or form.observation_ref != fact.evidence_ref
        or not form.media_evidence_ref.strip()
        or form.media_evidence_ref == fact.evidence_ref
    ):
        return False
    authorized, analysis = media_result
    captured_scope = authorized.scope
    if (
        (
            captured_scope.report_id,
            captured_scope.task_id,
            captured_scope.target_account_id,
        )
        != (scope.report_id, scope.task_id, scope.target_account_id)
        or captured_scope.owner_id != (media_scope.owner_id if media_scope else scope.owner_id)
        or authorized.work_id != work_id
        or authorized.kind != "video"
        or authorized.captured_at.utcoffset() is None
        or not authorized.storage_uri.strip()
        or re.fullmatch(r"[0-9a-fA-F]{64}", authorized.sha256) is None
        or analysis.work_id != work_id
        or form.work_format not in analysis.formats
    ):
        return False
    if media_scope is not None and captured_scope != media_scope:
        return False
    frames = [row for row in analysis.evidence if row.evidence_id == form.media_evidence_ref]
    if len(frames) != 1:
        return False
    frame = frames[0]
    return (
        frame.scope == captured_scope
        and frame.work_id == work_id
        and frame.kind == "frame"
        and frame.source == "media"
        and frame.status == "available"
        and "frame" in frame.covered_fields
        and frame.time_ms is not None
        and analysis.duration_ms is not None
        and 0 <= frame.time_ms <= analysis.duration_ms
        and frame.captured_at == authorized.captured_at
        and frame.original_uri == authorized.storage_uri
        and frame.original_sha256 == authorized.sha256
        and bool(frame.asset_key)
        and re.fullmatch(r"[0-9a-fA-F]{64}", frame.content_sha256 or "") is not None
    )


@dataclass(frozen=True)
class ComparisonCoverage:
    measured_works: int
    measured_accounts: int
    comparable_works: int
    comparable_accounts: int
    shortfall_reasons: tuple[str, ...]


@dataclass(frozen=True)
class BenchmarkComparison(PeerComparison):
    coverage: ComparisonCoverage
    coverage_by_source: Mapping[CaptureSource, ComparisonCoverage]
    excluded_observations: tuple[RejectedObservation, ...]


def _comparison_coverage(
    measured: set[WorkId], comparable: set[WorkId], reasons: set[str]
) -> ComparisonCoverage:
    return ComparisonCoverage(
        len(measured),
        len({(work.platform, work.canonical_account_id) for work in measured}),
        len(comparable),
        len({(work.platform, work.canonical_account_id) for work in comparable}),
        tuple(sorted(reasons)),
    )


def compare_benchmark_works(
    discovery: BenchmarkDiscovery,
    *,
    verified_formats: Mapping[WorkId, BenchmarkFormatEvidence],
    trusted_media: Mapping[WorkId, tuple[AuthorizedMedia, WorkAnalysis]] | None = None,
    media_scope: EvidenceScope | None = None,
    window_days: Literal[30, 90] = 30,
) -> BenchmarkComparison:
    """形式声明须在授权采集和独立分析清单中找到实际帧。

    报告所有人与搜索发起者不同时，由任务编排提供已授权的媒体范围。
    """
    facts = {fact.evidence_ref: fact for fact in discovery.collection.works}
    works = []
    sources: dict[WorkId, CaptureSource] = {}
    excluded = []
    for item in discovery.shortlist.candidates:
        fact = facts.get(item.primary_ref)
        if fact is None or (fact.platform, fact.canonical_account_id, fact.canonical_video_id) != (
            PLATFORM_DOUYIN,
            item.canonical_account_id,
            item.canonical_video_id,
        ):
            raise ValueError("同行候选缺少匹配的采集证据。")
        if item.canonical_account_id is None:
            excluded.append(RejectedObservation(item.primary_ref, "unknown_account_id"))
            continue
        work_id = WorkId(PLATFORM_DOUYIN, item.canonical_account_id, item.canonical_video_id)
        if "conflicting_observations" in item.comparability_gaps:
            excluded.append(RejectedObservation(item.primary_ref, "conflicting_observations"))
            continue
        form = verified_formats.get(work_id)
        format_matches = form is not None and _matches_authorized_frame(
            form,
            discovery.collection.scope,
            work_id,
            fact,
            trusted_media.get(work_id) if trusted_media is not None else None,
            media_scope,
        )
        if form is not None and not format_matches:
            excluded.append(RejectedObservation(item.primary_ref, "format_evidence_mismatch"))
        sources[work_id] = fact.source
        works.append(
            RelativeWork(
                id=work_id,
                published_at=fact.published_at,
                content_form=form.work_format if form is not None and format_matches else None,
                follower_count=fact.follower_count,
                digg_count=fact.likes,
                comment_count=fact.comments,
                collect_count=fact.collects,
                share_count=fact.shares,
                play_count=fact.play_count,
                play_definition=fact.play_definition,
                play_evidence_ref=fact.evidence_ref
                if fact.play_count is not None and fact.play_definition is not None
                else None,
            )
        )
    comparison = compare_peer_works(
        works, as_of=discovery.collection.captured_at, window_days=window_days
    )
    measured = {entry.work.id for group in comparison.cohorts for entry in group.works}
    comparable = {
        entry.work.id
        for group in comparison.cohorts
        for entry in group.works
        if entry.relative_index is not None
    }
    reasons: dict[CaptureSource, set[str]] = defaultdict(set)
    for issue in comparison.issues:
        reasons[sources[issue.id]].add(issue.reason)
    for rejected in excluded:
        reasons[facts[rejected.evidence_ref].source].add(rejected.reason)
    for group in comparison.cohorts:
        if group.baseline.unavailable_reason is not None:
            for entry in group.works:
                reasons[sources[entry.work.id]].add(group.baseline.unavailable_reason)
    return BenchmarkComparison(
        window_days=comparison.window_days,
        cohorts=comparison.cohorts,
        issues=comparison.issues,
        coverage=_comparison_coverage(measured, comparable, set().union(*reasons.values())),
        coverage_by_source={
            source: _comparison_coverage(
                {work for work in measured if sources[work] == source},
                {work for work in comparable if sources[work] == source},
                reasons[source],
            )
            for source in CaptureSource
        },
        excluded_observations=tuple(excluded),
    )
