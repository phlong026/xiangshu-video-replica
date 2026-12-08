from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from array import array
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Literal

import pytest
from PIL import Image
from pydantic import ValidationError

from app.account_diagnosis_media import probe_video
from app.account_diagnosis_media_analysis import (
    AuthorizedMedia,
    Evidence,
    EvidenceScope,
    MediaProvenance,
    ModelMedia,
    PerformanceObservation,
    analyze_own_works,
    analyze_work,
    gemini_media_model,
    inline_media_asr,
)
from app.account_diagnosis_metric_provenance import OwnPerformanceProvenance
from app.account_diagnosis_profile import (
    ProfileWork,
    Topic,
    WorkFormat,
    WorkObservation,
    WorkSource,
)
from app.account_diagnosis_relative_metrics import RelativeWork, WorkId
from app.analysis import ApilioGemini
from app.asr import AsrConfiguration, AsrSubmissionUncertain, DashScopeFunAsr, TranscriptResult
from app.media_tools import extract_audio
from app.storage import LocalStorageAdapter

NOW = datetime(2026, 12, 8, tzinfo=UTC)
SCOPE = EvidenceScope("fixture-report", "fixture-task", "fixture-owner", "fixture-account")


def _ffmpeg(*args: str) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("需要本机 FFmpeg 和 FFprobe")
    subprocess.run(
        [ffmpeg, "-v", "error", "-nostdin", "-y", *args],
        check=True,
        capture_output=True,
        timeout=20,
    )


@pytest.fixture(scope="module")
def videos(tmp_path_factory: pytest.TempPathFactory) -> dict[str, bytes]:
    directory = tmp_path_factory.mktemp("diagnosis-video")
    subtitle = directory / "cue.srt"
    subtitle.write_text(
        "1\n00:00:00,200 --> 00:00:01,200\n当前画面是蓝色\n\n"
        "2\n00:00:03,200 --> 00:00:04,100\n中段字幕\n",
        encoding="utf-8",
    )
    silent = directory / "silent.mp4"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=c=red:s=128x96:r=10:d=2",
        "-f",
        "lavfi",
        "-i",
        "color=c=green:s=128x96:r=10:d=2",
        "-f",
        "lavfi",
        "-i",
        "color=c=blue:s=128x96:r=10:d=2",
        "-filter_complex",
        "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
        "-map",
        "[v]",
        "-c:v",
        "mpeg4",
        str(silent),
    )
    talking = directory / "talking.mp4"
    _ffmpeg(
        "-i",
        str(silent),
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=16000:duration=6",
        "-i",
        str(subtitle),
        "-map",
        "0:v",
        "-map",
        "1:a",
        "-map",
        "2:s",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-c:s",
        "mov_text",
        str(talking),
    )
    shorter = directory / "short.mp4"
    static = directory / "static.mp4"
    for path, length in ((shorter, "0.4"), (static, "2.0")):
        _ffmpeg("-i", str(silent), "-t", length, "-c", "copy", str(path))
    return {path.stem: path.read_bytes() for path in (silent, talking, shorter, static)}


@pytest.fixture
def storage(tmp_path: Path) -> LocalStorageAdapter:
    return LocalStorageAdapter(root=tmp_path / "storage")


def _id(name: str) -> WorkId:
    return WorkId("douyin", SCOPE.target_account_id, name)


def _observations(work: RelativeWork) -> tuple[PerformanceObservation, ...]:
    interaction = PerformanceObservation(
        Evidence(
            f"fixture:interactions:{work.id.canonical_video_id}",
            SCOPE,
            work.id,
            "performance",
            "public",
            NOW,
            ("likes", "comments", "favorites", "shares"),
        ),
        digg_count=work.digg_count,
        comment_count=work.comment_count,
        collect_count=work.collect_count,
        share_count=work.share_count,
    )
    if work.play_evidence_ref is None:
        return (interaction,)
    return (
        interaction,
        PerformanceObservation(
            Evidence(
                work.play_evidence_ref,
                SCOPE,
                work.id,
                "performance",
                "authorized",
                NOW,
                ("plays", "playDefinition"),
            ),
            play_count=work.play_count,
            play_definition=work.play_definition,
        ),
    )


def _media(
    storage: LocalStorageAdapter,
    name: str,
    content: bytes,
    kind: Literal["video", "image"] = "video",
) -> AuthorizedMedia:
    stored = storage.put_object(
        f"authorized/{name}", content, content_type="video/mp4" if kind == "video" else "image/png"
    )
    return AuthorizedMedia(
        SCOPE, _id(name), stored.uri, hashlib.sha256(content).hexdigest(), NOW, kind
    )


def _profile(name: str, *observations: tuple[WorkFormat, WorkSource]) -> ProfileWork:
    return ProfileWork(
        name,
        NOW - timedelta(days=10),
        (
            WorkObservation("caption", "fixture-caption", caption="造价预算和户型解说"),
            *(
                WorkObservation(source, f"fixture-{form}", format=form)
                for form, source in observations
            ),
        ),
    )


def _model(request: ModelMedia) -> dict[str, object]:
    visual = next(
        (row for row in request.candidates if row.aspect == "scene" and row.kind == "observed"),
        None,
    )
    return {
        "confidence": "high",
        "conflict": False,
        "findings": [visual.model_dump(exclude={"kind"})] if visual else [],
    }


@pytest.mark.parametrize(
    ("form", "source", "route"),
    [
        (WorkFormat.REAL_PERSON_TALKING, "media_provenance", "talking"),
        (WorkFormat.CONSTRUCTION_FOOTAGE, "media_provenance", "visual"),
        (WorkFormat.CASE_SHOWCASE, "visual", "visual"),
        (WorkFormat.FLOOR_PLAN_WALKTHROUGH, "ocr", "keyframe"),
        (WorkFormat.EXPLAINER, "asr", "talking"),
        (WorkFormat.AI_VISUAL, "media_provenance", "visual"),
        (WorkFormat.STORY, "visual", "mixed"),
    ],
)
def test_routes_keep_real_frame_pts_and_subtitle_bound_to_same_work(
    storage: LocalStorageAdapter,
    videos: dict[str, bytes],
    form: WorkFormat,
    source: WorkSource,
    route: str,
) -> None:
    media = _media(storage, route, videos["talking"])
    result = analyze_work(
        media.work_id,
        scope=SCOPE,
        media=media,
        storage=storage,
        model=_model,
        profile=_profile(route, (form, source)),
    )
    assert result.route == route
    assert set(result.topics) == {Topic.BUDGET, Topic.FLOOR_PLAN}
    frames = [row for row in result.evidence if row.kind == "frame"]
    assert [(row.covered_fields[1], row.time_ms) for row in frames] == [
        ("opening", 0),
        ("middle", 2700),
        ("closing", 4800),
    ]
    for index, row in enumerate(frames):
        assert row.asset_key
        data = storage.get_object(row.asset_key)
        assert hashlib.sha256(data).hexdigest() == row.content_sha256
        rgb = Image.open(BytesIO(data)).convert("RGB").getpixel((40, 40))
        assert isinstance(rgb, tuple) and rgb[index] == max(rgb)
    subtitles = [row for row in result.evidence if row.kind == "subtitle"]
    assert [(row.time_ms, row.end_time_ms, row.text) for row in subtitles] == [
        (200, 1200, "当前画面是蓝色"),
        (3200, 4100, "中段字幕"),
    ]
    assert all(
        row.work_id == media.work_id
        and row.original_sha256 == media.sha256
        and row.scope == SCOPE
        and row.original_uri == media.storage_uri
        for row in result.evidence
    )
    assert result.usable


def test_asr_gateway_receives_actual_segmented_audio(
    storage: LocalStorageAdapter,
    videos: dict[str, bytes],
) -> None:
    requests = []

    def asr_http(
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        body: bytes | None,
        timeout_seconds: float,
    ) -> tuple[int, bytes]:
        assert method == "POST" and body is not None
        audio = json.loads(body)["input"]["messages"][0]["content"][0]["input_audio"]["data"]
        assert audio.startswith("data:audio/mp4;base64,")
        requests.append(audio)
        return 200, json.dumps(
            {"output": {"text": "受控转写结果"}, "usage": {"duration": 2}}
        ).encode()

    provider = DashScopeFunAsr(
        AsrConfiguration("https://asr.invalid", "fixture", "async", "flash", 8, 1, 1),
        transport=asr_http,
    )
    media = _media(storage, "segments", videos["talking"])
    result = analyze_work(
        media.work_id,
        scope=SCOPE,
        media=media,
        storage=storage,
        model=_model,
        transcribe=inline_media_asr(provider),
        asr_chunk_ms=2000,
    )
    clips = {row.evidence_id: row for row in result.evidence if row.kind == "audio"}
    chunks = [row for row in result.evidence if row.kind == "asr"]
    assert len(clips) == len(chunks) == len(requests) == 3
    assert [(row.time_ms, row.end_time_ms) for row in chunks] == [
        (0, 2000),
        (2000, 4000),
        (4000, 6000),
    ]
    for row in chunks:
        assert row.derived_from in clips and row.text == "受控转写结果"
        clip = clips[row.derived_from]
        assert clip.asset_key
        assert hashlib.sha256(storage.get_object(clip.asset_key)).hexdigest() == clip.content_sha256


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("short", "OWN_VIDEO_TOO_SHORT"),
        ("static", "OWN_VIDEO_FRAMES_INSUFFICIENT"),
        ("silent", "OWN_AUDIO_MISSING"),
    ],
)
def test_media_gaps_have_real_evidence(
    storage: LocalStorageAdapter,
    videos: dict[str, bytes],
    name: str,
    expected: str,
) -> None:
    media = _media(storage, name, videos[name])
    result = analyze_work(media.work_id, scope=SCOPE, media=media, storage=storage, model=_model)
    assert expected in result.missing_reasons
    assert len([row for row in result.evidence if row.kind == "frame"]) == (
        3 if name == "silent" else 1
    )
    assert not any(row.kind in {"asr", "audio"} for row in result.evidence)


def test_reference_api_uses_real_image_without_fabricating_video_time(
    storage: LocalStorageAdapter,
) -> None:
    picture = BytesIO()
    Image.new("RGB", (80, 90), "white").save(picture, "PNG")
    media = _media(storage, "layout", picture.getvalue(), "image")
    reference = WorkId("douyin", "fixture-peer", "fixture-floor-plan")
    media = replace(media, work_id=reference)
    result = analyze_work(
        reference, scope=SCOPE, media=media, storage=storage, model=_model, visual_only=True
    )
    assert result.route == "keyframe"
    assert result.evidence[0].time_ms is None
    assert result.evidence[0].work_id == reference and result.usable


def test_conflict_review_keeps_method_separate_from_inventory(
    storage: LocalStorageAdapter,
    videos: dict[str, bytes],
) -> None:
    media = _media(storage, "conflict", videos["talking"])
    calls = []

    def model(request: ModelMedia) -> object:
        calls.append((request.review, tuple(row.evidence_id for row in request.evidence)))
        value = _model(request)
        opening = next(row for row in request.evidence if "opening" in row.covered_fields)
        first_subtitle = next(row for row in request.evidence if row.kind == "subtitle")
        pixel = Image.open(BytesIO(request.images[opening.evidence_id])).getpixel((40, 40))
        assert isinstance(pixel, tuple)
        value["conflict"] = pixel[0] > pixel[2] and "蓝色" in (first_subtitle.text or "")
        return value

    result = analyze_work(media.work_id, scope=SCOPE, media=media, storage=storage, model=model)
    assert [review for review, _ in calls] == [False, True]
    assert calls[0][1] == calls[1][1]
    assert result.reviewed and not result.findings
    assert "OWN_MEDIA_CONFLICT" in result.missing_reasons
    assert {row.kind for row in result.evidence} >= {"frame", "subtitle"}


@pytest.mark.parametrize(
    ("outcome", "gap"),
    [
        ("low", "OWN_MEDIA_LOW_CONFIDENCE"),
        ("other_work", "OWN_MEDIA_INVALID_REFERENCE"),
        ("claim", "OWN_MEDIA_UNVERIFIED_CLAIM"),
    ],
)
def test_model_never_defines_evidence_or_promotes_unsupported_claims(
    storage: LocalStorageAdapter,
    videos: dict[str, bytes],
    outcome: str,
    gap: str,
) -> None:
    other = _media(storage, "other", videos["silent"])
    other_result = analyze_work(other.work_id, scope=SCOPE, media=other, storage=storage)
    media = _media(storage, "subject", videos["silent"])

    def model(request: ModelMedia) -> object:
        ref = (
            other_result.evidence[0].evidence_id
            if outcome == "other_work"
            else request.evidence[0].evidence_id
        )
        return {
            "confidence": "low" if outcome == "low" else "high",
            "conflict": False,
            "findings": [
                {
                    "aspect": "scene",
                    "text": "素材包含施工场景。",
                    "refs": [ref],
                    "claim": "real_case" if outcome == "claim" else None,
                }
            ],
        }

    result = analyze_work(media.work_id, scope=SCOPE, media=media, storage=storage, model=model)
    assert gap in result.missing_reasons and not result.findings
    assert all(row.work_id == media.work_id for row in result.evidence)
    assert other_result.evidence[0].evidence_id not in {row.evidence_id for row in result.evidence}


@pytest.mark.parametrize("mismatch", ["work", "account", "scope", "digest"])
def test_authorized_locator_has_to_match_scope_work_and_original_digest(
    storage: LocalStorageAdapter,
    videos: dict[str, bytes],
    mismatch: str,
) -> None:
    media = _media(storage, "binding", videos["silent"])
    changed = {
        "work": replace(media, work_id=_id("other-work")),
        "account": replace(media, work_id=WorkId("douyin", "other-account", "binding")),
        "scope": replace(media, scope=replace(SCOPE, owner_id="other-owner")),
        "digest": replace(media, sha256="0" * 64),
    }[mismatch]
    result = analyze_work(media.work_id, scope=SCOPE, media=changed, storage=storage, model=_model)
    assert not result.evidence and not result.findings
    assert result.missing_reasons[0] in {"OWN_MEDIA_UNAVAILABLE", "OWN_MEDIA_SOURCE_MISMATCH"}


def test_select_own_works_produces_unique_high_low_and_honest_partial_coverage(
    storage: LocalStorageAdapter,
    videos: dict[str, bytes],
) -> None:
    works = [
        RelativeWork(
            _id(f"fixture-{index}"),
            NOW - timedelta(days=10),
            "video",
            digg_count=index * 10,
            comment_count=1,
            collect_count=1,
            share_count=1,
        )
        for index in range(1, 7)
    ]
    with_asset = [row for row in works if row != works[2]]
    media = {
        row.id: _media(storage, row.id.canonical_video_id, videos["silent"]) for row in with_asset
    }
    profiles = {
        row.id: _profile(row.id.canonical_video_id, (WorkFormat.CASE_SHOWCASE, "visual"))
        for row in works
    }
    result = analyze_own_works(
        [*works, works[0]],
        scope=SCOPE,
        as_of=NOW,
        storage=storage,
        media_by_work=media,
        profiles=profiles,
        metric_observations=[record for work in works for record in _observations(work)],
        model=_model,
    )
    assert [item.performance.work.id for item in result.results] == [
        row.id for row in (*works[:2:-1], *works[:3])
    ]
    assert [item.performance.metric_value for item in result.results] == [63, 53, 43, 13, 23, 33]
    assert result.selection.baseline and result.selection.baseline.work_count == 6
    assert result.phase == ("succeeded", 5, 6)
    assert "OWN_SAMPLE_INSUFFICIENT" in result.missing_reasons
    assert result.report_fragment()["coverage"] == {"ownTarget": 6, "ownAnalyzed": 5}
    assert len({row.evidence_id for row in result.trusted_evidence}) == len(result.trusted_evidence)


@pytest.fixture
def playback_samples(
    storage: LocalStorageAdapter,
    videos: dict[str, bytes],
) -> tuple[list[RelativeWork], dict[WorkId, AuthorizedMedia], list[PerformanceObservation]]:
    works = [
        RelativeWork(
            _id(f"playback-{index}"),
            NOW - timedelta(days=10),
            "video",
            digg_count=interactions,
            comment_count=0,
            collect_count=0,
            share_count=0,
            play_count=100 if index < 5 else None,
            play_definition="fixture-v1" if index < 5 else None,
            play_evidence_ref=f"fixture:play:{index}" if index < 5 else None,
        )
        for index, interactions in enumerate((20, 4, 12, 30, 15, 100))
    ]
    media = {
        work.id: _media(storage, work.id.canonical_video_id, videos["talking"]) for work in works
    }
    return works, media, [record for work in works for record in _observations(work)]


def test_playback_metrics_use_original_observations_and_actual_five_work_cohort(
    storage: LocalStorageAdapter,
    playback_samples: tuple[
        list[RelativeWork], dict[WorkId, AuthorizedMedia], list[PerformanceObservation]
    ],
) -> None:
    works, media, observations = playback_samples
    result = analyze_own_works(
        [*works, works[0]],
        scope=SCOPE,
        as_of=NOW,
        storage=storage,
        media_by_work=media,
        metric_observations=observations,
        model=_model,
    )
    assert result.phase == ("succeeded", 4, 6)
    selected = [item.performance.work.id.canonical_video_id for item in result.results]
    assert selected == ["playback-3", "playback-0", "playback-1", "playback-2"]
    baseline = result.selection.baseline
    assert baseline and (baseline.basis.play_definition, baseline.work_count, baseline.median) == (
        "fixture-v1",
        5,
        0.15,
    )
    expected_refs = {
        row.evidence.evidence_id for row in observations if row.evidence.work_id != works[5].id
    }
    assert set(result.baseline_evidence_refs) == expected_refs
    assert {"fixture:play:4", "fixture:interactions:playback-4"} <= expected_refs
    item = result.results[0]
    assert item.metrics["comments"][0] == 0 and item.metrics["comments"][1].source == "public"
    assert item.metrics["plays"][1].evidence_id == "fixture:play:3"
    assert item.metrics["selectionMetric"][0] == 0.3 and item.metrics["relativeIndex"][0] == 2.0
    proof = item.performance_evidence
    assert proof and proof.work_id == works[3].id and set(proof.input_refs) == expected_refs
    assert proof.source == "authorized"
    projected = result.metric_provenance
    assert projected and projected.ruleVersion == "relative-performance-v2"
    assert (projected.unit, projected.playDefinition) == ("ratio", "fixture-v1")
    assert projected.recompute()[0] == 0.15
    assert set(projected.recompute()[1]) == {f"playback-{index}" for index in range(5)}
    assert {entry.evidenceRef for entry in projected.outputs} == {
        row.performance_evidence.evidence_id for row in result.results if row.performance_evidence
    }
    removed = projected.model_dump(mode="json")
    removed["members"] = [
        row for row in removed["members"] if row["canonicalVideoId"] != "playback-4"
    ]
    with pytest.raises(ValidationError, match="基准中位数"):
        OwnPerformanceProvenance.model_validate(removed)
    assert proof.contract_record()["inputRefs"] == result.baseline_evidence_refs
    assert next(
        record
        for record in result.source_observations
        if record.evidence.evidence_id == "fixture:play:4"
    ).contract_record()["observation"] == {
        "values": {"plays": 100},
        "playDefinition": "fixture-v1",
    }
    assert len({row.evidence_id for row in result.trusted_evidence}) == len(result.trusted_evidence)


@pytest.mark.parametrize(
    ("variant", "gap"),
    [
        ("missing_ref", "OWN_PLAY_OBSERVATION_UNAVAILABLE"),
        ("wrong_ref", "OWN_PLAY_OBSERVATION_UNAVAILABLE"),
        ("wrong_task", "OWN_PLAY_OBSERVATION_UNAVAILABLE"),
        ("wrong_report", "OWN_PLAY_OBSERVATION_UNAVAILABLE"),
        ("wrong_owner", "OWN_PLAY_OBSERVATION_UNAVAILABLE"),
        ("wrong_target", "OWN_PLAY_OBSERVATION_UNAVAILABLE"),
        ("wrong_work", "OWN_PLAY_OBSERVATION_UNAVAILABLE"),
        ("wrong_account", "OWN_PLAY_OBSERVATION_UNAVAILABLE"),
        ("wrong_platform", "OWN_PLAY_OBSERVATION_UNAVAILABLE"),
        ("different_clock", "OWN_PLAY_OBSERVATION_UNAVAILABLE"),
        ("unavailable", "OWN_PLAY_OBSERVATION_UNAVAILABLE"),
        ("different_definition", "OWN_PLAY_OBSERVATION_UNAVAILABLE"),
        ("conflicting_observation", "OWN_PLAY_OBSERVATION_UNAVAILABLE"),
        ("missing_interactions", "OWN_INTERACTION_OBSERVATION_UNAVAILABLE"),
        ("unselected_median", "OWN_PLAY_OBSERVATION_UNAVAILABLE"),
    ],
)
def test_untrusted_play_or_incomplete_interactions_fall_back_to_observed_counts(
    storage: LocalStorageAdapter,
    playback_samples: tuple[
        list[RelativeWork], dict[WorkId, AuthorizedMedia], list[PerformanceObservation]
    ],
    variant: str,
    gap: str,
) -> None:
    works, media, observations = playback_samples
    target = next(row for row in observations if row.evidence.evidence_id == "fixture:play:3")
    evidence = target.evidence
    if variant == "missing_ref":
        observations.remove(target)
    elif variant == "wrong_ref":
        works[3] = replace(works[3], play_evidence_ref="fixture:play:2")
    elif variant == "conflicting_observation":
        observations.append(replace(target, play_count=42))
    elif variant == "different_definition":
        observations[observations.index(target)] = replace(target, play_definition="other")
    elif variant == "missing_interactions":
        row = next(
            row
            for row in observations
            if row.evidence.evidence_id == "fixture:interactions:playback-3"
        )
        observations[observations.index(row)] = replace(row, comment_count=None)
    elif variant == "unselected_median":
        observations = [row for row in observations if row.evidence.evidence_id != "fixture:play:4"]
    else:
        changed = {
            "wrong_task": replace(evidence, scope=replace(SCOPE, task_id="other")),
            "wrong_report": replace(evidence, scope=replace(SCOPE, report_id="other")),
            "wrong_owner": replace(evidence, scope=replace(SCOPE, owner_id="other")),
            "wrong_target": replace(evidence, scope=replace(SCOPE, target_account_id="other")),
            "wrong_work": replace(evidence, work_id=works[2].id),
            "wrong_account": replace(
                evidence, work_id=replace(evidence.work_id, canonical_account_id="other")
            ),
            "wrong_platform": replace(
                evidence, work_id=replace(evidence.work_id, platform="wechat")
            ),
            "different_clock": replace(evidence, captured_at=NOW - timedelta(seconds=1)),
            "unavailable": replace(evidence, status="unavailable"),
        }[variant]
        observations[observations.index(target)] = replace(target, evidence=changed)

    result = analyze_own_works(
        works,
        scope=SCOPE,
        as_of=NOW,
        storage=storage,
        media_by_work=media,
        metric_observations=observations,
        model=_model,
    )
    assert result.phase == ("succeeded", 4 if variant == "missing_interactions" else 6, 6)
    assert gap in result.missing_reasons
    assert result.metric_provenance and result.metric_provenance.basis == "public_interactions"
    assert (
        result.metric_provenance.unit == "count" and result.metric_provenance.playDefinition is None
    )
    assert all(
        item.performance_evidence
        and item.performance_evidence.source == "public"
        and "plays" not in item.metrics
        for item in result.results
    )
    assert all(ref.startswith("fixture:interactions:") for ref in result.baseline_evidence_refs)
    if variant == "missing_interactions":
        assert all(item.performance.work.id != works[3].id for item in result.results)


@pytest.mark.parametrize("invalid", [0.0, False, None, 1])
def test_interaction_duplicate_types_and_values_are_checked_before_dedup(
    storage: LocalStorageAdapter,
    playback_samples,
    invalid,
) -> None:
    works, media, observations = playback_samples
    ref = "fixture:interactions:playback-4"
    valid = next(row for row in observations if row.evidence.evidence_id == ref)
    observations.remove(valid)
    other = replace(valid, share_count=invalid)
    projections = []
    for pair in ((other, valid), (valid, other)):
        result = analyze_own_works(
            works,
            scope=SCOPE,
            as_of=NOW,
            storage=storage,
            media_by_work=media,
            metric_observations=[*observations, *pair],
            model=_model,
        )
        assert result.phase == ("succeeded", 4, 6)
        assert "OWN_METRIC_OBSERVATION_CONFLICT" in result.missing_reasons
        assert ref not in result.baseline_evidence_refs
        assert result.metric_provenance and result.metric_provenance.basis == "public_interactions"
        projections.append(result.metric_provenance)
    assert projections[0] == projections[1]


def test_same_valid_zero_observation_is_idempotent_and_no_play_records_falls_back(
    storage: LocalStorageAdapter,
    playback_samples,
) -> None:
    works, media, observations = playback_samples
    public = [row for row in observations if row.evidence.source == "public"]
    projections = []
    for inputs in (public, [*reversed(public), public[0]]):
        result = analyze_own_works(
            works,
            scope=SCOPE,
            as_of=NOW,
            storage=storage,
            media_by_work=media,
            metric_observations=inputs,
            model=_model,
        )
        assert result.phase == ("succeeded", 6, 6)
        assert result.metric_provenance and result.metric_provenance.basis == "public_interactions"
        assert "OWN_METRIC_OBSERVATION_CONFLICT" not in result.missing_reasons
        assert all(member.shares.value == 0 for member in result.metric_provenance.members)
        projections.append(result.metric_provenance)
    assert projections[0] == projections[1]


def test_missing_original_interactions_are_excluded_before_selection(
    storage: LocalStorageAdapter,
    playback_samples: tuple[
        list[RelativeWork], dict[WorkId, AuthorizedMedia], list[PerformanceObservation]
    ],
) -> None:
    works, media, observations = playback_samples
    works[5] = replace(works[5], share_count=None)
    result = analyze_own_works(
        works,
        scope=SCOPE,
        as_of=NOW,
        storage=storage,
        media_by_work=media,
        metric_observations=observations,
        model=_model,
    )
    assert result.phase == ("succeeded", 4, 6)
    assert "OWN_INTERACTION_OBSERVATION_UNAVAILABLE" in result.missing_reasons
    assert any(
        issue.id == works[5].id and issue.reason == "missing_interactions"
        for issue in result.selection.issues
    )


def test_multimodal_gateway_payload_and_request_count(
    storage: LocalStorageAdapter,
    videos: dict[str, bytes],
) -> None:
    class GatewayTransport:
        calls = 0

        def post(
            self, url: str, *, headers: dict[str, str], body: bytes
        ) -> tuple[bytes, dict[str, str]]:
            self.calls += 1
            payload = json.loads(body)
            content = payload["messages"][0]["content"]
            first = json.loads(content[1]["text"])
            assert "canonicalVideoId" not in first
            assert content[2]["image_url"]["url"].startswith("data:image/png;base64,")
            choice = next(
                row
                for row in json.loads(content[-1]["text"])["candidates"]
                if row["text"] == "开场有一张彩色画面。"
            )
            assert choice["refs"] == [first["ref"]]
            reply = {
                "confidence": "high",
                "conflict": False,
                "findings": [choice],
            }
            return json.dumps(
                {"choices": [{"message": {"content": json.dumps(reply)}}]}
            ).encode(), {}

    transport = GatewayTransport()
    provider = ApilioGemini(api_key="fixture", transport=transport, fallback_models=())
    media = _media(storage, "gateway", videos["silent"])
    result = analyze_work(
        media.work_id,
        scope=SCOPE,
        media=media,
        storage=storage,
        model=gemini_media_model(provider),
        visual_only=True,
    )
    assert transport.calls == 1 and result.usable


def test_uncertain_asr_retains_source_clip_and_does_not_replay(
    storage: LocalStorageAdapter,
    videos: dict[str, bytes],
) -> None:
    requests = 0

    def transcribe(audio: bytes, seconds: float) -> TranscriptResult:
        nonlocal requests
        requests += 1
        assert audio and seconds > 0
        raise AsrSubmissionUncertain("测试请求结果未知")

    media = _media(storage, "uncertain", videos["talking"])
    profile = _profile(
        "uncertain",
        (WorkFormat.REAL_PERSON_TALKING, "media_provenance"),
        (WorkFormat.CONSTRUCTION_FOOTAGE, "media_provenance"),
    )
    result = analyze_work(
        media.work_id,
        scope=SCOPE,
        media=media,
        storage=storage,
        profile=profile,
        model=_model,
        transcribe=transcribe,
        asr_chunk_ms=2000,
    )
    assert result.route == "mixed" and result.usable
    assert requests == 1 and "OWN_ASR_UNAVAILABLE" in result.missing_reasons
    assert len([row for row in result.evidence if row.kind == "audio"]) == 1
    assert not any(row.kind == "asr" for row in result.evidence)


def test_original_cover_is_independent_and_cannot_be_replaced_by_opening_frame(
    storage: LocalStorageAdapter,
    videos: dict[str, bytes],
) -> None:
    media = replace(_media(storage, "cover", videos["silent"]), public_title="案例预告")
    picture = BytesIO()
    Image.new("RGB", (80, 90), "black").save(picture, "PNG")
    cover = replace(
        _media(storage, "cover-image", picture.getvalue(), "image"), work_id=media.work_id
    )

    def model(request: ModelMedia) -> object:
        return {
            "confidence": "medium",
            "conflict": False,
            "findings": [
                {"aspect": "title", "text": '标题文字："案例预告"', "refs": [row.evidence_id]}
                for row in request.evidence
                if row.kind == "title"
            ]
            + [
                {"aspect": "cover", "text": "封面使用深色背景。", "refs": [row.evidence_id]}
                for row in request.evidence
                if row.kind == "cover" or "opening" in row.covered_fields
            ],
        }

    result = analyze_work(
        media.work_id,
        scope=SCOPE,
        media=media,
        storage=storage,
        model=model,
        cover=cover,
    )
    assert {finding.aspect for finding in result.findings} == {"cover", "title"}
    assert "OWN_MEDIA_INVALID_REFERENCE" in result.missing_reasons
    original_cover = next(row for row in result.evidence if row.kind == "cover")
    assert original_cover.time_ms is None and original_cover.original_sha256 == cover.sha256
    assert next(row for row in result.evidence if row.kind == "title").source == "public"


def test_empty_selection_reports_skipped_stage_without_inventing_media(
    storage: LocalStorageAdapter,
) -> None:
    result = analyze_own_works(
        [],
        scope=SCOPE,
        as_of=NOW,
        storage=storage,
        media_by_work={},
    )
    assert result.phase == ("skipped", 0, 6)
    assert result.report_fragment()["analysisStage"] is None
    assert "OWN_SELECTION_NO_COMPARABLE_WORKS" in result.missing_reasons
    assert not result.trusted_evidence


def test_recent_limit_applies_to_unique_works_before_selection(
    storage: LocalStorageAdapter,
) -> None:
    works = [
        RelativeWork(
            _id(str(index)),
            NOW - timedelta(days=5, minutes=index),
            "video",
            digg_count=index,
            comment_count=1,
            collect_count=1,
            share_count=1,
        )
        for index in range(103)
    ]
    future = replace(works[0], id=_id("future"), published_at=NOW + timedelta(days=1))
    result = analyze_own_works(
        [*works, works[0], future],
        scope=SCOPE,
        as_of=NOW,
        storage=storage,
        media_by_work={},
        metric_observations=[record for work in works for record in _observations(work)],
    )
    assert result.excluded_over_limit == 4
    assert result.selection.recent_work_ids == tuple(row.id for row in works[:100])
    assert len(result.results) == 6 and result.phase == ("failed", 0, 6)


@pytest.mark.parametrize("recovers", [True, False])
def test_unknown_mixed_confidence_is_reviewed_once(
    storage: LocalStorageAdapter,
    videos: dict[str, bytes],
    recovers: bool,
) -> None:
    media = _media(storage, "unknown", videos["silent"])
    calls = []

    def model(request: ModelMedia) -> object:
        calls.append(request.review)
        return {**_model(request), "confidence": "high" if request.review and recovers else "low"}

    result = analyze_work(media.work_id, scope=SCOPE, media=media, storage=storage, model=model)
    assert calls == [False, True] and result.reviewed and result.usable == recovers
    assert ("OWN_MEDIA_LOW_CONFIDENCE" in result.missing_reasons) is not recovers


@pytest.mark.parametrize("claim", [None, "real_case"])
@pytest.mark.parametrize(
    "text",
    [
        "这是真实竣工案例，并非效果图或 AI 示意。",
        "这套住宅已经交付业主入住，画面为现场摄录。",
        "视频记录了业主入住后的现场，这套房不是电脑渲染的。",
        "建好后家人搬进来才录下这一段，镜头对着的就是那栋楼。",
        "画面左侧出现红色色块。那是业主住进去后的样子。",
    ],
)
def test_media_observations_do_not_accept_untethered_wording(
    storage: LocalStorageAdapter,
    videos: dict[str, bytes],
    claim: Literal["real_case"] | None,
    text: str,
) -> None:
    media = replace(_media(storage, "case", videos["silent"]), provenance="ai")

    def model(request: ModelMedia) -> object:
        frame = next(row for row in request.evidence if row.kind == "frame")
        return {
            "confidence": "high",
            "conflict": False,
            "findings": [
                {"aspect": "scene", "text": text, "refs": [frame.evidence_id], "claim": claim}
            ],
        }

    result = analyze_work(
        media.work_id,
        scope=SCOPE,
        media=media,
        storage=storage,
        model=model,
    )
    assert not result.findings
    assert "OWN_MEDIA_UNVERIFIED_CLAIM" in result.missing_reasons
    assert any(
        row.kind == "provenance" and row.original_sha256 == media.sha256 for row in result.evidence
    )


def _submitted(*rows: dict[str, object]) -> dict[str, object]:
    return {"confidence": "high", "conflict": False, "findings": list(rows)}


@pytest.mark.parametrize("provenance", ["ai", "unknown", "real_footage"])
def test_provenance_note_and_visible_observation_require_their_own_support(
    storage: LocalStorageAdapter,
    videos: dict[str, bytes],
    provenance: MediaProvenance,
) -> None:
    media = replace(_media(storage, "case", videos["silent"]), provenance=provenance)
    source_note = "这里是 AI 示意，并非实拍。"

    def model(request: ModelMedia) -> object:
        frame = next(row for row in request.evidence if "opening" in row.covered_fields)
        source_ref = next(
            (row.evidence_id for row in request.evidence if row.kind == "provenance"), None
        )
        refs = [frame.evidence_id, source_ref] if source_ref else [frame.evidence_id]
        return _submitted(
            {"aspect": "scene", "text": source_note, "refs": refs},
            {"aspect": "scene", "text": "开场画面左侧出现红色色块。", "refs": [frame.evidence_id]},
            {"aspect": "scene", "text": "电脑模拟的房子，镜头一次都没有去现场。", "refs": refs},
            {"aspect": "scene", "text": "开场画面右侧出现绿色色块。", "refs": [frame.evidence_id]},
        )

    result = analyze_work(media.work_id, scope=SCOPE, media=media, storage=storage, model=model)
    assert [row.kind for row in result.findings] == (
        ["confirmed", "observed"] if provenance == "ai" else ["observed"]
    )
    assert result.findings[-1].text == "开场画面左侧出现红色色块。"
    assert "OWN_MEDIA_UNVERIFIED_CLAIM" in result.missing_reasons
    if provenance == "ai":
        note = result.findings[0]
        assert note.text == source_note
        cited = {row.kind: row for row in result.evidence if row.evidence_id in note.refs}
        assert set(cited) == {"frame", "provenance"}
        assert cited["frame"].time_ms == 0
        assert cited["frame"].original_sha256 == cited["provenance"].original_sha256 == media.sha256
        assert cited["provenance"].covered_fields == ("mediaProvenance", "ai")


def _fact(
    storage: LocalStorageAdapter,
    media: AuthorizedMedia,
    fact: str,
    *,
    confirmed: bool = True,
    code: str | None = None,
) -> Evidence:
    ref = code or f"fixture-record:{media.work_id.canonical_video_id}:{fact}:{confirmed}"
    document = {
        "source": "independent_project_record",
        "scope": asdict(media.scope),
        "work": asdict(media.work_id),
        "recordRef": ref,
        "originalSha256": media.sha256,
        "capturedAt": NOW.isoformat(),
        "fact": fact,
        "confirmed": confirmed,
    }
    stored = storage.put_object(
        f"authorized/records/{media.work_id.canonical_video_id}/{hashlib.sha256(ref.encode()).hexdigest()}.json",
        json.dumps(document).encode(),
        content_type="application/json",
    )
    return Evidence(
        ref,
        media.scope,
        media.work_id,
        "media_fact",
        "authorized",
        NOW,
        (fact,),
        original_sha256=media.sha256,
        content_sha256=stored.sha256,
        original_uri=stored.uri,
        fact_confirmed=confirmed,
    )


@pytest.mark.parametrize("fact", ["completion", "handover", "occupancy", "on_site_recording"])
def test_real_history_uses_exact_independent_record_not_other_facts(
    storage: LocalStorageAdapter, videos: dict[str, bytes], fact: str
) -> None:
    media = replace(
        _media(storage, "record", videos["silent"]), provenance="verified_completed_case"
    )
    record = _fact(storage, media, fact)

    def model(request: ModelMedia) -> object:
        completion_candidates = [
            row.model_dump(exclude={"kind"})
            for row in request.candidates
            if row.claim == "real_case"
        ]
        first_frame = next(row for row in request.evidence if row.kind == "frame")
        verified = next(row for row in request.evidence if row.kind == "media_fact")
        return _submitted(
            *completion_candidates,
            {
                "text": "交房手续办完后全家住了半年，这是当时在工地录的。",
                "aspect": "scene",
                "refs": [first_frame.evidence_id, verified.evidence_id],
                "claim": "real_case",
            },
        )

    result = analyze_work(
        media.work_id,
        scope=SCOPE,
        media=replace(media, supporting_evidence=(record,)),
        storage=storage,
        model=model,
    )
    assert len(result.findings) == 1
    actual = result.findings[0]
    projected = next(row for row in result.evidence if row.kind == "media_fact")
    assert actual.kind == "confirmed" and projected.evidence_id in actual.refs
    assert projected.source_record_ref == record.evidence_id
    assert (
        actual.text
        == {
            "completion": "独立记录证实素材对应的项目已竣工。",
            "handover": "独立记录证实素材对应的项目已交付。",
            "occupancy": "独立记录证实素材对应的住户已入住。",
            "on_site_recording": "独立记录证实这段素材为项目现场摄录。",
        }[fact]
    )
    assert "OWN_MEDIA_UNVERIFIED_CLAIM" in result.missing_reasons


@pytest.mark.parametrize(
    "variant",
    [
        "unbound",
        "wrong_scope",
        "wrong_work",
        "wrong_sha",
        "contradictory",
        "same_ref",
        "source_conflict",
        "no_receipt",
        "wrong_receipt",
        "bad_receipt_hash",
        "derived",
        "indirect",
        "cycle",
        "unknown_parent",
    ],
)
def test_historical_records_cannot_cross_sources_or_hide_a_conflict(
    storage: LocalStorageAdapter, videos: dict[str, bytes], variant: str
) -> None:
    media = replace(_media(storage, "real", videos["silent"]), provenance="real_footage")
    record = _fact(storage, media, "occupancy")
    other = _fact(storage, replace(media, work_id=_id("different")), "occupancy")
    intermediate = _fact(storage, media, "occupancy", code="second-record")
    records = {
        "unbound": (),
        "wrong_scope": (replace(record, scope=replace(SCOPE, report_id="different")),),
        "wrong_work": (replace(record, work_id=_id("different")),),
        "wrong_sha": (replace(record, original_sha256="0" * 64),),
        "contradictory": (record, _fact(storage, media, "occupancy", confirmed=False)),
        "same_ref": (
            record,
            replace(record, fact_confirmed=False),
            intermediate,
        ),
        "source_conflict": (record,),
        "no_receipt": (replace(record, original_uri=None),),
        "wrong_receipt": (
            replace(record, original_uri=other.original_uri, content_sha256=other.content_sha256),
        ),
        "bad_receipt_hash": (replace(record, content_sha256="0" * 64),),
        "derived": (replace(record, derived_from="media:utterance"),),
        "indirect": (
            replace(record, derived_from=intermediate.evidence_id),
            replace(intermediate, derived_from="media:utterance"),
        ),
        "cycle": (
            replace(record, derived_from=intermediate.evidence_id),
            replace(intermediate, derived_from=record.evidence_id),
        ),
        "unknown_parent": (replace(record, input_refs=("unissued-record",)),),
    }[variant]

    def model(request: ModelMedia) -> object:
        frame = next(row for row in request.evidence if row.kind == "frame")
        return _submitted(
            *[row.model_dump(exclude={"kind"}) for row in request.candidates if row.claim],
            {
                "text": "独立记录证实素材对应的住户已入住。",
                "aspect": "scene",
                "refs": [frame.evidence_id],
            },
        )

    result = analyze_work(
        media.work_id,
        scope=SCOPE,
        media=replace(media, supporting_evidence=records),
        storage=storage,
        model=model,
        profile=_profile("real", (WorkFormat.AI_VISUAL, "media_provenance"))
        if variant == "source_conflict"
        else None,
    )
    assert not result.findings
    assert "OWN_MEDIA_UNVERIFIED_CLAIM" in result.missing_reasons
    if variant in {"contradictory", "same_ref"}:
        assert "OWN_MEDIA_SUPPORT_CONFLICT" in result.missing_reasons
    if variant == "source_conflict":
        assert "OWN_MEDIA_PROVENANCE_CONFLICT" in result.missing_reasons
        assert next(row for row in result.evidence if row.kind == "provenance").status == "partial"


def test_own_report_retains_asr_attribution_without_publishing_it_as_observed(
    storage: LocalStorageAdapter,
    playback_samples: tuple[
        list[RelativeWork], dict[WorkId, AuthorizedMedia], list[PerformanceObservation]
    ],
) -> None:
    works, media, observations = playback_samples
    subject = works[0].id
    real_media = replace(media[subject], provenance="real_footage")
    media = {
        **media,
        subject: replace(
            real_media, supporting_evidence=(_fact(storage, real_media, "completion"),)
        ),
    }
    speaker = "这套住宅已经交付业主入住，画面为现场摄录。"

    def model(request: ModelMedia) -> object:
        verified = [
            candidate
            for candidate in request.candidates
            if candidate.claim == "real_case" or candidate.kind == "unknown"
        ]
        voice = next(row for row in request.evidence if row.kind == "asr")
        frame = next(row for row in request.evidence if row.kind == "frame")
        return _submitted(
            *[row.model_dump(exclude={"kind"}) for row in verified],
            {"aspect": "oral_hook", "text": speaker, "refs": [voice.evidence_id]},
            {
                "aspect": "oral_hook",
                "text": speaker,
                "refs": [voice.evidence_id],
                "claim": "real_case",
            },
            {"aspect": "scene", "text": "观察素材的开场构图。", "refs": [frame.evidence_id]},
        )

    stage = analyze_own_works(
        works,
        scope=SCOPE,
        as_of=NOW,
        storage=storage,
        media_by_work=media,
        metric_observations=observations,
        model=model,
        transcribe=lambda _audio, duration: TranscriptResult(speaker, duration, "zh"),
    )
    report = stage.report_fragment()
    comparison = report["ownComparison"]["data"]
    assert report["coverage"] == {"ownAnalyzed": 4, "ownTarget": 6}
    assert {"OWN_MEDIA_UNVERIFIED_CLAIM", "OWN_MEDIA_CLAIM_REQUIRES_VERIFICATION"} <= set(
        report["missingReasons"]
    )
    report_evidence = {row["evidenceId"]: row for row in report["evidence"]}
    for work in [*comparison["high"], *comparison["low"]]:
        findings = work["findings"]
        assert all(row["text"] != speaker for row in findings)
        quoted = [row for row in findings if row["text"].startswith("口播声称（内容待核）")]
        assert quoted and all(row["kind"] == "unknown" and speaker in row["text"] for row in quoted)
        for row in quoted:
            assert [report_evidence[ref]["coveredFields"] for ref in row["evidenceRefs"]] == [
                ("transcript",),
                ("audio",),
            ]
        confirmed = [row for row in findings if row["kind"] == "confirmed"]
        if work["canonicalVideoId"] == subject.canonical_video_id:
            assert [row["text"] for row in confirmed] == ["独立记录证实素材对应的项目已竣工。"]
        else:
            assert not confirmed


def test_only_quoted_work_stays_out_of_media_coverage(
    storage: LocalStorageAdapter,
    playback_samples: tuple[
        list[RelativeWork], dict[WorkId, AuthorizedMedia], list[PerformanceObservation]
    ],
) -> None:
    works, assets, observations = playback_samples
    quoted_work = works[0].id
    speaker = "口播声称已实际竣工。"

    def model(request: ModelMedia) -> object:
        if request.evidence[0].work_id == quoted_work:
            return _submitted(
                *[
                    finding.model_dump(exclude={"kind"})
                    for finding in request.candidates
                    if finding.kind == "unknown"
                ]
            )
        return _model(request)

    stage = analyze_own_works(
        works,
        scope=SCOPE,
        as_of=NOW,
        storage=storage,
        media_by_work=assets,
        metric_observations=observations,
        model=model,
        transcribe=lambda _audio, duration: TranscriptResult(speaker, duration, "zh"),
    )
    fragment = stage.report_fragment()
    assert stage.phase == ("succeeded", 3, 6)
    assert fragment["coverage"] == {"ownTarget": 6, "ownAnalyzed": 3}
    assert isinstance(fragment["findings"], list) and fragment["findings"]
    evidence = {row["evidenceId"]: row for row in fragment["evidence"]}
    for quote in fragment["findings"]:
        assert quote["kind"] == "unknown" and speaker in quote["text"]
        refs = [evidence[ref] for ref in quote["evidenceRefs"]]
        assert [row["coveredFields"] for row in refs] == [("transcript",), ("audio",)]
        assert {row["canonicalVideoId"] for row in refs} == {quoted_work.canonical_video_id}


def test_same_fact_source_number_in_two_works_keeps_both_scoped_refs(
    storage: LocalStorageAdapter,
    playback_samples: tuple[
        list[RelativeWork], dict[WorkId, AuthorizedMedia], list[PerformanceObservation]
    ],
) -> None:
    works, assets, observations = playback_samples
    subjects = {works[0].id, works[2].id}
    for identity in subjects:
        asset = replace(assets[identity], provenance="real_footage")
        record = _fact(storage, asset, "completion", code="same-independent-reference")
        assets[identity] = replace(asset, supporting_evidence=(record, record))

    def model(request: ModelMedia) -> object:
        base = _model(request)
        return {
            **base,
            "findings": [
                row.model_dump(exclude={"kind"})
                for row in request.candidates
                if row.claim == "real_case" or (row.kind == "observed" and row.aspect == "scene")
            ],
        }

    stage = analyze_own_works(
        list(reversed(works)),
        scope=SCOPE,
        as_of=NOW,
        storage=storage,
        media_by_work=assets,
        metric_observations=observations,
        model=model,
    )
    evidence = {row.evidence_id: row for row in stage.trusted_evidence}
    assert len(evidence) == len(stage.trusted_evidence)
    for item in stage.results:
        result = item.analysis
        confirmed = [finding for finding in result.findings if finding.kind == "confirmed"]
        if result.work_id in subjects:
            (claim,) = confirmed
            assert {evidence[ref].work_id for ref in claim.refs} == {result.work_id}
            (record,) = [evidence[ref] for ref in claim.refs if evidence[ref].kind == "media_fact"]
            assert record.source_record_ref == "same-independent-reference"
        else:
            assert not confirmed


def test_default_second_audio_track_never_changes_diagnosis_time_axis(
    storage: LocalStorageAdapter,
    videos: dict[str, bytes],
    tmp_path: Path,
) -> None:
    source = tmp_path / "input.mp4"
    source.write_bytes(videos["silent"])
    multi = tmp_path / "multi.mp4"
    _ffmpeg(
        "-i",
        str(source),
        "-itsoffset",
        "3",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=350:duration=2",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=900:duration=6",
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-map",
        "2:a:0",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-disposition:a:0",
        "0",
        "-disposition:a:1",
        "default",
        str(multi),
    )
    tracks = probe_video(multi)
    freq = []

    def frequency(clip: Path) -> int:
        pcm = subprocess.check_output(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(clip),
                "-map",
                "0:a:0",
                "-ac",
                "1",
                "-ar",
                "8000",
                "-f",
                "s16le",
                "-",
            ],
            timeout=10,
        )
        samples = array("h", pcm)[4000:8000]
        return 2 * sum(a <= 0 < b for a, b in zip(samples, samples[1:]))

    def transcribe(data: bytes, seconds: float) -> TranscriptResult:
        clip = tmp_path / "diagnosis.m4a"
        clip.write_bytes(data)
        freq.append(frequency(clip))
        return TranscriptResult("受控抽音样本", seconds, "zh")

    media = _media(storage, "multi", multi.read_bytes())
    result = analyze_work(
        media.work_id,
        scope=SCOPE,
        media=media,
        storage=storage,
        model=_model,
        transcribe=transcribe,
    )
    assert freq and abs(freq[0] - 350) <= 10
    audio = next(row for row in result.evidence if row.kind == "audio")
    asr = next(row for row in result.evidence if row.kind == "asr")
    assert audio.stream_index == asr.stream_index == tracks.audio_stream_index == 1
    assert (audio.time_ms, audio.end_time_ms) == tracks.audio_range_ms
    assert audio.time_ms and 2900 <= audio.time_ms <= 3000
    assert asr.derived_from == audio.evidence_id and asr.original_sha256 == media.sha256
    default = tmp_path / "default.m4a"
    extract_audio("ffmpeg", multi, default)
    assert abs(frequency(default) - 900) <= 10


@pytest.mark.parametrize("exhausted", [False, True])
def test_detected_transient_panel_is_sampled_or_reports_budget_gap(
    storage: LocalStorageAdapter,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exhausted: bool,
) -> None:
    import app.account_diagnosis_media as media_tools

    path = tmp_path / "panel.mp4"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=c=red:s=128x96:r=10:d=6",
        "-vf",
        "drawbox=color=white:t=fill:enable='gte(t,1.2)*lt(t,1.8)'",
        "-c:v",
        "mpeg4",
        str(path),
    )
    if exhausted:
        monkeypatch.setattr(media_tools, "MAX_EXTRA_KEYFRAMES", 0)
    media = _media(storage, "panel", path.read_bytes())
    seen = []

    def model(request: ModelMedia) -> object:
        for row in request.evidence:
            if row.kind == "frame" and row.time_ms is not None:
                seen.append(row)
        return _model(request)

    result = analyze_work(
        media.work_id,
        scope=SCOPE,
        media=media,
        storage=storage,
        model=model,
        profile=_profile("panel", (WorkFormat.FLOOR_PLAN_WALKTHROUGH, "ocr")),
    )
    assert any(row.kind == "scene_cut" and row.time_ms == 1200 for row in result.evidence)
    panels = [row for row in seen if 1200 <= row.time_ms < 1800]
    assert bool(panels) is not exhausted
    assert ("OWN_KEYFRAME_SEGMENTS_UNCOVERED" in result.missing_reasons) is exhausted
    if panels:
        panel = panels[0]
        assert panel.work_id == media.work_id and panel.original_sha256 == media.sha256
        assert panel.asset_key
        image = storage.get_object(panel.asset_key)
        pixel = Image.open(BytesIO(image)).convert("RGB").getpixel((1, 1))
        assert isinstance(pixel, tuple) and min(pixel) > 240
