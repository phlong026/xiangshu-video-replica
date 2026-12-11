from __future__ import annotations

import gzip
import json
import time
import zlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
from http.client import IncompleteRead
from io import BytesIO
from types import SimpleNamespace
from typing import Any
from urllib.error import HTTPError, URLError

import psycopg
import pytest
from cryptography.fernet import Fernet
from test_account_diagnosis_media_analysis import _model
from test_account_diagnosis_media_analysis import storage as benchmark_media_storage  # noqa: F401
from test_account_diagnosis_media_analysis import videos as benchmark_media_videos  # noqa: F401
from test_customer_registration import registration_dsn  # noqa: F401

from app import viral_tikhub
from app.account_diagnosis_benchmark import (
    BenchmarkCollection,
    BenchmarkConfig,
    BenchmarkFormatEvidence,
    BenchmarkScope,
    CapturedWork,
    CaptureSource,
    build_benchmark_queries,
    compare_benchmark_works,
    discover_benchmarks,
    screen_benchmark_candidates,
)
from app.account_diagnosis_media_analysis import (
    AuthorizedMedia,
    EvidenceScope,
    WorkAnalysis,
    analyze_work,
)
from app.account_diagnosis_profile import (
    ProfileCorrection,
    ProfileWork,
    WorkFormat,
    WorkObservation,
    classify_recent_works,
    classify_work,
    observations_from_bio,
    resolve_profile,
)
from app.account_diagnosis_relative_metrics import WorkId
from app.auth import CurrentUser
from app.control_routes import read_external_call_response
from app.db_pg import DATABASE_URL_ENV, close_pg_pool
from app.db_portable import BusinessConnection
from app.external_calls import external_call_context, external_call_model
from app.settings import SETTINGS_KEY_ENV, SettingsRepository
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


def test_benchmark_cap_prioritizes_matching_accounts_before_id_order():
    profile, mix = _benchmark_profile()
    plan = build_benchmark_queries(profile, mix)

    def observed(video_id, account, title):
        return CapturedWork(
            evidence_ref=f"fixture.{video_id}",
            source=CaptureSource.SEARCH,
            captured_at=_BENCHMARK_NOW,
            platform="douyin",
            canonical_video_id=video_id,
            canonical_account_id=account,
            keyword=plan.keywords[0],
            title=title,
            tags=(),
            nickname=None,
            published_at=_BENCHMARK_NOW - timedelta(days=8),
            duration_ms=10000,
            follower_count=15000,
            likes=4,
            comments=0,
            shares=0,
            collects=0,
            play_count=100,
            play_definition="fixture",
        )

    works = (
        observed("101", _BENCHMARK_PEERS[0], "乡墅设计"),
        observed("102", _BENCHMARK_PEERS[1], "湖南乡墅设计 户型及预算"),
        observed("103", _BENCHMARK_PEERS[2], "湖南乡墅设计 户型及预算"),
        observed("104", _BENCHMARK_PEERS[1], "湖南乡墅设计 户型及预算"),
    )
    collection = BenchmarkCollection(
        scope=_benchmark_scope(),
        captured_at=_BENCHMARK_NOW,
        plan=plan,
        config=BenchmarkConfig(candidate_limit=2),
        works=works,
        search_status="available",
        search_reason=None,
        search_attempts=(),
        pool_status="empty",
        pool_scan_truncated=False,
    )
    shortlist = screen_benchmark_candidates(collection, target_follower_count=10000)
    assert {item.canonical_account_id for item in shortlist.candidates} == set(
        _BENCHMARK_PEERS[1:3]
    )
    assert (
        screen_benchmark_candidates(
            replace(collection, works=tuple(reversed(works))), target_follower_count=10000
        ).candidates
        == shortlist.candidates
    )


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
    coverage = result.shortlist.source_coverage[0]
    assert (coverage.eligible_works, coverage.shortlisted_works) == (7, 3)
    assert {"account_work_limit", "candidate_limit"} <= set(coverage.shortfall_reasons)


@pytest.mark.pg
def test_benchmark_default_bounds_and_reports_more_than_five_candidate_accounts(
    benchmark_pg, monkeypatch
):
    cards = [_search_card(str(n), account=f"test_douyin_peer_{n:04d}") for n in range(601, 641)]
    transport = _configure_search(monkeypatch, cards)
    result = _benchmark_discover(benchmark_pg)
    assert len(transport.requests) == result.collection.physical_search_requests == 3
    assert result.collection.search_status == "partial"
    assert len(result.collection.works) == 120
    assert {entry.reason for entry in result.collection.search_attempts[3:]} == {
        "search_capture_limit"
    }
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
    formats = _benchmark_formats(result, formats_by_range)
    # 错账号的同作品分类不能进入比较。
    wrong_identity = WorkId("douyin", _BENCHMARK_TARGET, "531")
    correct_identity = WorkId("douyin", _BENCHMARK_PEERS[5], "531")
    trusted_media = _benchmark_trusted_media(formats)
    formats[correct_identity] = replace(formats[correct_identity], work_id=wrong_identity)
    compared = compare_benchmark_works(
        result, verified_formats=formats, trusted_media=trusted_media
    )
    assert (compared.coverage.measured_works, compared.coverage.measured_accounts) == (17, 6)
    assert (compared.coverage.comparable_works, compared.coverage.comparable_accounts) == (6, 2)
    assert compared.coverage_by_source[CaptureSource.SEARCH] == compared.coverage
    assert {issue.reason for issue in compared.excluded_observations} == {
        "format_evidence_mismatch"
    }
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
    assert all(
        work.work.play_evidence_ref == formats[work.work.id].observation_ref for work in plays.works
    )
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


def _benchmark_formats(result, by_range=None):
    records = {}
    for candidate in result.shortlist.candidates:
        if candidate.canonical_account_id is None:
            continue
        work_id = WorkId("douyin", candidate.canonical_account_id, candidate.canonical_video_id)
        form = (
            by_range[int(candidate.canonical_video_id) // 10]
            if by_range
            else WorkFormat.REAL_PERSON_TALKING
        )
        records[work_id] = BenchmarkFormatEvidence(
            result.collection.scope,
            work_id,
            candidate.primary_ref,
            f"fixture.media.{work_id.canonical_video_id}",
            form,
        )
    return records


def _bind_benchmark_visual_observation(
    scope: BenchmarkScope,
    fact: CapturedWork,
    media: AuthorizedMedia,
    analysis: WorkAnalysis,
    profile: ProfileWork,
) -> BenchmarkFormatEvidence | None:
    # 只消费独立授权清单里支持该形式的真实帧，标题与指标引用不能作为形式证据。
    work_id = WorkId(fact.platform, fact.canonical_account_id or "", fact.canonical_video_id or "")
    expected_scope = EvidenceScope(
        report_id=scope.report_id,
        task_id=scope.task_id,
        owner_id=scope.owner_id,
        target_account_id=scope.target_account_id,
    )
    if (
        media.scope != expected_scope
        or media.work_id != work_id
        or analysis.work_id != work_id
        or profile.canonical_video_id != work_id.canonical_video_id
    ):
        return None
    supporting = {
        row.evidence_id
        for row in analysis.evidence
        if row.kind == "frame"
        and row.source == "media"
        and row.status == "available"
        and row.scope == expected_scope
        and row.work_id == work_id
        and row.captured_at == media.captured_at
        and row.original_uri == media.storage_uri
        and row.original_sha256 == media.sha256
        and row.time_ms is not None
    }
    for form in classify_work(profile).formats:
        if form.value is not None and form.value in analysis.formats:
            for ref in form.evidence_refs:
                if ref in supporting and ref != fact.evidence_ref:
                    return BenchmarkFormatEvidence(
                        scope, work_id, fact.evidence_ref, ref, form.value
                    )
    return None


@pytest.mark.pg
def test_benchmark_media_round_trip_uses_ad06_authorized_frames(
    benchmark_pg,
    monkeypatch,
    benchmark_media_storage,  # noqa: F811
    benchmark_media_videos,  # noqa: F811
):
    _pool_work(benchmark_pg, "708", owner="fixture-user-a")
    _pool_work(benchmark_pg, "709", owner="fixture-user-b")
    cards = [
        _search_card(str(701 + index), account=_BENCHMARK_PEERS[index % 2], likes=2 * (index + 1))
        for index in range(5)
    ]
    cards.extend(
        [
            _search_card("706", account=_BENCHMARK_PEERS[0]),
            _search_card("707", account=_BENCHMARK_PEERS[2], likes=None, other_metrics=None),
            _search_card("701", likes=2, play_count=None),
        ]
    )
    transport = _configure_search(monkeypatch, cards)
    result = _benchmark_discover(
        benchmark_pg, config=BenchmarkConfig(search_request_limit=1, works_per_account=6)
    )
    scope = result.collection.scope
    scope_fields = {
        "report_id": scope.report_id,
        "task_id": scope.task_id,
        "owner_id": scope.owner_id,
        "target_account_id": scope.target_account_id,
    }
    media_scope = EvidenceScope(**scope_fields)
    facts = {fact.evidence_ref: fact for fact in result.collection.works}
    assert result.collection.physical_search_requests == len(transport.requests) == 1
    assert len(facts) == 9
    assert (result.shortlist.works_found, result.shortlist.accounts_found) == (8, 3)
    assert {fact.canonical_video_id for fact in facts.values()} == {str(n) for n in range(701, 709)}
    pool = next(fact for fact in facts.values() if fact.canonical_video_id == "708")
    assert pool.source == CaptureSource.PRIVATE_POOL and pool.canonical_account_id is None

    storage = benchmark_media_storage
    analyze = partial(analyze_work, scope=media_scope, storage=storage, visual_only=True)
    content = benchmark_media_videos["talking"]
    original_digest = sha256(content).hexdigest()
    formats = {}
    trusted_media = {}
    successful_media = {}
    frame_times = {}
    for candidate in result.shortlist.candidates:
        fact = facts[candidate.primary_ref]
        if candidate.canonical_account_id is None:
            continue
        assert fact.source == CaptureSource.SEARCH
        video_id = candidate.canonical_video_id
        work_id = WorkId(fact.platform, candidate.canonical_account_id, video_id)
        if video_id == "706":
            missing = analyze(work_id, media=None)
            assert missing.missing_reasons == ("OWN_MEDIA_UNAVAILABLE",) and not missing.evidence
            continue
        stored = storage.put_object(
            f"authorized/peer/{video_id}", content, content_type="video/mp4"
        )
        media = AuthorizedMedia(
            media_scope, work_id, stored.uri, original_digest, _BENCHMARK_NOW, "video", fact.title
        )
        initial = analyze(work_id, media=media)
        frames = [row for row in initial.evidence if row.kind == "frame"]
        assert [(row.covered_fields[1], row.time_ms) for row in frames] == [
            ("opening", 0),
            ("middle", 2700),
            ("closing", 4800),
        ]
        for row in frames:
            assert (row.scope, row.work_id, row.source) == (media_scope, work_id, "media")
            assert (row.original_uri, row.original_sha256) == (media.storage_uri, original_digest)
            assert row.asset_key and sha256(storage.get_object(row.asset_key)).hexdigest() == (
                row.content_sha256
            )
        frame = frames[1]
        # 预置的合成视觉标注指向真实解码帧，语义模型使用已有确定性夹具。
        observation = WorkObservation(
            "visual", frame.evidence_id, format=WorkFormat.CASE_SHOWCASE, segment_id="middle"
        )
        profile = ProfileWork(video_id, fact.published_at, (observation,))
        analysis = analyze(work_id, media=media, profile=profile, model=_model)
        assert analysis.route == "visual" and analysis.formats == (WorkFormat.CASE_SHOWCASE,)
        assert analysis.duration_ms == 6000 and analysis.usable and not analysis.missing_reasons
        binding = _bind_benchmark_visual_observation(scope, fact, media, analysis, profile)
        assert binding is not None and binding.media_evidence_ref == frame.evidence_id
        assert binding.observation_ref == candidate.primary_ref
        formats[work_id] = binding
        trusted_media[work_id] = (media, analysis)
        successful_media[video_id] = (fact, media, analysis, profile)
        frame_times[video_id] = [row.time_ms for row in frames]
    assert len(formats) == 6

    compared = compare_benchmark_works(
        result, verified_formats=formats, trusted_media=trusted_media
    )
    assert (compared.coverage.measured_works, compared.coverage.measured_accounts) == (5, 2)
    assert (compared.coverage.comparable_works, compared.coverage.comparable_accounts) == (5, 2)
    assert compared.coverage_by_source[CaptureSource.SEARCH].comparable_works == 5
    assert compared.coverage_by_source[CaptureSource.PRIVATE_POOL].shortfall_reasons == (
        "unknown_account_id",
    )
    assert {(issue.id.canonical_video_id, issue.reason) for issue in compared.issues} == {
        ("706", "unknown_content_form"),
        ("707", "missing_interactions"),
    }
    groups = {group.baseline.basis.kind: group for group in compared.cohorts}
    assert groups["public_interactions"].baseline.median == 6
    plays = groups["interactions_per_play"]
    assert plays.baseline.median == pytest.approx(0.06)
    for row in plays.works:
        origin = facts[row.work.play_evidence_ref]
        assert (origin.canonical_video_id, origin.canonical_account_id) == (
            row.work.id.canonical_video_id,
            row.work.id.canonical_account_id,
        )
        assert (row.work.play_count, row.work.play_definition) == (
            origin.play_count,
            origin.play_definition,
        )
    reordered = replace(result.collection, works=tuple(reversed(result.collection.works)))
    reordered_shortlist = screen_benchmark_candidates(reordered, target_follower_count=10_000)
    assert reordered_shortlist == result.shortlist
    assert (
        compare_benchmark_works(
            replace(result, collection=reordered, shortlist=reordered_shortlist),
            verified_formats=formats,
            trusted_media=trusted_media,
        )
        == compared
    )

    fact, media, analysis, profile = successful_media["701"]
    other_fact, other_media, other_analysis, other_profile = successful_media["702"]
    work_id = media.work_id
    media_rejections = {
        "task": (
            replace(media, scope=replace(media_scope, task_id="other-task")),
            "OWN_MEDIA_UNAVAILABLE",
        ),
        "report": (
            replace(media, scope=replace(media_scope, report_id="other-report")),
            "OWN_MEDIA_UNAVAILABLE",
        ),
        "owner": (
            replace(media, scope=replace(media_scope, owner_id="other-owner")),
            "OWN_MEDIA_UNAVAILABLE",
        ),
        "target": (
            replace(media, scope=replace(media_scope, target_account_id=_BENCHMARK_PEERS[2])),
            "OWN_MEDIA_UNAVAILABLE",
        ),
        "platform": (
            replace(media, work_id=replace(work_id, platform="xiaohongshu")),
            "OWN_MEDIA_UNAVAILABLE",
        ),
        "author": (
            replace(media, work_id=replace(work_id, canonical_account_id=_BENCHMARK_PEERS[2])),
            "OWN_MEDIA_UNAVAILABLE",
        ),
        "work": (other_media, "OWN_MEDIA_UNAVAILABLE"),
        "source": (
            replace(media, storage_uri="fake://other-peer-catalog/701"),
            "OWN_MEDIA_SOURCE_MISMATCH",
        ),
        "digest": (replace(media, sha256="0" * 64), "OWN_MEDIA_SOURCE_MISMATCH"),
    }
    for untrusted_media, reason in media_rejections.values():
        rejected = analyze(work_id, media=untrusted_media, profile=profile)
        assert rejected.missing_reasons == (reason,) and not rejected.evidence
        assert _bind_benchmark_visual_observation(scope, fact, media, rejected, profile) is None
    assert _bind_benchmark_visual_observation(scope, fact, media, other_analysis, profile) is None
    foreign_reference = replace(profile, observations=other_profile.observations)
    title = next(row for row in analysis.evidence if row.kind == "title")
    title_reference = replace(
        profile, observations=(replace(profile.observations[0], evidence_ref=title.evidence_id),)
    )
    assert (
        _bind_benchmark_visual_observation(scope, fact, media, analysis, foreign_reference) is None
    )
    assert _bind_benchmark_visual_observation(scope, fact, media, analysis, title_reference) is None
    wrong_profile = replace(profile, canonical_video_id="702")
    with pytest.raises(ValueError, match="作品画像与媒体分析目标不一致"):
        analyze(work_id, media=media, profile=wrong_profile)
    assert _bind_benchmark_visual_observation(scope, fact, media, analysis, wrong_profile) is None

    wrong_bindings = {
        "observation": replace(formats[work_id], observation_ref=other_fact.evidence_ref),
        "replay": replace(formats[work_id], media_evidence_ref=fact.evidence_ref),
        "foreign_actual_frame": replace(
            formats[work_id], media_evidence_ref=formats[other_media.work_id].media_evidence_ref
        ),
    }
    for wrong in wrong_bindings.values():
        rejected = compare_benchmark_works(
            result,
            verified_formats={**formats, work_id: wrong},
            trusted_media=trusted_media,
        )
        assert ("701", "unknown_content_form") in {
            (issue.id.canonical_video_id, issue.reason) for issue in rejected.issues
        }
        assert any(
            issue.evidence_ref == fact.evidence_ref and issue.reason == "format_evidence_mismatch"
            for issue in rejected.excluded_observations
        )
        assert rejected.coverage.measured_works == 4 and rejected.coverage.comparable_works == 0
    wrong_scope = compare_benchmark_works(
        result,
        verified_formats=formats,
        trusted_media=trusted_media,
        media_scope=replace(media_scope, owner_id="other-owner"),
    )
    assert wrong_scope.coverage.measured_works == 0
    assert sum(
        issue.reason == "format_evidence_mismatch" for issue in wrong_scope.excluded_observations
    ) == len(formats)

    print(
        json.dumps(
            {
                "cohort_fixture": "AD04_AD06_AD05",
                "candidate_works": result.shortlist.works_found,
                "candidate_accounts": result.shortlist.accounts_found,
                "observations": len(facts),
                "synthetic_transport_attempts": len(transport.requests),
                "control_format_count": len(formats),
                "decoded_frame_times_ms": frame_times,
                "measured_works": compared.coverage.measured_works,
                "comparable_works": compared.coverage.comparable_works,
                "comparable_accounts": compared.coverage.comparable_accounts,
                "cohort_medians": {kind: group.baseline.median for kind, group in groups.items()},
                "duplicate_reversal_preserved_comparison": True,
                "comparison_issues": sorted(
                    (issue.id.canonical_video_id, issue.reason) for issue in compared.issues
                ),
                "excluded_observations": [issue.reason for issue in compared.excluded_observations],
                "bad_media": {key: reason for key, (_, reason) in media_rejections.items()},
                "bad_binding": [
                    "foreign_analysis",
                    "foreign_frame",
                    "public_title",
                    "wrong_profile",
                    *wrong_bindings,
                ],
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )


def _benchmark_trusted_media(formats):
    # 指标专项只用受控证据快照，实际解码回归单列在配对树。
    results = {}
    for work_id, declared in formats.items():
        uri = f"local://fixture/authorized/{work_id.canonical_video_id}"
        source = SimpleNamespace(
            scope=declared.scope,
            work_id=work_id,
            kind="video",
            storage_uri=uri,
            sha256="a" * 64,
            captured_at=_BENCHMARK_NOW,
        )
        frame = SimpleNamespace(
            evidence_id=declared.media_evidence_ref,
            scope=source.scope,
            work_id=work_id,
            kind="frame",
            source="media",
            status="available",
            covered_fields=("frame", "middle"),
            time_ms=1,
            captured_at=source.captured_at,
            original_uri=uri,
            original_sha256=source.sha256,
            asset_key="fixture.png",
            content_sha256="b" * 64,
        )
        results[work_id] = (
            source,
            SimpleNamespace(
                work_id=work_id, formats=(declared.work_format,), evidence=(frame,), duration_ms=10
            ),
        )
    return results


@pytest.mark.pg
@pytest.mark.parametrize("include_pool", [False, True])
def test_benchmark_excludes_all_observations_when_any_row_proves_own_account(
    benchmark_pg, monkeypatch, include_pool
):
    # 目标账号的行即使本身业务不相关也能证明归属。
    cards = [_search_card("781", account=_BENCHMARK_TARGET, title="测试个人记录")]
    cards.append(_search_card("781", account=None))
    if include_pool:
        _pool_work(benchmark_pg, "781", owner="fixture-user-a")
        _pool_work(benchmark_pg, "900", public=True)
    else:
        cards.append(_search_card("781", account=_BENCHMARK_PEERS[2]))
    _configure_search(monkeypatch, cards)
    result = _benchmark_discover(benchmark_pg, config=BenchmarkConfig(search_request_limit=1))
    assert not result.shortlist.candidates
    assert len(result.shortlist.rejections) == (4 if include_pool else 3)
    assert {item.reason for item in result.shortlist.rejections} == {"own_work"}
    expected_issue = "unknown_account_id" if include_pool else "conflicting_account_id"
    assert expected_issue in {item.identity_issue for item in result.shortlist.rejections}


@pytest.mark.pg
@pytest.mark.parametrize("retention_limit", [1, 3])
@pytest.mark.parametrize("include_pool", [False, True])
def test_benchmark_preserves_own_identity_before_capture_limit(
    benchmark_pg, monkeypatch, retention_limit, include_pool
):
    cards = [
        _search_card("781", account=None),
        _search_card("781", account=_BENCHMARK_TARGET),
        _search_card("781", account=_BENCHMARK_PEERS[1]),
    ]
    if include_pool:
        _pool_work(benchmark_pg, "781", owner="fixture-user-a")
    transport = _configure_search(monkeypatch, cards)
    result = _benchmark_discover(
        benchmark_pg,
        config=BenchmarkConfig(search_request_limit=1, search_observation_limit=retention_limit),
    )
    attempt = result.collection.search_attempts[0]
    assert len(transport.requests) == attempt.physical_requests == 1
    assert (attempt.work_rows, attempt.retained_rows) == (3, retention_limit)
    assert len(result.collection.works) == retention_limit + int(include_pool)
    assert result.shortlist.works_found == result.shortlist.accounts_found == 0
    assert {issue.reason for issue in result.shortlist.rejections} == {"own_work"}
    if retention_limit == 1:
        assert all(fact.canonical_account_id is None for fact in result.collection.works)
    if include_pool:
        assert result.collection.works[-1].source == CaptureSource.PRIVATE_POOL


@pytest.mark.pg
def test_benchmark_keeps_conflict_from_business_rejected_observation(benchmark_pg, monkeypatch):
    cards = [_search_card(str(n), account=_BENCHMARK_PEERS[n % 2]) for n in range(811, 816)]
    cards.append(
        _search_card("811", account=_BENCHMARK_PEERS[1], title="城市住宅", play_count=1000)
    )
    _configure_search(monkeypatch, cards)
    result = _benchmark_discover(benchmark_pg, config=BenchmarkConfig(search_request_limit=1))
    candidate = next(
        item for item in result.shortlist.candidates if item.canonical_video_id == "811"
    )
    excluded_ref = next(
        issue.evidence_ref
        for issue in result.shortlist.rejections
        if issue.reason == "unrelated_business"
    )
    assert set(candidate.metric_conflict_refs) == {candidate.primary_ref, excluded_ref}
    assert candidate.evidence_refs == (candidate.primary_ref,)
    formats = _benchmark_formats(result)
    trusted_media = _benchmark_trusted_media(formats)
    compared = compare_benchmark_works(
        result, verified_formats=formats, trusted_media=trusted_media
    )
    assert compared.coverage.measured_works == 4 and compared.coverage.comparable_works == 0
    assert {group.baseline.unavailable_reason for group in compared.cohorts} == {
        "insufficient_works"
    }
    assert [issue.reason for issue in compared.excluded_observations] == [
        "conflicting_observations"
    ]
    reverse = replace(result.collection, works=tuple(reversed(result.collection.works)))
    reversed_shortlist = screen_benchmark_candidates(reverse, target_follower_count=10_000)
    assert reversed_shortlist == result.shortlist
    assert (
        compare_benchmark_works(
            replace(result, collection=reverse, shortlist=reversed_shortlist),
            verified_formats=formats,
            trusted_media=trusted_media,
        )
        == compared
    )


@pytest.mark.pg
@pytest.mark.parametrize(
    ("cap", "conflict_first", "plays", "retained_refs", "measured", "comparable"),
    [
        (5, False, 1000, 1, 4, 0),
        (5, True, 1000, 2, 3, 0),
        (6, False, 1000, 2, 4, 0),
        (6, True, 1000, 2, 4, 0),
        (5, False, 100, 0, 5, 5),
    ],
)
def test_benchmark_keeps_same_page_metric_conflict_at_capture_limit(
    benchmark_pg, monkeypatch, cap, conflict_first, plays, retained_refs, measured, comparable
):
    cards = [_search_card(str(n), account=_BENCHMARK_PEERS[n % 2]) for n in range(811, 816)]
    extra = _search_card("811", account=_BENCHMARK_PEERS[1], title="城市住宅", play_count=plays)
    wire = _configure_search(monkeypatch, [extra, *cards] if conflict_first else [*cards, extra])
    result = _benchmark_discover(
        benchmark_pg,
        config=BenchmarkConfig(search_request_limit=1, search_observation_limit=cap),
    )
    attempt = result.collection.search_attempts[0]
    assert (attempt.work_rows, attempt.retained_rows, len(result.collection.works)) == (6, cap, cap)
    assert result.collection.physical_search_requests == len(wire.requests) == 1
    candidate = next(
        item for item in result.shortlist.candidates if item.canonical_video_id == "811"
    )
    assert len(candidate.metric_conflict_refs) == retained_refs
    if retained_refs:
        assert set(candidate.metric_conflict_refs) == {
            fact.evidence_ref
            for fact in result.collection.works
            if fact.canonical_video_id == "811"
        }
        assert "conflicting_observations" in candidate.comparability_gaps
    assert result.collection.truncated_metric_conflicts == (
        {("811", _BENCHMARK_PEERS[1])}
        if (cap, conflict_first, plays) == (5, False, 1000)
        else set()
    )
    forms = _benchmark_formats(result)
    compared = compare_benchmark_works(
        result, verified_formats=forms, trusted_media=_benchmark_trusted_media(forms)
    )
    assert (compared.coverage.measured_works, compared.coverage.comparable_works) == (
        measured,
        comparable,
    )


@pytest.mark.pg
def test_benchmark_author_cap_retains_correct_global_shortfall(benchmark_pg, monkeypatch):
    cards = [_search_card(str(n)) for n in range(841, 847)]
    _configure_search(monkeypatch, cards)
    result = _benchmark_discover(
        benchmark_pg,
        config=BenchmarkConfig(search_request_limit=1, candidate_limit=3, works_per_account=1),
    )
    shortlist = result.shortlist
    source = shortlist.source_coverage[0]
    assert (source.eligible_works, source.shortlisted_works, shortlist.works_target) == (6, 1, 3)
    assert shortlist.works_found == shortlist.accounts_found == 1
    assert "account_work_limit" in shortlist.missing_reasons
    assert "insufficient_eligible_works" not in shortlist.missing_reasons
    assert "no_eligible_external_works" not in shortlist.missing_reasons
    assert {issue.reason for issue in shortlist.rejections} == {"account_work_limit"}


@pytest.mark.pg
def test_benchmark_duplicate_playback_is_order_independent_and_never_splices_metrics(
    benchmark_pg, monkeypatch
):
    cards = [
        _search_card(str(index), account=_BENCHMARK_PEERS[index % 2]) for index in range(801, 806)
    ]
    cards.insert(0, _search_card("801", account=_BENCHMARK_PEERS[1], play_count=None))
    cards.append(cards[-1])
    _configure_search(monkeypatch, cards)
    result = _benchmark_discover(benchmark_pg, config=BenchmarkConfig(search_request_limit=1))
    reversed_collection = replace(result.collection, works=tuple(reversed(result.collection.works)))
    assert (
        screen_benchmark_candidates(reversed_collection, target_follower_count=10_000)
        == result.shortlist
    )
    formats = _benchmark_formats(result)
    trusted_media = _benchmark_trusted_media(formats)
    compared = compare_benchmark_works(
        result, verified_formats=formats, trusted_media=trusted_media
    )
    assert compare_benchmark_works(result, verified_formats=formats).coverage.measured_works == 0
    plays = next(
        group for group in compared.cohorts if group.baseline.basis.kind == "interactions_per_play"
    )
    assert (
        plays.baseline.work_count,
        plays.baseline.account_count,
        plays.baseline.unavailable_reason,
    ) == (
        5,
        2,
        None,
    )
    facts = {item.evidence_ref: item for item in result.collection.works}
    assert all(entry.work.play_evidence_ref in facts for entry in plays.works)
    item = next(
        candidate
        for candidate in result.shortlist.candidates
        if candidate.canonical_video_id == "801"
    )
    assert facts[item.primary_ref].play_count == 100
    wrong_ref = next(ref for ref in item.evidence_refs if ref != item.primary_ref)
    key = WorkId("douyin", _BENCHMARK_PEERS[1], "801")
    wrong_formats = {**formats, key: replace(formats[key], observation_ref=wrong_ref)}
    assert (
        compare_benchmark_works(
            result, verified_formats=wrong_formats, trusted_media=trusted_media
        ).coverage.comparable_works
        == 0
    )
    assert (
        compare_benchmark_works(
            result,
            verified_formats={
                **formats,
                key: replace(formats[key], scope=_benchmark_scope("other")),
            },
            trusted_media=trusted_media,
        )
        .excluded_observations[0]
        .reason
        == "format_evidence_mismatch"
    )

    replay = replace(formats[key], media_evidence_ref=formats[key].observation_ref)
    replayed = compare_benchmark_works(
        result, verified_formats={**formats, key: replay}, trusted_media=trusted_media
    )
    assert replayed.excluded_observations[0].reason == "format_evidence_mismatch"

    changed = replace(facts[wrong_ref], likes=123)
    conflicting = replace(
        result.collection,
        works=tuple(changed if fact.evidence_ref == wrong_ref else fact for fact in facts.values()),
    )
    screened = screen_benchmark_candidates(conflicting, target_follower_count=10_000)
    compared = compare_benchmark_works(
        replace(result, collection=conflicting, shortlist=screened),
        verified_formats=formats,
        trusted_media=trusted_media,
    )
    assert compared.coverage.comparable_works == 0
    assert compared.coverage.measured_works == 4
    assert compared.excluded_observations[0].reason == "conflicting_observations"

    split_facts = {
        **facts,
        item.primary_ref: replace(facts[item.primary_ref], play_definition=None),
        wrong_ref: replace(
            facts[wrong_ref], play_definition=facts[item.primary_ref].play_definition
        ),
    }
    split_collection = replace(result.collection, works=tuple(split_facts.values()))
    split = replace(
        result,
        collection=split_collection,
        shortlist=screen_benchmark_candidates(split_collection, target_follower_count=10_000),
    )
    split_formats = _benchmark_formats(split)
    split_comparison = compare_benchmark_works(
        split, verified_formats=split_formats, trusted_media=_benchmark_trusted_media(split_formats)
    )
    split_plays = next(
        group
        for group in split_comparison.cohorts
        if group.baseline.basis.kind == "interactions_per_play"
    )
    assert split_plays.baseline.work_count == 4
    assert split_plays.baseline.unavailable_reason == "insufficient_works"
    assert split_comparison.coverage.comparable_works == 5


@pytest.mark.pg
def test_benchmark_source_coverage_distinguishes_duplicate_and_play_only(benchmark_pg, monkeypatch):
    _pool_work(benchmark_pg, "851", owner="fixture-user-a")
    cards = [
        _search_card("851", likes=None, other_metrics=None),
        _search_card("852", account=_BENCHMARK_PEERS[1], other_metrics=None),
    ]
    _configure_search(monkeypatch, cards)
    result = _benchmark_discover(benchmark_pg, config=BenchmarkConfig(search_request_limit=1))
    assert (result.shortlist.works_found, result.shortlist.accounts_found) == (2, 2)
    assert "no_eligible_library_works" not in result.shortlist.missing_reasons
    source = {item.source: item for item in result.shortlist.source_coverage}
    pool = source[CaptureSource.PRIVATE_POOL]
    assert (pool.captured_rows, pool.eligible_works, pool.shortlisted_works) == (1, 1, 0)
    assert pool.shortfall_reasons == ("duplicate_work",)
    formats = _benchmark_formats(result)
    compared = compare_benchmark_works(
        result, verified_formats=formats, trusted_media=_benchmark_trusted_media(formats)
    )
    assert compared.coverage.measured_works == compared.coverage.comparable_works == 0
    assert compared.coverage.comparable_accounts == 0
    assert {issue.reason for issue in compared.issues} == {"missing_interactions"}
    assert compared.coverage_by_source[CaptureSource.SEARCH].shortfall_reasons == (
        "missing_interactions",
    )
    assert compared.coverage_by_source[CaptureSource.PRIVATE_POOL].shortfall_reasons == ()


@pytest.mark.pg
def test_benchmark_capture_budget_counts_rejected_rows_and_preserves_pool_reserve(
    benchmark_pg, monkeypatch
):
    _pool_work(benchmark_pg, "861", public=True)
    cards = [_search_card(str(n), title="城市住宅") for n in range(901, 1202)]
    transport = _configure_search(monkeypatch, cards)
    result = _benchmark_discover(benchmark_pg, config=BenchmarkConfig(search_observation_limit=8))
    assert len(transport.requests) == result.collection.physical_search_requests == 1
    first, *skipped = result.collection.search_attempts
    assert first.capture_limited and first.work_rows == 301 and first.retained_rows == 8
    assert all(
        entry.status == "skipped" and entry.reason == "search_capture_limit" for entry in skipped
    )
    assert len(result.collection.works) == 9 and len(result.shortlist.rejections) == 8
    assert result.shortlist.source_mode == "library_only"
    search = result.shortlist.source_coverage[0]
    assert "search_capture_limit" in search.shortfall_reasons


@pytest.mark.pg
@pytest.mark.parametrize(
    ("events", "limit", "expected_attempts", "expected_reasons", "expected_backoffs"),
    [
        (("success",), 1, 1, (None,), 0),
        (("gzip",), 1, 1, (None,), 0),
        (("timeout",), 1, 1, ("search_timeout",), 0),
        (("http_error",), 1, 1, ("search_request_failed",), 0),
        (("rate_limit", "rate_limit"), 2, 2, ("search_rate_limited",), 1),
        (("rate_limit", "success"), 2, 2, (None,), 1),
        (("backup", "success"), 2, 2, (None,), 0),
        (("backup",), 1, 1, ("search_request_failed",), 0),
        (("empty", "invalid_structure"), 2, 2, ("search_empty_page", "search_invalid_payload"), 0),
        (("invalid_card",), 1, 1, ("search_unparseable_work_rows",), 0),
        (("mixed_cards",), 1, 1, ("search_unparseable_work_rows",), 0),
        (("redirect",), 1, 1, ("search_request_failed",), 0),
        (("short_read",), 1, 1, ("search_request_failed",), 0),
        (("bad_deflate",), 1, 1, ("search_invalid_payload",), 0),
        (("truncated_gzip",), 1, 1, ("search_invalid_payload",), 0),
    ],
)
def test_benchmark_production_recorder_keeps_private_trace_metadata_only(
    benchmark_pg,
    registration_dsn,  # noqa: F811
    monkeypatch,
    caplog,
    events,
    limit,
    expected_attempts,
    expected_reasons,
    expected_backoffs,
):
    _pool_work(benchmark_pg, "875", owner="fixture-user-a")
    wire_errors = {"short_read", "bad_deflate", "truncated_gzip"}
    if wire_errors.intersection(events):
        _pool_work(benchmark_pg, "874", owner="fixture-user-b")
    marker = "fixture-ad04-private-response-marker"
    secret_author = "fixture_private_author_4242"
    card = _search_card("876", account=secret_author, title=f"乡墅设计 户型 {marker}")
    card["data"]["aweme_info"]["author"]["nickname"] = f"{marker}-nickname"
    invalid = {"type": 1, "data": {"aweme_info": {"desc": marker}}}
    headers = {"Content-Type": "application/json", "X-Request-Id": marker}

    class Response:
        status = 200

        def __init__(self, data):
            self.headers = headers
            self.body = json.dumps({"code": 200, "data": data, "task_id": marker}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            return self.body

    class ShortResponse(Response):
        def read(self):
            raise IncompleteRead(marker.encode(), 100)

    requests = []
    backoffs = []
    queue = iter(events)

    def opener(request, *, timeout):
        requests.append((request.full_url, json.loads(request.data)["keyword"]))
        event = next(queue)
        if event == "timeout":
            raise URLError(TimeoutError(marker))
        if event == "short_read":
            return ShortResponse({"business_data": [card]})
        error_status = {"http_error": 403, "rate_limit": 429, "backup": 502, "redirect": 302}
        if event in error_status:
            raise HTTPError(
                request.full_url,
                error_status[event],
                marker,
                headers,
                BytesIO(json.dumps({"message": marker, "task_id": marker}).encode()),
            )
        data = {
            "success": {"business_data": [card]},
            "gzip": {"business_data": [card]},
            "bad_deflate": {"business_data": [card]},
            "truncated_gzip": {"business_data": [card]},
            "empty": {"business_data": []},
            "invalid_structure": {"business_data": marker},
            "invalid_card": {"business_data": [invalid]},
            "mixed_cards": {"business_data": [invalid, card]},
        }[event]
        response = Response(data)
        if event in ("gzip", "bad_deflate", "truncated_gzip"):
            response.headers = {**headers, "Content-Encoding": "gzip"}
            response.body = gzip.compress(response.body)
            if event == "bad_deflate":
                response.body = response.body[:10] + b"\xff" + response.body[11:]
            if event == "truncated_gzip":
                response.body = response.body[:-4]
        return response

    settings = {"api_key": "synthetic-fixture-key"}
    if events[0] == "backup":
        settings[viral_tikhub.BACKUP_BASE_URL_FIELD] = "https://backup.example.invalid"
    monkeypatch.setenv(SETTINGS_KEY_ENV, Fernet.generate_key().decode("ascii"))
    scope = BusinessConnection.postgres(benchmark_pg)
    SettingsRepository(scope).save_provider_config(
        "tikhub", settings, actor_user_id="fixture-user-a"
    )
    monkeypatch.setattr(viral_tikhub, "_diagnosis_urlopen", opener)
    monkeypatch.setattr(
        viral_tikhub, "time", SimpleNamespace(monotonic=time.monotonic, sleep=backoffs.append)
    )
    monkeypatch.setenv(DATABASE_URL_ENV, registration_dsn)
    monkeypatch.setenv("ACCOUNT_DIAGNOSIS_DISABLED", "0")
    close_pg_pool()
    viral_tikhub._reset_channel_cooldowns()
    try:
        case = "-".join(events) + f"-{limit}"
        trace_id = f"fixture-ad04-metadata-only-{case}"
        prior_ops = {row[0] for row in benchmark_pg.execute("SELECT id FROM billing_operations")}
        with (
            external_call_context("ACCOUNT_DIAGNOSIS", trace_id, attempt=1),
            external_call_model(marker),
        ):
            result = _benchmark_discover(
                benchmark_pg, config=BenchmarkConfig(search_request_limit=limit)
            )
        assert len(requests) == expected_attempts == result.collection.physical_search_requests
        assert len(backoffs) == expected_backoffs
        assert (
            tuple(
                attempt.reason
                for attempt in result.collection.search_attempts
                if attempt.status != "skipped"
            )
            == expected_reasons
        )
        assert all(
            attempt.reason == "search_budget_exhausted"
            for attempt in result.collection.search_attempts
            if attempt.status == "skipped"
        )
        assert result.shortlist.source_mode == (
            "combined"
            if {"success", "gzip", "mixed_cards"}.intersection(events)
            else "library_only"
        )
        if events[0] == "backup":
            assert not requests[0][0].startswith("https://backup.example.invalid")
            if len(requests) > 1:
                assert requests[1][0].startswith("https://backup.example.invalid")
        physical = tuple(
            entry
            for search in result.collection.search_attempts
            for entry in search.physical_attempts
        )
        assert len(physical) == len(requests)
        if len(requests) == 2 and events[0] in ("backup", "rate_limit"):
            assert physical[0].http_status == (502 if events[0] == "backup" else 429)
            assert tuple(attempt.channel for attempt in physical) == (
                "primary",
                "backup" if events[0] == "backup" else "primary",
            )
        logs = benchmark_pg.execute(
            "SELECT l.id, l.outcome, row_to_json(l)::text, "
            "l.url_redacted, l.request_summary_json, l.response_headers_json, l.response_body, "
            "l.response_body_bytes, l.response_storage_uri, l.provider_task_id, "
            "l.provider_request_id, l.provider_error_code, l.provider_message, "
            "l.error_message_redacted, l.model "
            "FROM external_call_logs l JOIN external_call_observations o ON o.id=l.id "
            "WHERE l.task_id=%s",
            (trace_id,),
        ).fetchall()
        assert len(logs) == expected_attempts
        if "timeout" in events:
            assert [row[1] for row in logs] == ["TIMEOUT"]
        if "gzip" in events:
            assert [row[1] for row in logs] == ["SUCCEEDED"]
        if "rate_limit" in events:
            assert sum(row[1] == "PROVIDER_ERROR" for row in logs) == events.count("rate_limit")
        if wire_errors.intersection(events):
            expected_outcome = "NETWORK_ERROR" if "short_read" in events else "PARSE_ERROR"
            assert [row[1] for row in logs] == [expected_outcome]
            assert [json.loads(row[2])["http_status"] for row in logs] == [200]
            assert {fact.canonical_video_id for fact in result.collection.works} == {"875"}
            metered = [
                tuple(row)[1:]
                for row in benchmark_pg.execute(
                    "SELECT o.id, o.user_id, o.charged_credits, a.usage "
                    "FROM billing_operations o JOIN billing_attempts a ON a.operation_id=o.id"
                )
                if row[0] not in prior_ops
            ]
            assert metered == [(None, 0, None if "short_read" in events else 1)]
        assert (
            benchmark_pg.execute("SELECT count(*) FROM external_call_response_pending").fetchone()[
                0
            ]
            == 0
        )
        benchmark_pg.execute(
            "INSERT INTO users(id, username, display_name, role) "
            "VALUES ('trace-admin','trace-admin','admin','admin')"
        )
        admin = CurrentUser("trace-admin", "trace-admin", "admin", "admin")
        for call_id, _, serialized, *private_fields in logs:
            assert all(value is None for value in private_fields)
            for forbidden in (marker, secret_author, *result.collection.plan.keywords):
                assert forbidden not in serialized
                assert forbidden not in caplog.text
            response = read_external_call_response(scope, admin, call_id)
            assert response.response_body is None and response.response_headers is None
            assert response.response_body_bytes is None
        assert benchmark_pg.execute("SELECT count(*) FROM viral_videos").fetchone()[0] == (
            2 if wire_errors.intersection(events) else 1
        )

        # 同一生产 recorder 的普通搜索仍保留原有正文及请求摘要。
        monkeypatch.setattr(
            viral_tikhub, "urlopen", lambda *_a, **_k: Response({"business_data": [card]})
        )
        ordinary_trace = f"fixture-ordinary-search-{case}"
        with external_call_context("VIRAL_SEARCH", ordinary_trace, attempt=1):
            viral_tikhub.ViralSourceClient(api_key="synthetic-fixture-key").douyin_search_page(
                keyword="fixture-ordinary-keyword"
            )
        row = benchmark_pg.execute(
            "SELECT id, request_summary_json FROM external_call_logs WHERE task_id=%s",
            (ordinary_trace,),
        ).fetchone()
        assert row[1]["keyword"] == "fixture-ordinary-keyword"
        assert marker in read_external_call_response(scope, admin, row[0]).response_body
        if wire_errors.intersection(events):
            ordinary_error = {
                "short_read": IncompleteRead,
                "bad_deflate": zlib.error,
                "truncated_gzip": viral_tikhub.ViralSourceError,
            }[events[0]]
            queue = iter(events)
            monkeypatch.setattr(viral_tikhub, "urlopen", opener)
            failure_trace = f"fixture-ordinary-wire-error-{case}"
            with (
                external_call_context("VIRAL_SEARCH", failure_trace, attempt=1),
                pytest.raises(ordinary_error),
            ):
                viral_tikhub.ViralSourceClient(api_key="synthetic-fixture-key").douyin_search_page(
                    keyword="fixture-ordinary-keyword"
                )
            if events[0] == "short_read":
                assert (
                    benchmark_pg.execute(
                        "SELECT id FROM external_call_logs WHERE task_id=%s", (failure_trace,)
                    ).fetchone()
                    is None
                )
    finally:
        close_pg_pool()
        viral_tikhub._reset_channel_cooldowns()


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
    assert profile.observed_follower_count == 12345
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
    assert profile.observed_follower_count is None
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
@pytest.mark.parametrize("has_identity", [False, True])
def test_zero_statistics_do_not_make_a_profile_empty(
    wrapper: str | None, has_identity: bool
) -> None:
    profile_data = {
        "nickname": "合法新账号",
        "follower_count": 0,
        "following_count": 0,
        "total_favorited": 0,
        "aweme_count": 0,
    }
    if has_identity:
        profile_data["sec_uid"] = SEC_UID
    transport = _GetTransport(profile_data if wrapper is None else {wrapper: profile_data})
    profile = ViralSourceClient(api_key="test-key", transport=transport).douyin_user_profile(
        sec_user_id=SEC_UID
    )
    assert profile.sec_user_id == SEC_UID
    assert profile.nickname == "合法新账号"
    assert profile.follower_count == profile.following_count == 0
    assert profile.observed_follower_count == (0 if has_identity else None)
    assert profile.total_favorited == profile.aweme_count == 0


@pytest.mark.parametrize("handle", [None, "different_display_handle", "abc_123"])
def test_unique_id_profile_uses_exact_followers_only_with_matching_handle(
    handle: str | None,
) -> None:
    transport = _GetTransport(
        {"user": {"sec_uid": SEC_UID, "unique_id": handle, "follower_count": 3000}}
    )
    profile = ViralSourceClient(
        api_key="test-key", transport=transport
    ).douyin_user_profile_by_unique_id(unique_id="@abc_123")
    assert profile.sec_user_id == SEC_UID and profile.follower_count == 3000
    assert profile.observed_follower_count == (3000 if handle == "abc_123" else None)


@pytest.mark.parametrize("raw", [None, True, -1, 10.5, "1.5万", "+123"])
def test_user_profile_retains_unknown_exact_follower_count(raw) -> None:
    transport = _GetTransport({"user": {"sec_uid": SEC_UID, "follower_count": raw}})
    profile = ViralSourceClient(api_key="test-key", transport=transport).douyin_user_profile(
        sec_user_id=SEC_UID
    )
    assert profile.observed_follower_count is None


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
