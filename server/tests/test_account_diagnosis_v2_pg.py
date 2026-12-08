"""实际客户路由、异步服务和 PostgreSQL 的配对验收。"""

# pytest 通过参数名注入导入的夹具。
# ruff: noqa: F811
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from account_diagnosis_v2_fixtures import (
    V1_REPORT_ID,
    DiagnosisPrincipals,
    diagnosis_effects,
    diagnosis_principals,  # noqa: F401
)
from fastapi.testclient import TestClient
from test_account_diagnosis_pg import _L2Client
from test_account_diagnosis_report_writes_pg import _acquire, _mark_stage, _report_and_grants
from test_customer_registration import (
    client as registration_client,  # noqa: F401
)
from test_customer_registration import registration_dsn, route_state  # noqa: F401

from app.account_diagnosis_contract import prepare_report_snapshot, validate_report_document
from app.account_diagnosis_entitlement import release_free_quota
from app.account_diagnosis_job import (
    PHASES,
    V2_ENABLED_ENV,
    bind_canonical_account,
    finish_task,
    publish_basic_report,
)
from app.db_portable import BusinessConnection
from app.generation_worker import run_pg_worker_once
from app.main import app
from app.storage import FakeStorageAdapter

pytestmark = pytest.mark.pg

V1 = "/api/account-diagnosis"
V2 = f"{V1}/v2"
CANONICAL_ID = "synthetic_douyin_account_ad02"
ACCOUNT_LINK = f"https://www.douyin.com/user/{CANONICAL_ID}"
ALIAS = "unknown_alias"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv(V2_ENABLED_ENV, "1")
    return TestClient(app, client=("127.0.0.1", 50000))


def _submit(client, headers, key, input_text=ACCOUNT_LINK, max_credits=8):
    return client.post(
        f"{V2}/tasks",
        headers={**headers, "Idempotency-Key": key},
        json={"input": input_text, "maxCredits": max_credits},
    )


def _assert_error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["detail"]["code"] == code, response.text


def test_v2_openapi_exposes_typed_reports_quotes_and_task_replays(client):
    schema = client.get("/openapi.json").json()
    paths = schema["paths"]
    post = paths[f"{V2}/tasks"]["post"]
    response_schema = {
        "$ref": "#/components/schemas/DiagnosisTaskSubmissionResponse",
    }
    for status in ("200", "202"):
        assert post["responses"][status]["content"]["application/json"]["schema"] == response_schema
    assert post["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/DiagnosisTaskRequest",
    }
    assert any(p["name"] == "Idempotency-Key" and p["required"] for p in post["parameters"])
    shared_errors = {"401", "403", "422", "500", "503"}
    assert set(post["responses"]) == shared_errors | {"200", "202", "402", "404", "409", "429"}
    assert set(paths[f"{V2}/quote"]["get"]["responses"]) == shared_errors | {"200"}
    for suffix, method in (
        ("tasks/{task_id}", "get"),
        ("tasks/{task_id}/cancel", "post"),
        ("reports/{report_id}", "get"),
        ("reports/{report_id}/evidence/{evidence_id}", "get"),
    ):
        assert set(paths[f"{V2}/{suffix}"][method]["responses"]) == shared_errors | {"200", "404"}
    assert {
        entry["$ref"]
        for entry in post["responses"]["422"]["content"]["application/json"]["schema"]["anyOf"]
    } == {
        "#/components/schemas/DiagnosisValidationErrorResponse",
        "#/components/schemas/DiagnosisBusinessErrorResponse",
    }
    assert set(paths[f"{V2}/reports/{{report_id}}"]["get"]["responses"]["500"]["content"]) == {
        "application/json",
        "text/plain",
    }
    assert f"{V2}/quote" in paths and f"{V2}/tasks/{{task_id}}/cancel" in paths
    assert f"{V2}/reports/{{report_id}}/evidence/{{evidence_id}}" in paths
    report = schema["components"]["schemas"]["DiagnosisReportResponse"]
    assert (
        report["properties"]["report"]["$ref"] == "#/components/schemas/DiagnosisReportDocumentV2"
    )
    assert len(schema["components"]["schemas"]["DiagnosisModules"]["properties"]) == 12
    assert {"get", "post"} <= paths[V1].keys()


def test_v2_report_scope_stable_links_and_atomic_delivery(
    client,
    route_state,
    diagnosis_principals: DiagnosisPrincipals,
    monkeypatch,
):
    actors = diagnosis_principals
    master = actors.master_headers

    def effects():
        return diagnosis_effects(route_state, actors.wallet_owner_id)

    original = effects()
    _assert_error(client.get(f"{V2}/quote"), 401, "SESSION_TOKEN_REQUIRED")
    quote = client.get(f"{V2}/quote", headers=master)
    assert quote.json() == {"enabled": True, "freeQuota": False, "member": True, "priceCredits": 8}
    assert quote.headers["Cache-Control"] == "no-store"

    _assert_error(
        _submit(client, master, "price-rejected", max_credits=0),
        409,
        "ACCOUNT_DIAGNOSIS_QUOTE_CHANGED",
    )
    _assert_error(
        _submit(client, master, "invalid-target", input_text="这不是账号链接"),
        422,
        "ACCOUNT_LINK_UNSUPPORTED",
    )
    validation = client.post(
        f"{V2}/tasks",
        headers=master,
        json={"input": ACCOUNT_LINK, "maxCredits": "8"},
    )
    assert validation.status_code == 422
    assert {tuple(issue["loc"]) for issue in validation.json()["detail"]} == {
        ("header", "Idempotency-Key"),
        ("body", "maxCredits"),
    }
    _assert_error(
        client.post(
            f"{V2}/tasks",
            headers={**master, "Idempotency-Key": "invalid-platform"},
            json={"input": ACCOUNT_LINK, "platform": "unsupported", "maxCredits": 8},
        ),
        422,
        "ACCOUNT_DIAGNOSIS_UNSUPPORTED_PLATFORM",
    )
    assert effects() == original
    submitted = _submit(client, master, "original-key")
    assert submitted.status_code == 202, submitted.text
    task = submitted.json()
    assert task["status"] == "QUEUED" and not task["reportAvailable"]
    task_path = f"{V2}/tasks/{task['taskId']}"
    report_path = f"{V2}/reports/{task['reportId']}"
    evidence_path = f"{report_path}/evidence/own-frame"
    assert [phase["name"] for phase in task["stages"]] == list(PHASES)
    assert effects().wallet == (92, 8)
    _assert_error(
        _submit(client, master, "original-key", input_text=ALIAS),
        409,
        "ACCOUNT_DIAGNOSIS_IDEMPOTENCY_CONFLICT",
    )
    _assert_error(
        client.get(report_path, headers=master), 404, "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND"
    )

    lease = _acquire(route_state)
    with psycopg.connect(route_state) as raw:
        bind_canonical_account(
            BusinessConnection.postgres(raw),
            lease=lease,
            canonical_account_id=CANONICAL_ID,
        )
    _mark_stage(route_state, lease, "snapshot")
    basic_doc, grants = _report_and_grants(lease, task["reportId"])
    broken_basic = basic_doc.model_copy(deep=True)
    del broken_basic.modules
    unready = effects()
    with pytest.raises(ValueError, match="modules"), psycopg.connect(route_state) as raw:
        publish_basic_report(
            BusinessConnection.postgres(raw),
            lease=lease,
            report=prepare_report_snapshot(broken_basic, grants),
        )
    assert effects() == unready
    assert not client.get(task_path, headers=master).json()["reportAvailable"]
    _assert_error(
        client.get(report_path, headers=master), 404, "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND"
    )
    with psycopg.connect(route_state) as raw:
        publish_basic_report(
            BusinessConnection.postgres(raw),
            lease=lease,
            report=prepare_report_snapshot(basic_doc, grants),
        )
    basic_response = client.get(report_path, headers=master)
    assert basic_response.status_code == 200, basic_response.text
    basic = basic_response.json()
    assert basic["snapshotVersion"] == 1 and basic["kind"] == "basic"
    assert basic["report"]["completeness"] == "basic_only"
    assert basic["report"]["missingReasons"] == ["ACCOUNT_DIAGNOSIS_DEEP_ANALYSIS_UNAVAILABLE"]
    assert basic["report"]["modules"]["ownComparison"]["missingReasons"] == ["尚未完成深度分析。"]
    running = client.get(task_path, headers=master).json()
    assert running["status"] == "RUNNING" and running["reportAvailable"]
    assert running["stages"][0]["processed"] == basic["report"]["legacyScore"]["sample_size"] == 2
    assert client.get(evidence_path, headers=master).json()["evidence"]["timeMs"] == 0
    invalid_version = client.get(evidence_path, headers=master, params={"snapshotVersion": 0})
    assert invalid_version.status_code == 422
    assert invalid_version.json()["detail"][0]["loc"] == ["query", "snapshotVersion"]
    _assert_error(
        client.get(f"{report_path}/evidence/forged", headers=master),
        404,
        "ACCOUNT_DIAGNOSIS_EVIDENCE_NOT_FOUND",
    )

    def own_scope_denials(headers, status, task_code, report_code):
        before = effects()
        _assert_error(client.get(task_path, headers=headers), status, task_code)
        _assert_error(client.post(f"{task_path}/cancel", headers=headers), status, task_code)
        _assert_error(client.get(report_path, headers=headers), status, report_code)
        _assert_error(client.get(evidence_path, headers=headers), status, report_code)
        assert effects() == before

    disabled = "SUB_ACCOUNT_FEATURE_DISABLED"
    task_missing = "ACCOUNT_DIAGNOSIS_TASK_NOT_FOUND"
    report_missing = "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND"
    own_scope_denials({}, 401, "SESSION_TOKEN_REQUIRED", "SESSION_TOKEN_REQUIRED")
    _assert_error(client.get(f"{V2}/tasks/forged", headers=master), 404, task_missing)
    _assert_error(client.get(f"{V2}/reports/forged", headers=master), 404, report_missing)
    own_scope_denials(actors.sub_headers, 403, disabled, disabled)
    own_scope_denials(actors.outsider_headers, 404, task_missing, report_missing)
    before = effects()
    _assert_error(_submit(client, actors.sub_headers, "original-key"), 403, disabled)
    actors.set_sub_scope(client, ["account_diagnosis"])
    own_scope_denials(actors.sub_headers, 404, task_missing, report_missing)
    _assert_error(_submit(client, actors.sub_headers, "original-key"), 404, task_missing)
    _assert_error(
        _submit(client, actors.sub_headers, "different-key"),
        409,
        "ACCOUNT_DIAGNOSIS_IN_PROGRESS",
    )
    assert effects() == before

    for phase in PHASES[1:]:
        _mark_stage(route_state, lease, phase)
    final_doc, grants = _report_and_grants(lease, task["reportId"], complete=True)
    publication = prepare_report_snapshot(final_doc, grants)
    missing_modules = final_doc.model_copy(deep=True)
    del missing_modules.modules
    empty = final_doc.model_copy(deep=True)
    empty.legacyScore.sample_size = 0
    empty.coverage = empty.coverage.model_copy(
        update=dict.fromkeys(
            (
                "ownTarget",
                "ownAnalyzed",
                "benchmarkTarget",
                "benchmarkFound",
                "referenceTarget",
                "referenceAnalyzed",
            ),
            0,
        )
    )
    comparison = empty.modules.ownComparison.data
    assert comparison is not None
    comparison.high.clear()
    comparison.low.clear()
    for module in (
        empty.modules.benchmarkAccounts,
        empty.modules.referenceWorks,
        empty.modules.actionCards,
    ):
        assert module.data is not None
        module.data.clear()
    mismatched = final_doc.model_copy(deep=True)
    mismatched.legacyScore.sample_size += 1
    wrong_evidence = final_doc.model_copy(deep=True)
    wrong_evidence.evidence[0] = wrong_evidence.evidence[0].model_copy(update={"timeMs": 20})
    for invalid, reason in (
        (missing_modules, "modules"),
        (empty, "完整报告须提供自身高低对比"),
        (mismatched, "基础报告样本数与采集阶段不一致"),
        (wrong_evidence, "授权采集记录"),
    ):
        with pytest.raises(ValueError, match=reason), psycopg.connect(route_state) as raw:
            finish_task(
                BusinessConnection.postgres(raw),
                lease=lease,
                status="SUCCEEDED",
                report=prepare_report_snapshot(invalid, grants),
            )
        assert client.get(report_path, headers=master).json() == basic
        assert effects() == before
    with pytest.raises(RuntimeError, match="测试回滚"), psycopg.connect(route_state) as raw:
        finish_task(
            BusinessConnection.postgres(raw), lease=lease, status="SUCCEEDED", report=publication
        )
        raise RuntimeError("测试回滚")
    assert client.get(report_path, headers=master).json() == basic
    assert effects() == before

    with psycopg.connect(route_state) as raw:
        finish_task(
            BusinessConnection.postgres(raw), lease=lease, status="SUCCEEDED", report=publication
        )
    final = client.get(report_path, headers=master).json()
    assert final["reportId"] == task["reportId"] and final["snapshotVersion"] == 2
    assert final["report"] == final_doc.model_dump(mode="json")
    assert client.get(task_path, headers=master).json()["billedCredits"] == 8
    _assert_error(
        client.get(evidence_path, headers=master, params={"snapshotVersion": 1}),
        404,
        "ACCOUNT_DIAGNOSIS_EVIDENCE_NOT_FOUND",
    )
    assert (
        client.get(evidence_path, headers=master, params={"snapshotVersion": 2}).status_code == 200
    )
    closed = effects()
    assert closed.wallet == (92, 0)
    assert closed.free_grants == original.free_grants
    assert [row[0] for row in closed.ledger] == ["RESERVE", "SETTLE"]
    assert len(closed.jobs) == 1 and len(closed.snapshots) == 2 and len(closed.operations) == 1
    for key, disposition in (("original-key", "idempotent"), ("cache-key", "cached")):
        replay = _submit(client, master, key)
        assert replay.status_code == 200, replay.text
        assert replay.json()["taskId"] == task["taskId"]
        assert replay.json()["reportId"] == task["reportId"]
        assert replay.json()["disposition"] == disposition
    actors.set_sub_scope(client, ["viral_data"])
    _assert_error(_submit(client, actors.sub_headers, "cache-key"), 403, disabled)
    _assert_error(_submit(client, actors.sub_headers, "fresh-cache-input"), 403, disabled)
    assert effects() == closed

    monkeypatch.setenv(V2_ENABLED_ENV, "0")
    assert client.get(f"{V2}/quote", headers=master).json()["enabled"] is False
    _assert_error(
        _submit(client, master, "disabled-new", "new_adjusted_account"),
        503,
        "ACCOUNT_DIAGNOSIS_V2_DISABLED",
    )
    assert _submit(client, master, "original-key").status_code == 200
    assert client.get(report_path, headers=master).json() == final
    assert client.get(evidence_path, headers=master).status_code == 200
    assert client.post(f"{task_path}/cancel", headers=master).json()["status"] == "SUCCEEDED"
    assert effects() == closed

    historic = f"{V1}/{V1_REPORT_ID}"
    assert client.get(historic, headers=master).json()["report"] == {"score": 64}
    assert client.get(historic, headers=actors.sub_headers).status_code == 200
    _assert_error(client.get(historic, headers=actors.outsider_headers), 404, "REPORT_NOT_FOUND")
    assert [item["id"] for item in client.get(V1, headers=master).json()["items"]] == [V1_REPORT_ID]
    assert client.get(f"{V1}/availability", headers=master).json()["enabled"] is True
    _assert_error(client.get(f"{V2}/reports/{V1_REPORT_ID}", headers=master), 404, report_missing)


@pytest.mark.parametrize("free_alias", [False, True], ids=["paid-hold", "free-hold"])
def test_v2_late_alias_reuses_source_snapshot_without_charge(
    client,
    route_state,
    diagnosis_principals: DiagnosisPrincipals,
    free_alias: bool,
):
    master = diagnosis_principals.master_headers
    owner = diagnosis_principals.wallet_owner_id
    origin = _submit(client, master, "original-key").json()
    lease = _acquire(route_state)
    with psycopg.connect(route_state) as raw:
        bind_canonical_account(
            BusinessConnection.postgres(raw),
            lease=lease,
            canonical_account_id=CANONICAL_ID,
        )
    for phase in PHASES:
        _mark_stage(route_state, lease, phase)
    publication = prepare_report_snapshot(
        *_report_and_grants(lease, origin["reportId"], complete=True)
    )
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        finish_task(conn, lease=lease, status="SUCCEEDED", report=publication)
        if free_alias:
            release_free_quota(conn, owner_id=owner, report_id=V1_REPORT_ID)
    before = diagnosis_effects(route_state, owner)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(_submit, client, master, "alias-key", ALIAS) for _ in range(2)]
        accepted = [future.result() for future in futures]
    assert all(response.status_code == 202 for response in accepted)
    alias, replay = (response.json() for response in accepted)
    assert alias["taskId"] == replay["taskId"]
    assert alias["reportId"] == replay["reportId"] != origin["reportId"]
    assert {alias["disposition"], replay["disposition"]} == {"created", "idempotent"}
    assert alias["isFree"] == free_alias
    alias_path = f"{V2}/reports/{alias['reportId']}"
    origin_path = f"{V2}/reports/{origin['reportId']}"
    alias_lease = _acquire(route_state)
    pending = diagnosis_effects(route_state, owner)
    assert pending.wallet == ((92, 0) if free_alias else (84, 8))
    if free_alias:
        assert pending.free_grants == [(alias["reportId"],)]
    with pytest.raises(RuntimeError, match="测试回滚"), psycopg.connect(route_state) as raw:
        bound = bind_canonical_account(
            BusinessConnection.postgres(raw),
            lease=alias_lease,
            canonical_account_id=CANONICAL_ID,
            account_handle=ALIAS,
        )
        assert bound.report_available
        raise RuntimeError("测试回滚")
    _assert_error(
        client.get(alias_path, headers=master),
        404,
        "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND",
    )
    assert diagnosis_effects(route_state, owner) == pending

    with psycopg.connect(route_state) as raw:
        finished = bind_canonical_account(
            BusinessConnection.postgres(raw),
            lease=alias_lease,
            canonical_account_id=CANONICAL_ID,
            account_handle=ALIAS,
        )
    assert finished.status == "SUCCEEDED" and finished.report_available
    assert finished.report_id == alias["reportId"] and finished.billed_credits == 0
    origin_doc, alias_doc = (
        client.get(path, headers=master).json() for path in (origin_path, alias_path)
    )
    assert alias_doc == {**origin_doc, "reportId": alias["reportId"], "taskId": alias["taskId"]}
    evidence_path = f"{alias_path}/evidence/peer-frame?snapshotVersion=2"
    assert client.get(evidence_path, headers=master).json()["evidence"]["timeMs"] == 1000
    _assert_error(
        client.get(evidence_path, headers=diagnosis_principals.outsider_headers),
        404,
        "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND",
    )
    after = diagnosis_effects(route_state, owner)
    assert after.wallet == before.wallet and after.free_grants == before.free_grants
    assert after.snapshots == before.snapshots
    assert {job[2] for job in after.jobs} == {before.jobs[0][2]}
    assert [row[0] for row in after.ledger] == (
        ["RESERVE", "SETTLE"] if free_alias else ["RESERVE", "SETTLE", "RESERVE", "RELEASE"]
    )
    assert len(after.operations) == (1 if free_alias else 2)
    assert _submit(client, master, "alias-key", ALIAS).json()["billedCredits"] == 0
    assert diagnosis_effects(route_state, owner) == after


def test_v2_http_switch_closes_admission_and_worker_converges_to_v1(
    client,
    route_state,
    diagnosis_principals: DiagnosisPrincipals,
    monkeypatch,
):
    actors = diagnosis_principals
    actors.set_sub_scope(client, ["account_diagnosis"])
    monkeypatch.setattr(
        "app.account_diagnosis_basic_worker.account_diagnosis_client_from_settings",
        lambda _conn: _L2Client(),
    )
    monkeypatch.setattr(
        "app.account_diagnosis.account_diagnosis_client_from_settings",
        lambda _conn: _L2Client(),
    )
    monkeypatch.setenv("ACCOUNT_DIAGNOSIS_LLM_DISABLED", "1")
    sub = actors.sub_headers
    submitted = _submit(client, sub, "accepted-before-close")
    assert submitted.status_code == 202, submitted.text
    task = submitted.json()
    reserved = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert reserved.wallet == (92, 8)

    monkeypatch.setenv(V2_ENABLED_ENV, "0")
    assert client.get(f"{V2}/quote", headers=sub).json()["enabled"] is False
    assert client.get(f"{V1}/availability", headers=sub).json()["enabled"] is True
    replay = _submit(client, sub, "accepted-before-close")
    assert replay.status_code == 202 and replay.json()["taskId"] == task["taskId"]
    _assert_error(_submit(client, sub, "not-accepted"), 503, "ACCOUNT_DIAGNOSIS_V2_DISABLED")
    assert diagnosis_effects(route_state, actors.wallet_owner_id) == reserved

    assert (
        run_pg_worker_once(
            worker_id="diagnosis-v2-http",
            storage=FakeStorageAdapter(provider="fake", bucket="ad02"),
            max_tasks=1,
        )
        == 1
    )
    task_path = f"{V2}/tasks/{task['taskId']}"
    current = client.get(task_path, headers=sub).json()
    assert current["reportId"] == task["reportId"]
    assert current["status"] == "PARTIAL" and current["reportAvailable"]
    assert current["billedCredits"] == 0
    _assert_error(
        client.get(task_path, headers=actors.master_headers),
        404,
        "ACCOUNT_DIAGNOSIS_TASK_NOT_FOUND",
    )
    report = client.get(f"{V2}/reports/{task['reportId']}", headers=sub).json()["report"]
    assert report["dataLevel"] == "L2"
    assert report["missingReasons"] == ["ACCOUNT_DIAGNOSIS_DEEP_ANALYSIS_UNAVAILABLE"]
    converged = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert converged.wallet == (100, 0)
    assert converged.free_grants == reserved.free_grants
    assert [row[0] for row in converged.ledger] == ["RESERVE", "RELEASE"]

    v1 = client.post(
        V1,
        headers={**sub, "Idempotency-Key": "fallback-v1"},
        json={"input": ACCOUNT_LINK},
    )
    assert v1.status_code == 200, v1.text
    legacy = v1.json()
    assert legacy["status"] == "SUCCEEDED"
    for field in ("score", "rating", "dimensions", "risks"):
        assert legacy["report"][field] == report["legacyScore"][field]
    assert client.get(f"{V1}/{legacy['id']}", headers=sub).json()["report"] == legacy["report"]


def test_v2_http_cancels_accepted_task_while_disabled(
    client,
    route_state,
    diagnosis_principals: DiagnosisPrincipals,
    monkeypatch,
):
    actors = diagnosis_principals
    master = actors.master_headers
    submitted = _submit(client, master, "cancel-after-close")
    assert submitted.status_code == 202, submitted.text
    queued = submitted.json()
    assert diagnosis_effects(route_state, actors.wallet_owner_id).wallet == (92, 8)

    monkeypatch.setenv(V2_ENABLED_ENV, "0")
    path = f"{V2}/tasks/{queued['taskId']}/cancel"
    response = client.post(path, headers=master)
    assert response.status_code == 200, response.text
    canceled = response.json()
    assert canceled["status"] == "CANCELED" and not canceled["reportAvailable"]
    assert canceled["reportId"] == queued["reportId"] and canceled["billedCredits"] == 0
    after = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert after.wallet == (100, 0)
    assert after.free_grants == [(V1_REPORT_ID,)]
    assert [row[0] for row in after.ledger] == ["RESERVE", "RELEASE"]
    assert client.post(path, headers=master).json() == canceled
    assert diagnosis_effects(route_state, actors.wallet_owner_id) == after


@pytest.mark.parametrize("free", [False, True], ids=["paid-hold", "free-hold"])
def test_v2_partial_with_evidenced_content_releases_reservation(
    client,
    route_state,
    diagnosis_principals: DiagnosisPrincipals,
    free: bool,
):
    actor = diagnosis_principals
    owner = actor.wallet_owner_id
    headers = actor.master_headers
    if free:
        with psycopg.connect(route_state) as raw:
            release_free_quota(
                BusinessConnection.postgres(raw), owner_id=owner, report_id=V1_REPORT_ID
            )
    submitted = _submit(client, headers, "insufficient-peer-samples")
    assert submitted.status_code == 202, submitted.text
    task = submitted.json()
    assert task["isFree"] == free
    report_path = f"{V2}/reports/{task['reportId']}"
    lease = _acquire(route_state)
    with psycopg.connect(route_state) as raw:
        bind_canonical_account(
            BusinessConnection.postgres(raw),
            lease=lease,
            canonical_account_id=CANONICAL_ID,
        )
    _mark_stage(route_state, lease, "snapshot")
    with psycopg.connect(route_state) as raw:
        publish_basic_report(
            BusinessConnection.postgres(raw),
            lease=lease,
            report=prepare_report_snapshot(*_report_and_grants(lease, task["reportId"])),
        )
    _mark_stage(route_state, lease, "own_analysis")
    full, grants = _report_and_grants(lease, task["reportId"], complete=True)
    doc = full.model_dump(mode="json")
    doc.update(
        completeness="partial",
        analysisStage="own_analysis",
        missingReasons=["ACCOUNT_DIAGNOSIS_DEEP_ANALYSIS_UNAVAILABLE"],
    )
    doc["coverage"].update(benchmarkFound=0, referenceAnalyzed=0)
    doc["evidence"] = [
        entry for entry in doc["evidence"] if entry["canonicalAccountId"] == CANONICAL_ID
    ]
    for module in ("benchmarkAccounts", "referenceWorks", "actionCards"):
        doc["modules"][module] = {
            "status": "unavailable",
            "missingReasons": ["未找到可验证的同行样本。"],
        }
    partial = validate_report_document(doc)
    before = diagnosis_effects(route_state, owner)
    assert before.wallet == ((100, 0) if free else (92, 8))
    assert before.free_grants == ([(task["reportId"],)] if free else [(V1_REPORT_ID,)])
    broken = partial.model_copy(deep=True)
    del broken.modules
    with pytest.raises(ValueError, match="modules"), psycopg.connect(route_state) as raw:
        finish_task(
            BusinessConnection.postgres(raw),
            lease=lease,
            status="PARTIAL",
            report=prepare_report_snapshot(broken, grants),
            error_code="ACCOUNT_DIAGNOSIS_DEEP_ANALYSIS_UNAVAILABLE",
        )
    assert diagnosis_effects(route_state, owner) == before
    assert client.get(report_path, headers=headers).json()["snapshotVersion"] == 1
    with psycopg.connect(route_state) as raw:
        finished = finish_task(
            BusinessConnection.postgres(raw),
            lease=lease,
            status="PARTIAL",
            report=prepare_report_snapshot(partial, grants),
            error_code="ACCOUNT_DIAGNOSIS_DEEP_ANALYSIS_UNAVAILABLE",
        )
    response = client.get(report_path, headers=headers)
    assert response.status_code == 200, response.text
    assert finished.status == "PARTIAL" and finished.billed_credits == 0
    saved = response.json()
    assert saved["reportId"] == task["reportId"] and saved["snapshotVersion"] == 2
    assert saved["report"]["coverage"]["ownAnalyzed"] == 2
    assert saved["report"]["modules"]["referenceWorks"]["missingReasons"] == [
        "未找到可验证的同行样本。"
    ]
    after = diagnosis_effects(route_state, owner)
    assert after.wallet == (100, 0)
    assert after.free_grants == ([] if free else [(V1_REPORT_ID,)])
    assert [entry[0] for entry in after.ledger] == ([] if free else ["RESERVE", "RELEASE"])
