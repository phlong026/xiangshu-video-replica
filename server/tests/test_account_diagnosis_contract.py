from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.account_diagnosis_contract import DiagnosisEvidence, DiagnosisFinding, DiagnosisReportV2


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
