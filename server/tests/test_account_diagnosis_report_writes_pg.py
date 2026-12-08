"""F2 在同一 PostgreSQL 写入边界验证基础和终态报告。"""

# pytest 通过参数名注入导入的夹具。
# ruff: noqa: F811
from dataclasses import replace
from datetime import UTC, datetime

import psycopg
import pytest
from account_diagnosis_v2_fixtures import (
    V1_REPORT_ID,
    DiagnosisPrincipals,
    diagnosis_effects,
    diagnosis_principals,  # noqa: F401
)
from fastapi import HTTPException
from pydantic import ValidationError
from test_account_diagnosis_pg import _FakeClient
from test_account_diagnosis_scoring import _snapshot, _video
from test_customer_registration import (
    client as registration_client,  # noqa: F401
)
from test_customer_registration import registration_dsn, route_state  # noqa: F401

from app.account_diagnosis_contract import (
    DiagnosisEvidence,
    DiagnosisEvidenceGrant,
    DiagnosisFinding,
    DiagnosisReportDocumentV2,
    build_basic_report,
    prepare_report_snapshot,
)
from app.account_diagnosis_job import (
    DEFAULT_CONFIG_VERSION,
    PHASES,
    V2_ENABLED_ENV,
    DiagnosisLease,
    acquire_task,
    bind_canonical_account,
    finish_task,
    get_task,
    get_task_report,
    publish_basic_report,
    record_phase,
    submit_task,
)
from app.db_portable import BusinessConnection
from app.generation_worker import run_pg_worker_once
from app.storage import FakeStorageAdapter

pytestmark = pytest.mark.pg

CANONICAL_ID = "synthetic_douyin_account_ad02"
ACCOUNT_LINK = f"https://www.douyin.com/user/{CANONICAL_ID}"
REPORT_PHASE_SAMPLE_COUNTS = {
    "snapshot": 2,
    "own_analysis": 2,
    "benchmark": 1,
    "reference_analysis": 1,
    "synthesis": 1,
    "action_plan": 1,
}


@pytest.fixture(autouse=True)
def _enable_v2(monkeypatch):
    monkeypatch.setenv(V2_ENABLED_ENV, "1")


def _submit(dsn: str, actor: str):
    with psycopg.connect(dsn) as raw:
        return submit_task(
            BusinessConnection.postgres(raw),
            actor_id=actor,
            input_text=ACCOUNT_LINK,
            platform="douyin",
            idempotency_key="validate-publish",
            config_version=DEFAULT_CONFIG_VERSION,
            max_credits=8,
        ).task


def _acquire(dsn: str) -> DiagnosisLease:
    with psycopg.connect(dsn) as raw:
        lease = acquire_task(BusinessConnection.postgres(raw), worker_id="diagnosis-test")
        assert lease is not None
        return lease


def _mark_stage(dsn: str, lease: DiagnosisLease, phase: str) -> None:
    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        count = REPORT_PHASE_SAMPLE_COUNTS[phase]
        record_phase(conn, lease=lease, phase=phase, status="running", processed=0, target=count)
        record_phase(conn, lease=lease, phase=phase, status="succeeded", processed=count)


def _report_and_grants(
    lease: DiagnosisLease,
    report_id: str,
    *,
    complete: bool = False,
    canonical_account_id: str = CANONICAL_ID,
) -> tuple[DiagnosisReportDocumentV2, list[DiagnosisEvidenceGrant]]:
    collected_at = datetime(2026, 12, 8, tzinfo=UTC)
    own = DiagnosisEvidence(
        evidenceId="own-frame",
        platform="douyin",
        canonicalAccountId=canonical_account_id,
        canonicalVideoId="own-video",
        source="media",
        capturedAt=collected_at,
        timeMs=0,
        coveredFields=("openingFrame",),
    )
    peer = DiagnosisEvidence(
        evidenceId="peer-frame",
        platform="douyin",
        canonicalAccountId="peer-account",
        canonicalVideoId="peer-video",
        source="media",
        capturedAt=collected_at,
        timeMs=1000,
        coveredFields=("openingFrame",),
    )
    own_low = DiagnosisEvidence(
        evidenceId="own-low-frame",
        platform="douyin",
        canonicalAccountId=canonical_account_id,
        canonicalVideoId="own-low-video",
        source="media",
        capturedAt=collected_at,
        timeMs=300,
        coveredFields=("openingFrame",),
    )
    evidence = [own, peer, own_low] if complete else [own, own_low]
    grants = [
        DiagnosisEvidenceGrant(
            report_id, lease.task_id, lease.wallet_owner_id, canonical_account_id, entry
        )
        for entry in evidence
    ]
    videos = (
        replace(_video(1, 300, days_ago=4), aweme_id="own-video"),
        replace(_video(2, 30, days_ago=4), aweme_id="own-low-video"),
    )
    report = build_basic_report(
        _snapshot(videos=videos),
        canonical_account_id=canonical_account_id,
        config_version=lease.config_version,
        evidence=evidence,
    )
    if complete:
        observed = {
            "text": "作品开头展示场景",
            "kind": "observed",
            "evidenceRefs": [own.evidenceId],
        }
        doc = report.model_dump(mode="json")
        doc.update(completeness="complete", analysisStage="action_plan", missingReasons=[])
        doc["coverage"] = {
            "ownTarget": 2,
            "ownAnalyzed": 2,
            "benchmarkTarget": 1,
            "benchmarkFound": 1,
            "referenceTarget": 1,
            "referenceAnalyzed": 1,
        }
        doc["modules"].update(
            health={
                "status": "available",
                "evidenceRefs": [own.evidenceId],
                "data": {"coreIssues": [observed]},
            },
            ownComparison={
                "status": "available",
                "data": {
                    "high": [
                        {
                            "canonicalAccountId": canonical_account_id,
                            "canonicalVideoId": "own-video",
                            "evidenceRefs": [own.evidenceId],
                            "findings": [observed],
                        }
                    ],
                    "low": [
                        {
                            "canonicalAccountId": canonical_account_id,
                            "canonicalVideoId": "own-low-video",
                            "evidenceRefs": [own_low.evidenceId],
                            "findings": [
                                {
                                    "text": "开头是静止的室内画面",
                                    "kind": "observed",
                                    "evidenceRefs": [own_low.evidenceId],
                                }
                            ],
                        }
                    ],
                },
            },
            benchmarkAccounts={
                "status": "available",
                "data": [
                    {
                        "canonicalAccountId": "peer-account",
                        "evidenceRefs": [peer.evidenceId],
                        "matchReason": {**observed, "evidenceRefs": [peer.evidenceId]},
                    }
                ],
            },
            referenceWorks={
                "status": "available",
                "data": [
                    {
                        "canonicalAccountId": "peer-account",
                        "canonicalVideoId": "peer-video",
                        "evidenceRefs": [peer.evidenceId],
                        "structure": [{**observed, "evidenceRefs": [peer.evidenceId]}],
                    }
                ],
            },
            actionCards={
                "status": "available",
                "data": [
                    {
                        "actionId": "test-action",
                        "priority": "P0",
                        "problem": observed,
                        "steps": ["在开头展示施工场景"],
                        "before": "大家好，今天来看看。",
                        "after": "开头先展示现场施工。",
                        "acceptance": "对比开头留存",
                        "referenceEvidenceRefs": [peer.evidenceId],
                    }
                ],
            },
        )
        report = DiagnosisReportDocumentV2.model_validate(doc)
    return report, grants


def test_f2_report_write_rejects_untrusted_evidence_on_both_publication_paths(
    route_state,
    diagnosis_principals: DiagnosisPrincipals,
):
    actor = diagnosis_principals.wallet_owner_id
    task = _submit(route_state, actor)
    lease = _acquire(route_state)
    with psycopg.connect(route_state) as raw:
        bind_canonical_account(
            BusinessConnection.postgres(raw),
            lease=lease,
            canonical_account_id=CANONICAL_ID,
        )
    _mark_stage(route_state, lease, "snapshot")

    basic, grants = _report_and_grants(lease, task.report_id)
    invalid = basic.model_copy(deep=True)
    invalid.evidence[0] = invalid.evidence[0].model_copy(update={"canonicalVideoId": "wrong-video"})
    blank_reason = basic.model_copy(deep=True)
    blank_reason.missingReasons[:] = [" "]
    before_basic = diagnosis_effects(route_state, actor)
    for rejected, reason in ((invalid, "授权采集记录"), (blank_reason, "at least 1 character")):
        with pytest.raises(ValueError, match=reason), psycopg.connect(route_state) as raw:
            publish_basic_report(
                BusinessConnection.postgres(raw),
                lease=lease,
                report=prepare_report_snapshot(rejected, grants),
            )
        assert diagnosis_effects(route_state, actor) == before_basic
        assert not before_basic.snapshots
        with psycopg.connect(route_state) as raw:
            conn = BusinessConnection.postgres(raw)
            assert not get_task(conn, actor_id=actor, task_id=task.id).report_available
            with pytest.raises(HTTPException) as unavailable:
                get_task_report(conn, actor_id=actor, report_id=task.report_id)
            assert unavailable.value.status_code == 404
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        publish_basic_report(conn, lease=lease, report=prepare_report_snapshot(basic, grants))
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        stored_basic = get_task_report(conn, actor_id=actor, report_id=task.report_id)
    assert stored_basic.kind == "basic" and stored_basic.version == 1
    assert stored_basic.report["evidence"][0]["timeMs"] == 0

    for phase in PHASES[1:]:
        _mark_stage(route_state, lease, phase)
    final, grants = _report_and_grants(lease, task.report_id, complete=True)
    invalid_time = final.model_copy(deep=True)
    invalid_time.evidence[1] = invalid_time.evidence[1].model_copy(update={"timeMs": 9999})
    invalid_ref = final.model_copy(deep=True)
    observation = DiagnosisFinding(text="首帧有场景", kind="observed", evidenceRefs=["own-frame"])
    invalid_ref.findings.append(observation)
    mutated_publication = prepare_report_snapshot(invalid_ref, grants)
    observation.evidenceRefs.clear()
    before_final = diagnosis_effects(route_state, actor)
    for payload, error, reason in (
        (prepare_report_snapshot(invalid_time, grants), ValueError, "授权采集记录"),
        (mutated_publication, ValidationError, "事实观察必须提供证据"),
    ):
        with pytest.raises(error, match=reason), psycopg.connect(route_state) as raw:
            finish_task(
                BusinessConnection.postgres(raw),
                lease=lease,
                status="SUCCEEDED",
                report=payload,
            )
        assert diagnosis_effects(route_state, actor) == before_final
        with psycopg.connect(route_state) as raw:
            snapshot = get_task_report(
                BusinessConnection.postgres(raw),
                actor_id=actor,
                report_id=task.report_id,
            )
        assert snapshot == stored_basic
    assert before_final.wallet == (92, 8)
    assert [row[0] for row in before_final.ledger] == ["RESERVE"]

    with psycopg.connect(route_state) as raw:
        finished = finish_task(
            BusinessConnection.postgres(raw),
            lease=lease,
            status="SUCCEEDED",
            report=prepare_report_snapshot(final, grants),
        )
    with psycopg.connect(route_state) as raw:
        stored_final = get_task_report(
            BusinessConnection.postgres(raw),
            actor_id=actor,
            report_id=task.report_id,
        )
    assert finished.status == "SUCCEEDED" and finished.report_id == task.report_id
    assert stored_final.version == 2 and stored_final.kind == "final"
    assert stored_final.report["evidence"][1]["timeMs"] == 1000
    after = diagnosis_effects(route_state, actor)
    assert after.wallet == (92, 0)
    assert after.free_grants == before_final.free_grants
    assert [row[0] for row in after.ledger] == ["RESERVE", "SETTLE"]


def test_f2_worker_publishes_typed_basic_report_from_collected_snapshot(
    route_state,
    diagnosis_principals: DiagnosisPrincipals,
    monkeypatch,
):
    monkeypatch.setattr(
        "app.account_diagnosis_basic_worker.account_diagnosis_client_from_settings",
        lambda conn: _FakeClient(),
    )
    actor = diagnosis_principals.wallet_owner_id
    task = _submit(route_state, actor)
    assert (
        run_pg_worker_once(
            worker_id="diagnosis-test",
            storage=FakeStorageAdapter(provider="local", bucket="test"),
            max_tasks=1,
        )
        == 1
    )
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        result = get_task(conn, actor_id=actor, task_id=task.id)
        saved = get_task_report(conn, actor_id=actor, report_id=task.report_id)
    assert result.status == "PARTIAL" and result.report_available
    document = DiagnosisReportDocumentV2.model_validate(saved.report)
    assert saved.version == 1 and document.completeness == "basic_only"
    assert document.legacyScore.sample_size == 8
    assert {entry.canonicalAccountId for entry in document.evidence} == {CANONICAL_ID}
    works = [entry for entry in document.evidence if entry.canonicalVideoId is not None]
    assert [entry.canonicalVideoId for entry in works] == [f"aweme-{index}" for index in range(8)]
    assert set(document.modules.health.evidenceRefs) == {
        entry.evidenceId for entry in document.evidence
    }
    effects = diagnosis_effects(route_state, actor)
    assert effects.wallet == (100, 0)
    assert effects.free_grants == [(V1_REPORT_ID,)]
    assert [row[0] for row in effects.ledger] == ["RESERVE", "RELEASE"]
