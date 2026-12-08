from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from test_customer_registration import registration_dsn  # noqa: F401

from app.account_diagnosis_benchmark import (
    BenchmarkConfig,
    BenchmarkScope,
    CaptureSource,
    build_benchmark_queries,
    compare_benchmark_works,
    discover_benchmarks,
    screen_benchmark_candidates,
)
from app.account_diagnosis_profile import (
    ProfileCorrection,
    ProfileWork,
    WorkFormat,
    WorkObservation,
    classify_recent_works,
    observations_from_bio,
    resolve_profile,
)
from app.account_diagnosis_relative_metrics import WorkId
from app.db_portable import BusinessConnection
from app.viral_tikhub import (
    DOUYIN_GENERAL_SEARCH_PATH,
    DOUYIN_USER_POSTS_PATH,
    DOUYIN_USER_PROFILE_BY_UNIQUE_ID_PATH,
    DOUYIN_USER_PROFILE_PATH,
    ViralSourceClient,
    ViralSourceError,
    account_diagnosis_disabled,
)

SEC_UID = "MS4wLjABAAAAxakJHNxB0cmKZ6c6FthE2vA7he6kHmgSBp9YjggHR8"
_BENCHMARK_NOW = datetime(2026, 12, 8, 2, tzinfo=UTC)
_BENCHMARK_TARGET = "test_douyin_target_0001"
_BENCHMARK_PEERS = tuple(f"test_douyin_peer_{index:04d}" for index in range(1, 7))


def _benchmark_profile():
    profile = resolve_profile(
        observations_from_bio("主营：乡墅设计；角色：设计师；服务范围：湖南", "fixture.bio")
    )
    mix = classify_recent_works(
        [
            ProfileWork(
                "900",
                _BENCHMARK_NOW - timedelta(days=8),
                (WorkObservation("caption", "fixture.own.900", caption="自建房户型和造价"),),
            )
        ],
        collected_at=_BENCHMARK_NOW,
    )
    return profile, mix


def _benchmark_scope(owner: str = "fixture-user-a") -> BenchmarkScope:
    return BenchmarkScope(f"task-{owner}", f"report-{owner}", owner, _BENCHMARK_TARGET)


def _search_card(
    video_id: str,
    *,
    account: str | None = _BENCHMARK_PEERS[0],
    title: str = "湖南乡墅设计 户型及预算",
    age: int | None = 8,
    followers: int | None = 15_000,
    likes: int | None = 4,
    play_count: int | None = 100,
    other_metrics: int | None = 0,
) -> dict[str, Any]:
    return {
        "type": 1,
        "data": {
            "aweme_info": {
                "aweme_id": video_id,
                "desc": title,
                "author": {"sec_uid": account, "nickname": "同昵称", "follower_count": followers},
                "create_time": int((_BENCHMARK_NOW - timedelta(days=age)).timestamp())
                if age is not None
                else None,
                "statistics": {
                    "digg_count": likes,
                    "play_count": play_count,
                    "comment_count": other_metrics,
                    "share_count": other_metrics,
                    "collect_count": other_metrics,
                },
                "video": {"duration": 10_000},
            }
        },
    }


@pytest.fixture()
def benchmark_pg(registration_dsn):  # noqa: F811
    with psycopg.connect(registration_dsn) as raw:
        for actor in ("fixture-user-a", "fixture-user-b", "shared-wallet"):
            raw.execute(
                "INSERT INTO users (id, username, display_name, role) VALUES (%s,%s,%s,'customer')",
                (actor, actor, actor),
            )
        yield raw
        raw.rollback()


def _benchmark_discover(raw, *, owner="fixture-user-a", allowed=True, config=BenchmarkConfig()):
    profile, mix = _benchmark_profile()
    return discover_benchmarks(
        BusinessConnection.postgres(raw),
        scope=_benchmark_scope(owner),
        profile=profile,
        content_mix=mix,
        external_search_allowed=allowed,
        config=config,
        now=_BENCHMARK_NOW,
        target_follower_count=10_000,
    )


def _configure_search(monkeypatch, cards):
    transport = _GetTransport({"business_data": cards})
    monkeypatch.delenv("VIDEO_REPLICA_DATABASE_URL", raising=False)
    monkeypatch.setenv("ACCOUNT_DIAGNOSIS_DISABLED", "0")
    monkeypatch.setattr(
        "app.account_diagnosis_benchmark.account_diagnosis_client_from_settings",
        lambda _: ViralSourceClient(api_key="test-key", transport=transport),
    )
    return transport


def test_benchmark_keywords_use_ad03_corrections_and_controlled_vocabulary():
    profile, mix = _benchmark_profile()
    plan = build_benchmark_queries(profile, mix)
    assert plan.keywords == (
        "乡墅设计",
        "湖南乡墅设计",
        "乡墅设计 造价",
        "乡墅设计 户型",
        "乡墅设计 设计师",
        "乡墅设计 案例",
    )
    assert plan.own_video_ids == {"900"}
    corrected = resolve_profile(
        observations_from_bio("主营：乡墅设计", "fixture.bio"),
        corrections={
            "business": ProfileCorrection("旧房改造", "fixture.correction"),
            "service_area": ProfileCorrection("湖南某村某户", "fixture.correction"),
        },
    )
    assert build_benchmark_queries(corrected, mix, keyword_limit=4).keywords == (
        "农村旧房改造",
        "农村旧房改造 造价",
        "农村旧房改造 户型",
        "农村旧房改造 案例",
    )
    no_works = classify_recent_works([], collected_at=_BENCHMARK_NOW)
    assert build_benchmark_queries(resolve_profile([]), no_works).keywords == ()


def test_benchmark_transport_preserves_diagnosis_facts_only_when_requested():
    transport = _GetTransport({"business_data": [_search_card("101", followers=None, likes=0)]})
    client = ViralSourceClient(api_key="test-key", transport=transport)
    ordinary = client.douyin_search_page(keyword="乡墅").videos[0]
    diagnosis = client.douyin_search_page(keyword="乡墅", include_diagnosis_facts=True).videos[0]
    assert diagnosis.native["_douyin_author_sec_uid"] == _BENCHMARK_PEERS[0]
    assert diagnosis.native["_douyin_author_follower_count"] is None
    assert diagnosis.native["_douyin_play_count"] == 100
    assert ordinary.likes == diagnosis.likes == 0
    assert ordinary.to_client_dict() == diagnosis.to_client_dict()
    assert "_douyin_author_sec_uid" not in ordinary.native


def test_benchmark_transport_rejects_unrecognized_payload_and_keeps_rounded_counts_unknown():
    card = _search_card("101", likes="1.2万+", followers="2万", play_count=True)
    transport = _GetTransport({"business_data": [card]})
    client = ViralSourceClient(api_key="test-key", transport=transport)
    assert client.douyin_search_page(keyword="乡墅").videos[0].likes == 12_000
    diagnosis = client.douyin_search_page(keyword="乡墅", include_diagnosis_facts=True).videos[0]
    assert diagnosis.likes is None
    assert diagnosis.native["_douyin_author_follower_count"] is None
    assert diagnosis.native["_douyin_play_count"] is None
    transport.data = {}
    with pytest.raises(ViralSourceError, match="结构不可识别"):
        client.douyin_search_page(keyword="乡墅", include_diagnosis_facts=True)


@pytest.mark.pg
def test_benchmark_entry_filters_deduplicates_and_exposes_actual_coverage(
    benchmark_pg, monkeypatch
):
    cards = [
        _search_card("101"),
        _search_card("102", account=_BENCHMARK_PEERS[1], followers=70_000, likes=0),
        _search_card("103", account=None, followers=None),
        _search_card("104", account=_BENCHMARK_PEERS[2], title="手游 乡墅设计户型"),
        _search_card("105", account=_BENCHMARK_PEERS[2], title="城市高层住宅设计"),
        _search_card("106", account=_BENCHMARK_PEERS[2], title="农村旧房翻新"),
        _search_card("107", age=91),
        _search_card("108", age=None),
        _search_card("109", age=-1),
        _search_card("110", likes=None, play_count=None, other_metrics=None),
        _search_card("111", account=_BENCHMARK_TARGET),
        _search_card("900", account=None),
        _search_card(""),
        _search_card("bad/video"),
        _search_card("112"),
        _search_card("112", account=_BENCHMARK_PEERS[2]),
    ]
    transport = _configure_search(monkeypatch, cards)
    result = _benchmark_discover(
        benchmark_pg, config=BenchmarkConfig(keyword_limit=4, search_request_limit=2)
    )
    collection, shortlist = result.collection, result.shortlist
    sent = [json.loads(request["body"]) for request in transport.requests]
    assert [request["keyword"] for request in sent] == list(collection.plan.keywords[:2])
    assert all(request["publish_time"] == "180" for request in sent)
    assert all(DOUYIN_GENERAL_SEARCH_PATH in request["url"] for request in transport.requests)
    assert collection.search_status == "partial"
    assert [attempt.work_rows for attempt in collection.search_attempts] == [16, 16, 0, 0]
    assert len(collection.works) == 32
    assert shortlist.source_mode == "external_only"
    assert (shortlist.works_found, shortlist.works_target) == (3, 30)
    assert (shortlist.accounts_found, shortlist.accounts_target) == (2, 5)
    assert {item.size_band for item in shortlist.accounts} == {"partner", "growth"}
    assert {row.canonical_video_id for row in shortlist.candidates} == {"101", "102", "103"}
    assert "candidate_accounts_unverified" in shortlist.missing_reasons
    assert "insufficient_identified_accounts" in shortlist.missing_reasons
    assert {row.reason for row in shortlist.rejections} == {
        "irrelevant_content",
        "unrelated_business",
        "inactive_work",
        "unknown_publish_time",
        "future_publish_time",
        "no_comparable_metrics",
        "own_work",
        "invalid_video_id",
        "conflicting_account_id",
        "duplicate_work",
    }
    facts = {row.evidence_ref: row for row in collection.works}
    for candidate in shortlist.candidates:
        assert set(candidate.hit_keywords) == set(collection.plan.keywords[:2])
        assert len(candidate.evidence_refs) == 2
        assert facts[candidate.primary_ref].canonical_url.endswith(candidate.canonical_video_id)
        for ref in candidate.evidence_refs:
            assert facts[ref].canonical_account_id == candidate.canonical_account_id
            assert facts[ref].canonical_video_id == candidate.canonical_video_id
    unknown = next(item for item in shortlist.candidates if item.canonical_account_id is None)
    assert facts[unknown.primary_ref].follower_count is None
    assert facts[unknown.primary_ref].nickname == "同昵称"
    assert screen_benchmark_candidates(collection, target_follower_count=10_000) == shortlist
    assert benchmark_pg.execute("SELECT count(*) FROM viral_videos").fetchone()[0] == 0
    assert benchmark_pg.execute("SELECT count(*) FROM viral_content_sources").fetchone()[0] == 0


@pytest.mark.pg
def test_benchmark_candidate_and_author_caps_preserve_distinct_account_coverage(
    benchmark_pg, monkeypatch
):
    cards = [
        *[_search_card(str(n)) for n in range(210, 214)],
        _search_card("220", account=_BENCHMARK_PEERS[1]),
        _search_card("230", account=_BENCHMARK_PEERS[2]),
        _search_card("240", account=_BENCHMARK_PEERS[3]),
    ]
    _configure_search(monkeypatch, cards)
    result = _benchmark_discover(
        benchmark_pg,
        config=BenchmarkConfig(candidate_limit=3, works_per_account=1, search_request_limit=1),
    )
    assert (result.shortlist.works_found, result.shortlist.accounts_found) == (3, 3)
    assert result.shortlist.accounts_target == 5
    assert {issue.reason for issue in result.shortlist.rejections} == {
        "account_work_limit",
        "candidate_limit",
    }


@pytest.mark.pg
def test_benchmark_default_bounds_and_reports_more_than_five_candidate_accounts(
    benchmark_pg, monkeypatch
):
    cards = [_search_card(str(n), account=f"test_douyin_peer_{n:04d}") for n in range(601, 641)]
    transport = _configure_search(monkeypatch, cards)
    result = _benchmark_discover(benchmark_pg)
    assert len(transport.requests) == 6
    assert result.collection.search_status == "available"
    assert len(result.collection.works) == 240
    assert result.shortlist.works_found == result.shortlist.works_target == 30
    assert (result.shortlist.accounts_found, result.shortlist.accounts_target) == (30, 5)


def _pool_work(raw, video_id, *, owner=None, public=False, visibility=None):
    raw.execute(
        "INSERT INTO viral_videos(platform,video_id,title,author,likes,published_at,"
        "collection_published,pushed_at) "
        "VALUES('douyin',%s,'乡墅设计 户型','同昵称',0,%s,%s,CASE WHEN %s THEN now() END)",
        (video_id, int((_BENCHMARK_NOW - timedelta(days=7)).timestamp()), int(public), public),
    )
    if owner:
        raw.execute(
            "INSERT INTO viral_link_resolution_receipts(id,owner_user_id,idempotency_key,"
            "normalized_url,purpose,request_hash,status,response_json,lease_owner,"
            "lease_expires_at) "
            "VALUES(%s,%s,%s,'https://example.invalid/share','replica','hash','SUCCEEDED',%s,'t',now())",
            (
                video_id,
                owner,
                video_id,
                json.dumps({"item": {"platform": "douyin", "videoId": video_id}}),
            ),
        )
    if public:
        raw.execute(
            "INSERT INTO viral_content_sources(batch_id,source_kind,platform,video_id,keyword) "
            "VALUES(%s,'admin_link_import','douyin',%s,'')",
            (video_id, video_id),
        )
        raw.execute(
            "INSERT INTO viral_media_preparations"
            "(id,platform,video_id,media_kind,status,storage_uri) "
            "VALUES(%s,'douyin',%s,'video','SUCCEEDED','fake://test/video.mp4')",
            (video_id, video_id),
        )
    if visibility:
        raw.execute(
            "INSERT INTO viral_video_visibility(platform,video_id,status) VALUES('douyin',%s,%s)",
            (video_id, visibility),
        )


@pytest.mark.pg
@pytest.mark.parametrize(
    ("external", "expected_status", "expected_reason"),
    [
        ("disabled", "disabled", "search_disabled"),
        ("missing_config", "unavailable", "source_configuration_unavailable"),
        ("failure", "unavailable", "search_requests_failed"),
        ("empty", "partial", "no_eligible_external_works"),
    ],
)
def test_benchmark_pool_fallback_uses_existing_actor_visibility(
    benchmark_pg, monkeypatch, external, expected_status, expected_reason
):
    _pool_work(benchmark_pg, "301", public=True)
    _pool_work(benchmark_pg, "302", owner="fixture-user-a")
    _pool_work(benchmark_pg, "303", owner="fixture-user-b")
    _pool_work(benchmark_pg, "304", owner="fixture-user-a", visibility="HIDDEN")
    _pool_work(benchmark_pg, "305", public=True, visibility="UNAVAILABLE")
    _pool_work(benchmark_pg, "306")
    _pool_work(benchmark_pg, "307", owner="fixture-user-a")
    benchmark_pg.execute("UPDATE viral_videos SET deleted_at=now() WHERE video_id='307'")
    if external == "missing_config":
        monkeypatch.setenv("ACCOUNT_DIAGNOSIS_DISABLED", "0")
    else:
        transport = _configure_search(monkeypatch, [])
    if external == "failure":

        def failed(*args, **kwargs):
            raise TimeoutError("测试不导出上游地址")

        monkeypatch.setattr(transport, "request", failed)

    for actor, own_id in (
        ("fixture-user-a", "302"),
        ("fixture-user-b", "303"),
        ("shared-wallet", None),
    ):
        result = _benchmark_discover(
            benchmark_pg,
            owner=actor,
            allowed=external != "disabled",
            config=BenchmarkConfig(search_request_limit=1),
        )
        by_id = {fact.canonical_video_id: fact for fact in result.collection.works}
        assert result.collection.scope.owner_id == actor
        assert result.collection.search_status == expected_status
        assert expected_reason in result.shortlist.missing_reasons
        assert result.shortlist.source_mode == "library_only"
        assert set(by_id) == ({"301", own_id} if own_id else {"301"})
        assert by_id["301"].source == CaptureSource.PUBLIC_POOL
        if own_id:
            assert by_id[own_id].source == CaptureSource.PRIVATE_POOL
        assert result.shortlist.accounts_found == 0
        assert result.shortlist.works_found == len(by_id)
        assert by_id["301"].likes == 0 and by_id["301"].follower_count is None
        if external == "failure":
            assert result.collection.search_attempts[0].reason == "search_timeout"
    assert benchmark_pg.execute("SELECT count(*) FROM viral_videos").fetchone()[0] == 7


@pytest.mark.pg
def test_benchmark_pool_scan_limit_and_global_diagnosis_switch(benchmark_pg, monkeypatch):
    for work_id in ("401", "402", "403"):
        _pool_work(benchmark_pg, work_id, public=True)
    transport = _configure_search(monkeypatch, [])
    monkeypatch.setenv("ACCOUNT_DIAGNOSIS_DISABLED", "1")
    result = _benchmark_discover(benchmark_pg, config=BenchmarkConfig(pool_scan_limit=2))
    assert transport.requests == []
    assert result.collection.pool_scan_truncated
    assert "library_scan_limited" in result.shortlist.missing_reasons
    assert result.shortlist.works_found == 2


@pytest.mark.pg
def test_benchmark_mixed_sources_do_not_enrich_external_hits_from_other_owners(
    benchmark_pg, monkeypatch
):
    _pool_work(benchmark_pg, "451", owner="fixture-user-b")
    _pool_work(benchmark_pg, "452", owner="fixture-user-a")
    benchmark_pg.execute("UPDATE viral_videos SET likes=888 WHERE video_id='451'")
    _configure_search(monkeypatch, [_search_card("451", likes=4)])
    result = _benchmark_discover(benchmark_pg, config=BenchmarkConfig(search_request_limit=1))
    assert result.shortlist.source_mode == "combined"
    assert {
        (work.canonical_video_id, work.source, work.likes) for work in result.collection.works
    } == {
        ("451", CaptureSource.SEARCH, 4),
        ("452", CaptureSource.PRIVATE_POOL, 0),
    }
    observations = {fact.evidence_ref: fact for fact in result.collection.works}
    for candidate in result.shortlist.candidates:
        assert all(
            observations[ref].canonical_video_id == candidate.canonical_video_id
            for ref in candidate.evidence_refs
        )
    assert result.shortlist.works_found == 2
    assert result.shortlist.accounts_found == 1


@pytest.mark.pg
def test_benchmark_combination_calls_ad05_with_verified_formats_and_honest_denominators(
    benchmark_pg, monkeypatch
):
    def sample(n, account, *, likes=9, play_count=100):
        return _search_card(
            str(n), account=_BENCHMARK_PEERS[account], likes=likes, play_count=play_count
        )

    cards = [
        *[
            sample(n, n % 2, likes=n - 501, play_count=100 if n < 506 else None)
            for n in range(501, 507)
        ],
        *[sample(n, 2) for n in range(511, 516)],
        *[sample(n, 3 + n % 2, likes=0, play_count=0) for n in range(521, 526)],
        sample(531, 5, play_count=None),
        sample(532, 5),
    ]
    _configure_search(monkeypatch, cards)
    result = _benchmark_discover(
        benchmark_pg, config=BenchmarkConfig(search_request_limit=1, works_per_account=6)
    )
    assert (result.shortlist.works_found, result.shortlist.accounts_found) == (18, 6)
    unverified = compare_benchmark_works(result, verified_formats={})
    assert not unverified.cohorts
    assert len(unverified.issues) == 18
    assert {issue.reason for issue in unverified.issues} == {"unknown_content_form"}

    formats_by_range = {
        50: WorkFormat.REAL_PERSON_TALKING,
        51: WorkFormat.CONSTRUCTION_FOOTAGE,
        52: WorkFormat.CASE_SHOWCASE,
        53: WorkFormat.FLOOR_PLAN_WALKTHROUGH,
    }
    formats = {
        WorkId("douyin", item.canonical_account_id, item.canonical_video_id): formats_by_range[
            int(item.canonical_video_id) // 10
        ]
        for item in result.shortlist.candidates
        if item.canonical_account_id
    }
    # 错账号的同作品分类不能进入比较。
    wrong_identity = WorkId("douyin", _BENCHMARK_TARGET, "531")
    del formats[WorkId("douyin", _BENCHMARK_PEERS[5], "531")]
    compared = compare_benchmark_works(
        result, verified_formats={**formats, wrong_identity: WorkFormat.STORY}
    )
    groups = {
        (entry.baseline.content_form, entry.baseline.basis.kind): entry
        for entry in compared.cohorts
    }
    talks = groups[WorkFormat.REAL_PERSON_TALKING, "public_interactions"]
    plays = groups[WorkFormat.REAL_PERSON_TALKING, "interactions_per_play"]
    assert (talks.baseline.work_count, talks.baseline.account_count, talks.baseline.median) == (
        6,
        2,
        2.5,
    )
    assert (plays.baseline.work_count, plays.baseline.account_count, plays.baseline.median) == (
        5,
        2,
        0.02,
    )
    assert plays.baseline.basis.play_definition == "douyin_search_aweme_play_count_v1"
    assert talks.works[0].relative_index == 2
    assert plays.works[0].relative_index == 2
    for form, issue, count in (
        (WorkFormat.CONSTRUCTION_FOOTAGE, "insufficient_accounts", 5),
        (WorkFormat.CASE_SHOWCASE, "nonpositive_median", 5),
        (WorkFormat.FLOOR_PLAN_WALKTHROUGH, "insufficient_works", 1),
    ):
        bucket = groups[form, "public_interactions"]
        assert (bucket.baseline.unavailable_reason, bucket.baseline.work_count) == (issue, count)
        assert all(work.relative_index is None for work in bucket.works)
    assert ("531", "unknown_content_form") in {
        (issue.id.canonical_video_id, issue.reason) for issue in compared.issues
    }
    assert ("506", "missing_play_count") in {
        (issue.id.canonical_video_id, issue.reason) for issue in compared.issues
    }

    bad = replace(result.shortlist.candidates[0], primary_ref="ad04.invalid")
    tampered = replace(result, shortlist=replace(result.shortlist, candidates=(bad,)))
    with pytest.raises(ValueError, match="匹配的采集证据"):
        compare_benchmark_works(tampered, verified_formats=formats)


class _GetTransport:
    """记录 GET 请求并把预置 data 段包装成上游信封."""

    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data
        self.requests: list[dict[str, Any]] = []

    def request(self, method: str, url: str, *, headers, body=None) -> bytes:
        self.requests.append({"method": method, "url": url, "body": body, "headers": dict(headers)})
        return json.dumps({"code": 200, "data": self.data}, ensure_ascii=False).encode("utf-8")


def _profile_payload() -> dict[str, Any]:
    return {
        "user": {
            "sec_uid": SEC_UID,
            "unique_id": "zsj001",
            "nickname": "众墅之家",
            "avatar_larger": {"url_list": ["https://cdn.example/avatar.jpg"]},
            "signature": "分享装修干货",
            "province": "浙江",
            "city": "杭州",
            "ip_location": "浙江",
            "follower_count": 12345,
            "following_count": 67,
            "total_favorited": 89012,
            "aweme_count": 345,
        }
    }


def test_user_profile_uses_get_without_body() -> None:
    transport = _GetTransport(_profile_payload())
    client = ViralSourceClient(api_key="test-key", transport=transport)
    profile = client.douyin_user_profile(sec_user_id=SEC_UID)

    assert profile.sec_user_id == SEC_UID
    assert profile.unique_id == "zsj001"
    assert profile.nickname == "众墅之家"
    assert profile.avatar_url == "https://cdn.example/avatar.jpg"
    assert profile.province == "浙江"
    assert profile.ip_location == "浙江"
    assert profile.follower_count == 12345
    assert profile.total_favorited == 89012
    assert profile.aweme_count == 345

    request = transport.requests[0]
    assert request["method"] == "GET"
    assert request["body"] is None
    assert DOUYIN_USER_PROFILE_PATH in request["url"]
    assert f"sec_user_id={SEC_UID}" in request["url"]


def test_user_profile_by_unique_id_hits_the_v2_path() -> None:
    transport = _GetTransport({"user_info": {"nickname": "另一个号"}})
    client = ViralSourceClient(api_key="test-key", transport=transport)
    profile = client.douyin_user_profile_by_unique_id(unique_id="@abc_123")

    assert profile.nickname == "另一个号"
    # 上游没回 sec_uid 时保留空串，由上层决定是否二次解析。
    assert profile.sec_user_id == ""
    assert DOUYIN_USER_PROFILE_BY_UNIQUE_ID_PATH in transport.requests[0]["url"]
    assert "unique_id=abc_123" in transport.requests[0]["url"]


@pytest.mark.parametrize("lookup", ["sec_uid", "unique_id"])
@pytest.mark.parametrize(
    "data",
    [
        {},
        {"user": {}},
        {"user_info": {}},
        {"user": None},
        {"user_info": None},
        {"user": []},
        {"user_info": []},
        {"user": "unavailable"},
        {"user_info": "unavailable"},
    ],
    ids=[
        "empty-response",
        "empty-user",
        "empty-user-info",
        "null-user",
        "null-user-info",
        "list-user",
        "list-user-info",
        "scalar-user",
        "scalar-user-info",
    ],
)
def test_empty_profile_is_rejected_before_falling_back_to_the_requested_id(
    data: dict[str, Any], lookup: str
) -> None:
    transport = _GetTransport(data)
    client = ViralSourceClient(api_key="test-key", transport=transport)
    with pytest.raises(ViralSourceError, match="账号资料"):
        if lookup == "sec_uid":
            client.douyin_user_profile(sec_user_id=SEC_UID)
        else:
            client.douyin_user_profile_by_unique_id(unique_id="abc_123")
    assert len(transport.requests) == 1


@pytest.mark.parametrize("wrapper", [None, "user", "user_info"])
def test_zero_statistics_do_not_make_a_profile_empty(wrapper: str | None) -> None:
    profile_data = {
        "nickname": "合法新账号",
        "follower_count": 0,
        "following_count": 0,
        "total_favorited": 0,
        "aweme_count": 0,
    }
    transport = _GetTransport(profile_data if wrapper is None else {wrapper: profile_data})
    profile = ViralSourceClient(api_key="test-key", transport=transport).douyin_user_profile(
        sec_user_id=SEC_UID
    )
    assert profile.sec_user_id == SEC_UID
    assert profile.nickname == "合法新账号"
    assert profile.follower_count == profile.following_count == 0
    assert profile.total_favorited == profile.aweme_count == 0


def test_user_posts_parse_statistics_and_missing_play_count() -> None:
    transport = _GetTransport(
        {
            "aweme_list": [
                {
                    "aweme_id": "7600000000000000001",
                    "desc": "三层小别墅开工",
                    "create_time": 1_700_000_000,
                    "statistics": {
                        "digg_count": 1200,
                        "comment_count": 34,
                        "share_count": 12,
                        "collect_count": 56,
                    },
                    "video": {"duration": 18_000},
                },
                {"aweme_id": "", "desc": "缺少 id 的脏数据"},
            ],
            "max_cursor": 1_699_000_000,
            "has_more": 1,
        }
    )
    client = ViralSourceClient(api_key="test-key", transport=transport)
    page = client.douyin_user_posts(sec_user_id=SEC_UID, count=99, sort_type=7)

    assert len(page.posts) == 1
    post = page.posts[0]
    assert post.aweme_id == "7600000000000000001"
    assert post.title == "三层小别墅开工"
    assert post.created_at == 1_700_000_000
    assert post.digg_count == 1200
    assert post.comment_count == 34
    assert post.share_count == 12
    assert post.collect_count == 56
    assert post.play_count is None
    assert post.duration_ms == 18_000
    assert page.max_cursor == 1_699_000_000
    assert page.has_more is True

    url = transport.requests[0]["url"]
    assert DOUYIN_USER_POSTS_PATH in url
    assert "count=20" in url  # 上游上限 20，超出必须在本地收口
    assert "sort_type=1" in url


def test_user_posts_accepts_nested_data_block() -> None:
    transport = _GetTransport(
        {"data": {"aweme_list": [{"aweme_id": "1", "desc": "嵌套", "create_time": 1}]}}
    )
    client = ViralSourceClient(api_key="test-key", transport=transport)
    page = client.douyin_user_posts(sec_user_id=SEC_UID)
    assert [post.aweme_id for post in page.posts] == ["1"]
    assert page.posts[0].play_count is None


def test_empty_sec_uid_is_rejected_before_any_request() -> None:
    transport = _GetTransport({})
    client = ViralSourceClient(api_key="test-key", transport=transport)
    with pytest.raises(ViralSourceError):
        client.douyin_user_profile(sec_user_id="  ")
    with pytest.raises(ViralSourceError):
        client.douyin_user_posts(sec_user_id="")
    assert transport.requests == []


def test_account_diagnosis_switch_is_independent_of_viral_retirement(monkeypatch) -> None:
    monkeypatch.delenv("ACCOUNT_DIAGNOSIS_DISABLED", raising=False)
    assert account_diagnosis_disabled() is False
    monkeypatch.setenv("ACCOUNT_DIAGNOSIS_DISABLED", "1")
    assert account_diagnosis_disabled() is True


@pytest.mark.parametrize(
    "data",
    [{"id": 777123, "nick_name": "星图达人"}, {"id": 777123, "user": None}],
    ids=["plain", "empty-optional-user"],
)
def test_xingtu_kol_id_parses_the_star_id(data: dict[str, Any]) -> None:
    from app.viral_tikhub import DOUYIN_XINGTU_KOL_ID_PATH

    transport = _GetTransport(data)
    client = ViralSourceClient(api_key="test-key", transport=transport)
    kol_id = client.douyin_xingtu_kol_id(sec_user_id=SEC_UID)

    assert kol_id == "777123"
    assert DOUYIN_XINGTU_KOL_ID_PATH in transport.requests[0]["url"]
    assert f"sec_user_id={SEC_UID}" in transport.requests[0]["url"]


def test_xingtu_kol_id_returns_none_for_uncollected_account() -> None:
    transport = _GetTransport({"id": 0})
    client = ViralSourceClient(api_key="test-key", transport=transport)
    assert client.douyin_xingtu_kol_id(sec_user_id=SEC_UID) is None


def test_xingtu_author_videos_parse_rates() -> None:
    from app.viral_tikhub import DOUYIN_XINGTU_AUTHOR_VIDEOS_PATH

    transport = _GetTransport(
        {
            "items": [
                {
                    "item_id": "7600000000000000001",
                    "watch_cnt": "12.3万",
                    "finish_rate": "45.6%",
                    "interact_rate": 6.1,
                },
                {"item_id": "7600000000000000002", "watch_cnt": 800, "finish_rate": 30},
            ],
        }
    )
    client = ViralSourceClient(api_key="test-key", transport=transport)
    videos = client.douyin_xingtu_author_videos(o_author_id="777123", page=2)

    assert len(videos) == 2
    assert videos[0].watch_cnt == 123_000
    assert videos[0].finish_rate == 45.6
    assert videos[0].interact_rate == 6.1
    assert videos[1].finish_rate == 30.0
    url = transport.requests[0]["url"]
    assert DOUYIN_XINGTU_AUTHOR_VIDEOS_PATH in url
    assert "o_author_id=777123" in url
    assert "page=2" in url
