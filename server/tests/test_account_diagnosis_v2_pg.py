"""实际客户路由、异步服务和 PostgreSQL 的配对验收。"""

# pytest 通过参数名注入导入的夹具。
# ruff: noqa: F811
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from statistics import median

import psycopg
import pytest
from account_diagnosis_v2_fixtures import (
    V1_REPORT_ID,
    DiagnosisPrincipals,
    diagnosis_effects,
    diagnosis_principals,  # noqa: F401
)
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from test_account_diagnosis_media_analysis import storage, videos  # noqa: F401
from test_account_diagnosis_pg import _L2Client
from test_account_diagnosis_report_writes_pg import _acquire, _mark_stage, _report_and_grants
from test_customer_registration import (
    client as registration_client,  # noqa: F401
)
from test_customer_registration import registration_dsn, route_state  # noqa: F401

from app.account_diagnosis_contract import (
    DiagnosisEvidenceGrant,
    prepare_report_snapshot,
    validate_report_document,
)
from app.account_diagnosis_entitlement import release_free_quota
from app.account_diagnosis_job import (
    PHASES,
    V2_ENABLED_ENV,
    LeaseLost,
    acquire_task,
    bind_canonical_account,
    finish_task,
    publish_basic_report,
    record_phase,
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


def test_v2_authorized_request_key_lookup_preserves_business_state(
    client, route_state, diagnosis_principals
):
    actor = diagnosis_principals
    key = "synthetic-lookup"
    submitted = _submit(client, actor.master_headers, key)
    assert submitted.status_code == 202
    accepted = submitted.json()
    before = diagnosis_effects(route_state, actor.wallet_owner_id)
    headers = {**actor.master_headers, "Idempotency-Key": key}
    for _ in range(2):
        response = client.get(f"{V2}/task-lookup", headers=headers)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json() == {
            "taskId": accepted["taskId"],
            "reportId": accepted["reportId"],
            "reportAvailable": accepted["reportAvailable"],
            "status": accepted["status"],
        }
    assert diagnosis_effects(route_state, actor.wallet_owner_id) == before


def test_v2_keeps_omitted_and_explicit_unknown_profiles_distinct(
    client, route_state, diagnosis_principals
):
    actor = diagnosis_principals
    path = f"{V2}/tasks"
    original = {"input": ACCOUNT_LINK, "maxCredits": 8}
    unknown = {**original, "profile": {"serviceArea": None}}
    changed = {**original, "profile": {"serviceArea": "湖州市"}}

    def post(key, body):
        return client.post(
            path, headers={**actor.master_headers, "Idempotency-Key": key}, json=body
        )

    for key, request, conflicts in (
        ("profile-omitted", original, (unknown, changed)),
        ("profile-unknown", unknown, (original, changed)),
    ):
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = list(pool.map(lambda _: post(key, request), range(2)))
        assert first.status_code == second.status_code == 202
        accepted = first.json()
        assert accepted["taskId"] == second.json()["taskId"]
        assert {accepted["disposition"], second.json()["disposition"]} == {"created", "idempotent"}
        held = diagnosis_effects(route_state, actor.wallet_owner_id)
        assert held.wallet == (92, 8)
        for conflicting in conflicts:
            _assert_error(post(key, conflicting), 409, "ACCOUNT_DIAGNOSIS_IDEMPOTENCY_CONFLICT")
        assert diagnosis_effects(route_state, actor.wallet_owner_id) == held
        cancelled = client.post(f"{path}/{accepted['taskId']}/cancel", headers=actor.master_headers)
        assert cancelled.status_code == 200 and cancelled.json()["billedCredits"] == 0
        closed = diagnosis_effects(route_state, actor.wallet_owner_id)
        assert closed.wallet == (100, 0)
        assert len(closed.operations) == len(closed.jobs) == len(closed.ledger) // 2

    from test_cw056_supported_head_matrix import HEAD_REVISION, _downgrade, _upgrade

    _downgrade(route_state, "20261208T1100_account_diagnosis_jobs")
    _upgrade(route_state, HEAD_REVISION)
    assert post("profile-omitted", original).status_code == 200
    assert post("profile-unknown", unknown).status_code == 200
    _assert_error(post("profile-omitted", unknown), 409, "ACCOUNT_DIAGNOSIS_IDEMPOTENCY_CONFLICT")
    _assert_error(post("profile-unknown", original), 409, "ACCOUNT_DIAGNOSIS_IDEMPOTENCY_CONFLICT")
    assert diagnosis_effects(route_state, actor.wallet_owner_id) == closed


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
        ("reports/{report_id}/evidence/{evidence_id}/png", "get"),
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
    models = schema["components"]["schemas"]
    assert models["DiagnosisReportDocumentV2"]["properties"]["ownPerformanceProvenance"][
        "anyOf"
    ] == [{"$ref": "#/components/schemas/OwnPerformanceProvenance"}, {"type": "null"}]
    assert models["DiagnosisEvidence"]["properties"]["inputRefs"]["type"] == "array"
    assert "ownPerformanceProvenanceVersion" in models["DiagnosisEvidenceResponse"]["properties"]
    assert models["OwnPerformanceProvenance"]["properties"]["ruleVersion"]["const"] == (
        "relative-performance-v2"
    )
    assert paths[f"{V2}/reports/{{report_id}}/evidence/{{evidence_id}}/png"]["get"]["responses"][
        "200"
    ]["content"] == {"image/png": {"schema": {"type": "string", "format": "binary"}}}
    assert {"get", "post"} <= paths[V1].keys()


def test_v2_old_basic_snapshot_replays_without_rewriting_or_hiding_conflicts(
    client, route_state, diagnosis_principals
):
    actors = diagnosis_principals
    headers = actors.master_headers
    submitted = _submit(client, headers, "legacy-basic-replay")
    assert submitted.status_code == 202, submitted.text
    task_id, report_id = (submitted.json()[key] for key in ("taskId", "reportId"))
    lease = _acquire(route_state)
    with psycopg.connect(route_state) as raw:
        bind_canonical_account(
            BusinessConnection.postgres(raw), lease=lease, canonical_account_id=CANONICAL_ID
        )
    _mark_stage(route_state, lease, "snapshot")
    report, grants = _report_and_grants(lease, report_id)
    publication = prepare_report_snapshot(report, grants)
    with psycopg.connect(route_state) as raw:
        publish_basic_report(BusinessConnection.postgres(raw), lease=lease, report=publication)
        archived = report.model_dump(mode="json", exclude={"ownPerformanceProvenance"})
        for row in archived["evidence"]:
            row.pop("observation")
            row.pop("inputRefs")
            row.pop("peerProvenance")
        raw.execute(
            "UPDATE account_diagnosis_job_reports SET report_json=%s WHERE source_task_id=%s",
            (Jsonb(archived), task_id),
        )
        raw.execute(
            "UPDATE account_diagnosis_jobs SET lease_until=clock_timestamp() WHERE id=%s",
            (task_id,),
        )
    with psycopg.connect(route_state) as raw:
        recovered = acquire_task(BusinessConnection.postgres(raw), worker_id="basic-recovery")
        assert recovered is not None and recovered.task_id == task_id
        assert recovered.token != lease.token
    before = diagnosis_effects(route_state, actors.wallet_owner_id)
    path = f"{V2}/reports/{report_id}"
    original = client.get(path, headers=headers)
    assert original.status_code == 200
    assert original.json()["report"]["ownPerformanceProvenance"] is None
    assert original.json()["snapshotVersion"] == 1
    with pytest.raises(LeaseLost), psycopg.connect(route_state) as raw:
        publish_basic_report(BusinessConnection.postgres(raw), lease=lease, report=publication)
    with psycopg.connect(route_state) as raw:
        ongoing = publish_basic_report(
            BusinessConnection.postgres(raw), lease=recovered, report=publication
        )
        assert ongoing.status == "RUNNING" and ongoing.report_available
    conflicting = report.model_copy(deep=True)
    conflicting.account.nickname = "提交内容已经变更"
    with pytest.raises(ValueError, match="基础报告已固定"), psycopg.connect(route_state) as raw:
        publish_basic_report(
            BusinessConnection.postgres(raw),
            lease=recovered,
            report=prepare_report_snapshot(conflicting, grants),
        )
    assert client.get(path, headers=headers).json() == original.json()
    assert diagnosis_effects(route_state, actors.wallet_owner_id) == before
    with psycopg.connect(route_state) as raw:
        assert raw.execute(
            "SELECT report_json FROM account_diagnosis_job_reports WHERE source_task_id=%s",
            (task_id,),
        ).fetchone() == (archived,)


def test_v2_publishes_verified_frame_text_and_keeps_unverified_speech_separate(
    client, route_state, diagnosis_principals, monkeypatch, storage, videos, tmp_path
):
    import hashlib
    import json

    from PIL import Image, ImageDraw
    from test_account_diagnosis_media_analysis import _ffmpeg
    from test_account_diagnosis_paired_pg import _prepare_fixture

    from app import account_diagnosis_paired_worker as paired
    from app.account_diagnosis_contract import _reference_holders
    from app.account_diagnosis_media_analysis import Evidence, analyze_work
    from app.asr import TranscriptResult

    actors = diagnosis_principals
    actors.set_sub_scope(client, ["account_diagnosis"])
    headers = actors.sub_headers
    analysis, _, _ = _prepare_fixture("play", storage, videos, monkeypatch)
    panel = tmp_path / "panel.png"
    picture = Image.new("RGB", (128, 96), "white")
    ImageDraw.Draw(picture).text((20, 40), "ROOM A7", fill="black")
    picture.save(panel)
    original = tmp_path / "panel.mp4"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=c=red:s=128x96:r=10:d=6",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=16000:duration=6",
        "-i",
        str(panel),
        "-filter_complex",
        "[0:v][2:v]overlay=enable='gte(t,1.2)*lt(t,1.8)'[v]",
        "-map",
        "[v]",
        "-map",
        "1:a",
        "-c:v",
        "mpeg4",
        "-c:a",
        "aac",
        str(original),
    )
    video = original.read_bytes()
    asset = storage.put_object("frame-text/authorized-panel.mp4", video, content_type="video/mp4")
    digest = hashlib.sha256(video).hexdigest()
    speech = "画面为住户搬入后到场摄录，现场已经有人居住。"
    quoted_speech = "口播声称（内容待核）：" + json.dumps(speech, ensure_ascii=False)
    quoted_panel = '画面文字："ROOM A7"'
    repeated_input_ref = "same-collector-receipt"
    text_works = {"own-1", "own-2"}
    speech_work = "own-4"
    good_frames = {}
    frame_digests = {}
    rejected_supports = set()

    def transcribe(data, seconds):
        assert data and seconds > 0
        return TranscriptResult(speech, seconds, "zh")

    def collect(scope, actor_id, as_of):
        inputs = analysis.collect(scope, actor_id, as_of)
        supplied = dict(inputs.media)
        for key, media in inputs.media.items():
            name = key.canonical_video_id
            if key.canonical_account_id != scope.target_account_id or (
                name not in text_works and name != speech_work
            ):
                continue
            media = replace(media, storage_uri=asset.uri, sha256=digest)
            if name in text_works:
                capture = analyze_work(
                    key,
                    scope=scope,
                    media=media,
                    storage=storage,
                    profile=inputs.profiles[key],
                )
                frame = next(
                    row for row in capture.evidence if row.kind == "frame" and row.time_ms == 1200
                )
                opening = next(
                    row for row in capture.evidence if row.kind == "frame" and row.time_ms == 0
                )
                assert frame.asset_key
                png = storage.get_object(frame.asset_key)
                assert hashlib.sha256(png).hexdigest() == frame.content_sha256
                assert png.startswith(b"\x89PNG")
                good_frames[name] = frame.evidence_id
                frame_digests[name] = frame.content_sha256
                text = Evidence(
                    repeated_input_ref,
                    scope,
                    key,
                    "frame_text",
                    "authorized",
                    as_of,
                    ("frameText",),
                    time_ms=1200,
                    original_sha256=digest,
                    content_sha256=frame.content_sha256,
                    text="ROOM A7",
                )
                invalid = (
                    ("original", {"original_sha256": "0" * 64}),
                    ("frame", {"content_sha256": opening.content_sha256}),
                    ("time", {"time_ms": 1300}),
                    ("work", {"work_id": replace(key, canonical_video_id="other-video")}),
                    ("account", {"work_id": replace(key, canonical_account_id="other-account")}),
                    ("scope", {"scope": replace(scope, report_id="other-report")}),
                )
                bad_records = tuple(
                    replace(text, evidence_id=f"invalid-{case}", text=f"INVALID {case}", **fields)
                    for case, fields in invalid
                )
                media = replace(media, supporting_evidence=(text, *bad_records))
            supplied[key] = media

        def model(request):
            work = next(iter(request.evidence)).work_id
            candidates = getattr(request, "candidates", ())
            if work.canonical_video_id == speech_work and any(
                row.kind == "asr" for row in request.evidence
            ):
                quote = next(item for item in candidates if item.text == quoted_speech)
                selected = [quote]
            else:
                visual = next(
                    (item for item in candidates if item.aspect == "scene" and item.claim is None),
                    None,
                )
                selected = [visual] if visual else []
                if work.canonical_video_id in text_works:
                    text = next((item for item in candidates if item.text == quoted_panel), None)
                    if text is not None:
                        selected.append(text)
                    if work.canonical_video_id == "own-1":
                        selected.extend(item for item in candidates if item.text == quoted_speech)
                    rejected_supports.update(
                        case
                        for case in ("original", "frame", "time", "work", "account", "scope")
                        if all(f"INVALID {case}" not in item.text for item in candidates)
                    )
            return {
                "confidence": "high",
                "conflict": False,
                "findings": [
                    item.model_dump(include={"aspect", "text", "refs", "claim"}, exclude_none=True)
                    for item in selected
                ],
            }

        return replace(inputs, media=supplied, model=model, transcribe=transcribe)

    submitted = _submit(client, headers, "frame-text-e1466")
    assert submitted.status_code == 202, submitted.text
    task_id, report_id = (submitted.json()[key] for key in ("taskId", "reportId"))
    report_path = f"{V2}/reports/{report_id}"
    orig_finish = paired.finish_task
    orig_media_grant = paired._media_grant
    blocked: list[str] = []
    projection_errors: list[str] = []

    def media_grant(scope, record):
        if "frameText" in record.covered_fields:
            assert record.scope == scope
            assert record.original_sha256 == digest and record.time_ms == 1200
            name = record.work_id.canonical_video_id
            assert record.content_sha256 == frame_digests[name]
            if record.source == "media":
                assert record.source_record_ref == repeated_input_ref
                assert record.derived_from == good_frames[name]
        try:
            return orig_media_grant(scope, record)
        except ValueError as exc:
            projection_errors.append(str(exc))
            raise

    def finish(conn, *, report=None, **kwargs):
        if report is None:
            return orig_finish(conn, **kwargs)
        basic = client.get(report_path, headers=headers).json()
        before = diagnosis_effects(route_state, actors.wallet_owner_id)
        assert basic["snapshotVersion"] == 1 and before.wallet == (92, 8)
        text_row = next(row for row in report.report.evidence if "frameText" in row.coveredFields)
        frame_id = good_frames[text_row.canonicalVideoId]
        duplicate = report.report.model_copy(
            update={"evidence": [*report.report.evidence, text_row]}
        )
        no_frame = report.report.model_copy(
            update={
                "evidence": [row for row in report.report.evidence if row.evidenceId != frame_id]
            }
        )
        orphan = no_frame.model_copy(deep=True)
        for holder, _ in _reference_holders(orphan):
            if frame_id in holder.evidenceRefs:
                holder.evidenceRefs.remove(frame_id)
        tampered_text = text_row.model_copy(update={"timeMs": 1201})
        moved_quote = report.report.model_copy(deep=True)
        root_quote = next(row for row in moved_quote.findings if row.text == quoted_speech)
        comparison = moved_quote.modules.ownComparison.data
        assert comparison is not None
        nested = next(
            finding
            for work in (*comparison.high, *comparison.low)
            if work.canonicalVideoId == "own-1"
            for finding in work.findings
            if finding.text == root_quote.text
        )
        assert root_quote.evidenceRefs != nested.evidenceRefs
        root_quote.evidenceRefs = nested.evidenceRefs

        def tamper(changes):
            return report.report.model_copy(
                update={
                    "evidence": [
                        row.model_copy(update=changes) if row == text_row else row
                        for row in report.report.evidence
                    ]
                }
            )

        wrong_grant = tuple(
            replace(row, owner_id="other-wallet") if row.evidence == text_row else row
            for row in report.grants
        )
        lineage_errors = {
            "drop-source-frame": "自身媒体证明的原证据",
            "document-and-grant-time": "自身媒体证明的原证据",
            "pending-other-work": "待核原话及音轨引用",
        }
        for case, document, grants in (
            ("duplicate-public-id", duplicate, report.grants),
            (
                "missing-frame",
                no_frame,
                tuple(row for row in report.grants if row.evidence.evidenceId != frame_id),
            ),
            (
                "drop-source-frame",
                orphan,
                tuple(row for row in report.grants if row.evidence.evidenceId != frame_id),
            ),
            (
                "document-and-grant-time",
                tamper({"timeMs": 1201}),
                tuple(
                    replace(row, evidence=tampered_text) if row.evidence == text_row else row
                    for row in report.grants
                ),
            ),
            ("pending-other-work", moved_quote, report.grants),
            ("wrong-public-time", tamper({"timeMs": 1300}), report.grants),
            ("wrong-public-work", tamper({"canonicalVideoId": "foreign-video"}), report.grants),
            (
                "wrong-public-author",
                tamper({"canonicalAccountId": "foreign-account"}),
                report.grants,
            ),
            ("wrong-wallet-grant", report.report, wrong_grant),
        ):
            if case in lineage_errors:
                document = validate_report_document(document.model_dump(mode="json"))
            with pytest.raises(ValueError, match=lineage_errors.get(case)):
                orig_finish(conn, report=prepare_report_snapshot(document, grants), **kwargs)
            assert client.get(report_path, headers=headers).json() == basic
            assert diagnosis_effects(route_state, actors.wallet_owner_id) == before
            blocked.append(case)
        return orig_finish(conn, report=report, **kwargs)

    monkeypatch.setattr(paired, "finish_task", finish)
    monkeypatch.setattr(paired, "_media_grant", media_grant)
    assert (
        run_pg_worker_once(
            worker_id="e1466-frame-text",
            storage=storage,
            max_tasks=1,
            diagnosis_analysis=replace(analysis, collect=collect),
        )
        == 1
    )
    assert not projection_errors, projection_errors
    assert blocked == [
        "duplicate-public-id",
        "missing-frame",
        "drop-source-frame",
        "document-and-grant-time",
        "pending-other-work",
        "wrong-public-time",
        "wrong-public-work",
        "wrong-public-author",
        "wrong-wallet-grant",
    ]
    assert rejected_supports == {"original", "frame", "time", "work", "account", "scope"}
    task = client.get(f"{V2}/tasks/{task_id}", headers=headers).json()
    assert (task["status"], task["billedCredits"], task["reportAvailable"]) == ("PARTIAL", 0, True)
    own_stage = next(row for row in task["stages"] if row["name"] == "own_analysis")
    root = client.get(report_path, headers=headers).json()
    assert root["snapshotVersion"] == 2
    document = root["report"]
    rows = {row["evidenceId"]: row for row in document["evidence"]}
    comparison = document["modules"]["ownComparison"]["data"]
    works = {row["canonicalVideoId"]: row for row in comparison["high"] + comparison["low"]}
    assert speech_work not in works
    assert len(works) == own_stage["processed"] == document["coverage"]["ownAnalyzed"] == 3
    claim = next(row for row in document["findings"] if row["text"] == quoted_speech)
    assert claim["kind"] == "unknown" and claim["confidence"] == "low"
    speech_rows = [rows[ref] for ref in claim["evidenceRefs"]]
    assert {row["canonicalVideoId"] for row in speech_rows} == {speech_work}
    assert {field for row in speech_rows for field in row["coveredFields"]} == {
        "audio",
        "transcript",
    }
    assert not any(
        finding["kind"] != "unknown" and speech in finding["text"]
        for finding in [
            *document["findings"],
            *(f for work in works.values() for f in work["findings"]),
        ]
    )
    text_refs = set()
    observed_refs = set(claim["evidenceRefs"])
    readback = {}
    for name in sorted(text_works):
        finding = next(row for row in works[name]["findings"] if row["text"] == quoted_panel)
        assert finding["kind"] == "observed"
        assert good_frames[name] in finding["evidenceRefs"]
        linked = [rows[ref] for ref in finding["evidenceRefs"]]
        text = next(row for row in linked if "frameText" in row["coveredFields"])
        assert {(row["source"], row["canonicalVideoId"], row["timeMs"]) for row in linked} == {
            ("media", name, 1200)
        }
        text_refs.add(text["evidenceId"])
        observed_refs.update(finding["evidenceRefs"])
        readback[name] = {
            "time_ms": 1200,
            "text": quoted_panel,
            "evidence": finding["evidenceRefs"],
        }
    assert len(text_refs) == 2 and repeated_input_ref not in text_refs
    assert "OWN_MEDIA_SUPPORT_UNAVAILABLE" in document["missingReasons"]
    assert client.get(report_path).status_code == 401
    for foreign in (actors.outsider_headers, actors.master_headers):
        _assert_error(
            client.get(report_path, headers=foreign), 404, "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND"
        )
    for ref in observed_refs:
        path = f"{report_path}/evidence/{ref}"
        response = client.get(path, headers=headers, params={"snapshotVersion": 2})
        assert response.status_code == 200 and response.json()["evidence"] == rows[ref]
        _assert_error(
            client.get(path, headers=headers, params={"snapshotVersion": 1}),
            404,
            "ACCOUNT_DIAGNOSIS_EVIDENCE_NOT_FOUND",
        )
        for foreign in (actors.outsider_headers, actors.master_headers):
            _assert_error(
                client.get(path, headers=foreign),
                404,
                "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND",
            )
    actors.set_sub_scope(client, ["viral_data"])
    for path in (report_path, f"{report_path}/evidence/{min(text_refs)}"):
        _assert_error(client.get(path, headers=headers), 403, "SUB_ACCOUNT_FEATURE_DISABLED")
    after = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert after.wallet == (100, 0) and after.free_grants == [(V1_REPORT_ID,)]
    assert [row[0] for row in after.ledger] == ["RESERVE", "RELEASE"]
    assert [row[2] for row in after.snapshots] == [1, 2]

    actors.set_sub_scope(client, ["account_diagnosis"])
    # 历史快照可能在引入独立证明前已公开，读取不回验旧阶段材料。
    with psycopg.connect(route_state) as raw:
        removed = raw.execute(
            "UPDATE account_diagnosis_job_phases SET checkpoint=checkpoint - 'ownMediaEvidence' "
            "WHERE task_id=%s AND position=%s AND checkpoint ? 'ownMediaEvidence'",
            (task_id, PHASES.index("own_analysis")),
        )
        assert removed.rowcount == 1
    assert client.get(report_path, headers=headers).json() == root
    assert diagnosis_effects(route_state, actors.wallet_owner_id) == after
    retry = _submit(client, headers, "frame-text-e1466-recovery")
    assert retry.status_code == 202, retry.text
    retry_id, retry_report = (retry.json()[key] for key in ("taskId", "reportId"))
    recovery_path = f"{V2}/reports/{retry_report}"
    monkeypatch.setattr(paired, "finish_task", orig_finish)

    def interrupt(*args, **kwargs):
        raise RuntimeError("自身阶段 checkpoint 落库后中断")

    def no_replay(*args, **kwargs):
        pytest.fail("已提交自身阶段的换租约恢复不能再次采集、分析或对标")

    with monkeypatch.context() as fault:
        fault.setattr(paired, "discover_benchmarks", interrupt)
        assert (
            run_pg_worker_once(
                worker_id="e1466-before-recovery",
                storage=storage,
                max_tasks=1,
                diagnosis_analysis=replace(analysis, collect=collect),
            )
            == 1
        )
    assert client.get(recovery_path, headers=headers).json()["snapshotVersion"] == 1
    held = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert held.wallet == (92, 8) and held.free_grants == after.free_grants
    with psycopg.connect(route_state) as raw:
        raw.execute(
            "UPDATE account_diagnosis_jobs SET lease_until=now()-interval '1 second' WHERE id=%s",
            (retry_id,),
        )
    with monkeypatch.context() as fault:
        fault.setattr(paired, "analyze_own_works", no_replay)
        fault.setattr(paired, "discover_benchmarks", no_replay)
        assert (
            run_pg_worker_once(
                worker_id="e1466-after-recovery",
                storage=storage,
                max_tasks=1,
                diagnosis_analysis=replace(analysis, collect=no_replay),
            )
            == 1
        )
    recovered = client.get(recovery_path, headers=headers).json()
    recovered_report = recovered["report"]
    assert recovered["snapshotVersion"] == 2 and recovered_report["analysisStage"] == "own_analysis"
    assert recovered_report["coverage"]["ownAnalyzed"] == 3
    recovered_claim = next(
        row for row in recovered_report["findings"] if row["text"] == quoted_speech
    )
    assert recovered_claim["kind"] == "unknown"
    recovered_comparison = recovered_report["modules"]["ownComparison"]["data"]
    verified = [
        finding
        for work in recovered_comparison["high"] + recovered_comparison["low"]
        for finding in work["findings"]
        if finding["text"] == quoted_panel
    ]
    assert len(verified) == 2
    for finding in (recovered_claim, *verified):
        for ref in finding["evidenceRefs"]:
            assert (
                client.get(
                    f"{recovery_path}/evidence/{ref}",
                    headers=headers,
                    params={"snapshotVersion": 2},
                ).status_code
                == 200
            )
    recovered_task = client.get(f"{V2}/tasks/{retry_id}", headers=headers).json()
    assert (recovered_task["status"], recovered_task["billedCredits"]) == ("PARTIAL", 0)
    settled = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert settled.wallet == (100, 0) and settled.free_grants == held.free_grants
    assert [row[0] for row in settled.ledger] == ["RESERVE", "RELEASE"] * 2
    assert sorted(row[2] for row in settled.snapshots) == [1, 1, 2, 2]
    print(
        "e1466 "
        + json.dumps(
            {
                "http_report_and_evidence": 200,
                "denials": {
                    "version": 404,
                    "out_of_scope": 404,
                    "unauthenticated": 401,
                    "business": 403,
                },
                "snapshot_versions": [1, 2],
                "frame_text": readback,
                "pending_speech": {
                    "kind": claim["kind"],
                    "text": claim["text"],
                    "work": speech_work,
                },
                "own_coverage": [own_stage["processed"], own_stage["target"]],
                "rejected_inputs": sorted(rejected_supports),
                "rejected_publications": blocked,
                "rejected_publications_wallet": [92, 8],
                "wallet_after": after.wallet,
                "ledger": [row[0] for row in after.ledger],
                "status": task["status"],
                "billed": task["billedCredits"],
                "checkpoint_recovery": {
                    "snapshot_version": recovered["snapshotVersion"],
                    "own_analyzed": recovered_report["coverage"]["ownAnalyzed"],
                    "verified_frame_text_count": len(verified),
                    "pending_kind": recovered_claim["kind"],
                    "wallet_held": held.wallet,
                    "wallet_settled": settled.wallet,
                    "ledger": [row[0] for row in settled.ledger],
                    "billed": recovered_task["billedCredits"],
                },
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )


def test_v2_recovers_committed_pending_speech_without_completed_own_work(
    client, route_state, diagnosis_principals, monkeypatch, storage, videos
):
    from test_account_diagnosis_paired_pg import _prepare_fixture

    from app import account_diagnosis_paired_worker as paired
    from app.asr import TranscriptResult

    actor = diagnosis_principals
    actor.set_sub_scope(client, ["account_diagnosis"])
    headers = actor.sub_headers
    worker, _, _ = _prepare_fixture("play", storage, videos, monkeypatch)
    speech_bytes = videos["talking"]
    audio_source = storage.put_object("pending/voice.mp4", speech_bytes, content_type="video/mp4")
    speech = "口播声称这里曾有人入住。"

    def collect(scope, actor_id, as_of):
        inputs = worker.collect(scope, actor_id, as_of)
        return replace(
            inputs,
            media={
                work: replace(media, storage_uri=audio_source.uri, sha256=audio_source.sha256)
                for work, media in inputs.media.items()
            },
            model=lambda request: {
                "confidence": "high",
                "conflict": False,
                "findings": [
                    item.model_dump(include={"aspect", "text", "refs", "claim"}, exclude_none=True)
                    for item in request.candidates
                    if item.kind == "unknown"
                ],
            },
            transcribe=lambda _, seconds: TranscriptResult(speech, seconds, "zh"),
        )

    requested = _submit(client, headers, "e1622-pending-only")
    assert requested.status_code == 202, requested.text
    task_id, report_id = (requested.json()[key] for key in ("taskId", "reportId"))
    report_path = f"{V2}/reports/{report_id}"

    def interrupt(*args, **kwargs):
        raise RuntimeError("纯待核自身阶段已经落库")

    with monkeypatch.context() as fault:
        fault.setattr(paired, "discover_benchmarks", interrupt)
        assert (
            run_pg_worker_once(
                worker_id="e1622-pending-before-recovery",
                storage=storage,
                max_tasks=1,
                diagnosis_analysis=replace(worker, collect=collect),
            )
            == 1
        )

    held = diagnosis_effects(route_state, actor.wallet_owner_id)
    assert client.get(report_path, headers=headers).json()["snapshotVersion"] == 1
    assert held.wallet == (92, 8) and [row[0] for row in held.ledger] == ["RESERVE"]
    with psycopg.connect(route_state) as raw:
        status, processed, checkpoint = raw.execute(
            "SELECT status, processed, checkpoint FROM account_diagnosis_job_phases "
            "WHERE task_id=%s AND position=%s",
            (task_id, PHASES.index("own_analysis")),
        ).fetchone()
        assert (status, processed) == ("failed", 0) and "ownMetricEvidence" not in checkpoint
        proof = checkpoint["ownMediaEvidence"]
        assert not proof["frameText"] and proof["pendingSpeech"]
        assert {entry["placement"] for entry in proof["pendingSpeech"]} == {"top"}
        raw.execute(
            "UPDATE account_diagnosis_jobs SET lease_until=now()-interval '1 second' WHERE id=%s",
            (task_id,),
        )

    def no_replay(*args, **kwargs):
        pytest.fail("恢复已提交的纯待核阶段不得重新采集、转写或对标")

    with monkeypatch.context() as fault:
        fault.setattr(paired, "analyze_own_works", no_replay)
        fault.setattr(paired, "discover_benchmarks", no_replay)
        assert (
            run_pg_worker_once(
                worker_id="e1622-pending-after-recovery",
                storage=storage,
                max_tasks=1,
                diagnosis_analysis=replace(worker, collect=no_replay),
            )
            == 1
        )
    restored = client.get(report_path, headers=headers).json()
    assert restored["snapshotVersion"] == 2
    document = restored["report"]
    assert document["coverage"]["ownAnalyzed"] == 0
    assert document["ownPerformanceProvenance"] is None
    assert document["modules"]["ownComparison"]["data"] is None
    quotes = [row for row in document["findings"] if speech in row["text"]]
    assert len(quotes) == len(proof["pendingSpeech"])
    for quote in quotes:
        assert quote["kind"] == "unknown"
        entries = []
        for ref in quote["evidenceRefs"]:
            response = client.get(
                f"{report_path}/evidence/{ref}?snapshotVersion=2", headers=headers
            )
            assert response.status_code == 200
            entries.append(response.json()["evidence"])
        assert len({entry["canonicalVideoId"] for entry in entries}) == 1
        assert {name for entry in entries for name in entry["coveredFields"]} == {
            "transcript",
            "audio",
        }
    task = client.get(f"{V2}/tasks/{task_id}", headers=headers).json()
    assert (task["status"], task["billedCredits"]) == ("PARTIAL", 0)
    after = diagnosis_effects(route_state, actor.wallet_owner_id)
    assert after.wallet == (100, 0) and after.free_grants == held.free_grants
    assert [row[0] for row in after.ledger] == ["RESERVE", "RELEASE"]
    print("e1622 pure pending: failed/0 own phase, same-work audio and ASR v2, PARTIAL zero debit")


def test_r07_partial_action_requires_an_evidenced_reference_work_frame(
    client, route_state, diagnosis_principals
):
    actor = diagnosis_principals
    headers = actor.master_headers
    submitted = _submit(client, headers, "r07-partial-actions")
    assert submitted.status_code == 202, submitted.text
    task_id, report_id = (submitted.json()[key] for key in ("taskId", "reportId"))
    report_path = f"{V2}/reports/{report_id}"
    lease = _acquire(route_state)
    with psycopg.connect(route_state) as raw:
        bind_canonical_account(
            BusinessConnection.postgres(raw), lease=lease, canonical_account_id=CANONICAL_ID
        )
    _mark_stage(route_state, lease, "snapshot")
    basic = prepare_report_snapshot(*_report_and_grants(lease, report_id))
    with psycopg.connect(route_state) as raw:
        publish_basic_report(BusinessConnection.postgres(raw), lease=lease, report=basic)
    for phase in PHASES[1:]:
        _mark_stage(route_state, lease, phase)
    document, grants = _report_and_grants(lease, report_id, complete=True)
    partial = document.model_copy(
        update={"completeness": "partial", "missingReasons": ["REFERENCE_COVERAGE_INSUFFICIENT"]}
    )
    prior = diagnosis_effects(route_state, actor.wallet_owner_id)
    baseline = client.get(report_path, headers=headers).json()

    def finish(report, proof):
        with psycopg.connect(route_state) as raw:
            return finish_task(
                BusinessConnection.postgres(raw),
                lease=lease,
                status="PARTIAL",
                error_code="REFERENCE_COVERAGE_INSUFFICIENT",
                report=prepare_report_snapshot(report, proof),
            )

    own_frame = partial.model_copy(deep=True)
    own_frame.modules.actionCards.data[0].referenceEvidenceRefs = ["own-low-frame"]
    incomplete_frame = partial.model_copy(deep=True)
    entry = next(row for row in incomplete_frame.evidence if row.evidenceId == "peer-frame")
    without_timestamp = entry.model_copy(update={"timeMs": None})
    incomplete_frame.evidence = [
        without_timestamp if row == entry else row for row in incomplete_frame.evidence
    ]
    incomplete_grants = [
        replace(grant, evidence=without_timestamp) if grant.evidence == entry else grant
        for grant in grants
    ]
    for rejected, proof in ((own_frame, grants), (incomplete_frame, incomplete_grants)):
        with pytest.raises(ValueError, match="已验证的同行作品帧"):
            finish(rejected, proof)
        assert client.get(report_path, headers=headers).json() == baseline
        assert diagnosis_effects(route_state, actor.wallet_owner_id) == prior

    delivered = finish(partial, grants)
    assert delivered.status == "PARTIAL" and delivered.billed_credits == 0
    assert client.get(f"{V2}/tasks/{task_id}", headers=headers).json()["status"] == "PARTIAL"
    proof = client.get(f"{report_path}/evidence/peer-frame?snapshotVersion=2", headers=headers)
    assert proof.status_code == 200 and proof.json()["evidence"]["timeMs"] == 1000
    legacy_png = f"{report_path}/evidence/peer-frame/png"
    for version in (1, 2):
        _assert_error(
            client.get(legacy_png, headers=headers, params={"snapshotVersion": version}),
            404,
            "ACCOUNT_DIAGNOSIS_EVIDENCE_NOT_FOUND",
        )
    _assert_error(
        client.get(legacy_png, headers=actor.outsider_headers),
        404,
        "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND",
    )
    _assert_error(
        client.get(legacy_png, headers=actor.sub_headers),
        403,
        "SUB_ACCOUNT_FEATURE_DISABLED",
    )
    assert client.get(legacy_png).status_code == 401
    saved = diagnosis_effects(route_state, actor.wallet_owner_id)
    assert saved.wallet == (100, 0) and saved.free_grants == prior.free_grants
    assert [row[0] for row in saved.ledger] == ["RESERVE", "RELEASE"]
    assert [row[2] for row in saved.snapshots] == [1, 2]


def test_v2_metric_proof_publishes_and_reads_the_entire_trusted_group(
    client, route_state, diagnosis_principals, monkeypatch, storage, videos
):
    from test_account_diagnosis_paired_pg import _prepare_fixture

    from app import account_diagnosis_basic_worker as basic_worker
    from app import account_diagnosis_paired_worker as paired

    actors = diagnosis_principals
    actors.set_sub_scope(client, ["account_diagnosis"])
    headers = actors.sub_headers
    analysis, _, _ = _prepare_fixture("play", storage, videos, monkeypatch)
    collect = analysis.collect
    numerators = (32, 5, 23, 9, 17, 90)
    ages = (8, 10, 28, 36, 32, 12)
    source_client = basic_worker.account_diagnosis_client_from_settings

    def sample_index(video: str) -> int:
        return int(video.rsplit("-", 1)[1]) - 1

    def capture(settings):
        source = source_client(settings)
        posts = source.douyin_user_posts

        def capture_posts(**kwargs):
            page = posts(**kwargs)
            rows = []
            for post in page.posts:
                i = sample_index(post.aweme_id)
                rows.append(
                    replace(
                        post,
                        digg_count=numerators[i],
                        play_count=100 if i < 5 else None,
                        created_at=post.created_at - (ages[i] - 7) * 86400,
                    )
                )
            return replace(page, posts=rows)

        source.douyin_user_posts = capture_posts
        return source

    monkeypatch.setattr(basic_worker, "account_diagnosis_client_from_settings", capture)

    def collect_distinct_observations(scope, actor_id, as_of):
        inputs = collect(scope, actor_id, as_of)
        observations = []
        for row in inputs.works:
            work, grant = row.work, row.grant
            if grant.evidence.evidenceId in {"split-count", "split-definition"}:
                continue
            video = work.id.canonical_video_id
            i = sample_index(video)
            work = replace(
                work,
                digg_count=numerators[i],
                play_count=100 if i < 5 else None,
                published_at=work.published_at - timedelta(days=ages[i] - 7),
            )
            if work.play_evidence_ref is None:
                observations.append(replace(row, work=work))
                continue
            plays = f"plays-{video}"
            observations.append(
                paired.CapturedPerformance(
                    replace(work, play_count=None, play_definition=None, play_evidence_ref=None),
                    replace(
                        grant,
                        evidence=grant.evidence.model_copy(
                            update={"coveredFields": ("likes", "comments", "favorites", "shares")}
                        ),
                    ),
                )
            )
            observations.append(
                paired.CapturedPerformance(
                    replace(
                        work,
                        digg_count=None,
                        comment_count=None,
                        collect_count=None,
                        share_count=None,
                        play_evidence_ref=plays,
                    ),
                    replace(
                        grant,
                        evidence=grant.evidence.model_copy(
                            update={
                                "evidenceId": plays,
                                "source": "authorized",
                                "coveredFields": ("plays", "playDefinition"),
                            }
                        ),
                    ),
                )
            )
        return replace(inputs, works=tuple(observations))

    submitted = _submit(client, headers, "real-metric-proof")
    assert submitted.status_code == 202, submitted.text
    task_id, report_id = (submitted.json()[key] for key in ("taskId", "reportId"))
    report_path = f"{V2}/reports/{report_id}"
    task_path = f"{V2}/tasks/{task_id}"

    def effects():
        return diagnosis_effects(route_state, actors.wallet_owner_id)

    original = paired.finish_task
    rejected = []
    cohort_refs = {f"{prefix}-own-{i}" for prefix in ("observed", "plays") for i in range(1, 6)}
    median_refs = {"observed-own-5", "plays-own-5"}

    def verify_failed_publications(conn, *, report=None, **kwargs):
        if report is None:
            return original(conn, **kwargs)
        before = effects()
        assert before.wallet == (92, 8)
        basic = client.get(report_path, headers=headers).json()
        assert (basic["snapshotVersion"], basic["report"]["ownPerformanceProvenance"]) == (1, None)
        source = report.report
        grants = report.grants
        proof = source.ownPerformanceProvenance
        assert proof is not None
        phase_sql = "WHERE task_id=%s AND position=%s"
        phase_key = (task_id, PHASES.index("own_analysis"))
        with psycopg.connect(route_state) as raw:
            phase = raw.execute(
                "SELECT status,processed,target,checkpoint FROM account_diagnosis_job_phases "
                + phase_sql,
                phase_key,
            ).fetchone()
        assert phase is not None and phase[:3] == ("succeeded", 4, 6)
        stage = phase[3]["ownMetricEvidence"]
        assert stage["provenance"] == proof.model_dump(mode="json")
        assert {row["evidenceId"] for row in stage["rawEvidence"]} == cohort_refs
        # 回滚故障注入，随后仍用同一事务和真实锁内入口验证正常发布。
        for change in ("checkpoint=NULL", "status='running', completed_at=NULL"):
            with pytest.raises(ValueError, match="独立的完整选组"), conn.raw.transaction():
                conn.execute(
                    f"UPDATE account_diagnosis_job_phases SET {change} " + phase_sql,
                    phase_key,
                )
                original(conn, report=report, **kwargs)
            assert client.get(report_path, headers=headers).json() == basic
            assert effects() == before
        assert {member.canonicalVideoId for member in proof.members} == {
            f"own-{i}" for i in range(1, 6)
        }
        assert "own-5" not in {row.canonicalVideoId for row in proof.outputs}
        without_grants = tuple(g for g in grants if g.evidence.evidenceId not in median_refs)
        document = source.model_copy(deep=True)
        document.evidence = [row for row in document.evidence if row.evidenceId not in median_refs]
        document.modules.ownComparison.data.selection.evidenceRefs = sorted(
            cohort_refs - median_refs
        )
        variants = [
            ("grant-only", source, without_grants, "授权采集记录"),
            ("document-only", document, grants, "可信作品观测"),
            ("both", document, without_grants, "可信作品观测"),
            (
                "wrong-grant-owner",
                source,
                tuple(
                    replace(g, owner_id="other-owner")
                    if g.evidence.evidenceId in median_refs
                    else g
                    for g in grants
                ),
                "授权采集记录",
            ),
        ]
        discarded = document.model_copy(deep=True)
        discarded.ownPerformanceProvenance = None
        variants.append(("proof-omitted", discarded, without_grants, "完整选组"))

        rewritten = document.model_copy(deep=True)
        remaining = tuple(row for row in proof.members if row.canonicalVideoId != "own-5")
        new_median = median(row.metricValue for row in remaining)
        rewritten.ownPerformanceProvenance = proof.model_copy(
            update={
                "members": remaining,
                "median": new_median,
                "outputs": tuple(
                    row.model_copy(update={"relativeIndex": None}) for row in proof.outputs
                ),
            }
        )
        own = rewritten.modules.ownComparison.data
        own.selection.median = new_median
        own.selection.sampleSize = len(remaining)
        for work in [*own.high, *own.low]:
            work.metrics["relativeIndex"] = work.metrics["relativeIndex"].model_copy(
                update={
                    "status": "unknown",
                    "value": None,
                    "metricSource": None,
                    "evidenceRefs": [],
                    "missingReason": "可比组样本不足。",
                }
            )
        rewritten.evidence = [
            row.model_copy(
                update={
                    "inputRefs": tuple(sorted(cohort_refs - median_refs)),
                    "coveredFields": ("selectionMetric",),
                }
            )
            if row.inputRefs
            else row
            for row in rewritten.evidence
        ]
        rewritten_grants = tuple(
            replace(
                grant,
                evidence=next(
                    row for row in rewritten.evidence if row.evidenceId == grant.evidence.evidenceId
                ),
            )
            if grant.evidence.inputRefs
            else grant
            for grant in without_grants
        )
        variants.append(
            ("coherent-but-smaller-cohort", rewritten, rewritten_grants, "阶段的完整选组")
        )

        playback = next(row for row in source.evidence if row.evidenceId == "plays-own-5")
        for label, update in (
            (
                "wrong-raw-value",
                {"observation": playback.observation.model_copy(update={"values": {"plays": 1}})},
            ),
            (
                "wrong-denominator",
                {
                    "observation": playback.observation.model_copy(
                        update={"playDefinition": "other"}
                    )
                },
            ),
            ("wrong-account", {"canonicalAccountId": "another-account"}),
            ("wrong-work", {"canonicalVideoId": "another-work"}),
            ("wrong-time", {"capturedAt": proof.capturedAt - timedelta(seconds=1)}),
        ):
            forged = playback.model_copy(update=update)
            submitted_report = source.model_copy(
                update={"evidence": [forged if row == playback else row for row in source.evidence]}
            )
            submitted_grants = tuple(
                replace(grant, evidence=forged) if grant.evidence == playback else grant
                for grant in grants
            )
            variants.append((label, submitted_report, submitted_grants, "可信作品观测"))

        altered_value = source.model_copy(deep=True)
        work = altered_value.modules.ownComparison.data.high[0]
        work.metrics["selectionMetric"].value = 99
        variants.append(("wrong-output-value", altered_value, grants, "可重算的值"))
        derived = next(row for row in source.evidence if row.inputRefs)
        wrong_inputs = derived.model_copy(
            update={"inputRefs": tuple(sorted(cohort_refs - median_refs))}
        )
        variants.append(
            (
                "wrong-derived-references",
                source.model_copy(
                    update={
                        "evidence": [
                            wrong_inputs if row == derived else row for row in source.evidence
                        ]
                    }
                ),
                tuple(
                    replace(grant, evidence=wrong_inputs) if grant.evidence == derived else grant
                    for grant in grants
                ),
                "同账号同次观测",
            )
        )

        for label, attempted, allowance, error in variants:
            attempted = validate_report_document(attempted.model_dump(mode="json"))
            with pytest.raises(ValueError, match=error):
                original(conn, report=prepare_report_snapshot(attempted, allowance), **kwargs)
            assert client.get(report_path, headers=headers).json() == basic, label
            assert effects() == before, label
            rejected.append(label)
        return original(conn, report=report, **kwargs)

    monkeypatch.setattr(paired, "finish_task", verify_failed_publications)
    assert (
        run_pg_worker_once(
            worker_id="m2-metric-proof",
            storage=storage,
            max_tasks=1,
            diagnosis_analysis=replace(analysis, collect=collect_distinct_observations),
        )
        == 1
    )
    assert len(rejected) == 13, rejected
    task = client.get(task_path, headers=headers).json()
    assert (task["status"], task["billedCredits"], task["reportId"]) == ("PARTIAL", 0, report_id)
    own_progress = next(row for row in task["stages"] if row["name"] == "own_analysis")
    assert (own_progress["processed"], own_progress["target"]) == (4, 6)
    report = client.get(report_path, headers=headers)
    assert (report.status_code, report.headers["cache-control"]) == (200, "no-store")
    snapshot = report.json()
    assert snapshot["snapshotVersion"] == 2
    document = snapshot["report"]
    proof = document["ownPerformanceProvenance"]
    assert (proof["version"], proof["ruleVersion"], proof["unit"], proof["basis"]) == (
        1,
        "relative-performance-v2",
        "ratio",
        "interactions_per_play",
    )
    assert proof["playDefinition"] == "fixture_plays_v1"
    assert len(proof["members"]) == 5 and len(proof["outputs"]) == 4
    assert len(cohort_refs) == 10
    raw_refs = {
        row[field]["evidenceRef"]
        for row in proof["members"]
        for field in ("likes", "comments", "favorites", "shares", "plays")
    }
    assert raw_refs == cohort_refs
    evidence_paths = {}
    observations = {}
    proof_refs = raw_refs | {row["evidenceRef"] for row in proof["outputs"]}
    for row in document["evidence"]:
        ref = row["evidenceId"]
        path = f"{report_path}/evidence/{ref}?snapshotVersion=2"
        evidence_paths[ref] = path
        evidence_response = client.get(path, headers=headers)
        assert (evidence_response.status_code, evidence_response.headers["cache-control"]) == (
            200,
            "no-store",
        )
        read = evidence_response.json()
        assert read["evidence"] == row
        assert read["ownPerformanceProvenanceVersion"] == (1 if ref in proof_refs else None)
        if ref in raw_refs:
            assert row["observation"] and row["capturedAt"] == proof["capturedAt"]
            observations[ref] = read["evidence"]["observation"]
        elif ref in proof_refs:
            assert set(row["inputRefs"]) == raw_refs
    assert proof_refs <= evidence_paths.keys()
    recomputed = {}
    for member in proof["members"]:
        values = {
            field: observations[member[field]["evidenceRef"]]["values"][field]
            for field in ("likes", "comments", "favorites", "shares", "plays")
        }
        assert values["comments"] == values["favorites"] == values["shares"] == 0
        playback = observations[member["plays"]["evidenceRef"]]
        assert playback["playDefinition"] == proof["playDefinition"]
        metric = (
            sum(values[k] for k in ("likes", "comments", "favorites", "shares")) / values["plays"]
        )
        assert metric == pytest.approx(member["metricValue"])
        recomputed[member["canonicalVideoId"]] = metric
    median_member = next(row for row in proof["members"] if row["canonicalVideoId"] == "own-5")
    assert proof["windowDays"] == 90
    assert proof["median"] == pytest.approx(0.17)
    assert median(recomputed.values()) == pytest.approx(proof["median"])
    assert proof["median"] == pytest.approx(median_member["metricValue"])
    output = next(row for row in proof["outputs"] if row["canonicalVideoId"] == "own-1")
    assert output["selectionMetric"] == pytest.approx(0.32)
    assert output["relativeIndex"] == pytest.approx(1.8823529411764706)
    for output in proof["outputs"]:
        assert output["selectionMetric"] == pytest.approx(recomputed[output["canonicalVideoId"]])
        assert output["relativeIndex"] == pytest.approx(output["selectionMetric"] / proof["median"])

    settled = effects()
    assert settled.wallet == (100, 0) and settled.free_grants == [(V1_REPORT_ID,)]
    assert [entry[0] for entry in settled.ledger] == ["RESERVE", "RELEASE"]
    assert [row[2] for row in settled.snapshots] == [1, 2]
    median_path = evidence_paths["plays-own-5"]
    for path in (report_path, median_path):
        assert client.get(path).status_code == 401
        _assert_error(
            client.get(path, headers=actors.outsider_headers),
            404,
            "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND",
        )
        _assert_error(
            client.get(path, headers=actors.master_headers),
            404,
            "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND",
        )
    _assert_error(
        client.get(median_path.replace("Version=2", "Version=1"), headers=headers),
        404,
        "ACCOUNT_DIAGNOSIS_EVIDENCE_NOT_FOUND",
    )
    actors.set_sub_scope(client, ["viral_data"])
    for path in (report_path, median_path):
        _assert_error(client.get(path, headers=headers), 403, "SUB_ACCOUNT_FEATURE_DISABLED")
    actors.set_sub_scope(client, ["account_diagnosis"])
    assert _submit(client, headers, "real-metric-proof").json()["reportId"] == report_id
    assert effects() == settled
    assert client.get(f"{V1}/{V1_REPORT_ID}", headers=actors.master_headers).json()["report"] == {
        "score": 64
    }

    # 用历史 JSON 夹具验证读取兼容，保留原实测值且不追加历史推算证据。
    old = document.copy()
    old.pop("ownPerformanceProvenance")
    old["evidence"] = [
        {key: value for key, value in row.items() if key not in {"observation", "inputRefs"}}
        for row in old["evidence"]
    ]
    with psycopg.connect(route_state) as raw:
        raw.execute(
            "UPDATE account_diagnosis_job_reports SET report_json=%s "
            "WHERE source_task_id=%s AND version=2",
            (Jsonb(old), task_id),
        )
    historic = client.get(report_path, headers=headers).json()["report"]
    assert historic["ownPerformanceProvenance"] is None
    assert historic["modules"]["ownComparison"] == document["modules"]["ownComparison"]
    historic_row = client.get(median_path, headers=headers).json()
    assert historic_row["ownPerformanceProvenanceVersion"] is None
    assert historic_row["evidence"]["observation"] is None
    assert effects() == settled

    monkeypatch.setattr(paired, "finish_task", original)

    def collect_without_metrics(scope, actor_id, as_of):
        return replace(collect(scope, actor_id, as_of), works=())

    new_job = _submit(client, headers, "real-metric-proof-unavailable")
    assert new_job.status_code == 202, new_job.text
    alt_id = new_job.json()["reportId"]
    assert alt_id != report_id
    assert (
        run_pg_worker_once(
            worker_id="m2-metric-proof-unavailable",
            storage=storage,
            max_tasks=1,
            diagnosis_analysis=replace(analysis, collect=collect_without_metrics),
        )
        == 1
    )
    alternate = f"{V2}/reports/{alt_id}"
    alternate_report = client.get(alternate, headers=headers).json()["report"]
    assert alternate_report["completeness"] == "partial"
    assert alternate_report["ownPerformanceProvenance"] is None
    assert alternate_report["modules"]["ownComparison"]["data"] is None
    assert alternate_report["modules"]["ownComparison"]["missingReasons"]
    without_metrics = effects()
    assert without_metrics.wallet == (100, 0)
    assert without_metrics.free_grants == settled.free_grants
    assert [row[0] for row in without_metrics.ledger] == ["RESERVE", "RELEASE"] * 2
    _assert_error(
        client.get(f"{alternate}/evidence/plays-own-5?snapshotVersion=2", headers=headers),
        404,
        "ACCOUNT_DIAGNOSIS_EVIDENCE_NOT_FOUND",
    )
    assert effects() == without_metrics
    print(
        f"实测组 5/6、原值引用 10、输出 4、中位未入选、报告和证据 HTTP 200；"
        f"拒绝 {', '.join(rejected)}，保留基础快照及 (92,8)；"
        "实测与缺项 PARTIAL 均返回 (100,0)，各一次 RESERVE/RELEASE；历史无重算依据"
    )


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


def _public_cohort_for_cache(report):
    raw = report.model_dump(mode="json")
    own = raw["modules"]["ownComparison"]["data"]
    examples = (own["high"][0], own["low"][0])
    videos = [row["canonicalVideoId"] for row in examples]
    refs = [f"public-input:{video}" for video in videos]
    captured = report.account.collectedAt
    observations, members, outputs = [], [], []
    for work, raw_ref, value in zip(examples, refs, (300, 30), strict=True):
        video = work["canonicalVideoId"]
        source = {
            "platform": "douyin",
            "canonicalAccountId": CANONICAL_ID,
            "canonicalVideoId": video,
            "source": "public",
            "capturedAt": captured.isoformat(),
        }
        derived_ref = f"public-output:{video}"
        values = {"likes": value, "comments": 0, "favorites": 0, "shares": 0}
        observations.append(
            {
                **source,
                "evidenceId": raw_ref,
                "coveredFields": list(values),
                "observation": {"values": values},
            }
        )
        members.append(
            {
                "canonicalVideoId": video,
                "publishedAt": (captured - timedelta(days=4)).isoformat(),
                "metricValue": value,
                "plays": None,
                **{key: {"value": count, "evidenceRef": raw_ref} for key, count in values.items()},
            }
        )
        outputs.append(
            {
                "canonicalVideoId": video,
                "evidenceRef": derived_ref,
                "selectionMetric": value,
                "relativeIndex": None,
            }
        )
        raw["evidence"].append(
            {
                **source,
                "evidenceId": derived_ref,
                "coveredFields": ["selectionMetric"],
                "inputRefs": refs,
            }
        )
        work["metrics"]["selectionMetric"] = {
            "status": "measured",
            "value": value,
            "metricSource": "public",
            "evidenceRefs": [derived_ref],
        }
    group = {
        "ruleVersion": "relative-performance-v2",
        "basis": "public_interactions",
        "playDefinition": None,
        "windowDays": 30,
        "median": 165,
    }
    own["selection"] = {
        **group,
        "sampleSize": 2,
        "accountCount": 1,
        "selectedHigh": videos[:1],
        "selectedLow": videos[1:],
        "evidenceRefs": refs,
    }
    provenance = {
        **group,
        "unit": "count",
        "canonicalAccountId": CANONICAL_ID,
        "capturedAt": captured.isoformat(),
        "contentForm": "case-showcase",
        "members": members,
        "outputs": outputs,
    }
    raw["ownPerformanceProvenance"] = provenance
    raw["evidence"].extend(observations)
    return validate_report_document(raw), {"provenance": provenance, "rawEvidence": observations}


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
    report, grants = _report_and_grants(lease, origin["reportId"], complete=True)
    proof_checkpoint = None
    if not free_alias:
        report, proof_checkpoint = _public_cohort_for_cache(report)
        grants = [
            DiagnosisEvidenceGrant(origin["reportId"], lease.task_id, owner, CANONICAL_ID, row)
            for row in report.evidence
        ]
    for phase in PHASES:
        if phase == "own_analysis" and proof_checkpoint is not None:
            with psycopg.connect(route_state) as raw:
                conn = BusinessConnection.postgres(raw)
                record_phase(
                    conn, lease=lease, phase=phase, status="running", processed=0, target=2
                )
                record_phase(
                    conn,
                    lease=lease,
                    phase=phase,
                    status="succeeded",
                    processed=2,
                    checkpoint={"ownMetricEvidence": proof_checkpoint},
                )
        else:
            _mark_stage(route_state, lease, phase)
    publication = prepare_report_snapshot(report, grants)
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
    if not free_alias:
        group = origin_doc["report"]["ownPerformanceProvenance"]
        assert (group["version"], group["unit"], group["median"]) == (1, "count", 165)
        for result in group["outputs"]:
            assert result["relativeIndex"] is None
        ref = "public-input:own-video"
        suffix = f"/evidence/{ref}?snapshotVersion={origin_doc['snapshotVersion']}"
        original, copied = (
            client.get(f"{path}{suffix}", headers=master).json()
            for path in (origin_path, alias_path)
        )
        assert copied == {**original, "reportId": alias["reportId"]}
        assert copied["ownPerformanceProvenanceVersion"] == 1
        assert copied["evidence"]["observation"]["values"]["comments"] == 0
        assert (
            client.get(
                f"{alias_path}{suffix}", headers=diagnosis_principals.outsider_headers
            ).status_code
            == 404
        )
        assert (
            client.get(
                f"{alias_path}{suffix}", headers=diagnosis_principals.sub_headers
            ).status_code
            == 403
        )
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


@pytest.fixture
def checkpoint_settlement_task(client, route_state, diagnosis_principals):
    """用正常写入保存合成检查点和对账数据，只推进隔离库的任务时钟。"""
    from app.account_diagnosis_job import begin_external_operation, complete_external_operation

    actors = diagnosis_principals
    actors.set_sub_scope(client, ["account_diagnosis"])

    def prepare(mode, call_status, *, publish=True):
        key = "checkpoint-settlement"
        response = _submit(client, actors.sub_headers, key)
        assert response.status_code == 202, response.text
        task_id, report_id = (response.json()[field] for field in ("taskId", "reportId"))
        lease = _acquire(route_state)
        assert (lease.task_id, lease.actor_id, lease.wallet_owner_id) == (
            task_id,
            actors.sub_id,
            actors.wallet_owner_id,
        )
        report, grants = _report_and_grants(lease, report_id)
        checkpoint = {
            "referenceDelivery": {
                "report": report.model_dump(mode="json"),
                "grants": [row.evidence.model_dump(mode="json") for row in grants],
            },
            "peerPrivate": {"versioned": mode == "versioned"},
        }
        with psycopg.connect(route_state) as raw:
            conn = BusinessConnection.postgres(raw)
            bind_canonical_account(conn, lease=lease, canonical_account_id=CANONICAL_ID)
            record_phase(conn, lease=lease, phase="snapshot", status="running", processed=0)
            for sample_key, status, result, audit in (
                ("profile-bookkeeping", "succeeded", {"fixture": True}, "local-profile-record"),
                ("optional-bookkeeping", call_status, None, "local-reconciliation-record"),
            ):
                call = begin_external_operation(
                    conn, lease=lease, phase="snapshot", sample_key=sample_key
                )
                assert call.status == "new"
                if status != "started":
                    complete_external_operation(
                        conn,
                        lease=lease,
                        key=call.key,
                        status=status,
                        result=result,
                        audit_ref=audit,
                    )
            count = report.legacyScore.sample_size
            record_phase(
                conn,
                lease=lease,
                phase="snapshot",
                status="succeeded",
                processed=count,
                target=count,
            )
            if publish:
                publish_basic_report(
                    conn, lease=lease, report=prepare_report_snapshot(report, grants)
                )
            if mode is not None:
                for phase in ("own_analysis", "benchmark"):
                    record_phase(
                        conn,
                        lease=lease,
                        phase=phase,
                        status="skipped",
                        processed=0,
                        error_code="ACCOUNT_DIAGNOSIS_PARTIAL",
                    )
                record_phase(
                    conn, lease=lease, phase="reference_analysis", status="running", processed=0
                )
                record_phase(
                    conn,
                    lease=lease,
                    phase="reference_analysis",
                    status="succeeded",
                    processed=1,
                    target=6,
                    checkpoint=checkpoint,
                )
        return key, lease, checkpoint

    return prepare


@pytest.mark.parametrize(
    ("mode", "call_status", "publish"),
    [
        pytest.param("fixed", "uncertain", True, id="fixed-uncertain"),
        pytest.param("versioned", "started", True, id="versioned-started"),
        pytest.param("fixed", "uncertain", False, id="fixed-no-report"),
    ],
)
def test_v2_recovery_releases_committed_reference_with_pending_call(
    client,
    route_state,
    diagnosis_principals,
    checkpoint_settlement_task,
    mode,
    call_status,
    publish,
):
    from app.account_diagnosis_job import recover_tasks

    actors = diagnosis_principals
    key, lease, checkpoint = checkpoint_settlement_task(mode, call_status, publish=publish)
    task_id, report_id = lease.task_id, lease.report_id
    report_path = f"{V2}/reports/{report_id}"
    initial_report = client.get(report_path, headers=actors.sub_headers)
    assert initial_report.status_code == (200 if publish else 404)
    before = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert before.wallet == (92, 8)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        assert recover_tasks(conn, reference_mode=mode) == 0
        previous_rows = raw.execute(
            "SELECT sample_key,status,operation_key,result_json,audit_ref,completed_at "
            "FROM account_diagnosis_job_calls WHERE task_id=%s ORDER BY sample_key",
            (task_id,),
        ).fetchall()
        previous_calls = [tuple(row) for row in previous_rows]
        raw.execute(
            "UPDATE account_diagnosis_jobs SET lease_until=clock_timestamp()-interval '1 second', "
            "deadline=clock_timestamp()-interval '1 second' WHERE id=%s",
            (task_id,),
        )
        assert recover_tasks(conn) == 0
        assert acquire_task(conn, worker_id="recovery-check", reference_mode=mode) is None

    def recover(specific_mode):
        with psycopg.connect(route_state) as raw:
            return recover_tasks(
                BusinessConnection.postgres(raw),
                reference_mode=mode if specific_mode else None,
                include_local_reference=not specific_mode,
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(recover, (True, False))) == [0, 1]
    assert recover(True) == 0
    result = client.get(f"{V2}/tasks/{task_id}", headers=actors.sub_headers)
    assert result.status_code == 200, result.text
    task = result.json()
    status = "PARTIAL" if publish else "FAILED"
    assert (task["status"], task["billedCredits"], task["reportAvailable"], task["retryable"]) == (
        status,
        0,
        publish,
        False,
    )
    assert task["errorCode"] == "ACCOUNT_DIAGNOSIS_EXTERNAL_UNCERTAIN"
    final_report = client.get(report_path, headers=actors.sub_headers)
    assert final_report.status_code == initial_report.status_code
    assert final_report.json() == initial_report.json()
    if publish:
        assert final_report.json()["snapshotVersion"] == 1
    after = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert after.snapshots == before.snapshots
    assert after.wallet == (100, 0)
    assert after.ledger == [("RESERVE", -8, 8), ("RELEASE", 8, -8)]
    replay = _submit(client, actors.sub_headers, key)
    assert replay.status_code == 200 and replay.json()["taskId"] == task_id
    assert diagnosis_effects(route_state, actors.wallet_owner_id) == after
    with psycopg.connect(route_state) as raw:
        stage = raw.execute(
            "SELECT status,processed,checkpoint FROM account_diagnosis_job_phases "
            "WHERE task_id=%s AND position=%s",
            (task_id, PHASES.index("reference_analysis")),
        ).fetchone()
        assert stage == ("succeeded", 1, checkpoint)
        calls = raw.execute(
            "SELECT sample_key,status,operation_key,result_json,audit_ref,completed_at "
            "FROM account_diagnosis_job_calls WHERE task_id=%s ORDER BY sample_key",
            (task_id,),
        ).fetchall()
        if call_status == "started":
            previous, settled = previous_calls[0], calls[0]
            assert settled[:5] == (previous[0], "uncertain", previous[2], None, previous[2])
            assert settled[5] is not None
            assert calls[1:] == previous_calls[1:]
        else:
            assert calls == previous_calls
    print(
        "R07_SETTLEMENT",
        mode,
        call_status,
        status,
        "snapshot",
        int(publish),
        "billed",
        task["billedCredits"],
        "ledger",
        [row[0] for row in after.ledger],
        "durable_receipts",
        len(calls),
    )


@pytest.mark.parametrize(
    "mode", [pytest.param(None, id="ordinary"), pytest.param("fixed", id="fixed")]
)
def test_v2_recovery_keeps_known_failure_reclaim_and_expiry(
    client, route_state, diagnosis_principals, checkpoint_settlement_task, mode
):
    from app.account_diagnosis_job import recover_tasks

    actors = diagnosis_principals
    _, lease, _ = checkpoint_settlement_task(mode, "failed")
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute(
            "UPDATE account_diagnosis_jobs SET lease_until=clock_timestamp()-interval '1 second' "
            "WHERE id=%s",
            (lease.task_id,),
        )
        assert recover_tasks(conn, reference_mode=mode) == 0
        if mode is not None:
            assert acquire_task(conn, worker_id="ordinary-worker") is None
        claimed = acquire_task(conn, worker_id="retry-worker", reference_mode=mode)
        assert claimed is not None and claimed.task_id == lease.task_id
        assert claimed.token != lease.token and claimed.reference_resume_mode == mode
    assert diagnosis_effects(route_state, actors.wallet_owner_id).wallet == (92, 8)
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute(
            "UPDATE account_diagnosis_jobs SET lease_until=clock_timestamp()-interval '1 second', "
            "deadline=clock_timestamp()-interval '1 second' WHERE id=%s",
            (lease.task_id,),
        )
        assert recover_tasks(conn, reference_mode=mode) == 1
        assert recover_tasks(conn, reference_mode=mode) == 0
    response = client.get(f"{V2}/tasks/{lease.task_id}", headers=actors.sub_headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["status"], body["errorCode"], body["billedCredits"], body["retryable"]) == (
        "PARTIAL",
        "ACCOUNT_DIAGNOSIS_TASK_EXPIRED",
        0,
        True,
    )
    after = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert after.wallet == (100, 0)
    assert after.ledger == [("RESERVE", -8, 8), ("RELEASE", 8, -8)]
    print("R07_EXPIRY", mode or "ordinary", "reclaimed", True, "retryable", body["retryable"])
