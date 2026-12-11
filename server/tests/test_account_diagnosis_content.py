from __future__ import annotations

# pytest 通过参数名注入导入的夹具。
# ruff: noqa: F811
import hashlib
import json
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from statistics import median
from uuid import uuid4

import psycopg
import pytest
from account_diagnosis_v2_fixtures import diagnosis_effects, diagnosis_principals  # noqa: F401
from PIL import Image
from psycopg.types.json import Jsonb
from test_account_diagnosis_media_analysis import storage, videos  # noqa: F401
from test_account_diagnosis_report_writes_pg import _acquire, _mark_stage, _report_and_grants
from test_account_diagnosis_source import _benchmark_profile, _pool_work
from test_account_diagnosis_v2_pg import V2, _submit, client  # noqa: F401
from test_customer_registration import client as registration_client  # noqa: F401
from test_customer_registration import registration_dsn, route_state  # noqa: F401

from app import account_diagnosis_content as content
from app.account_diagnosis_benchmark import (
    BenchmarkCollection,
    BenchmarkConfig,
    BenchmarkDiscovery,
    BenchmarkFormatEvidence,
    BenchmarkScope,
    CapturedWork,
    CaptureSource,
    QueryPlan,
    discover_benchmarks,
    screen_benchmark_candidates,
)
from app.account_diagnosis_content import ReferenceMedia
from app.account_diagnosis_contract import prepare_report_snapshot, validate_report_document
from app.account_diagnosis_job import (
    bind_canonical_account,
    checkpoint_for,
    finish_task,
    publish_basic_report,
    record_phase,
)
from app.account_diagnosis_media_analysis import AuthorizedMedia, EvidenceScope, analyze_work
from app.account_diagnosis_profile import ProfileWork, Topic, WorkFormat, WorkObservation
from app.account_diagnosis_relative_metrics import WorkId
from app.asr import TranscriptResult
from app.db_portable import BusinessConnection

NOW = datetime(2026, 12, 8, tzinfo=UTC)
SCOPE = EvidenceScope("ad07-report", "ad07-task", "ad07-owner", "synthetic_douyin_account_ad02")


def _discovery(scope=SCOPE, *, count=7, source=CaptureSource.SEARCH):
    """人工观测行通过实际 AD-04 修后粗筛，无搜索请求和上游播放。"""
    rows = tuple(
        CapturedWork(
            f"ad07.raw.{i}",
            source,
            NOW,
            "douyin",
            str(9000000000000000000 + i),
            f"synthetic_peer_account_{i}",
            None,
            f"乡墅造价预算模拟样本 {i}",
            (),
            None,
            NOW - timedelta(days=8),
            6000,
            1000,
            i * 10,
            0,
            2,
            3,
            100 + 10 * i,
            "douyin_search_aweme_play_count_v1",
        )
        for i in range(count)
    )
    collection = BenchmarkCollection(
        BenchmarkScope(scope.task_id, scope.report_id, scope.owner_id, scope.target_account_id),
        NOW,
        QueryPlan(("乡墅 造价",), None, None, (Topic.BUDGET,), frozenset()),
        BenchmarkConfig(search_request_limit=0, search_observation_limit=0),
        rows,
        "disabled",
        "search_disabled",
        (),
        "empty",
        False,
    )
    return BenchmarkDiscovery(collection, screen_benchmark_candidates(collection))


def _id(row):
    return WorkId(row.platform, row.canonical_account_id, row.canonical_video_id)


def _put(storage, scope, work, data, kind):
    obj = storage.put_object(
        f"authorized/{work.canonical_video_id}/{kind}",
        data,
        content_type="video/mp4" if kind == "video" else "image/png",
    )
    return AuthorizedMedia(scope, work, obj.uri, hashlib.sha256(data).hexdigest(), NOW, kind)


def _sources(discovery, scope, storage, video):
    buffer = BytesIO()
    Image.new("RGB", (80, 44), "white").save(buffer, format="PNG")
    return {
        work: ReferenceMedia(
            _put(storage, scope, work, video, "video"),
            _put(storage, scope, work, buffer.getvalue(), "image"),
            analysis_allowed=True,
        )
        for row in discovery.collection.works
        for work in [_id(row)]
    }


def _model(request):
    refs = {row.kind: row.evidence_id for row in reversed(request.evidence)}
    opening = next(
        (row.evidence_id for row in request.evidence if "opening" in row.covered_fields), None
    )
    findings = []
    if opening:
        findings.extend(
            {"aspect": aspect, "text": text, "refs": [opening]}
            for aspect, text in (
                ("visual_hook", "开头先展示一块红色背景。"),
                ("story_hook", "先出现单一画面，随后推进到下一段。"),
                ("structure", "用不同颜色划分前后段落。"),
            )
        )
    for aspect, kind, text in (
        ("text_hook", "subtitle", "字幕用于引入第一段画面。"),
        ("oral_hook", "asr", "开头口播以简短的介绍切入。"),
        ("cover", "cover", "封面使用留白。"),
    ):
        if kind in refs:
            findings.append({"aspect": aspect, "text": text, "refs": [refs[kind]]})
    return {"confidence": "high", "conflict": False, "findings": findings}


def _asr(audio, seconds):
    assert audio and seconds > 0
    return TranscriptResult("合成测试用转写，原音轨为非人声。", seconds, "zh")


def _formats(discovery, storage, sources):
    result = {}
    for row in discovery.collection.works:
        work = _id(row)
        media = sources[work].original
        result_work = analyze_work(
            work, scope=media.scope, media=media, storage=storage, visual_only=True
        )
        frame = next(entry for entry in result_work.evidence if entry.kind == "frame")
        result[work] = (
            BenchmarkFormatEvidence(
                discovery.collection.scope,
                work,
                row.evidence_ref,
                frame.evidence_id,
                WorkFormat.REAL_PERSON_TALKING,
            ),
            frame,
        )
    return result


def test_six_reference_works_and_same_observation_peer_baseline(storage, videos):
    discovery = _discovery()
    sources = _sources(discovery, SCOPE, storage, videos["talking"])
    formats = _formats(discovery, storage, sources)
    batch = content.analyze_reference_works(
        discovery,
        scope=SCOPE,
        storage=storage,
        media_by_work=sources,
        formats=formats,
        model=_model,
        transcribe=_asr,
    )
    assert batch.phase == ("succeeded", 6, 6)
    assert batch.module.status == "available", batch.missing_reasons
    assert len({item.id for item in batch.works}) == 6
    assert len(batch.source_observations) == 7
    unused = next(
        item
        for item in batch.source_observations
        if item.evidence.work_id not in {row.id for row in batch.works}
    )
    for item in batch.works:
        work = item.work
        assert work is not None
        assert item.source_url.endswith(f"/video/{item.id.canonical_video_id}")
        assert len(work.hooks) == 4 and work.structure and work.adaptable and work.avoid
        assert 0 == item.frames[0].time_ms < item.frames[1].time_ms < item.frames[2].time_ms < 6000
        assert {entry.work_id for entry in item.frames} == {item.id}
        assert {entry.original_sha256 for entry in item.frames} == {
            sources[item.id].original.sha256
        }
        assert item.cover is not None
        assert item.cover.original_sha256 == sources[item.id].cover.sha256
        for name in ("likes", "comments", "shares", "favorites", "plays"):
            assert work.metrics[name].evidenceRefs == [item.raw.evidence.evidence_id]
        assert work.metrics["comments"].value == 0
        assert (
            work.metrics["interactionsPerPlay"].value
            == (item.raw.digg_count + 5) / item.raw.play_count
        )
        assert (
            work.metrics["interactionsPerPlay"].evidenceRefs != work.metrics["plays"].evidenceRefs
        )
    relatives = [metric for metric in batch.derived_metrics if metric.name == "relativePlayIndex"]
    assert len(relatives) == 6
    for metric in relatives:
        assert unused.evidence.evidence_id in metric.evidence.input_refs
        assert metric.baseline.work_count == 7 and metric.baseline.account_count == 7
        assert metric.basis.play_definition == unused.play_definition
    # 锁内持久化所需的落选组成员和显示作品都来自原始可信记录。
    bindings = batch.private_frame_bindings()
    group_frame = formats[unused.evidence.work_id][1]
    assert bindings[group_frame.evidence_id]["role"] == "group_format"
    assert bindings[group_frame.evidence_id]["sourceObservationId"] == unused.evidence.evidence_id
    assert {
        bindings[frame.evidence_id]["role"] for item in batch.works for frame in item.frames
    } == {"frame"}
    assert bindings[group_frame.evidence_id]["pngSize"] == len(
        storage.get_object(group_frame.asset_key)
    )
    assert "originalAssetId" not in json.dumps(batch.provenance_checkpoint())
    if path := os.getenv("AD07_REVIEW_CHECKPOINT"):
        scrubbed = {
            ref: {
                **binding,
                "originalAssetId": "<private-original>",
                "frameAssetId": "<private-frame>",
            }
            for ref, binding in bindings.items()
        }
        Path(path).write_text(
            json.dumps(
                {
                    **batch.provenance_checkpoint(),
                    "frameBindings": scrubbed,
                    "actionRefs": batch.action_reference_refs([item.id for item in batch.works]),
                    "phase": batch.phase,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    assert len(batch.action_reference_refs([item.id for item in batch.works])) == 4
    assert len(batch.action_reference_refs([batch.works[0].id] * 6)) == 1
    assert not batch.action_reference_refs(
        [WorkId("douyin", "alias", batch.works[0].id.canonical_video_id)]
    )


def test_single_work_public_pool_without_play_and_short_group(storage, videos):
    discovery = _discovery(count=1, source=CaptureSource.PUBLIC_POOL)
    sources = _sources(discovery, SCOPE, storage, videos["short"])
    work = next(iter(sources))
    single = content.analyze_reference_work(
        discovery,
        work,
        scope=SCOPE,
        storage=storage,
        media=sources[work],
        model=_model,
        transcribe=_asr,
    )
    assert single is not None and single.work is not None
    assert len(single.frames) == 1
    assert single.work.metrics["plays"].status == "unknown"
    assert "REFERENCE_REPRESENTATIVE_FRAMES_INSUFFICIENT" in single.missing_reasons
    frame = single.frames[0]
    with Image.open(
        BytesIO(content.read_reference_image(frame, report_scope=SCOPE, storage=storage))
    ) as image:
        assert image.getpixel((10, 10))[0] > 200
    assert (
        content.analyze_reference_work(
            discovery,
            replace(work, canonical_account_id="wrong_alias"),
            scope=SCOPE,
            storage=storage,
            media=None,
        )
        is None
    )
    batch = content.analyze_reference_works(
        discovery,
        scope=SCOPE,
        storage=storage,
        media_by_work=sources,
        model=_model,
    )
    assert batch.phase == ("succeeded", 1, 6)
    assert (
        batch.module.status == "partial"
        and "REFERENCE_SAMPLE_INSUFFICIENT" in batch.missing_reasons
    )


def test_source_permissions_private_pool_and_stale_observation(storage, videos, caplog):
    discovery = _discovery(count=1, source=CaptureSource.PRIVATE_POOL)
    sources = _sources(discovery, SCOPE, storage, videos["talking"])

    def forbidden(*_args):
        pytest.fail("私有证据不能送外部模型或 ASR")

    batch = content.analyze_reference_works(
        discovery,
        scope=SCOPE,
        storage=storage,
        media_by_work=sources,
        model=forbidden,
        transcribe=forbidden,
    )
    assert batch.phase == ("failed", 0, 6) and batch.module.data is None
    assert batch.works[0].raw.evidence.source == "authorized"
    assert batch.works[0].raw.play_count is None
    assert len(batch.works[0].frames) == 3 and not batch.derived_metrics
    report = json.dumps(batch.report_fragment(), ensure_ascii=False)
    assert "乡墅造价预算模拟样本" not in report + caplog.text
    assert "authorized/" not in report + caplog.text
    wrong = replace(SCOPE, owner_id="other-owner")
    with pytest.raises(ValueError, match="授权"):
        content.analyze_reference_works(
            discovery, scope=wrong, storage=storage, media_by_work=sources
        )
    with pytest.raises(PermissionError):
        content.read_reference_image(batch.works[0].frames[0], report_scope=wrong, storage=storage)
    old = replace(discovery.collection.works[0], captured_at=NOW - timedelta(seconds=1))
    invalid = replace(discovery, collection=replace(discovery.collection, works=(old,)))
    rejected = content.analyze_reference_works(
        invalid, scope=SCOPE, storage=storage, media_by_work=sources
    )
    assert not rejected.works and not rejected.trusted_evidence


def test_conflict_rechecks_once_and_withholds_unverified_claims(storage, videos):
    discovery = _discovery(count=1)
    sources = _sources(discovery, SCOPE, storage, videos["talking"])
    seen = []

    def conflict(request):
        seen.append(request.review)
        return {**_model(request), "conflict": True}

    batch = content.analyze_reference_works(
        discovery,
        scope=SCOPE,
        storage=storage,
        media_by_work=sources,
        model=conflict,
        transcribe=_asr,
    )
    assert seen == [False, True]
    assert batch.works[0].reviewed and len(batch.works[0].frames) == 3
    assert batch.phase == ("failed", 0, 6) and "REFERENCE_MEDIA_CONFLICT" in batch.missing_reasons
    assert not batch.action_reference_refs(tuple(sources))

    def bad_claims(request):
        reply = _model(request)
        ref = next(row.evidence_id for row in request.evidence if row.kind == "frame")
        for text, claim in (
            ("保留结构观察。", "technical"),
            ("这个项目是真实工地。", None),
            ("预算为20万元。", None),
            ("工期为90天。", None),
            ("将示意图确认成真实案例。", "real_case"),
        ):
            reply["findings"].append(
                {"aspect": "scene", "text": text, "refs": [ref], "claim": claim}
            )
        return reply

    clean = content.analyze_reference_works(
        discovery,
        scope=SCOPE,
        storage=storage,
        media_by_work=sources,
        model=bad_claims,
        transcribe=_asr,
    )
    assert clean.phase == ("succeeded", 1, 6)
    encoded = json.dumps(clean.report_fragment(), ensure_ascii=False)
    assert not any(text in encoded for text in ("20万元", "90天", "真实工地", "保留结构观察"))
    assert "REFERENCE_MEDIA_UNVERIFIED_CLAIM" in clean.missing_reasons


def test_no_media_no_screenshot_or_action_and_shared_wallet_actor(storage):
    actor = replace(SCOPE, owner_id="synthetic_sub_account")
    discovery = _discovery(actor, count=1)
    with pytest.raises(ValueError, match="授权"):
        content.analyze_reference_works(discovery, scope=SCOPE, storage=storage, media_by_work={})
    batch = content.analyze_reference_works(
        discovery,
        scope=SCOPE,
        actor_id=actor.owner_id,
        storage=storage,
        media_by_work={},
    )
    assert batch.phase == ("failed", 0, 6)
    assert not batch.works[0].frames and not batch.action_reference_refs([batch.works[0].id])
    assert batch.works[0].raw.play_count == 100
    assert batch.grants()[0].owner_id == SCOPE.owner_id
    assert "REFERENCE_MEDIA_UNAUTHORIZED_OR_MISSING" in batch.missing_reasons


@pytest.mark.parametrize("change", ["author", "video", "time", "slot", "hash", "uri", "scope"])
def test_media_inventory_refuses_mismatched_screenshots(storage, videos, monkeypatch, change):
    discovery = _discovery(count=1)
    sources = _sources(discovery, SCOPE, storage, videos["talking"])
    work = next(iter(sources))
    media = sources[work]
    real = analyze_work(
        work,
        scope=SCOPE,
        media=media.original,
        cover=media.cover,
        storage=storage,
        model=_model,
        transcribe=_asr,
    )
    frame = next(row for row in real.evidence if row.kind == "frame")
    values = {
        "author": {"work_id": replace(work, canonical_account_id="different_author")},
        "video": {"work_id": replace(work, canonical_video_id="101")},
        "time": {"time_ms": 6000},
        "slot": {"covered_fields": ("frame", "closing")},
        "hash": {"original_sha256": "b" * 64},
        "uri": {"original_uri": "local://other"},
        "scope": {"scope": replace(SCOPE, report_id="other-report")},
    }
    monkeypatch.setattr(
        content,
        "analyze_work",
        lambda *args, **kwargs: replace(
            real,
            evidence=tuple(
                replace(row, **values[change]) if row == frame else row for row in real.evidence
            ),
        ),
    )
    result = content.analyze_reference_work(
        discovery, work, scope=SCOPE, storage=storage, media=media
    )
    assert result is not None and result.work is None
    assert len(result.frames) == 2 and frame.evidence_id not in {
        row.evidence_id for row in result.media
    }
    assert "REFERENCE_REPRESENTATIVE_FRAMES_INSUFFICIENT" in result.missing_reasons


def test_observations_are_never_reassembled_from_secondary_rows(storage, videos):
    primary = _discovery(count=1)
    original = primary.collection.works[0]
    row = replace(original, likes=20, comments=None, play_count=None, play_definition=None)
    other = replace(original, evidence_ref="ad07.raw.secondary", likes=None, comments=999)
    collection = replace(primary.collection, works=(row, other))
    discovery = BenchmarkDiscovery(collection, screen_benchmark_candidates(collection))
    sources = _sources(discovery, SCOPE, storage, videos["talking"])
    batch = content.analyze_reference_works(
        discovery,
        scope=SCOPE,
        storage=storage,
        media_by_work=sources,
        model=_model,
        transcribe=_asr,
        formats=_formats(primary, storage, sources),
    )
    item = batch.works[0]
    assert item.work is not None and item.raw.evidence.evidence_id in {
        row.evidence_ref,
        other.evidence_ref,
    }
    assert not (item.raw.digg_count is not None and item.raw.comment_count is not None)
    assert not batch.derived_metrics
    conflicting = replace(other, canonical_account_id="different_peer_account")
    malformed = replace(discovery, collection=replace(collection, works=(row, conflicting)))
    rejected = content.analyze_reference_works(
        malformed, scope=SCOPE, storage=storage, media_by_work=sources
    )
    assert (
        not rejected.works and "REFERENCE_SOURCE_OR_IDENTITY_UNVERIFIED" in rejected.missing_reasons
    )


@pytest.mark.parametrize(
    "loss, reason",
    [
        ("revoke", "REFERENCE_FORMAT_AUTHORIZATION_UNAVAILABLE"),
        ("no-grant", "REFERENCE_FORMAT_AUTHORIZATION_UNAVAILABLE"),
        ("no-original", "REFERENCE_FORMAT_ORIGINAL_UNAVAILABLE"),
        ("changed-original", "REFERENCE_FORMAT_ORIGINAL_UNAVAILABLE"),
        ("no-png", "REFERENCE_FORMAT_FRAME_MISSING_OR_CHANGED"),
        ("changed-png", "REFERENCE_FORMAT_FRAME_MISSING_OR_CHANGED"),
        ("wrong-pts", "REFERENCE_FORMAT_BINDING_INVALID"),
        ("borrowed-identical-png", "REFERENCE_FORMAT_BINDING_INVALID"),
    ],
)
def test_revoked_or_unverifiable_seventh_member_recomputes_both_baselines(
    storage,
    videos,
    loss,
    reason,
):
    discovery = _discovery()
    sources = _sources(discovery, SCOPE, storage, videos["talking"])
    formats = _formats(discovery, storage, sources)
    seventh, other = tuple(sources)[:2]
    fact = discovery.collection.works[0]
    form, frame = formats[seventh]
    original = sources[seventh].original
    no_read = lambda asset: loss != "revoke" or asset.work_id != seventh  # noqa: E731
    options = dict(
        scope=SCOPE,
        storage=storage,
        media_by_work=sources,
        formats=formats,
        model=_model,
        transcribe=_asr,
    )
    if loss == "no-grant":
        del sources[seventh]
    elif loss == "no-original":
        storage.delete_object(f"authorized/{seventh.canonical_video_id}/video")
    elif loss == "changed-original":
        storage.put_object(
            f"authorized/{seventh.canonical_video_id}/video",
            videos["short"],
            content_type="video/mp4",
        )
    elif loss == "no-png":
        storage.delete_object(frame.asset_key)
    elif loss == "changed-png":
        storage.put_object(frame.asset_key, b"changed image", content_type="image/png")
    elif loss == "wrong-pts":
        formats[seventh] = form, replace(frame, time_ms=1)
    elif loss == "borrowed-identical-png":
        other_frame = formats[other][1]
        assert frame.content_sha256 == other_frame.content_sha256
        formats[seventh] = form, replace(frame, asset_key=other_frame.asset_key)

    batch = content.analyze_reference_works(discovery, authorize_media=no_read, **options)
    assert batch.phase == ("succeeded", 6, 6)
    assert dict(batch.comparison_rejections)[fact.evidence_ref] == reason
    assert fact.evidence_ref in {row.evidence.evidence_id for row in batch.source_observations}
    assert seventh not in {proof.frame.work_id for proof in batch.frame_proofs}
    assert frame.evidence_id not in {row.evidence_id for row in batch.trusted_evidence}
    balances = {
        _id(row): (row.likes + row.comments + row.collects + row.shares, row.play_count)
        for row in discovery.collection.works[1:]
    }
    for name in ("relativeInteractionIndex", "relativePlayIndex"):
        relatives = [metric for metric in batch.derived_metrics if metric.name == name]
        assert len(relatives) == 6
        values = {
            work: count / plays if name == "relativePlayIndex" else count
            for work, (count, plays) in balances.items()
        }
        for metric in relatives:
            assert metric.baseline.work_count == 6 and metric.baseline.median == median(
                values.values()
            )
            assert metric.value == pytest.approx(
                values[metric.evidence.work_id] / metric.baseline.median
            )
            assert (
                len(metric.evidence.input_refs) == 12
                and fact.evidence_ref not in metric.evidence.input_refs
            )
    if loss == "revoke":
        with pytest.raises(ValueError, match=reason):
            content.verify_reference_frame(
                original,
                frame,
                scope=SCOPE,
                storage=storage,
                source_observation_id=fact.evidence_ref,
                authorize_media=no_read,
            )


def test_deleted_selected_comparison_frame_is_not_repaired_before_comparison(storage, videos):
    discovery = _discovery()
    sources = _sources(discovery, SCOPE, storage, videos["talking"])
    formats = _formats(discovery, storage, sources)
    first = _id(discovery.collection.works[-1])
    form, frame = formats[first]
    storage.delete_object(frame.asset_key)
    batch = content.analyze_reference_works(
        discovery,
        scope=SCOPE,
        storage=storage,
        media_by_work=sources,
        formats=formats,
        model=_model,
        transcribe=_asr,
    )
    assert batch.phase == ("succeeded", 6, 6) and storage.head_object(frame.asset_key) is not None
    assert (
        dict(batch.comparison_rejections)[form.observation_ref]
        == "REFERENCE_FORMAT_FRAME_MISSING_OR_CHANGED"
    )
    assert all(
        frame.evidence_id not in metric.evidence.input_refs for metric in batch.derived_metrics
    )


def test_unselected_frame_lost_during_analysis_cannot_enter_baseline(storage, videos):
    discovery = _discovery()
    sources = _sources(discovery, SCOPE, storage, videos["talking"])
    formats = _formats(discovery, storage, sources)
    unused = _id(discovery.collection.works[0])
    form, frame = formats[unused]

    def model(request):
        if storage.head_object(frame.asset_key) is not None:
            storage.delete_object(frame.asset_key)
        return _model(request)

    batch = content.analyze_reference_works(
        discovery,
        scope=SCOPE,
        storage=storage,
        media_by_work=sources,
        formats=formats,
        model=model,
        transcribe=_asr,
    )
    assert batch.phase == ("succeeded", 6, 6)
    assert (
        dict(batch.comparison_rejections)[form.observation_ref]
        == "REFERENCE_FORMAT_FRAME_MISSING_OR_CHANGED"
    )
    assert all(
        frame.evidence_id not in metric.evidence.input_refs for metric in batch.derived_metrics
    )


def test_source_pts_is_not_reconstructed_from_milliseconds(monkeypatch, tmp_path):
    original = tmp_path / "source"
    original.write_bytes(b"\x1aE\xdf\xa3")
    facts = {
        "format": {"start_time": "2.0"},
        "streams": [{"time_base": "1/10000"}],
        "frames": [{"pts": 20001}, {"pts": 20004}, {"pts": 20602}],
    }
    monkeypatch.setattr(content, "_tool", lambda *args: (json.dumps(facts).encode(), b""))
    assert content._original_frame_pts(original, 0, {0, 60}) == ({60: 20602}, "1/10000")


def test_private_frame_reader_rechecks_authorization_original_and_png(storage, videos):
    discovery = _discovery(count=1)
    sources = _sources(discovery, SCOPE, storage, videos["talking"])
    result = content.analyze_reference_works(
        discovery,
        scope=SCOPE,
        storage=storage,
        media_by_work=sources,
        model=_model,
        transcribe=_asr,
    )
    proof = result.frame_proofs[0]
    assert proof.frame.time_ms == 0 and proof.role == "peer_reference_frame"
    assert proof.original_size == len(videos["talking"])
    png = content.read_verified_reference_frame(
        proof, scope=SCOPE, storage=storage, authorize_media=lambda _: True
    )
    assert (
        len(png) == proof.png_size and hashlib.sha256(png).hexdigest() == proof.frame.content_sha256
    )
    with pytest.raises(ValueError, match="AUTHORIZATION"):
        content.read_verified_reference_frame(
            proof, scope=SCOPE, storage=storage, authorize_media=lambda _: False
        )
    storage.delete_object(f"authorized/{proof.frame.work_id.canonical_video_id}/video")
    with pytest.raises(ValueError, match="ORIGINAL"):
        content.read_verified_reference_frame(
            proof, scope=SCOPE, storage=storage, authorize_media=lambda _: True
        )


@pytest.mark.parametrize("attempt_limit, expected", [(0, 0), (6, 5), (7, 6)])
def test_backfill_only_spends_approved_attempts_including_provider_failures(
    storage,
    videos,
    monkeypatch,
    attempt_limit,
    expected,
):
    discovery = _discovery(count=8)
    sources = _sources(discovery, SCOPE, storage, videos["talking"])
    highest, failing = [_id(row) for row in discovery.collection.works[-1:-3:-1]]
    sources[highest] = replace(sources[highest], analysis_allowed=False)
    media_calls = []
    actual_analysis = content.analyze_work

    def trace_analysis(work, **kwargs):
        media_calls.append(work)
        return actual_analysis(work, **kwargs)

    def failing_model(request):
        if request.evidence[0].work_id == failing:
            raise TimeoutError("受控模型超时")
        return _model(request)

    monkeypatch.setattr(content, "analyze_work", trace_analysis)
    result = content.analyze_reference_works(
        discovery,
        scope=SCOPE,
        storage=storage,
        media_by_work=sources,
        model=failing_model,
        transcribe=_asr,
        analysis_attempt_limit=attempt_limit,
    )
    assert result.phase[1:] == (expected, 6)
    assert highest not in media_calls
    assert (
        result.spend.attempted
        == result.spend.model_calls
        == result.spend.asr_calls
        == attempt_limit
    )
    diagnostics = {item.id: item.missing_reasons for item in result.works}
    assert diagnostics[highest] == ("REFERENCE_ANALYSIS_PERMISSION_UNAVAILABLE",)
    if attempt_limit:
        assert failing in media_calls and "REFERENCE_MEDIA_MODEL_INVALID" in diagnostics[failing]
    if expected == 6:
        assert result.module.status == "available"
    else:
        assert "REFERENCE_ANALYSIS_BUDGET_EXHAUSTED" in result.missing_reasons
        assert "REFERENCE_SAMPLE_INSUFFICIENT" in result.missing_reasons


@pytest.mark.parametrize("change", ["delete-original", "same-bytes-new-locator"])
def test_delivery_excludes_changed_selected_asset_and_uses_remaining_budget(
    storage, videos, change
):
    discovery = _discovery()
    sources = _sources(discovery, SCOPE, storage, videos["talking"])
    formats = _formats(discovery, storage, sources)
    first, second = [_id(row) for row in discovery.collection.works[-1:-3:-1]]
    abandoned = set()

    def model(request):
        work = request.evidence[0].work_id
        if work == first:
            abandoned.update(row.evidence_id for row in request.evidence)
        if work == second:
            if change == "delete-original":
                storage.delete_object(f"authorized/{first.canonical_video_id}/video")
            else:
                asset = storage.put_object(
                    "replacement/same.mp4", videos["talking"], content_type="video/mp4"
                )
                sources[first] = replace(
                    sources[first], original=replace(sources[first].original, storage_uri=asset.uri)
                )
        return _model(request)

    result = content.analyze_reference_works(
        discovery,
        scope=SCOPE,
        storage=storage,
        media_by_work=sources,
        formats=formats,
        model=model,
        transcribe=_asr,
        analysis_attempt_limit=7,
    )
    (dropped,) = [item for item in result.works if item.id == first]
    assert dropped.delivery_excluded and dropped.work is None
    assert not (dropped.frames or dropped.media or dropped.cover or dropped.frame_proofs)
    assert result.phase == ("succeeded", 6, 6) and result.spend.attempted == 7
    assert dropped.raw.evidence.evidence_id not in result.provenance_checkpoint()["works"]
    assert dropped.raw.evidence.evidence_id in result.provenance_checkpoint()["deliveryRejections"]
    assert abandoned.isdisjoint(result.private_frame_bindings())
    assert abandoned.isdisjoint(row.evidence.evidenceId for row in result.grants())
    assert not result.action_reference_refs([first])
    relative = [entry for entry in result.derived_metrics if entry.baseline]
    assert all(entry.baseline.work_count == 6 for entry in relative)
    assert all(abandoned.isdisjoint(entry.evidence.input_refs) for entry in relative)


@pytest.mark.parametrize("outcome", ["healthy", "deny-review", "cover-revoked", "png-changed"])
def test_per_call_authority_gets_actual_actor_and_bound_payload(storage, videos, outcome):
    actor = "fixture-actual-r07-actor"
    discovery = _discovery(replace(SCOPE, owner_id=actor), count=1)
    sources = _sources(discovery, SCOPE, storage, videos["talking"])
    (work,) = sources
    media = replace(
        sources[work],
        authorization_id="video-grant",
        authorization_version="permit-1",
        original_version="original-1",
        cover_authorization_id="cover-grant",
        cover_authorization_version="permit-2",
        cover_version="cover-1",
    )
    timeline = []
    permissions = {media.original, media.cover}
    checks = []

    def authorize(call):
        assert call.actor_id == actor and call.original.scope == SCOPE
        assert call.authorization_id == "video-grant" and call.authorization_version == "permit-1"
        assert call.original_version == "original-1"
        checks.append(call)
        if call.operation == "asr":
            assert len(call.audio_sha256) == 64 and call.audio_duration_s > 0 and not call.evidence
            assert call.cover is None
        else:
            assert call.cover == media.cover and call.cover_authorization_id == "cover-grant"
            assert (
                call.cover_version == "cover-1" and call.cover_authorization_version == "permit-2"
            )
            assert len(call.frame_proofs) == 3 and call.frame_proofs[0].pts == 0
            assert {row.frame.content_sha256 for row in call.frame_proofs} <= {
                row.content_sha256 for row in call.evidence
            }
        return not (call.operation == "review" and outcome == "deny-review")

    def asr(data, seconds):
        timeline.append("asr")
        assert checks[-1].audio_sha256 == hashlib.sha256(data).hexdigest()
        if outcome == "cover-revoked":
            permissions.remove(media.cover)
        return _asr(data, seconds)

    def model(request):
        timeline.append("review" if request.review else "visual")
        if outcome == "png-changed":
            frame = checks[-1].frame_proofs[0].frame
            storage.put_object(frame.asset_key, b"replaced", content_type="image/png")
        return {**_model(request), "conflict": not request.review}

    result = content.analyze_reference_works(
        discovery,
        scope=SCOPE,
        actor_id=actor,
        storage=storage,
        media_by_work={work: media},
        model=model,
        transcribe=asr,
        authorize_media=permissions.__contains__,
        authorize_call=authorize,
    )
    assert (
        timeline
        == {
            "healthy": ["asr", "visual", "review"],
            "deny-review": ["asr", "visual"],
            "cover-revoked": ["asr"],
            "png-changed": ["asr", "visual"],
        }[outcome]
    )
    assert result.spend.asr_calls == 1 and result.spend.model_calls == len(timeline) - 1
    if outcome == "healthy":
        assert result.phase[1] == 1 and result.action_reference_refs([work])
    else:
        assert result.phase[1] == 0 and not result.action_reference_refs([work])
        assert not result.trusted_evidence and not result.private_frame_bindings()
    if sample := os.getenv("AD07_REREVIEW_CALLS"):
        Path(sample, f"calls-{outcome}.json").write_text(
            json.dumps(
                {
                    "authorityChecks": [
                        {
                            "operation": call.operation,
                            "actorId": call.actor_id,
                            "originalSha256": call.original.sha256,
                            "originalVersion": call.original_version,
                            "authorizationId": call.authorization_id,
                            "authorizationVersion": call.authorization_version,
                            "coverSha256": call.cover.sha256 if call.cover else None,
                            "coverAuthorizationId": call.cover_authorization_id,
                            "audioSha256": call.audio_sha256,
                            "audioDurationSeconds": call.audio_duration_s,
                            "frames": [
                                {
                                    "ref": proof.frame.evidence_id,
                                    "pngSha256": proof.frame.content_sha256,
                                    "pts": proof.pts,
                                    "timeBase": proof.time_base,
                                }
                                for proof in call.frame_proofs
                            ],
                            "actuallyInvoked": call.operation in timeline,
                        }
                        for call in checks
                    ],
                    "actualCalls": timeline,
                    "spend": result.provenance_checkpoint()["spend"],
                    "phase": result.phase,
                    "missing": result.missing_reasons,
                    "deliveryRejections": result.provenance_checkpoint()["deliveryRejections"],
                    "workRefs": [
                        item.raw.evidence.evidence_id
                        for item in result.works
                        if item.work is not None
                    ],
                    "actionRefs": result.action_reference_refs([work]),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )


@pytest.mark.parametrize(
    "form", ["whole", "segment", "cross-segment", "old-version", "unverified", "overlap"]
)
def test_source_receipts_use_exact_asset_permission_and_frame_span(storage, videos, form):
    discovery = _discovery(count=1)
    work = _id(discovery.collection.works[0])
    source = _sources(discovery, SCOPE, storage, videos["talking"])[work]
    profile = ProfileWork(
        work.canonical_video_id,
        None,
        (WorkObservation("media_provenance", "old-ai-profile", format=WorkFormat.AI_VISUAL),),
    )
    receipt = content.ReferenceSourceReceipt(
        "fixture-ai-receipt",
        source.original,
        "media-grant",
        "asset-1",
        "ai",
        "permit-1",
        whole_asset=form not in {"segment", "cross-segment"},
        start_pts=0 if form in {"segment", "cross-segment"} else None,
        end_pts=10240 if form in {"segment", "cross-segment"} else None,
        time_base="1/10240" if form in {"segment", "cross-segment"} else None,
    )
    receipts = (receipt,)
    if form == "overlap":
        receipts += (replace(receipt, receipt_id="fixture-real-receipt", kind="real"),)
    media = replace(
        source,
        profile=profile,
        authorization_id="media-grant",
        authorization_version="permit-1",
        original_version="asset-2" if form == "old-version" else "asset-1",
        source_receipts=receipts,
    )

    def model(request):
        refs = [row.evidence_id for row in request.evidence if "opening" in row.covered_fields]
        if form == "cross-segment":
            refs += [row.evidence_id for row in request.evidence if "middle" in row.covered_fields]
        return {
            "confidence": "high",
            "conflict": False,
            "findings": [
                {"aspect": "scene", "text": "这里是 AI 示意，并非实拍。", "refs": refs},
            ],
        }

    batch = content.analyze_reference_works(
        discovery,
        scope=SCOPE,
        storage=storage,
        media_by_work={work: media},
        model=model,
        authorize_media=lambda asset: asset in {media.original, media.cover},
        validate_source_receipt=lambda source: form != "unverified" and source in receipts,
    )
    if form in {"whole", "segment"}:
        (item,) = batch.works
        (observed,) = [row for row in item.work.findings if "AI 示意" in row.text]
        assert (
            observed.kind == "confirmed" and observed.evidenceRefs[0] == item.frames[0].evidence_id
        )
        assert batch.private_source_bindings()[observed.evidenceRefs[1]] == receipt
    else:
        assert batch.phase[1] == 0 and not batch.private_source_bindings()
    assert not batch.action_reference_refs([work])


@pytest.mark.parametrize(
    "description, observed",
    [
        ("开头是红色背景，中段变为绿色背景。", True),
        ("开场背景为红色，到了中段变成绿色。", True),
        ("开场背景为绿色，到了中段变成红色。", False),
        ("开头是红色背景，中段变为绿色背景，梁可以拆除。", False),
    ],
)
def test_natural_color_transition_requires_real_frames_and_no_claim(
    storage, videos, description, observed
):
    discovery = _discovery(count=1)
    sources = _sources(discovery, SCOPE, storage, videos["talking"])

    def model(request):
        frames = {
            row.covered_fields[1]: row.evidence_id
            for row in request.evidence
            if row.kind == "frame"
        }
        return {
            "confidence": "high",
            "conflict": False,
            "findings": [
                {
                    "aspect": "scene",
                    "text": description,
                    "refs": [frames["opening"], frames["middle"]],
                }
            ],
        }

    batch = content.analyze_reference_works(
        discovery, scope=SCOPE, storage=storage, media_by_work=sources, model=model
    )
    assert (batch.phase[1] == 1) == observed
    assert bool(batch.action_reference_refs(tuple(sources))) == observed
    if observed:
        (item,) = batch.module.data
        (finding,) = [row for row in item.findings if row.text == description]
        assert finding.kind == "observed" and len(finding.evidenceRefs) == 2


@pytest.mark.parametrize(
    "change", ["unchanged", "overlap", "disjoint", "unavailable", "replacement"]
)
def test_delivery_reloads_current_source_set_for_exact_frames(storage, videos, change):
    actor = "delegated-source-actor"
    discovery = _discovery(replace(SCOPE, owner_id=actor), count=2)
    first, second = [_id(row) for row in reversed(discovery.collection.works)]
    sources = _sources(discovery, SCOPE, storage, videos["talking"])
    media = replace(
        sources[first], authorization_id="grant", authorization_version="p1", original_version="v1"
    )
    sources[first] = media
    ai = content.ReferenceSourceReceipt(
        "ai-start",
        media.original,
        "grant",
        "v1",
        "ai",
        "p1",
        start_pts=0,
        end_pts=10240,
        time_base="1/10240",
    )
    captured = (ai,)
    advanced = False
    queries = []

    def current(query):
        assert (query.actor_id, query.original, query.original_version) == (
            actor,
            media.original,
            "v1",
        )
        assert (query.authorization_id, query.authorization_version) == ("grant", "p1")
        ((_, pts, base),) = query.frame_points
        assert (pts, base) == (0, "1/10240")
        queries.append(query)
        if advanced and change == "unavailable":
            return None
        return content.ReferenceSourceSnapshot(
            "revision-2" if advanced else "revision-1", "d" * 64, captured
        )

    def model(request):
        nonlocal advanced, captured
        if request.evidence[0].work_id == second:
            advanced = True
            if change == "overlap":
                captured = (ai, replace(ai, receipt_id="real-start", kind="real"))
            elif change == "disjoint":
                captured = (
                    ai,
                    replace(
                        ai, receipt_id="real-later", kind="real", start_pts=10240, end_pts=20480
                    ),
                )
            elif change == "replacement":
                captured = (replace(ai, receipt_id="new-ai"),)
            return _model(request)
        opening = next(row for row in request.evidence if "opening" in row.covered_fields)
        result = _model(request)
        result["findings"].append(
            {"aspect": "scene", "text": "这里是 AI 示意，并非实拍", "refs": [opening.evidence_id]}
        )
        return result

    batch = content.analyze_reference_works(
        discovery,
        scope=SCOPE,
        actor_id=actor,
        storage=storage,
        media_by_work=sources,
        model=model,
        load_source_receipts=current,
    )
    displayed = next(row for row in batch.works if row.id == first)
    assert (
        displayed.work is not None and batch.phase[1] == 2 and batch.action_reference_refs([first])
    )
    assert len(queries) == 2 and queries[0] == queries[1]
    assert any(finding.kind == "observed" for finding in displayed.work.hooks)
    if change in {"overlap", "unavailable"}:
        assert not batch.private_source_checks()
        assert not any("AI 示意" in row.text for row in displayed.work.findings)
        assert not any("mediaProvenance" in row.covered_fields for row in batch.trusted_evidence)
        assert "REFERENCE_SOURCE_PROVENANCE_UNVERIFIED" in displayed.missing_reasons
    else:
        (check,) = batch.private_source_checks().values()
        assert check.revision == "revision-2" and check.snapshot_sha256 == "d" * 64
        assert check.receipt.receipt_id == ("new-ai" if change == "replacement" else "ai-start")
    if output := os.getenv("AD07_THIRD77_SAMPLES"):
        Path(output, f"source-{change}.json").write_text(
            json.dumps(
                {
                    "queries": [
                        {
                            "actorId": query.actor_id,
                            "taskId": query.original.scope.task_id,
                            "reportId": query.original.scope.report_id,
                            "walletId": query.original.scope.owner_id,
                            "originalUri": "<private-original>",
                            "originalSha256": query.original.sha256,
                            "originalVersion": query.original_version,
                            "authorizationId": query.authorization_id,
                            "authorizationVersion": query.authorization_version,
                            "framePoints": query.frame_points,
                        }
                        for query in queries
                    ],
                    "currentKinds": [receipt.kind for receipt in captured],
                    "privateSourceChecks": {
                        ref: {
                            "revision": proof.revision,
                            "snapshotSha256": proof.snapshot_sha256,
                            "receiptId": proof.receipt.receipt_id,
                        }
                        for ref, proof in batch.private_source_checks().items()
                    },
                    "missing": displayed.missing_reasons,
                    "actionRefs": batch.action_reference_refs([first]),
                    "coverage": batch.phase,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )


@pytest.mark.parametrize("limit", [6, 7])
def test_delivery_source_conflict_removes_coverage_and_allows_backfill(storage, videos, limit):
    discovery = _discovery(count=7)
    first, second = [_id(row) for row in discovery.collection.works[-1:-3:-1]]
    sources = _sources(discovery, SCOPE, storage, videos["talking"])
    first_media = replace(
        sources[first], authorization_id="grant", authorization_version="p1", original_version="v1"
    )
    ai = content.ReferenceSourceReceipt(
        "ai", first_media.original, "grant", "v1", "ai", "p1", whole_asset=True
    )
    real = replace(ai, receipt_id="real", kind="real")
    sources[first] = replace(first_media, source_receipts=(ai,))

    def model(request):
        opening = next(row for row in request.evidence if "opening" in row.covered_fields)
        if opening.work_id == first:
            return {
                "confidence": "high",
                "conflict": False,
                "findings": [
                    {
                        "aspect": "scene",
                        "text": "这里是 AI 示意，并非实拍",
                        "refs": [opening.evidence_id],
                    }
                ],
            }
        if opening.work_id == second:
            sources[first] = replace(first_media, source_receipts=(ai, real))
        return _model(request)

    batch = content.analyze_reference_works(
        discovery,
        scope=SCOPE,
        storage=storage,
        media_by_work=sources,
        model=model,
        analysis_attempt_limit=limit,
        validate_source_receipt=lambda receipt: receipt in (ai, real),
    )
    assert batch.phase[1] == limit - 1 and batch.spend.attempted == limit
    first_item = next(item for item in batch.works if item.id == first)
    assert first_item.work is None and not batch.private_source_checks()
    assert "REFERENCE_SOURCE_PROVENANCE_UNVERIFIED" in first_item.missing_reasons
    assert not any("mediaProvenance" in row.evidence.coveredFields for row in batch.grants())
    assert not batch.action_reference_refs([first])


@pytest.mark.parametrize(
    "change",
    ["none", "asr-delete", "asr-change", "visual-delete", "review-change", "alias", "audio-revoke"],
)
def test_asr_parent_checked_before_each_use_and_delivery(storage, videos, monkeypatch, change):
    discovery = _discovery(count=1)
    sources = _sources(discovery, SCOPE, storage, videos["talking"])
    (work,) = sources
    put = storage.put_object
    captured = {}
    requests = {}
    allowed = True
    actual_analysis = content.analyze_work

    def capture(key, data, *, content_type):
        obj = put(key, data, content_type=content_type)
        if content_type == "audio/mp4":
            captured[obj.key] = data
        return obj

    def mutate(action):
        (key,) = captured
        if action.endswith("delete"):
            storage.delete_object(key)
        else:
            put(key, b"changed", content_type="audio/mp4")

    def collect(*args, **kwargs):
        inventory = actual_analysis(*args, **kwargs)
        if change == "alias":
            ((key, data),) = captured.items()
            alias = put(f"alias/{key}", data, content_type="audio/mp4")
            inventory = replace(
                inventory,
                evidence=tuple(
                    replace(row, asset_key=alias.key) if row.kind == "audio" else row
                    for row in inventory.evidence
                ),
            )
        return inventory

    def asr(data, seconds):
        assert (data,) == tuple(captured.values())
        if change.startswith("asr-"):
            mutate(change)
        return _asr(data, seconds)

    def model(request):
        nonlocal allowed
        operation = "review" if request.review else "visual"
        requests[operation] = [row.evidence_id for row in request.evidence if row.kind == "asr"]
        if change.startswith(operation + "-"):
            mutate(change)
        if operation == "visual" and change == "audio-revoke":
            allowed = False
        return {**_model(request), "conflict": not request.review}

    def authorize_audio(proof):
        assert proof.actor_id == SCOPE.owner_id and proof.original == sources[work].original
        return allowed

    monkeypatch.setattr(storage, "put_object", capture)
    monkeypatch.setattr(content, "analyze_work", collect)
    result = content.analyze_reference_works(
        discovery,
        scope=SCOPE,
        storage=storage,
        media_by_work=sources,
        model=model,
        transcribe=asr,
        authorize_audio=authorize_audio,
    )
    (item,) = result.works
    assert result.phase[1] == 1 and result.action_reference_refs([work])
    assert (result.spend.asr_calls, result.spend.model_calls) == (1, 2)
    assert bool(requests["visual"]) == (
        change in {"none", "visual-delete", "review-change", "audio-revoke"}
    )
    assert bool(requests["review"]) == (change in {"none", "review-change"})
    assert bool(result.private_asr_parents()) == (change == "none")
    assert bool(result.private_audio_bindings()) == (change == "none")
    assert any(hook.text.startswith("口播钩子") for hook in item.work.hooks) == (change == "none")
    if change != "none":
        assert "REFERENCE_ASR_PARENT_AUDIO_UNAVAILABLE" in item.missing_reasons
        assert not any(row.kind in {"audio", "asr"} for row in result.trusted_evidence)
        assert not any(
            row.evidence.coveredFields in (["audio"], ["transcript"]) for row in result.grants()
        )
    else:
        (audio_ref,) = result.private_asr_parents().values()
        proof = result.private_audio_bindings()[audio_ref]
        content.verify_reference_audio(
            proof,
            scope=SCOPE,
            actor_id=SCOPE.owner_id,
            storage=storage,
            authorize_media=lambda asset: asset == sources[work].original,
            authorize_audio=authorize_audio,
        )
        assert proof.size == len(captured[proof.segment.asset_key])
    if output := os.getenv("AD07_THIRD77_SAMPLES"):
        Path(output, f"audio-{change}.json").write_text(
            json.dumps(
                {
                    "requests": requests,
                    "spend": result.provenance_checkpoint()["spend"],
                    "missing": item.missing_reasons,
                    "parents": result.private_asr_parents(),
                    "audioBindings": {
                        ref: {
                            "storageUri": "<private-audio>",
                            "originalUri": "<private-original>",
                            "size": proof.size,
                            "sha256": proof.segment.content_sha256,
                            "originalSha256": proof.original.sha256,
                            "timeMs": proof.segment.time_ms,
                            "endTimeMs": proof.segment.end_time_ms,
                            "streamIndex": proof.stream_index,
                        }
                        for ref, proof in result.private_audio_bindings().items()
                    },
                    "actionRefs": result.action_reference_refs([work]),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )


@pytest.mark.parametrize("case", ["converge", "conflict", "independent"])
def test_rebound_source_ids_keep_current_proof_and_reference_closure(storage, videos, case):
    discovery = _discovery(count=1)
    work = _id(discovery.collection.works[0])
    initial = _sources(discovery, SCOPE, storage, videos["talking"])[work]
    media = replace(
        initial,
        authorization_id="source-grant",
        authorization_version="v1",
        original_version="asset-v1",
    )
    earlier = content.ReferenceSourceReceipt(
        "earlier", media.original, "source-grant", "asset-v1", "ai", "v1", whole_asset=True
    )
    current = replace(earlier, receipt_id="current")
    requests = []

    def source(query):
        requests.append(query)
        number = len(requests)
        if case == "independent":
            chosen = earlier if query.frame_points[0][1] == 0 else current
        else:
            chosen = earlier if number == 1 else current
        if case == "conflict" and number == 4:
            return content.ReferenceSourceSnapshot("different-binding", "2" * 64, (chosen,))
        return content.ReferenceSourceSnapshot(
            "original" if number <= 2 else "current", "1" * 64, (chosen,)
        )

    def model(request):
        frame_ids = {
            row.covered_fields[1]: row.evidence_id
            for row in request.evidence
            if row.kind == "frame"
        }
        response = _model(request)
        response["findings"].extend(
            {"aspect": "scene", "text": text, "refs": [frame_ids[slot]]}
            for text, slot in (
                ("这里是 AI 示意，并非实拍。", "opening"),
                ("这里是 AI 示意，并非实拍", "middle" if case == "independent" else "opening"),
            )
        )
        return response

    result = content.analyze_reference_works(
        discovery,
        scope=SCOPE,
        storage=storage,
        media_by_work={work: media},
        model=model,
        load_source_receipts=source,
    )
    (item,) = result.works
    report = content.DiagnosisReferenceWork.model_validate(item.work.model_dump(mode="json"))
    refs = report.evidenceRefs
    bindings = result.private_source_checks()
    grants = [grant.evidence.evidenceId for grant in result.grants()]
    assert len(requests) == 4 and len(grants) == len(set(grants))
    assert set(refs) <= set(grants) and len(refs) == len(set(refs))
    assert [ref for ref in refs if ref in bindings] == list(bindings)
    for finding in (
        *report.findings,
        *report.hooks,
        *report.structure,
        *report.adaptable,
        *report.avoid,
    ):
        assert set(finding.evidenceRefs) <= set(refs)
    for ref, proof in bindings.items():
        assert set(proof.evidence.input_refs) <= set(result.private_frame_bindings())
        assert any(ref in finding.evidenceRefs for finding in report.findings)
    assert result.action_reference_refs([work])
    claims = [finding for finding in report.findings if "AI 示意" in finding.text]
    if case == "conflict":
        assert not bindings and not claims
        assert "REFERENCE_SOURCE_PROVENANCE_CONFLICT" in result.missing_reasons
    else:
        assert len(bindings) == (1 if case == "converge" else 2)
        assert len(claims) == 2 and {finding.evidenceRefs[-1] for finding in claims} == set(
            bindings
        )


@pytest.mark.parametrize(
    ("case", "visual", "expected_claims"),
    [
        ("stable", True, 2),
        ("distinct-range", True, 2),
        ("consistent-update", True, 2),
        ("restabilized", True, 2),
        ("later-denial", True, 0),
        ("later-denial", False, 0),
        ("moving", True, 0),
        ("missing", True, 0),
        ("invalid-response", True, 0),
        ("current-empty-range", True, 1),
        ("same-version-overlap", True, 0),
    ],
)
def test_delivery_source_proofs_share_one_authority_view(
    storage, videos, case, visual, expected_claims
):
    actor = "same-source-view-child"
    discovery = _discovery(replace(SCOPE, owner_id=actor), count=1)
    work = _id(discovery.collection.works[0])
    initial = _sources(discovery, SCOPE, storage, videos["talking"])[work]
    media = replace(
        initial,
        authorization_id="grant",
        authorization_version="permit-v1",
        original_version="asset-v1",
    )
    historical = content.ReferenceSourceReceipt(
        "history", media.original, "grant", "asset-v1", "ai", "permit-v1", whole_asset=True
    )
    current = replace(historical, receipt_id="current")
    real = replace(current, receipt_id="real", kind="real")
    reads = []

    def load(query):
        assert (query.actor_id, query.original, query.original_version) == (
            actor,
            media.original,
            "asset-v1",
        )
        assert (query.authorization_id, query.authorization_version) == ("grant", "permit-v1")
        ((ref, pts, base),) = query.frame_points
        assert base == "1/10240"
        number = len(reads)
        revision, receipts = "r1", (historical,)
        if number >= 2 and case != "stable":
            revision, receipts = "r2", (current,)
            starting = replace(
                current,
                receipt_id="opening-ai",
                whole_asset=False,
                start_pts=0,
                end_pts=10240,
                time_base=base,
            )
            if case in {"distinct-range", "current-empty-range", "same-version-overlap"}:
                if pts == 0:
                    receipts = (starting,)
                elif case == "distinct-range":
                    receipts = (
                        replace(starting, receipt_id="middle-ai", start_pts=pts, end_pts=pts + 1),
                    )
                else:
                    receipts = (real,) if case == "same-version-overlap" else ()
            elif case == "moving":
                revision = f"r{number}"
            elif case == "restabilized" and number >= 4:
                revision, receipts = "r4", (replace(current, receipt_id="settled-ai"),)
            elif pts != 0 and case in {"later-denial", "restabilized"}:
                revision = "r3"
                receipts = (real,) if case == "later-denial" else (current,)
        digest = hashlib.sha256(repr((query.frame_points, receipts)).encode()).hexdigest()
        reads.append(
            {
                "ref": ref,
                "pts": pts,
                "revision": revision,
                "sha256": digest,
                "receiptKinds": [receipt.kind for receipt in receipts],
            }
        )
        if len(reads) == 4 and case == "missing":
            reads[-1]["revision"] = None
            return None
        if len(reads) == 4 and case == "invalid-response":
            digest = "invalid"
            reads[-1]["sha256"] = digest
        return content.ReferenceSourceSnapshot(revision, digest, receipts)

    def model(request):
        frames = {
            row.covered_fields[1]: row.evidence_id
            for row in request.evidence
            if row.kind == "frame"
        }
        findings = [
            {"aspect": "scene", "text": "这里是 AI 示意，并非实拍。", "refs": [frames[slot]]}
            for slot in ("opening", "middle")
        ]
        if visual:
            findings.append(
                {
                    "aspect": "visual_hook",
                    "text": "开头先展示一块红色背景。",
                    "refs": [frames["opening"]],
                }
            )
        return {"confidence": "high", "conflict": False, "findings": findings}

    batch = content.analyze_reference_works(
        discovery,
        scope=SCOPE,
        actor_id=actor,
        storage=storage,
        media_by_work={work: media},
        model=model,
        load_source_receipts=load,
    )
    (item,) = batch.works
    checks = batch.private_source_checks()
    grants = {
        grant.evidence.evidenceId
        for grant in batch.grants()
        if "mediaProvenance" in grant.evidence.coveredFields
    }
    claims = [f for f in item.work.findings if "AI 示意" in f.text] if item.work else []
    actions = batch.action_reference_refs([work])
    assert len(reads) == (6 if case in {"restabilized", "moving"} else 4)
    current_reads = reads[-2:]
    assert [read["pts"] for read in reads[:2]] == [read["pts"] for read in current_reads]
    assert current_reads[0]["sha256"] != current_reads[1]["sha256"]
    assert len(claims) == len(checks) == expected_claims
    assert set(checks) == grants == {finding.evidenceRefs[-1] for finding in claims}
    assert {proof.revision for proof in checks.values()} == (
        {current_reads[0]["revision"]} if expected_claims else set()
    )
    assert all(
        proof.snapshot_sha256 in {read["sha256"] for read in current_reads}
        for proof in checks.values()
    )
    if case == "restabilized":
        assert {proof.receipt.receipt_id for proof in checks.values()} == {"settled-ai"}
    assert batch.phase[1] == int(visual or expected_claims != 0)
    if visual:
        assert (
            actions == [item.frames[0].evidence_id] and actions[0] in batch.private_frame_bindings()
        )
        content.DiagnosisReferenceWork.model_validate(item.work.model_dump(mode="json"))
    else:
        assert not actions and item.work is None
    if case in {"later-denial", "moving"}:
        assert "REFERENCE_SOURCE_PROVENANCE_CONFLICT" in item.missing_reasons
    if case in {"missing", "invalid-response"}:
        assert "REFERENCE_SOURCE_SNAPSHOT_UNAVAILABLE" in item.missing_reasons
    if output := os.getenv("AD07_FIFTH77_SAMPLES"):
        Path(output, f"source-view-{case}-{visual}.json").write_text(
            json.dumps(
                {
                    "reads": reads,
                    "phase": batch.phase,
                    "sourceGrants": sorted(grants),
                    "actions": actions,
                    "missing": item.missing_reasons,
                    "spend": batch.provenance_checkpoint()["spend"],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )


@pytest.mark.parametrize("case", ["healthy", "deleted", "no-independent-visual"])
def test_delivery_advice_uses_only_an_independent_verified_frame_after_audio_loss(
    storage, videos, monkeypatch, case
):
    discovery = _discovery(count=2)
    first, second = [_id(row) for row in reversed(discovery.collection.works)]
    media = _sources(discovery, SCOPE, storage, videos["talking"])
    put = storage.put_object
    audio = []
    retired = set()

    def capture(key, data, *, content_type):
        obj = put(key, data, content_type=content_type)
        if content_type == "audio/mp4":
            audio.append(obj.key)
        return obj

    def model(request):
        opening = next(row for row in request.evidence if "opening" in row.covered_fields)
        if opening.work_id == second:
            if case != "healthy":
                storage.delete_object(audio[0])
            return _model(request)
        transcript = next(row for row in request.evidence if row.kind == "asr")
        retired.update([transcript.evidence_id, transcript.derived_from])
        findings = [
            {
                "aspect": "scene",
                "text": "观察到画面切换。",
                "refs": [opening.evidence_id, transcript.evidence_id],
            }
        ]
        if case != "no-independent-visual":
            findings.append(
                {
                    "aspect": "visual_hook",
                    "text": "开头先展示一块红色背景。",
                    "refs": [opening.evidence_id],
                }
            )
        return {"confidence": "high", "conflict": False, "findings": findings}

    monkeypatch.setattr(storage, "put_object", capture)
    batch = content.analyze_reference_works(
        discovery, scope=SCOPE, storage=storage, media_by_work=media, model=model, transcribe=_asr
    )
    item = next(row for row in batch.works if row.id == first)
    action_refs = batch.action_reference_refs([first])
    assert batch.spend.asr_calls == batch.spend.model_calls == 2
    if case == "healthy":
        assert item.work is not None and action_refs
        assert retired & set(item.work.adaptable[0].evidenceRefs)
        return
    assert retired.isdisjoint(row.evidence.evidenceId for row in batch.grants())
    assert retired.isdisjoint(batch.private_asr_parents()) and retired.isdisjoint(
        batch.private_audio_bindings()
    )
    if case == "no-independent-visual":
        assert item.work is None and not action_refs and batch.phase[1] == 1
        assert "REFERENCE_ACTION_BASIS_UNAVAILABLE" in item.missing_reasons
        return
    assert batch.phase[1] == 2 and item.work is not None
    (ref,) = action_refs
    assert ref == item.frames[0].evidence_id and ref in batch.private_frame_bindings()
    assert (
        item.work.hooks[0].evidenceRefs
        == item.work.adaptable[0].evidenceRefs
        == item.work.avoid[0].evidenceRefs
        == [ref]
    )
    (recommended,) = [finding for finding in item.work.findings if finding.kind == "inferred"]
    assert recommended.evidenceRefs == [item.raw.evidence.evidence_id, ref]
    assert "开场画面" in recommended.text


@pytest.mark.pg
def test_r07_m1_publication_action_refs_http_and_private_evidence(
    client,
    route_state,
    diagnosis_principals,
    storage,
    videos,
):
    actor = diagnosis_principals
    actor.set_sub_scope(client, ["account_diagnosis"])
    response = _submit(client, actor.sub_headers, "ad07-reference-proof")
    assert response.status_code == 202, response.text
    task = response.json()
    lease = _acquire(route_state)
    assert lease.actor_id == actor.sub_id and lease.wallet_owner_id == actor.wallet_owner_id
    scope = EvidenceScope(
        task["reportId"], lease.task_id, actor.wallet_owner_id, SCOPE.target_account_id
    )
    with psycopg.connect(route_state) as raw:
        bind_canonical_account(
            BusinessConnection.postgres(raw),
            lease=lease,
            canonical_account_id=scope.target_account_id,
        )
    _mark_stage(route_state, lease, "snapshot")
    with psycopg.connect(route_state) as raw:
        publish_basic_report(
            BusinessConnection.postgres(raw),
            lease=lease,
            report=prepare_report_snapshot(*_report_and_grants(lease, scope.report_id)),
        )
    for stage in ("own_analysis", "benchmark"):
        _mark_stage(route_state, lease, stage)

    profile, mix = _benchmark_profile()
    capture_scope = BenchmarkScope(
        lease.task_id, scope.report_id, lease.actor_id, scope.target_account_id
    )
    with psycopg.connect(route_state) as raw:
        _pool_work(raw, "911011", owner=actor.sub_id)
        _pool_work(raw, "911012", owner=actor.wallet_owner_id)
        pool = discover_benchmarks(
            BusinessConnection.postgres(raw),
            scope=capture_scope,
            profile=profile,
            content_mix=mix,
            external_search_allowed=False,
            now=NOW,
        )
    assert pool.collection.physical_search_requests == 0
    assert {row.canonical_video_id for row in pool.collection.works} == {"911011"}
    assert pool.collection.works[0].source == CaptureSource.PRIVATE_POOL
    pool_result = content.analyze_reference_works(
        pool,
        scope=scope,
        actor_id=lease.actor_id,
        storage=storage,
        media_by_work={},
    )
    assert pool_result.phase == ("skipped", 0, 6)
    assert "REFERENCE_SOURCE_OR_IDENTITY_UNVERIFIED" in pool_result.missing_reasons

    public = _discovery(replace(scope, owner_id=lease.actor_id), count=4)
    private = replace(
        public.collection.works[-1], source=CaptureSource.PRIVATE_POOL, title="乡墅造价私有测试标题"
    )
    collection = replace(public.collection, works=(*public.collection.works[:-1], private))
    discovery = BenchmarkDiscovery(collection, screen_benchmark_candidates(collection))
    sources = _sources(discovery, scope, storage, videos["talking"])
    rebound_work, trigger = [_id(row) for row in collection.works[-2:-4:-1]]
    rebound_media = replace(
        sources[rebound_work],
        authorization_id="pg-grant",
        authorization_version="v1",
        original_version="asset-v1",
    )
    sources[rebound_work] = rebound_media
    old_receipt = content.ReferenceSourceReceipt(
        "pg-old-ai", rebound_media.original, "pg-grant", "asset-v1", "ai", "v1", whole_asset=True
    )
    current_receipt = replace(old_receipt, receipt_id="pg-current-ai")
    source_queries = []
    parent_key = None

    def load_sources(query):
        assert query.actor_id == lease.actor_id and query.original == rebound_media.original
        source_queries.append(query)
        receipt = old_receipt if len(source_queries) == 1 else current_receipt
        return content.ReferenceSourceSnapshot(receipt.receipt_id, "1" * 64, (receipt,))

    def authorize_inputs(request):
        nonlocal parent_key
        if request.original.work_id == rebound_work and request.operation == "visual":
            (parent,) = request.audio_proofs
            parent_key = parent.segment.asset_key
        return True

    def reference_model(request):
        model_result = _model(request)
        opening = next(row for row in request.evidence if "opening" in row.covered_fields)
        if opening.work_id == trigger:
            assert parent_key is not None
            storage.delete_object(parent_key)
        if opening.work_id == rebound_work:
            transcript = next(row for row in request.evidence if row.kind == "asr")
            for finding in model_result["findings"]:
                if finding["aspect"] == "structure":
                    finding["refs"].append(transcript.evidence_id)
            model_result["findings"].extend(
                {"aspect": "scene", "text": text, "refs": [opening.evidence_id]}
                for text in ("这里是 AI 示意，并非实拍。", "这里是 AI 示意，并非实拍")
            )
        return model_result

    batch = content.analyze_reference_works(
        discovery,
        scope=scope,
        actor_id=lease.actor_id,
        storage=storage,
        media_by_work=sources,
        model=reference_model,
        transcribe=_asr,
        formats=_formats(discovery, storage, sources),
        load_source_receipts=load_sources,
        authorize_call=authorize_inputs,
    )
    assert batch.phase == ("succeeded", 3, 6)
    (source_ref,) = batch.private_source_checks()
    assert (
        len(source_queries) == 4 and batch.private_source_bindings()[source_ref] == current_receipt
    )
    rebound_item = next(row for row in batch.works if row.id == rebound_work)
    assert rebound_item.work is not None and not rebound_item.work.structure
    assert rebound_item.work.evidenceRefs.count(source_ref) == 1
    (visual_ref,) = batch.action_reference_refs([rebound_work])
    assert visual_ref == rebound_item.frames[0].evidence_id
    assert rebound_item.work.adaptable[0].evidenceRefs == [visual_ref]
    status, processed, target = batch.phase
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        record_phase(
            conn,
            lease=lease,
            phase="reference_analysis",
            status="running",
            target=target,
            processed=0,
        )
        record_phase(
            conn,
            lease=lease,
            phase="reference_analysis",
            status=status,
            processed=processed,
            checkpoint=batch.provenance_checkpoint(),
        )
        phase, checkpoint = checkpoint_for(conn, lease=lease, phase="reference_analysis")
        assert (phase.status, phase.processed, phase.target) == batch.phase
        assert checkpoint == batch.provenance_checkpoint()
    for stage in ("synthesis", "action_plan"):
        _mark_stage(route_state, lease, stage)

    old, grants = _report_and_grants(lease, scope.report_id, complete=True)
    document = old.model_dump(mode="json")
    fragment = batch.report_fragment()
    document.update(completeness="partial", missingReasons=fragment["missingReasons"])
    document["coverage"].update(fragment["coverage"], benchmarkFound=0)
    document["modules"]["benchmarkAccounts"] = {
        "status": "unavailable",
        "missingReasons": ["本用例只发布参考阶段。"],
    }
    document["modules"]["referenceWorks"] = fragment["referenceWorks"]
    action = document["modules"]["actionCards"]["data"][0]
    refs = batch.action_reference_refs(tuple(sources))
    assert len(refs) == 3
    action["referenceEvidenceRefs"] = refs
    document["evidence"] = [
        row for row in document["evidence"] if row["canonicalAccountId"] == scope.target_account_id
    ] + fragment["evidence"]
    report = validate_report_document(document)
    all_grants = (*grants, *batch.grants())
    private_evidence = next(
        item.raw.evidence for item in batch.works if item.origin == CaptureSource.PRIVATE_POOL
    )
    root = f"{V2}/reports/{scope.report_id}"
    original = client.get(root, headers=actor.sub_headers).json()
    prior = diagnosis_effects(route_state, actor.wallet_owner_id)
    with (
        pytest.raises(ValueError, match="同行报告缺少本任务已提交的可信阶段"),
        psycopg.connect(route_state) as raw,
    ):
        finish_task(
            BusinessConnection.postgres(raw),
            lease=lease,
            status="PARTIAL",
            report=prepare_report_snapshot(report, all_grants),
            error_code="ACCOUNT_DIAGNOSIS_DEEP_ANALYSIS_UNAVAILABLE",
        )
    assert client.get(root, headers=actor.sub_headers).json() == original
    assert original["snapshotVersion"] == 1
    assert diagnosis_effects(route_state, actor.wallet_owner_id) == prior

    # 模块快照只能作为已发布历史种子；真实 v1 发布由共享 Worker 夹具覆盖。
    snapshot_id = str(uuid4())
    with psycopg.connect(route_state) as raw:
        raw.execute(
            "INSERT INTO account_diagnosis_job_reports "
            "(id,source_task_id,version,kind,report_json) VALUES (%s,%s,2,'final',%s)",
            (snapshot_id, lease.task_id, Jsonb(report.model_dump(mode="json"))),
        )
        raw.execute(
            "UPDATE account_diagnosis_jobs SET report_snapshot_id=%s WHERE id=%s",
            (snapshot_id, lease.task_id),
        )
        finished = finish_task(
            BusinessConnection.postgres(raw),
            lease=lease,
            status="PARTIAL",
            error_code="ACCOUNT_DIAGNOSIS_DEEP_ANALYSIS_UNAVAILABLE",
        )
    assert finished.status == "PARTIAL" and finished.billed_credits == 0
    assert diagnosis_effects(route_state, actor.wallet_owner_id).wallet == (100, 0)
    saved = client.get(root, headers=actor.sub_headers)
    assert saved.status_code == 200, saved.text
    assert client.get(root, headers=actor.master_headers).status_code == 404
    payload = saved.json()
    assert payload["snapshotVersion"] == 2
    assert payload["report"]["coverage"]["referenceAnalyzed"] == 3
    assert payload["report"]["modules"]["actionCards"]["data"][0]["referenceEvidenceRefs"] == refs
    assert "乡墅造价私有测试标题" not in saved.text and "authorized/" not in saved.text
    for ref in (
        *refs,
        source_ref,
        private_evidence.evidence_id,
        batch.derived_metrics[0].evidence.evidence_id,
    ):
        url = f"{root}/evidence/{ref}"
        read = client.get(url, headers=actor.sub_headers)
        assert read.status_code == 200, read.text
        assert read.headers["Cache-Control"] == "no-store"
        assert read.json()["evidence"]["evidenceId"] == ref
        assert client.get(url, headers=actor.outsider_headers).status_code == 404
        assert client.get(url, headers=actor.master_headers).status_code == 404
        assert client.get(url).status_code == 401
        assert client.get(f"{url}?snapshotVersion=1", headers=actor.sub_headers).status_code == 404
        assert client.get(f"{url}/png", headers=actor.sub_headers).status_code == 404
    print("旧模块检查点拒绝新写；已有快照元数据可读，同版私有 PNG 不存在")
    audit = os.getenv("AD07_TEST_EVIDENCE_PATH")
    if audit:
        Path(audit).write_text(
            json.dumps(
                {
                    "report": payload["report"],
                    "snapshotVersion": 2,
                    "status": finished.status,
                    "billedCredits": finished.billed_credits,
                    "phase": batch.phase,
                    "verifiedActions": refs,
                    "reboundSourceRef": source_ref,
                    "reselectedVisualRef": visual_ref,
                    "delegatedActorVerified": True,
                    "sameWalletOtherActorDenied": True,
                    "privatePoolWithoutSearch": {"accessibleCount": 1, "usableCount": 0},
                    "provenance": checkpoint,
                    "inputRefs": {
                        item.evidence.evidence_id: item.evidence.input_refs
                        for item in batch.derived_metrics
                    },
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
