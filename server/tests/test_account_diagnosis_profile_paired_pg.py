"""画像纠正和独立内容评价在隔离 PostgreSQL 上使用正式发布、鉴权与 HTTP 读回。"""

# pytest 通过参数名注入导入的夹具。
# ruff: noqa: F811
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

import psycopg
import pytest
from account_diagnosis_v2_fixtures import (
    DiagnosisPrincipals,
    diagnosis_effects,
    diagnosis_principals,  # noqa: F401
)
from alembic import op
from fastapi.testclient import TestClient
from sqlalchemy.exc import DBAPIError
from test_account_diagnosis_report_writes_pg import _acquire, _mark_stage
from test_account_diagnosis_scoring import _account, _snapshot, _video
from test_customer_registration import client as registration_client  # noqa: F401
from test_customer_registration import registration_dsn, route_state  # noqa: F401
from test_cw056_supported_head_matrix import HEAD_REVISION, _downgrade, _upgrade

from app.account_diagnosis_basic_worker import prepare_basic_payload
from app.account_diagnosis_contract import (
    DiagnosisEvidence,
    DiagnosisEvidenceGrant,
    DiagnosisReportPublication,
    validate_report_document,
)
from app.account_diagnosis_job import (
    DEFAULT_CONFIG_VERSION,
    V2_ENABLED_ENV,
    bind_canonical_account,
    finish_task,
    publish_basic_report,
    submit_task,
)
from app.account_diagnosis_knowledge import (
    RUBRIC_VERSION,
    CheckObservation,
    ContentEvidence,
    Dimension,
    RubricSample,
    Source,
)
from app.account_diagnosis_profile import WorkFormat, WorkObservation
from app.account_diagnosis_profile_publication import CollectedSegment, prepare_profile_publication
from app.account_diagnosis_profile_routes import router as profile_router
from app.account_diagnosis_profile_store import (
    PROFILE_REVISION_OPTION,
    collect_task_profile_corrections,
    stamp_profile_options,
)
from app.account_diagnosis_v2_routes import router as diagnosis_router
from app.db_portable import BusinessConnection

pytestmark = pytest.mark.pg
V2 = "/api/account-diagnosis/v2"
ACCOUNT = "synth_profile_paired_account"
LINK = f"https://www.douyin.com/user/{ACCOUNT}"
ALIAS = "synth_profile_alias"
ERR = "ACCOUNT_DIAGNOSIS_DEEP_ANALYSIS_UNAVAILABLE"
M1 = "20261208T1100_account_diagnosis_jobs"


@pytest.fixture
def client(registration_client, monkeypatch) -> TestClient:
    monkeypatch.setenv(V2_ENABLED_ENV, "1")
    registration_client.app.include_router(diagnosis_router)
    registration_client.app.include_router(profile_router)
    return registration_client


def _submit_http(client, headers, key, input_text=LINK):
    response = client.post(
        f"{V2}/tasks",
        json={"input": input_text, "maxCredits": 8},
        headers={**headers, "Idempotency-Key": key},
    )
    assert response.status_code == 202, response.text
    return response.json()["reportId"]


def _submit_stamped(dsn, actor, key, input_text):
    # 配对组装在现有幂等检查后接此钩子。本测试以相同钩子和真实受理服务单独执行。
    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        options = stamp_profile_options(
            conn, actor_id=actor, wallet_owner_id=actor, platform="douyin", request_options={}
        )
        assert options[PROFILE_REVISION_OPTION] > 0
        return submit_task(
            conn,
            actor_id=actor,
            input_text=input_text,
            platform="douyin",
            idempotency_key=key,
            config_version=DEFAULT_CONFIG_VERSION,
            max_credits=8,
            request_options=options,
        ).task.report_id


def _start(dsn, *, handle=None):
    lease = _acquire(dsn)
    with psycopg.connect(dsn) as raw:
        bind_canonical_account(
            BusinessConnection.postgres(raw),
            lease=lease,
            canonical_account_id=ACCOUNT,
            account_handle=handle,
        )
    _mark_stage(dsn, lease, "snapshot")
    return lease


def _snapshot_input():
    return _snapshot(
        account=_account(signature="主营：乡墅施工；服务范围：未公开"),
        videos=(
            replace(_video(1, 300, days_ago=4), aweme_id="own-1", title="建房预算"),
            replace(_video(2, 30, days_ago=4), aweme_id="own-2", title="户型避坑"),
        ),
    )


def _basic(dsn, lease, snapshot):
    base = prepare_basic_payload(snapshot, lease=lease, canonical_account_id=ACCOUNT)
    assert isinstance(base, DiagnosisReportPublication)
    with psycopg.connect(dsn) as raw:
        corrections = collect_task_profile_corrections(
            BusinessConnection.postgres(raw), lease=lease
        )
    return base, corrections


def _read(client, headers, report_id):
    response = client.get(f"{V2}/reports/{report_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _write_basic(dsn, lease, published):
    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        publish_basic_report(conn, lease=lease, report=published)
        finish_task(conn, lease=lease, status="PARTIAL", error_code=ERR)


@pytest.mark.parametrize("first", ["patch", "ddl"])
def test_profile_correction_downgrade_preserves_history_and_fences_writes(
    client, route_state, diagnosis_principals, monkeypatch, first
):
    actor = diagnosis_principals
    headers = actor.master_headers
    report_id = _submit_http(client, headers, f"profile-rollback-{first}")
    lease = _start(route_state)
    basic, _ = _basic(route_state, lease, _snapshot_input())
    _write_basic(route_state, lease, basic)
    report = _read(client, headers, report_id)
    effects = diagnosis_effects(route_state, actor.wallet_owner_id)
    path = f"{V2}/reports/{report_id}/profile-corrections"

    def patch():
        return client.patch(path, headers=headers, json={"serviceArea": None})

    with monkeypatch.context() as stopped:
        stopped.delenv(V2_ENABLED_ENV)
        assert patch().status_code == 503
        assert client.get(path, headers=headers).json() == []
        assert client.patch(path, headers=actor.outsider_headers, json={}).status_code == 404

    acquired, writer, allow_commit = Event(), Event(), Event()
    execute = BusinessConnection.execute
    migration_execute = op.execute

    def observe_write(conn, sql, params=()):
        if "IN ROW EXCLUSIVE MODE NOWAIT" in sql and "account_diagnosis_profile_corrections" in sql:
            writer.set()
        if "INSERT INTO account_diagnosis_profile_corrections" not in sql:
            return execute(conn, sql, params)
        result = execute(conn, sql, params)
        if first == "patch":
            acquired.set()
            assert allow_commit.wait(10)
        return result

    def observe_ddl(sql, *args, **kwargs):
        result = migration_execute(sql, *args, **kwargs)
        if first == "ddl" and str(sql).startswith(
            "LOCK TABLE account_diagnosis_profile_corrections"
        ):
            acquired.set()
            assert writer.wait(10)
        return result

    with monkeypatch.context() as observed, ThreadPoolExecutor(max_workers=1) as pool:
        observed.setattr(BusinessConnection, "execute", observe_write)
        observed.setattr(op, "execute", observe_ddl)
        if first == "patch":
            response = pool.submit(patch)
            try:
                assert acquired.wait(10)
                with pytest.raises(DBAPIError) as blocked:
                    _downgrade(route_state, M1)
                assert blocked.value.orig.sqlstate == "55P03"
            finally:
                allow_commit.set()
            assert response.result(timeout=10).status_code == 200
        else:
            migration = pool.submit(_downgrade, route_state, M1)
            try:
                assert acquired.wait(10)
                reads = client.get(path, headers=headers)
                assert reads.status_code == 503
                assert reads.json()["detail"]["code"] == "ACCOUNT_DIAGNOSIS_PROFILE_UNAVAILABLE"
                assert client.get(path, headers=actor.outsider_headers).status_code == 404
                denied = patch()
                assert denied.status_code == 503
                assert denied.json()["detail"]["code"] == "ACCOUNT_DIAGNOSIS_PROFILE_UNAVAILABLE"
                migration.result(timeout=10)
                with psycopg.connect(route_state) as raw:
                    assert raw.execute("SELECT version_num FROM alembic_version").fetchall() == [
                        (M1,)
                    ]
                assert client.get(path, headers=headers).status_code == 503
            finally:
                writer.set()
                try:
                    migration.result(timeout=10)
                finally:
                    _upgrade(route_state, HEAD_REVISION)
            assert client.get(path, headers=headers).json() == []
            assert patch().status_code == 200

    saved = client.get(path, headers=headers).json()
    assert [(row["field"], row["kind"], row["value"]) for row in saved] == [
        ("service_area", "unknown", None)
    ]
    with pytest.raises(DBAPIError, match="画像纠正历史必须保留") as history:
        _downgrade(route_state, M1)
    assert history.value.orig.sqlstate == "P0001"
    with psycopg.connect(route_state) as raw:
        assert raw.execute("SELECT version_num FROM alembic_version").fetchall() == [
            (HEAD_REVISION,)
        ]
    _upgrade(route_state, HEAD_REVISION)
    with monkeypatch.context() as stopped:
        stopped.delenv(V2_ENABLED_ENV)
        assert client.get(path, headers=headers).json() == saved
        assert patch().status_code == 503
    assert _read(client, headers, report_id) == report
    assert diagnosis_effects(route_state, actor.wallet_owner_id) == effects


def test_authorized_corrections_reach_next_bound_task_and_old_report_stays_stable(
    client,
    route_state,
    diagnosis_principals: DiagnosisPrincipals,
) -> None:
    principal = diagnosis_principals
    headers = principal.master_headers
    snapshot = _snapshot_input()
    first = _submit_http(client, headers, "before-edit")
    lease = _start(route_state)
    base, input_fields = _basic(route_state, lease, snapshot)
    before = prepare_profile_publication(
        base, lease=lease, snapshot=snapshot, corrections=input_fields
    )
    assert not input_fields.labels
    assert before.labels["service_area"].missing_reason == "service_area_placeholder"
    assert before.labels["persona"].missing_reason == "no_evidence"
    _write_basic(route_state, lease, before.publication)
    old = _read(client, headers, first)
    profile = old["report"]["modules"]["profile"]["data"]
    assert profile["business"]["kind"] == "observed"
    assert profile["serviceArea"]["evidenceRefs"] == ["snapshot-profile"]
    assert profile["persona"]["evidenceRefs"] == []

    endpoint = f"{V2}/reports/{first}/profile-corrections"
    assert client.get(endpoint, headers=headers).json() == []
    assert client.get(endpoint, headers=principal.outsider_headers).status_code == 404
    assert (
        client.patch(
            endpoint, headers=principal.sub_headers, json={"serviceArea": "湖州市"}
        ).status_code
        == 403
    )
    principal.set_sub_scope(client, ["account_diagnosis"])
    assert (
        client.patch(
            endpoint, headers=principal.sub_headers, json={"serviceArea": "湖州市"}
        ).status_code
        == 404
    )
    assert client.patch(endpoint, headers=headers, json={"role": "无效角色"}).status_code == 422
    response = client.patch(
        endpoint,
        headers=headers,
        json={"business": "设计施工一体", "role": "site_manager", "serviceArea": "湖州市"},
    )
    assert response.status_code == 200, response.text
    saved = {row["field"]: row for row in response.json()}
    assert response.headers["Cache-Control"] == "no-store"
    assert saved["persona"]["value"] == "construction_lead"
    assert saved["service_area"]["kind"] == "confirmed"

    second = _submit_stamped(route_state, principal.wallet_owner_id, "after-edit", ALIAS)
    cleared = client.patch(endpoint, headers=headers, json={"serviceArea": None})
    assert cleared.status_code == 200, cleared.text
    latest = {row["field"]: row for row in client.get(endpoint, headers=headers).json()}
    assert latest["service_area"]["missingReason"] == "user_unset"
    assert latest["business"] == saved["business"]

    lease = _start(route_state, handle=ALIAS)
    base, input_fields = _basic(route_state, lease, snapshot)
    composed = prepare_profile_publication(
        base, lease=lease, snapshot=snapshot, corrections=input_fields
    )
    _write_basic(route_state, lease, composed.publication)
    fresh = _read(client, headers, second)
    assert fresh["report"]["modules"]["profile"]["data"]["serviceArea"]["text"] == "湖州市"
    ref = saved["service_area"]["evidenceRef"]
    evidence = client.get(f"{V2}/reports/{second}/evidence/{ref}", headers=headers).json()
    assert (evidence["snapshotVersion"], evidence["evidence"]["source"]) == (1, "authorized")
    assert evidence["evidence"]["coveredFields"] == ["profileCorrection", "service_area"]
    assert client.get(f"{V2}/reports/{first}/evidence/{ref}", headers=headers).status_code == 404

    third = _submit_stamped(route_state, principal.wallet_owner_id, "after-explicit-clear", LINK)
    lease = _start(route_state)
    base, input_fields = _basic(route_state, lease, snapshot)
    composed = prepare_profile_publication(
        base, lease=lease, snapshot=snapshot, corrections=input_fields
    )
    assert composed.labels["service_area"].missing_reason == "user_unset"
    _write_basic(route_state, lease, composed.publication)
    cleared_area = _read(client, headers, third)["report"]["modules"]["profile"]["data"][
        "serviceArea"
    ]
    assert cleared_area["kind"] == "unknown" and cleared_area["evidenceRefs"] == [
        latest["service_area"]["evidenceRef"]
    ]
    assert _read(client, headers, first) == old
    assert _read(client, headers, second) == fresh


def _captured_media(lease, snapshot):
    rows = (
        ("voice-real", "own-1", 10),
        ("voice-digital", "own-1", 30),
        ("real-other", "own-2", 10),
        ("digital-other", "own-2", 200),
    )
    media = tuple(
        DiagnosisEvidenceGrant(
            lease.report_id,
            lease.task_id,
            lease.wallet_owner_id,
            ACCOUNT,
            DiagnosisEvidence(
                evidenceId=ref,
                platform="douyin",
                canonicalAccountId=ACCOUNT,
                canonicalVideoId=video,
                source="media",
                capturedAt=snapshot.collected_at,
                timeMs=stamp,
                coveredFields=("sourceProvenance",),
            ),
        )
        for ref, video, stamp in rows
    )
    return (
        *media,
        DiagnosisEvidenceGrant(
            lease.report_id,
            lease.task_id,
            lease.wallet_owner_id,
            ACCOUNT,
            DiagnosisEvidence(
                evidenceId="brand-context",
                platform="douyin",
                canonicalAccountId=ACCOUNT,
                canonicalVideoId="own-2",
                source="authorized",
                capturedAt=snapshot.collected_at,
                coveredFields=("contentGoal",),
            ),
        ),
    )


def test_profile_stage_uses_current_grants_and_reads_null_score_over_http(
    client,
    route_state,
    diagnosis_principals: DiagnosisPrincipals,
) -> None:
    headers = diagnosis_principals.master_headers
    report_id = _submit_http(client, headers, "profile-evaluation-stage")
    snapshot = _snapshot_input()
    lease = _start(route_state)
    base, corrections = _basic(route_state, lease, snapshot)
    media = _captured_media(lease, snapshot)
    raw = base.report.model_dump(mode="json")
    raw.update(analysisStage="own_analysis", completeness="partial")
    raw["coverage"]["ownAnalyzed"] = 2
    raw["evidence"].extend(grant.evidence for grant in media)
    raw["modules"]["ownComparison"] = {
        "status": "available",
        "data": {
            "high": [
                {
                    "canonicalAccountId": ACCOUNT,
                    "canonicalVideoId": "own-1",
                    "evidenceRefs": ["voice-real"],
                }
            ],
            "low": [
                {
                    "canonicalAccountId": ACCOUNT,
                    "canonicalVideoId": "own-2",
                    "evidenceRefs": ["real-other"],
                }
            ],
        },
    }
    staged = DiagnosisReportPublication(validate_report_document(raw), (*base.grants, *media))
    observations = {
        "own-1": (
            WorkObservation(
                "media_provenance",
                "voice-real",
                format=WorkFormat.REAL_PERSON_TALKING,
                segment_id="clip",
            ),
            WorkObservation(
                "media_provenance",
                "voice-digital",
                format=WorkFormat.DIGITAL_HUMAN_TALKING,
                segment_id="clip",
            ),
        ),
        "own-2": (
            WorkObservation(
                "media_provenance",
                "real-other",
                format=WorkFormat.REAL_PERSON_TALKING,
                segment_id="clip-a",
            ),
            WorkObservation(
                "media_provenance",
                "digital-other",
                format=WorkFormat.DIGITAL_HUMAN_TALKING,
                segment_id="clip-b",
            ),
        ),
    }
    segments = (
        CollectedSegment("own-1", "clip", 0, 50),
        CollectedSegment("own-2", "clip-a", 0, 50),
        CollectedSegment("own-2", "clip-b", 180, 240),
    )
    a = ContentEvidence("voice-real", "own-1", Source.VISUAL)
    b = ContentEvidence("voice-digital", "own-1", Source.OCR)
    sample = RubricSample(
        "own-1",
        (
            CheckObservation(1, True, (a,)),
            CheckObservation(2, True, (a,)),
            CheckObservation(2, False, (b,)),
        ),
    )

    exempt = RubricSample(
        "own-2",
        not_applicable_evidence=(ContentEvidence("brand-context", "own-2", Source.CONTEXT),),
    )

    def project(payload=staged, scopes=segments, samples=(sample,)):
        return prepare_profile_publication(
            payload,
            lease=lease,
            snapshot=snapshot,
            corrections=corrections,
            work_observations=observations,
            segments=scopes,
            rubric_samples={Dimension.HOOK: samples, Dimension.CALL_TO_ACTION: (exempt,)},
        )

    with pytest.raises(ValueError, match="片段范围"):
        project(scopes=(replace(segments[0], end_ms=20), *segments[1:]))
    with pytest.raises(ValueError, match="唯一作品标识"):
        project(samples=(sample, sample))
    for edited in (
        replace(media[0], task_id="unrelated"),
        replace(
            media[0], evidence=media[0].evidence.model_copy(update={"canonicalVideoId": "own-2"})
        ),
        replace(
            media[0], evidence=media[0].evidence.model_copy(update={"canonicalAccountId": "other"})
        ),
        replace(media[0], evidence=media[0].evidence.model_copy(update={"platform": "kuaishou"})),
    ):
        with pytest.raises(ValueError, match="授权采集记录"):
            project(DiagnosisReportPublication(staged.report, (*base.grants, edited, *media[1:])))
    duplicate = staged.report.model_copy(deep=True)
    duplicate.modules.ownComparison.data.low = duplicate.modules.ownComparison.data.high
    with pytest.raises(ValueError, match="不能重复"):
        project(DiagnosisReportPublication(duplicate, staged.grants))

    artifact = project()
    assert artifact.content_mix.sample_size == 2 and artifact.content_mix.format_conflict_count == 1
    classified = {item.canonical_video_id: item for item in artifact.content_mix.works}
    assert not classified["own-1"].formats
    assert {label.value for label in classified["own-2"].formats} == {
        WorkFormat.REAL_PERSON_TALKING,
        WorkFormat.DIGITAL_HUMAN_TALKING,
    }
    assert [item.reason for item in artifact.evaluations[0].issues] == [
        "conflicting_check_evidence",
        "missing_check_evidence",
        "missing_check_evidence",
    ]
    assert (artifact.evaluations[1].status, artifact.evaluations[1].applicable_count) == (
        "not_applicable",
        0,
    )
    basic = prepare_profile_publication(
        base, lease=lease, snapshot=snapshot, corrections=corrections
    )
    with psycopg.connect(route_state) as raw_conn:
        publish_basic_report(
            BusinessConnection.postgres(raw_conn), lease=lease, report=basic.publication
        )
    old = _read(client, headers, report_id)
    assert old["snapshotVersion"] == 1
    assert (
        client.get(f"{V2}/reports/{report_id}/evidence/voice-real", headers=headers).status_code
        == 404
    )
    with pytest.raises(ValueError, match="实际进度"), psycopg.connect(route_state) as raw_conn:
        finish_task(
            BusinessConnection.postgres(raw_conn),
            lease=lease,
            status="PARTIAL",
            error_code=ERR,
            report=artifact.publication,
        )
    assert _read(client, headers, report_id) == old
    _mark_stage(route_state, lease, "own_analysis")
    wrong = artifact.publication.report.model_copy(deep=True)
    wrong.coverage.ownAnalyzed = 1
    with pytest.raises(ValueError, match="覆盖数量"), psycopg.connect(route_state) as raw_conn:
        finish_task(
            BusinessConnection.postgres(raw_conn),
            lease=lease,
            status="PARTIAL",
            error_code=ERR,
            report=DiagnosisReportPublication(wrong, artifact.publication.grants),
        )
    assert _read(client, headers, report_id) == old
    with psycopg.connect(route_state) as raw_conn:
        result = finish_task(
            BusinessConnection.postgres(raw_conn),
            lease=lease,
            status="PARTIAL",
            error_code=ERR,
            report=artifact.publication,
        )
    assert result.billed_credits == 0
    saved = _read(client, headers, report_id)
    assert saved["snapshotVersion"] == 2
    assert saved["report"]["coverage"]["ownAnalyzed"] == 2
    assert saved["report"]["contentRubricVersion"] == RUBRIC_VERSION
    rating = saved["report"]["modules"]["contentEvaluation"]
    assert rating["missingReasons"] == ["conflicting_check_evidence", "missing_check_evidence"]
    assert rating["data"][0]["score"] is None
    assert rating["data"][1]["status"] == "not_applicable" and rating["data"][1]["score"] is None
    conflict = next(row for row in saved["report"]["findings"] if "来源存在冲突" in row["text"])
    assert conflict["evidenceRefs"] == ["voice-real", "voice-digital"]
    for ref in conflict["evidenceRefs"]:
        evidence = client.get(f"{V2}/reports/{report_id}/evidence/{ref}", headers=headers).json()
        assert (evidence["snapshotVersion"], evidence["evidence"]["canonicalVideoId"]) == (
            2,
            "own-1",
        )
