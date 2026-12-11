from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from statistics import median

import pytest
from pydantic import ValidationError
from test_account_diagnosis_scoring import _snapshot, _video

from app.account_diagnosis_contract import (
    DiagnosisEvidence,
    DiagnosisEvidenceGrant,
    DiagnosisFinding,
    DiagnosisReportDocumentV2,
    DiagnosisReportV2,
    build_basic_report,
    prepare_report_snapshot,
    serialize_report_snapshot,
    validate_report_document,
)
from app.account_diagnosis_scoring import diagnose, report_to_dict


def _evidence() -> DiagnosisEvidence:
    return DiagnosisEvidence.model_validate(
        {
            "evidenceId": "frame-a",
            "platform": "douyin",
            "canonicalAccountId": "example-account",
            "canonicalVideoId": "example-video",
            "source": "media",
            "capturedAt": "2026-12-08T00:00:00Z",
            "timeMs": 0,
        }
    )


def test_v2_round_trip_keeps_data_level_separate_from_completeness() -> None:
    report = DiagnosisReportV2(
        dataLevel="L2",
        completeness="partial",
        missingReasons=["BENCHMARK_UNAVAILABLE"],
        findings=[DiagnosisFinding(text="首帧有标题", kind="observed", evidenceRefs=["frame-a"])],
        evidence=[_evidence()],
    )
    reloaded = DiagnosisReportV2.model_validate_json(report.model_dump_json())
    assert reloaded == report
    assert reloaded.schemaVersion == 2
    assert reloaded.evidence[0].timeMs == 0


def test_v2_rejects_unbound_or_ambiguous_facts() -> None:
    with pytest.raises(ValidationError, match="事实观察必须提供证据"):
        DiagnosisFinding(text="事实", kind="observed")
    finding = DiagnosisFinding(text="事实", kind="observed", evidenceRefs=["frame-b"])
    with pytest.raises(ValidationError, match="只能引用本报告"):
        DiagnosisReportV2(
            dataLevel="L1", completeness="complete", findings=[finding], evidence=[_evidence()]
        )
    with pytest.raises(ValidationError, match="证据编号不能重复"):
        DiagnosisReportV2(
            dataLevel="L1", completeness="complete", evidence=[_evidence(), _evidence()]
        )


def test_frame_text_uses_existing_media_timing_and_references() -> None:
    frame = _evidence().model_copy(update={"timeMs": 1200, "coveredFields": ("frame",)})
    text = frame.model_copy(update={"evidenceId": "text-a", "coveredFields": ("frameText",)})
    report = DiagnosisReportV2(
        dataLevel="L1",
        completeness="partial",
        missingReasons=["OWN_SAMPLE_INSUFFICIENT"],
        findings=[
            DiagnosisFinding(
                text='画面文字："ROOM A7"', kind="observed", evidenceRefs=["frame-a", "text-a"]
            )
        ],
        evidence=[frame, text],
    )
    loaded = DiagnosisReportV2.model_validate_json(report.model_dump_json())
    assert loaded.findings[0].evidenceRefs == [frame.evidenceId, text.evidenceId]
    assert {(row.source, row.canonicalVideoId, row.timeMs) for row in loaded.evidence} == {
        ("media", "example-video", 1200)
    }
    with pytest.raises(ValidationError, match="时间戳必须归属"):
        DiagnosisEvidence.model_validate({**text.model_dump(), "source": "authorized"})


@pytest.mark.parametrize(
    "patch",
    [{"timeMs": -1}, {"timeMs": "0"}, {"canonicalVideoId": None}, {"source": "public"}],
)
def test_v2_rejects_invalid_frame_metadata(patch: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        DiagnosisEvidence.model_validate({**_evidence().model_dump(), **patch})


def test_v2_requires_missing_reason_for_partial_report() -> None:
    with pytest.raises(ValidationError, match="须说明缺项"):
        DiagnosisReportV2(dataLevel="L1", completeness="basic_only")


@pytest.mark.parametrize(
    "case",
    ["evidence_id_and_ref", "account_id", "frame_video_id", "finding_text", "missing_reason"],
)
def test_v2_json_rejects_whitespace_at_each_evidence_field(case: str) -> None:
    evidence = _evidence().model_dump(mode="json")
    finding = {"text": "有首帧标题", "kind": "observed", "evidenceRefs": ["frame-a"]}
    document = {
        "schemaVersion": 2,
        "dataLevel": "L1",
        "completeness": "partial",
        "missingReasons": ["BENCHMARK_UNAVAILABLE"],
        "evidence": [evidence],
        "findings": [finding],
    }
    assert DiagnosisReportV2.model_validate_json(json.dumps(document)).evidence[0].timeMs == 0
    if case == "evidence_id_and_ref":
        evidence["evidenceId"] = " "
        finding["evidenceRefs"] = [" "]
    elif case == "account_id":
        evidence["canonicalAccountId"] = " \t"
    elif case == "frame_video_id":
        evidence["canonicalVideoId"] = " "
    elif case == "finding_text":
        finding["text"] = " "
    elif case == "missing_reason":
        document["missingReasons"] = [" "]
    with pytest.raises(ValidationError):
        DiagnosisReportV2.model_validate_json(json.dumps(document))


@pytest.fixture
def basic_document() -> DiagnosisReportDocumentV2:
    return build_basic_report(
        _snapshot(),
        canonical_account_id="example-account",
        config_version="test-v2",
        evidence=[_evidence()],
    )


@pytest.fixture
def own_media_publication():
    snapshot = _snapshot(videos=tuple(_video(i, 10 * i, days_ago=5) for i in (1, 2)))
    raw = build_basic_report(
        snapshot, canonical_account_id="example-account", config_version="test-v2", evidence=[]
    ).model_dump(mode="json")
    raw.update(completeness="partial", analysisStage="own_analysis")
    raw["coverage"]["ownAnalyzed"] = 1
    captured = raw["account"]["collectedAt"]

    def evidence(ref, work, fields, start, end=None):
        return {
            "evidenceId": ref,
            "platform": "douyin",
            "canonicalAccountId": "example-account",
            "canonicalVideoId": work,
            "source": "media",
            "capturedAt": captured,
            "timeMs": start,
            "endTimeMs": end,
            "coveredFields": fields,
        }

    frame = evidence("frame-2", "video-2", ["frame"], 1200)
    text = evidence("ocr-2", "video-2", ["frameText"], 1200)
    observation = {
        "text": '画面文字："ROOM A7"',
        "kind": "observed",
        "confidence": "medium",
        "evidenceRefs": ["frame-2", "ocr-2"],
    }
    speech = []
    for number, placement in ((1, "top"), (2, "work")):
        transcript = evidence(f"asr-{number}", f"video-{number}", ["transcript"], 0, 2600)
        audio = evidence(f"audio-{number}", f"video-{number}", ["audio"], 0, 2600)
        speech.append(
            {
                "placement": placement,
                "originalSha256": str(number) * 64,
                "transcript": transcript,
                "audio": audio,
                "finding": {
                    "text": '口播声称（内容待核）："住户已经搬入。"',
                    "kind": "unknown",
                    "confidence": "low",
                    "evidenceRefs": [f"asr-{number}", f"audio-{number}"],
                },
            }
        )
    raw["findings"] = [speech[0]["finding"].copy()]
    raw["modules"]["ownComparison"] = {
        "status": "partial",
        "missingReasons": ["OWN_SAMPLE_INSUFFICIENT"],
        "data": {
            "high": [
                {
                    "canonicalAccountId": "example-account",
                    "canonicalVideoId": "video-2",
                    "evidenceRefs": ["frame-2", "ocr-2"],
                    "findings": [observation.copy(), speech[1]["finding"].copy()],
                }
            ],
            "low": [],
        },
    }
    raw["evidence"] = [
        row.copy()
        for row in (
            frame,
            text,
            *(entry[key] for entry in speech for key in ("audio", "transcript")),
        )
    ]
    checkpoint = {
        "version": 1,
        "scope": {
            "task_id": "task",
            "report_id": "report",
            "actor_id": "actor",
            "owner_id": "wallet",
            "target_account_id": "example-account",
            "config_version": "test-v2",
            "captured_at": captured,
        },
        "frameText": [
            {
                "originalSha256": "2" * 64,
                "frameSha256": "4" * 64,
                "sourceRecordRef": "frame-collection-receipt",
                "frame": frame,
                "textEvidence": text,
                "finding": observation,
            }
        ],
        "pendingSpeech": speech,
    }
    return raw, checkpoint


def _serialize_own_media(raw, checkpoint):
    report = validate_report_document(raw)
    return serialize_report_snapshot(
        report,
        report_id="report",
        task_id="task",
        actor_id="actor",
        owner_id="wallet",
        canonical_account_id="example-account",
        config_version="test-v2",
        own_media_checkpoint=checkpoint,
        grants=[
            DiagnosisEvidenceGrant("report", "task", "wallet", "example-account", row)
            for row in report.evidence
        ],
    )


def test_valid_media_publication_preserves_timed_frame_and_quote(own_media_publication):
    raw, checkpoint = own_media_publication
    assert _serialize_own_media(raw, checkpoint) == validate_report_document(raw).model_dump(
        mode="json"
    )
    raw["coverage"]["ownAnalyzed"] = 0
    raw["modules"]["ownComparison"] = {
        "status": "unavailable",
        "missingReasons": ["OWN_SAMPLE_INSUFFICIENT"],
    }
    raw["evidence"] = [row for row in raw["evidence"] if row["canonicalVideoId"] == "video-1"]
    checkpoint["frameText"] = []
    checkpoint["pendingSpeech"] = checkpoint["pendingSpeech"][:1]
    published = _serialize_own_media(raw, checkpoint)
    assert published["coverage"]["ownAnalyzed"] == 0
    assert published["findings"][0]["kind"] == "unknown"


@pytest.mark.parametrize(
    "case",
    [
        "drop-source-frame",
        "document-and-grant-time",
        "pending-other-work",
        "missing-checkpoint",
        "wrong-actor",
        "bad-digest",
        "quote-promoted",
        "quote-relabeled",
    ],
)
def test_media_publication_rejects_rebound_evidence_but_saved_json_remains_readable(
    own_media_publication,
    case,
):
    raw, checkpoint = own_media_publication
    work = raw["modules"]["ownComparison"]["data"]["high"][0]
    if case == "drop-source-frame":
        raw["evidence"] = [row for row in raw["evidence"] if row["evidenceId"] != "frame-2"]
        work["evidenceRefs"] = ["ocr-2"]
        work["findings"][0]["evidenceRefs"] = ["ocr-2"]
    elif case == "document-and-grant-time":
        text = next(row for row in raw["evidence"] if row["evidenceId"] == "ocr-2")
        text["timeMs"] = 1201
    elif case == "pending-other-work":
        raw["findings"][0]["evidenceRefs"] = ["asr-2", "audio-2"]
    elif case == "missing-checkpoint":
        checkpoint = None
    elif case == "wrong-actor":
        checkpoint["scope"]["actor_id"] = "other-actor"
    elif case == "bad-digest":
        checkpoint["frameText"][0]["frameSha256"] = "invalid"
    elif case == "quote-promoted":
        raw["findings"][0]["kind"] = "confirmed"
    else:
        raw["findings"][0]["text"] = "已经交付"
        checkpoint = None
    # 历史 GET 只验证原公开报告形状，写入另外要求可信阶段依据。
    assert validate_report_document(raw).schemaVersion == 2
    with pytest.raises(ValueError):
        _serialize_own_media(raw, checkpoint)


def test_r05_cannot_hide_the_unselected_median_in_both_publication_inputs() -> None:
    # 与评审反例相同的可解释比率，中位作品从未入选展示。
    likes_by_video = (32, 9, 11, 17, 20)
    snapshot = _snapshot(
        videos=tuple(
            _video(i, likes, days_ago=4, play_count=100) for i, likes in enumerate(likes_by_video)
        )
    )
    collected_at = snapshot.collected_at.isoformat()
    report = build_basic_report(
        snapshot,
        canonical_account_id="example-account",
        config_version="test-v2",
        evidence=[],
    ).model_dump(mode="json")
    report.update(completeness="partial", analysisStage="own_analysis")
    report["coverage"]["ownAnalyzed"] = 1
    interaction_fields = ("likes", "comments", "favorites", "shares")
    members, raw = [], []
    for i, likes in enumerate(likes_by_video):
        member = {
            "canonicalVideoId": f"video-{i}",
            "publishedAt": (snapshot.collected_at - timedelta(days=4)).isoformat(),
            "metricValue": likes / 100,
        }
        for ref, values, play_definition in (
            (f"interactions:{i}", dict.fromkeys(interaction_fields, 0) | {"likes": likes}, None),
            (f"play:{i}", {"plays": 100}, "qualified-play"),
        ):
            raw.append(
                {
                    "evidenceId": ref,
                    "platform": "douyin",
                    "canonicalAccountId": "example-account",
                    "canonicalVideoId": f"video-{i}",
                    "source": "public" if play_definition is None else "authorized",
                    "capturedAt": collected_at,
                    "coveredFields": [
                        *values,
                        *([] if play_definition is None else ["playDefinition"]),
                    ],
                    "observation": {"values": values, "playDefinition": play_definition},
                }
            )
            member.update({key: {"value": val, "evidenceRef": ref} for key, val in values.items()})
        members.append(member)
    raw_refs = [row["evidenceId"] for row in raw]
    common = {
        "ruleVersion": "relative-performance-v2",
        "basis": "interactions_per_play",
        "playDefinition": "qualified-play",
        "windowDays": 30,
        "median": median(likes_by_video) / 100,
    }
    output = {
        "canonicalVideoId": "video-0",
        "evidenceRef": "derived:0",
        "selectionMetric": 0.32,
        "relativeIndex": 0.32 / 0.17,
    }
    proof = {
        **common,
        "version": 1,
        "platform": "douyin",
        "canonicalAccountId": "example-account",
        "capturedAt": collected_at,
        "unit": "ratio",
        "contentForm": "case-showcase",
        "members": members,
        "outputs": [output],
    }
    report["ownPerformanceProvenance"] = proof
    report["modules"]["ownComparison"] = {
        "status": "partial",
        "missingReasons": ["OWN_MEDIA_INSUFFICIENT"],
        "data": {
            "high": [
                {
                    "canonicalAccountId": "example-account",
                    "canonicalVideoId": "video-0",
                    "evidenceRefs": ["derived:0"],
                    "metrics": {
                        key: {
                            "status": "measured",
                            "value": output[key],
                            "metricSource": "authorized",
                            "evidenceRefs": ["derived:0"],
                        }
                        for key in ("selectionMetric", "relativeIndex")
                    },
                }
            ],
            "low": [],
            "selection": {
                **common,
                "sampleSize": 5,
                "accountCount": 1,
                "selectedHigh": ["video-0"],
                "selectedLow": [],
                "evidenceRefs": raw_refs,
            },
        },
    }
    report["evidence"] = [
        *raw,
        {
            "evidenceId": "derived:0",
            "platform": "douyin",
            "canonicalAccountId": "example-account",
            "canonicalVideoId": "video-0",
            "source": "authorized",
            "capturedAt": collected_at,
            "coveredFields": ["selectionMetric", "relativeIndex"],
            "inputRefs": raw_refs,
        },
    ]
    before_publication = {"provenance": proof, "rawEvidence": raw}
    document = validate_report_document(report)
    grants = tuple(
        DiagnosisEvidenceGrant("report", "task", "wallet", "example-account", row)
        for row in document.evidence
    )

    def serialize(attempt, allowances=grants, checkpoint=before_publication):
        return serialize_report_snapshot(
            attempt,
            report_id="report",
            task_id="task",
            owner_id="wallet",
            canonical_account_id="example-account",
            config_version="test-v2",
            grants=allowances,
            own_metric_checkpoint=checkpoint,
        )

    serialized = serialize(document)
    assert serialized["ownPerformanceProvenance"]["median"] == 0.17
    assert serialized["ownPerformanceProvenance"]["members"][3]["comments"]["value"] == 0
    assert serialized["ownPerformanceProvenance"]["outputs"][0]["relativeIndex"] == pytest.approx(
        1.8823529411764706
    )
    trimmed = document.model_copy(deep=True)
    deleted = {"interactions:3", "play:3"}
    trimmed.modules.ownComparison.data.selection.evidenceRefs = [
        ref for ref in raw_refs if ref not in deleted
    ]
    trimmed.evidence = [row for row in document.evidence if row.evidenceId not in deleted]
    with pytest.raises(ValueError, match="可信作品观测"):
        serialize(
            trimmed, tuple(grant for grant in grants if grant.evidence.evidenceId not in deleted)
        )
    with pytest.raises(ValueError, match="完整选组"):
        serialize(document, checkpoint=None)
    trimmed.ownPerformanceProvenance = None
    trimmed.evidence = [
        row.model_copy(update={"observation": None, "inputRefs": ()}) for row in trimmed.evidence
    ]
    historical = validate_report_document(
        trimmed.model_dump(mode="json", exclude={"ownPerformanceProvenance"})
    )
    assert historical.ownPerformanceProvenance is None
    with pytest.raises(ValueError, match="完整选组"):
        serialize(
            historical,
            tuple(
                DiagnosisEvidenceGrant("report", "task", "wallet", "example-account", row)
                for row in historical.evidence
            ),
            checkpoint=None,
        )


@pytest.fixture
def r07_peer_fixture():
    fixture = json.loads(
        Path(__file__)
        .with_name("fixtures")
        .joinpath("account_diagnosis_r07_peer_evidence.json")
        .read_text(encoding="utf-8")
    )
    checkpoint = fixture["peerEvidence"]
    patch = fixture["reportFixturePatch"]
    report = build_basic_report(
        _snapshot(),
        canonical_account_id=checkpoint["canonicalAccountId"],
        config_version="test-v2",
        evidence=[],
    ).model_dump(mode="json")
    report.update(analysisStage="action_plan", completeness="partial", evidence=patch["evidence"])
    report["coverage"]["referenceAnalyzed"] = 1
    report["modules"]["referenceWorks"] = {
        "status": "available",
        "data": [{**patch["referenceWork"], "evidenceRefs": ["r07-observation-1"]}],
    }
    report["modules"]["actionCards"] = {
        "status": "available",
        "data": [
            {
                "actionId": "evidenced-action",
                "priority": "P1",
                "problem": {"text": "开头尚待核对", "kind": "unknown"},
                "steps": ["核对有出处的画面"],
                "acceptance": "比对开场画面",
                **patch["actionCard"],
            }
        ],
    }
    return report, checkpoint


def _serialize_r07_fixture(raw, checkpoint, *, actor=None):
    report = validate_report_document(raw)
    return serialize_report_snapshot(
        report,
        report_id=checkpoint["reportId"],
        task_id=checkpoint["taskId"],
        actor_id=actor or checkpoint["actorId"],
        owner_id=checkpoint["walletOwnerId"],
        canonical_account_id=checkpoint["canonicalAccountId"],
        config_version="test-v2",
        grants=[
            DiagnosisEvidenceGrant(
                checkpoint["reportId"],
                checkpoint["taskId"],
                checkpoint["walletOwnerId"],
                checkpoint["canonicalAccountId"],
                row,
            )
            for row in report.evidence
        ],
        peer_evidence_checkpoint=checkpoint,
    )


def test_r07_snapshot_projects_raw_evidence_without_exposing_asset_locators(r07_peer_fixture):
    report, checkpoint = r07_peer_fixture
    serialized = _serialize_r07_fixture(report, checkpoint)
    rows = {row["evidenceId"]: row for row in serialized["evidence"]}
    assert rows["r07-peer-frame-1"]["peerProvenance"] == {
        "version": 1,
        "role": "frame",
        "hasSnapshotPng": True,
        "metric": None,
    }
    assert rows["r07-observation-1"]["observation"]["values"]["favorites"] == 0
    derived = rows["r07-derived-1"]
    assert set(derived["inputRefs"]) == {"r07-observation-1", "r07-peer-frame-1"}
    assert derived["peerProvenance"]["metric"]["metric"] == "publicInteractions"
    assert derived["peerProvenance"]["metric"]["baseline"] is None
    assert all(
        key not in json.dumps(serialized)
        for key in ("storageUri", "authorizationId", "pngAsset", "originalAsset", "local://")
    )


def test_r07_relative_index_anchors_unselected_group_members_and_account_weights(r07_peer_fixture):
    report, checkpoint = r07_peer_fixture
    template_raw, template_image, template_output = report["evidence"]
    template_binding = checkpoint["frameBindings"]["r07-peer-frame-1"]
    template_value = checkpoint["rawObservations"]["r07-observation-1"]
    derived_ref = "r07-peer-relative"
    cohort = ["r07-observation-1", "r07-peer-frame-1"]
    for i, (author, likes) in enumerate(
        (
            ("r07-peer-author-1", 10),
            ("r07-peer-author-1", 20),
            ("r07-other", 30),
            ("r07-other", 50),
        ),
        start=2,
    ):
        raw_ref, frame_ref = f"r07-observation-{i}", f"r07-peer-frame-{i}"
        identity = {"canonicalAccountId": author, "canonicalVideoId": f"r07-peer-video-{i}"}
        cohort.extend((raw_ref, frame_ref))
        report["evidence"].extend(
            (
                {**template_raw, **identity, "evidenceId": raw_ref},
                {**template_image, **identity, "evidenceId": frame_ref},
            )
        )
        checkpoint["rawObservations"][raw_ref] = {
            **template_value,
            "counts": {"likes": likes, "comments": 0, "favorites": 0, "shares": 0},
        }
        checkpoint["frameBindings"][frame_ref] = {
            **deepcopy(template_binding),
            **identity,
            "sourceObservationRef": raw_ref,
            "purpose": "group_format",
        }
    report["evidence"].append(
        {
            **template_output,
            "evidenceId": derived_ref,
            "coveredFields": ["relativeInteractionIndex"],
        }
    )
    basis = checkpoint["derivedMetrics"]["r07-derived-1"]["basis"]
    checkpoint["derivedMetrics"][derived_ref] = {
        "inputRefs": cohort,
        "basis": basis,
        "baseline": {
            "platform": "douyin",
            "basis": basis,
            "content_form": "case-showcase",
            "follower_tier": "B",
            "age_band_end_days": 30,
            "oldest_published_at": "2026-11-19T08:30:00Z",
            "newest_published_at": "2026-12-04T08:30:00Z",
            "work_count": 5,
            "account_count": 2,
            "median": 27.5,
            "unavailable_reason": None,
        },
    }
    report["modules"]["referenceWorks"]["data"][0]["metrics"]["relativeInteractionIndex"] = {
        "value": 15 / 27.5,
        "status": "measured",
        "metricSource": "public",
        "evidenceRefs": [derived_ref],
    }
    result = _serialize_r07_fixture(report, checkpoint)
    rows = {row["evidenceId"]: row for row in result["evidence"]}
    assert len(rows[derived_ref]["inputRefs"]) == 10
    assert rows[derived_ref]["peerProvenance"]["metric"]["baseline"]["median"] == 27.5
    assert rows["r07-peer-frame-5"]["peerProvenance"]["role"] == "group_format"
    report["evidence"] = [row for row in report["evidence"] if row["evidenceId"] not in cohort[-2:]]
    with pytest.raises(ValueError, match="作品证据"):
        _serialize_r07_fixture(report, checkpoint)


@pytest.mark.parametrize(
    "case",
    [
        "actor",
        "pts",
        "version",
        "digest",
        "value",
        "author",
        "video",
        "source",
        "missing_approval",
        "wrong_purpose",
        "omit_frame",
    ],
)
def test_r07_rejects_invalid_peer_checkpoint_or_result(r07_peer_fixture, case):
    report, checkpoint = r07_peer_fixture
    binding = checkpoint["frameBindings"]["r07-peer-frame-1"]
    actor = None
    if case == "actor":
        actor = "other-actor"
    elif case == "pts":
        binding["pts"]["value"] += 1
    elif case == "version":
        checkpoint["version"] = 2
    elif case == "digest":
        binding["pngAsset"]["sha256"] = "invalid"
    elif case == "value":
        report["modules"]["referenceWorks"]["data"][0]["metrics"]["publicInteractions"]["value"] = (
            16
        )
    elif case == "author":
        binding["canonicalAccountId"] = "other-author"
    elif case == "video":
        binding["canonicalVideoId"] = "other-video"
    elif case == "source":
        binding["sourceObservationRef"] = "missing-observation"
    elif case == "missing_approval":
        checkpoint["actionReferenceRefs"] = []
    elif case == "wrong_purpose":
        binding["purpose"] = "group_format"
    else:
        report["modules"]["actionCards"]["data"][0]["referenceEvidenceRefs"] = []
        report["modules"]["referenceWorks"]["data"][0]["adaptable"] = []
        report["evidence"] = [
            row for row in report["evidence"] if row["evidenceId"] != "r07-peer-frame-1"
        ]
    with pytest.raises(ValueError):
        _serialize_r07_fixture(report, checkpoint, actor=actor)


def test_v2_basic_report_preserves_v1_score_and_explains_missing_fields(
    basic_document: DiagnosisReportDocumentV2,
) -> None:
    legacy = basic_document.legacyScore.model_dump(mode="json", exclude={"rubricVersion"})
    assert legacy == report_to_dict(diagnose(_snapshot()))
    assert basic_document.analysisStage == "snapshot"
    assert basic_document.completeness == "basic_only"
    assert len(basic_document.modules.model_dump()) == 12
    assert basic_document.modules.health.evidenceRefs == ["frame-a"]
    funnel = basic_document.modules.funnel.data
    assert funnel is not None
    assert funnel.openingRetention.value is None
    assert funnel.openingRetention.missingReason
    assert basic_document.modules.commentInsights.status == "unavailable"
    assert basic_document.modules.commentInsights.missingReasons == ["评论分析尚未开放。"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"owner_id": "different-wallet"},
        {"report_id": "different-report"},
        {"task_id": "different-task"},
        {"target_account_id": "different-account"},
        {"evidence": _evidence().model_copy(update={"timeMs": 100})},
    ],
)
def test_v2_rejects_evidence_from_different_scope_or_with_edited_metadata(
    basic_document: DiagnosisReportDocumentV2, overrides: dict[str, str | DiagnosisEvidence]
) -> None:
    grant = DiagnosisEvidenceGrant(
        report_id="report-a",
        task_id="task-a",
        owner_id="wallet-a",
        target_account_id="example-account",
        evidence=_evidence(),
    )
    scope = {
        "report_id": grant.report_id,
        "task_id": grant.task_id,
        "owner_id": grant.owner_id,
        "canonical_account_id": grant.target_account_id,
        "config_version": basic_document.configVersion,
    }
    encoded = serialize_report_snapshot(basic_document, **scope, grants=[grant])
    assert DiagnosisReportDocumentV2.model_validate(encoded) == basic_document
    with pytest.raises(ValueError, match="授权采集记录"):
        serialize_report_snapshot(basic_document, **scope, grants=[replace(grant, **overrides)])


@pytest.mark.parametrize(
    ("account_id", "video_id", "finding_refs", "message"),
    [
        ("example-account", "other-video", ["frame-a"], "账号或作品不一致"),
        ("other-account", "example-video", ["frame-a"], "账号或作品不一致"),
        ("example-account", "example-video", ["unknown-ref"], "只能引用本报告"),
    ],
)
def test_v2_enforces_nested_video_evidence(
    basic_document: DiagnosisReportDocumentV2,
    account_id: str,
    video_id: str,
    finding_refs: list[str],
    message: str,
) -> None:
    doc = basic_document.model_dump(mode="json")
    doc["modules"]["ownComparison"] = {
        "status": "available",
        "data": {
            "high": [
                {
                    "canonicalAccountId": account_id,
                    "canonicalVideoId": video_id,
                    "evidenceRefs": ["frame-a"],
                    "findings": [
                        {"kind": "observed", "text": "首帧有文字", "evidenceRefs": finding_refs}
                    ],
                },
            ],
            "low": [],
        },
    }
    with pytest.raises(ValidationError, match=message):
        DiagnosisReportDocumentV2.model_validate(doc)


def test_v2_peer_evidence_requires_exact_server_grant(
    basic_document: DiagnosisReportDocumentV2,
) -> None:
    doc = basic_document.model_dump(mode="json")
    peer_evidence = DiagnosisEvidence.model_validate(
        {
            **_evidence().model_dump(),
            "evidenceId": "peer-frame",
            "canonicalAccountId": "peer-account",
            "canonicalVideoId": "peer-video",
        }
    )
    doc["evidence"].append(peer_evidence.model_dump(mode="json"))
    doc.update(completeness="partial", analysisStage="benchmark")
    doc["coverage"]["benchmarkFound"] = 1
    doc["modules"]["benchmarkAccounts"] = {
        "status": "available",
        "data": [
            {
                "canonicalAccountId": "peer-account",
                "evidenceRefs": ["peer-frame"],
                "matchReason": {
                    "kind": "observed",
                    "text": "样本标题涉及同类建造业务",
                    "evidenceRefs": ["peer-frame"],
                },
            }
        ],
    }
    report = DiagnosisReportDocumentV2.model_validate(doc)
    scope = dict(
        report_id="report-a",
        task_id="task-a",
        owner_id="wallet-a",
        canonical_account_id="example-account",
        config_version=basic_document.configVersion,
    )
    grant = DiagnosisEvidenceGrant("report-a", "task-a", "wallet-a", "example-account", _evidence())
    with pytest.raises(ValueError, match="授权采集记录"):
        serialize_report_snapshot(report, **scope, grants=[grant])
    serialized = serialize_report_snapshot(
        report, **scope, grants=[grant, replace(grant, evidence=peer_evidence)]
    )
    assert serialized["evidence"][1]["canonicalVideoId"] == "peer-video"


def test_v2_publication_revalidates_mutated_report_json(
    basic_document: DiagnosisReportDocumentV2,
) -> None:
    observed = DiagnosisFinding(text="首帧有文字", kind="observed", evidenceRefs=["frame-a"])
    basic_document.findings.append(observed)
    grant = DiagnosisEvidenceGrant("report-a", "task-a", "wallet-a", "example-account", _evidence())
    publish = prepare_report_snapshot(basic_document, [grant])
    scope = dict(
        report_id="report-a",
        task_id="task-a",
        owner_id="wallet-a",
        canonical_account_id="example-account",
        config_version=basic_document.configVersion,
    )
    assert serialize_report_snapshot(publish.report, grants=publish.grants, **scope)["findings"][0][
        "evidenceRefs"
    ] == ["frame-a"]
    observed.evidenceRefs.clear()
    with pytest.raises(ValidationError, match="事实观察必须提供证据"):
        serialize_report_snapshot(publish.report, grants=publish.grants, **scope)


@pytest.mark.parametrize("succeeded", [True, False])
def test_async_billing_uses_original_payer_after_reassignment(monkeypatch, succeeded):
    import json
    from unittest.mock import Mock

    from app import usage_billing as billing

    snapshot = {
        "service": "account_diagnosis",
        "unit": billing.SERVICES["account_diagnosis"].unit,
        "enabled": True,
        "unit_credits": "20",
        "unit_rounding": "exact",
        "discount_basis_points": 10_000,
        "consumption_rounding": "ceil",
        "points_per_yuan": "100",
        "reserved_wallet_owner_id": "untrusted-input",
    }
    operation = {}
    main = Mock()
    main.api_key_id = None
    main.auth_source = "session"
    amounts = {"wallet-a": [100, 0], "wallet-b": [55, 45]}
    parent = ["wallet-a"]

    def execute(sql, args=()):
        result = Mock()
        result.rowcount = 1
        if "pg_advisory" in sql:
            pass
        elif sql.startswith("SELECT id, budget_units"):
            result.fetchone.return_value = operation or None
        elif sql.startswith("SELECT parent_user_id"):
            result.fetchone.return_value = (parent[0],)
        elif sql.startswith("SELECT available_credits"):
            result.fetchone.return_value = (amounts[args[0]][0],)
        elif "available_credits=available_credits-%s" in sql:
            available, reserved, owner, _ = args
            amounts[owner][0] -= available
            amounts[owner][1] += reserved
        elif sql.startswith("SELECT id,credits,remaining_credits"):
            result.fetchall.return_value = []
        elif sql.startswith("INSERT INTO billing_operations"):
            operation.update(
                id=args[0],
                user_id=args[1],
                billing_round=args[5],
                pricing_snapshot_json=args[9],
                budget_units=args[11],
                reserved_credits=args[12],
                funding_json=args[13],
                request_fingerprint=args[14],
                state="PENDING",
            )
        elif sql.startswith("SELECT * FROM billing_operations"):
            result.fetchone.return_value = operation
        elif sql.startswith("SELECT user_id FROM wallets"):
            assert args == ("wallet-a",)
        elif "available_credits=available_credits+%s" in sql:
            refund, reserved, owner, _ = args
            amounts[owner][0] += refund
            amounts[owner][1] -= reserved
        elif sql.startswith("UPDATE billing_operations SET state="):
            operation.update(state=args[0], actual_units=args[1], charged_credits=args[2])
        else:
            pytest.fail(f"Unexpected SQL: {sql}")
        return result

    main.execute.side_effect = execute
    monkeypatch.setattr(billing, "enforce_sub_account_feature", Mock())
    monkeypatch.setattr(billing, "enforce_sub_account_quota", Mock())
    ledger = Mock()
    monkeypatch.setattr(billing, "_ledger", ledger)
    args = dict(
        user_id="employee",
        service="account_diagnosis",
        source_id="example-task",
        units=1,
        pricing_snapshot=snapshot,
        pin_wallet_owner=True,
    )
    first = billing.accept_operation(main, **args)
    assert json.loads(operation["pricing_snapshot_json"])["reserved_wallet_owner_id"] == "wallet-a"
    assert snapshot["reserved_wallet_owner_id"] == "untrusted-input"
    assert amounts == {"wallet-a": [80, 20], "wallet-b": [55, 45]}
    parent[0] = "wallet-b"
    assert billing.accept_operation(main, **args) == first
    recorded = operation["pricing_snapshot_json"]
    operation["pricing_snapshot_json"] = json.dumps(snapshot | {"reserved_wallet_owner_id": None})
    outcome = dict(
        operation_id=first,
        units=1,
        succeeded=succeeded,
        cancelled=not succeeded,
        require_pinned_wallet_owner=True,
    )
    with pytest.raises(RuntimeError, match="缺少有效原付款账户"):
        billing.finish_operation(main, **outcome)
    assert amounts == {"wallet-a": [80, 20], "wallet-b": [55, 45]}
    operation["pricing_snapshot_json"] = recorded
    charged = 20 if succeeded else 0
    assert billing.finish_operation(main, **outcome) == charged
    assert billing.finish_operation(main, **outcome) == charged
    assert amounts == {"wallet-a": [100 - charged, 0], "wallet-b": [55, 45]}
    assert [call.args[2:5] for call in ledger.call_args_list] == [
        ("wallet-a", 1, "RESERVE"),
        ("wallet-a", 1, "SETTLE" if succeeded else "RELEASE"),
    ]
