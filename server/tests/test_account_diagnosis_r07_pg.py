"""受控固定来源用真实工作线程、PG 发布和已鉴权的同版 PNG。"""

# ruff: noqa: F401, F811
import hashlib
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from io import BytesIO
from threading import Event

import psycopg
import pytest
from account_diagnosis_v2_fixtures import diagnosis_effects, diagnosis_principals
from alembic import command
from cryptography.fernet import Fernet
from PIL import Image
from psycopg.types.json import Jsonb
from sqlalchemy.exc import DBAPIError
from test_account_diagnosis_content import _discovery, _model
from test_account_diagnosis_media_analysis import _ffmpeg, storage, videos
from test_account_diagnosis_paired_pg import _independent_png, _prepare_fixture
from test_account_diagnosis_v2_pg import (
    ALIAS,
    CANONICAL_ID,
    V2,
    _submit,
    client,
    registration_dsn,
    route_state,
)
from test_customer_registration import _alembic_config
from test_customer_registration import client as registration_client

from app import account_diagnosis_paired_worker as paired
from app import account_diagnosis_r07 as r07
from app import generation_worker
from app.account_diagnosis_basic_worker import ReferenceResume
from app.account_diagnosis_content import ReferenceMedia
from app.account_diagnosis_job import PHASES, acquire_task, bind_canonical_account
from app.account_diagnosis_media_analysis import AuthorizedMedia, analyze_work
from app.account_diagnosis_profile import ProfileWork, WorkFormat, WorkObservation
from app.account_diagnosis_r07_authority import (
    FIXED_AUTHORITY_ENV,
    VERSIONED_AUTHORITY_ENV,
    FixedReferenceAuthority,
    reference_loopback_enabled,
)
from app.asr import TranscriptResult
from app.billing_meter import diagnosis_physical_request
from app.db_pg import CUSTOMER_PRODUCTION_ENV, DATABASE_URL_ENV
from app.db_portable import BusinessConnection
from app.settings import SETTINGS_KEY_ENV
from app.storage import STORAGE_ROOT_ENV

pytestmark = pytest.mark.pg


def fixed_r07_fixture(
    client,
    actors,
    monkeypatch,
    storage,
    videos,
    tmp_path,
    *,
    source_mode="whole",
    epoch=1,
    versioned=False,
    target_fields=None,
    complete=False,
):
    from app.account_diagnosis_benchmark import CaptureSource

    actors.set_sub_scope(client, ["account_diagnosis"])
    worker, transport, _ = _prepare_fixture(
        "complete" if complete else "play",
        storage,
        videos,
        monkeypatch,
        target_fields=target_fields,
    )
    manifest_file = tmp_path / "trusted-local-authority.json"
    monkeypatch.setenv(
        VERSIONED_AUTHORITY_ENV if versioned else FIXED_AUTHORITY_ENV, str(manifest_file)
    )
    monkeypatch.setenv(STORAGE_ROOT_ENV, str(storage.root))
    manifest = {"version": 1, "grants": []}
    calls = []
    media_state = {}

    def write_manifest():
        candidate = manifest_file.with_suffix(".tmp")
        candidate.write_text(json.dumps(manifest), encoding="utf-8")
        candidate.replace(manifest_file)

    write_manifest()

    def spawn_grant(actor_id, asset, *, allow_audio=False, ai=False):
        name = f"{asset.work_id.canonical_video_id}-{asset.kind}"
        grant = {
            "actor_id": actor_id,
            "account_id": asset.work_id.canonical_account_id,
            "video_id": asset.work_id.canonical_video_id,
            "asset_id": f"original-{name}",
            "uri": asset.storage_uri,
            "sha256": asset.sha256,
            "kind": asset.kind,
            "asset_version": f"file-{epoch}",
            "authorization_id": f"permission-{name}",
            "authorization_version": f"permission-v{epoch}",
            "revision": f"authority-{epoch}",
            "allow_audio": allow_audio,
            "receipts": [{"id": f"source-{name}", "kind": "ai"}] if ai else [],
        }
        if ai and source_mode == "opening":
            grant["receipts"][0].update(start_pts=0, end_pts=2048, time_base="1/10240")
        elif ai and source_mode == "disjoint":
            grant["receipts"][0].update(start_pts=0, end_pts=2048, time_base="1/10240")
            grant["receipts"].append(
                {
                    "id": "middle-denial",
                    "kind": "real",
                    "start_pts": 20000,
                    "end_pts": 35200,
                    "time_base": "1/10240",
                }
            )
        elif ai and source_mode == "conflict":
            grant["receipts"].append({"id": "late-conflict", "kind": "real"})
        manifest["grants"].append(grant)
        return grant["authorization_id"]

    def collect(scope, actor_id, as_of):
        assert actor_id == actors.sub_id and scope.owner_id == actors.wallet_owner_id
        inputs = worker.collect(scope, actor_id, as_of)
        media, receipts = dict(inputs.media), dict(inputs.format_frames)
        fixed_media, rows = {}, []
        seeds = (
            _discovery(count=6, source=CaptureSource.PUBLIC_POOL).collection.works
            if complete
            else _discovery(count=5).collection.works
        )
        peers = sorted(key for key in media if key.canonical_account_id != scope.target_account_id)
        cover = BytesIO()
        Image.new("RGB", (84, 44), "white").save(cover, format="PNG")
        manifest["grants"].clear()
        for seed, key in zip(seeds, peers, strict=True):
            is_voice = complete or key.canonical_video_id == "201"
            original = media[key]
            if is_voice:
                stored = storage.put_object(
                    "r07/voice.mp4", videos["talking"], content_type="video/mp4"
                )
                original = replace(original, storage_uri=stored.uri, sha256=stored.sha256)
                media[key] = original
                scan = analyze_work(
                    key, scope=scope, media=original, storage=storage, visual_only=True
                )
                anchor = next(row for row in scan.evidence if "middle" in row.covered_fields)
                receipts[f"format-{key.canonical_video_id}"] = replace(
                    anchor, authorized_actor_id=actor_id
                )
            if key.canonical_video_id == "202":
                path = tmp_path / "format-1200.mp4"
                path.write_bytes(videos["silent"])
                png = _independent_png(
                    path, tmp_path / "format-1200.png", index=12, actual_seconds="1.2"
                )
                blob = storage.put_object(
                    "r07/format-receipt-1200.png", png, content_type="image/png"
                )
                receipts["format-202"] = replace(
                    receipts["format-202"],
                    time_ms=1200,
                    asset_key=blob.key,
                    content_sha256=blob.sha256,
                )
            portrait = storage.put_object(
                f"r07/covers/{key.canonical_video_id}.png",
                cover.getvalue(),
                content_type="image/png",
            )
            image = AuthorizedMedia(scope, key, portrait.uri, portrait.sha256, as_of, "image")
            permit = spawn_grant(actor_id, original, allow_audio=is_voice, ai=is_voice)
            cover_permit = spawn_grant(actor_id, image)
            profile = inputs.profiles[key]
            if is_voice:
                profile = ProfileWork(
                    key.canonical_video_id,
                    profile.published_at,
                    (
                        WorkObservation(
                            "media_provenance",
                            f"format-{key.canonical_video_id}",
                            format=WorkFormat.REAL_PERSON_TALKING,
                        ),
                    ),
                )
            fixed_media[key] = ReferenceMedia(
                original,
                image,
                profile,
                analysis_allowed=True,
                authorization_id=permit,
                cover_authorization_id=cover_permit,
                original_version=f"file-{epoch}",
                authorization_version=f"permission-v{epoch}",
                cover_version=f"file-{epoch}",
                cover_authorization_version=f"permission-v{epoch}",
            )
            rows.append(
                replace(
                    seed,
                    canonical_video_id=key.canonical_video_id,
                    canonical_account_id=key.canonical_account_id,
                    captured_at=as_of,
                    published_at=profile.published_at,
                    title="湖南乡墅设计 户型及预算",
                )
            )
        media_state.update(fixed_media)
        write_manifest()
        return replace(
            inputs,
            grants=tuple(
                replace(grant, evidence=grant.evidence.model_copy(update={"timeMs": 1200}))
                if grant.evidence.evidenceId == "format-202"
                else grant
                for grant in inputs.grants
            ),
            media=media,
            format_frames=receipts,
            fixed_peer_facts=tuple(rows),
            reference_media=fixed_media,
            reference_model=model,
            reference_transcribe=asr,
            model=own_model if complete else inputs.model,
        )

    def own_model(request):
        return {
            "confidence": "high",
            "conflict": False,
            "findings": [
                row.model_dump(exclude={"kind"})
                for row in request.candidates
                if row.aspect == "scene"
            ],
        }

    def model(request):
        calls.append("review" if request.review else "visual")
        with diagnosis_physical_request():
            reply = _model(request)
        if request.evidence[0].work_id.canonical_video_id == "201":
            for slot in ("opening", "middle"):
                frame = next(row for row in request.evidence if slot in row.covered_fields)
                reply["findings"].append(
                    {
                        "aspect": "scene",
                        "text": "这里是 AI 示意，并非实拍。",
                        "refs": [frame.evidence_id],
                    }
                )
        return reply

    def asr(content, duration):
        calls.append("asr")
        assert content and duration > 0
        with diagnosis_physical_request():
            return TranscriptResult("合成原片的短语，不构成真实项目结论。", duration, "zh")

    return replace(
        worker,
        collect=collect,
        fixed_reference=True,
        versioned_reference=versioned,
        external_search_allowed=False,
    ), (
        manifest,
        write_manifest,
        media_state,
        transport,
        calls,
    )


@pytest.mark.parametrize("complete", (True, False))
def test_resident_settles_only_complete_r07_report(
    client, route_state, diagnosis_principals, monkeypatch, storage, videos, tmp_path, complete
):
    import socket
    from time import monotonic
    from types import SimpleNamespace
    from uuid import uuid4

    from test_account_diagnosis_source import _pool_work

    from app.account_diagnosis_resident import _external_receipt, _lock_authorized_media

    connect = socket.socket.connect

    def loopback(sock, address):
        if isinstance(address, tuple) and address[0] not in {"127.0.0.1", "::1", "localhost"}:
            raise AssertionError("隔离验收仅允许回环连接")
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", loopback)
    actors = diagnosis_principals
    worker, (manifest, write_manifest, _, _, calls) = fixed_r07_fixture(
        client,
        actors,
        monkeypatch,
        storage,
        videos,
        tmp_path,
        complete=complete,
        target_fields={"follower_count": 1000},
    )
    collect = worker.collect
    actor = SimpleNamespace(actor_id=actors.sub_id, wallet_owner_id=actors.wallet_owner_id)

    def seeded(scope, actor_id, as_of):
        inputs = collect(scope, actor_id, as_of)
        with psycopg.connect(route_state) as raw:
            for work, asset in inputs.media.items():
                if work.canonical_account_id != scope.target_account_id:
                    continue
                raw.execute(
                    "DELETE FROM viral_media_preparations WHERE id=%s",
                    (f"resident-{work.canonical_video_id}",),
                )
                raw.execute(
                    "DELETE FROM viral_videos WHERE platform=%s AND video_id=%s",
                    (work.platform, work.canonical_video_id),
                )
                _pool_work(raw, work.canonical_video_id, owner=actor_id)
                raw.execute(
                    "INSERT INTO viral_media_preparations "
                    "(id,platform,video_id,media_kind,status,storage_uri) "
                    "VALUES (%s,%s,%s,'video','SUCCEEDED',%s)",
                    (
                        f"resident-{work.canonical_video_id}",
                        work.platform,
                        work.canonical_video_id,
                        asset.storage_uri,
                    ),
                )
            if complete:
                raw.execute(
                    "INSERT INTO billing_tariffs (service,enabled,unit_credits,unit_rounding) "
                    "VALUES ('analysis',true,2,'ceil') ON CONFLICT (service) DO UPDATE SET "
                    "enabled=EXCLUDED.enabled,unit_credits=EXCLUDED.unit_credits,"
                    "unit_rounding=EXCLUDED.unit_rounding"
                )
                for grant in manifest["grants"]:
                    if grant["kind"] != "video":
                        continue
                    video_id = grant["video_id"]
                    project_id = f"resident-creative-project-{video_id}"
                    asset_id = f"resident-creative-asset-{video_id}"
                    raw.execute(
                        "INSERT INTO projects (id,owner_user_id,name) "
                        "VALUES (%s,%s,'合成创作项目')",
                        (project_id, actor_id),
                    )
                    raw.execute(
                        "INSERT INTO assets (id,project_id,kind,storage_uri,sha256,size_bytes,"
                        "content_type,metadata_json,created_by_user_id) "
                        "VALUES (%s,%s,'reference_video',%s,%s,%s,'video/mp4',%s,%s)",
                        (
                            asset_id,
                            project_id,
                            grant["uri"],
                            grant["sha256"],
                            len(videos["talking"]),
                            json.dumps({"duration_seconds": 6}),
                            actor_id,
                        ),
                    )
                    grant.update(
                        creative_project_id=project_id,
                        creative_asset_id=asset_id,
                        breakdown_version="synthetic-breakdown-v1",
                    )
                write_manifest()
        return inputs

    class MeteredFixtureWorker(paired.PairedDiagnosis):
        def __call__(self, connection, lease, basic, snapshot):
            def collect_metered(scope, actor_id, as_of):
                inputs = seeded(scope, actor_id, as_of)

                def observe(request):
                    work = request.evidence[0].work_id

                    def invoke():
                        with diagnosis_physical_request():
                            return inputs.model(request)

                    return _external_receipt(
                        connection,
                        lease,
                        work,
                        f"fixture-own:{work.canonical_video_id}",
                        invoke,
                        media_version=inputs.media[work].source_version,
                    )

                return replace(inputs, model=observe)

            paired.PairedDiagnosis.__call__(
                replace(self, collect=collect_metered), connection, lease, basic, snapshot
            )

    worker = MeteredFixtureWorker(
        storage,
        collect=seeded,
        fixed_reference=True,
        authorize_own=lambda conn, versions: _lock_authorized_media(conn, actor, versions),
    )
    monkeypatch.setattr(generation_worker, "get_media_storage", lambda _: storage)
    monkeypatch.setattr(
        generation_worker, "reclaim_expired_content_objects_throttled", lambda _: None
    )
    monkeypatch.setattr(generation_worker, "dispatch_alert_digest_throttled", lambda: None)
    monkeypatch.setattr(generation_worker, "_recharge_sweep_due", lambda: False)
    monkeypatch.setattr(generation_worker, "_reconcile_due", lambda: False)
    monkeypatch.setattr(generation_worker, "sweep_replica_pipelines", lambda **_: None)
    publish = paired._finish_reference_delivery

    def observe_publish(*args, **kwargs):
        try:
            return publish(*args, **kwargs)
        except ValueError as exc:
            print("RESIDENT_PUBLICATION_REJECTED", str(exc), flush=True)
            raise

    monkeypatch.setattr(paired, "_finish_reference_delivery", observe_publish)
    key = f"resident-shared-{complete}"
    initial = diagnosis_effects(route_state, actors.wallet_owner_id)
    submitted = _submit(client, actors.sub_headers, key)
    assert submitted.status_code == 202, submitted.text
    task_id, report_id = (submitted.json()[field] for field in ("taskId", "reportId"))
    assert diagnosis_effects(route_state, actors.wallet_owner_id).wallet == (92, 8)
    deadline = monotonic() + 120

    def terminal():
        with psycopg.connect(route_state) as raw:
            result = raw.execute(
                "SELECT status FROM account_diagnosis_jobs WHERE id=%s", (task_id,)
            ).fetchone()
            return result[0] in {"PARTIAL", "FAILED", "SUCCEEDED"} or monotonic() > deadline

    generation_worker.run_forever_pg(
        worker_id="shared-resident",
        idle_seconds=0.05,
        stop_requested=terminal,
        diagnosis_analysis=worker,
    )
    task = client.get(f"{V2}/tasks/{task_id}", headers=actors.sub_headers).json()
    path = f"{V2}/reports/{report_id}"
    response = client.get(path, headers=actors.sub_headers)
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["snapshotVersion"] == 2, (task["status"], task["errorCode"], task["stages"])
    reference = next(row for row in report["report"]["evidence"] if row["source"] == "public")
    evidence = client.get(
        f"{path}/evidence/{reference['evidenceId']}",
        headers=actors.sub_headers,
        params={"snapshotVersion": 2},
    )
    assert evidence.status_code == 200 and evidence.json()["snapshotVersion"] == 2
    after = diagnosis_effects(route_state, actors.wallet_owner_id)
    with psycopg.connect(route_state) as raw:
        receipts = raw.execute(
            "SELECT sample_key,status FROM account_diagnosis_job_calls WHERE task_id=%s "
            "ORDER BY sample_key",
            (task_id,),
        ).fetchall()
        attempts = raw.execute(
            "SELECT count(*) FROM billing_attempts a "
            "JOIN billing_operations b ON a.operation_id=b.id "
            "WHERE b.api_metadata::jsonb->>'diagnosis_operation_key' IN "
            "(SELECT operation_key FROM account_diagnosis_job_calls WHERE task_id=%s)",
            (task_id,),
        ).fetchone()[0]
        physical = raw.execute(
            "SELECT COALESCE(sum((result_json->>'physicalRequests')::int),0) "
            "FROM account_diagnosis_job_calls WHERE task_id=%s",
            (task_id,),
        ).fetchone()[0]
        saved = raw.execute(
            "SELECT j.actor_id,j.wallet_owner_id,j.report_id,r.version "
            "FROM account_diagnosis_jobs j JOIN account_diagnosis_job_reports r "
            "ON r.id=j.report_snapshot_id WHERE j.id=%s",
            (task_id,),
        ).fetchone()
        assert saved == (actors.sub_id, actors.wallet_owner_id, report_id, 2)
    ledger = [row[0] for row in after.ledger]
    print(
        "RESIDENT_OBSERVED",
        {
            "complete_input": complete,
            "status": task["status"],
            "billed": task["billedCredits"],
            "snapshot": report["snapshotVersion"],
            "coverage": report["report"]["coverage"],
            "gaps": report["report"]["missingReasons"],
            "module_gaps": {
                key: report["report"]["modules"][key]["missingReasons"]
                for key in ("ownComparison", "benchmarkAccounts", "referenceWorks", "actionCards")
            },
            "ledger": ledger,
            "before": initial.wallet,
            "after": after.wallet,
            "receipts": receipts,
            "billing_attempts": attempts,
            "reference_requests": calls,
            "reference_physical_receipts": physical,
        },
        flush=True,
    )
    assert all(status == "succeeded" for _, status in receipts) and attempts > 0
    assert physical == len(calls) > 0
    assert task["status"] == ("SUCCEEDED" if complete else "PARTIAL")
    assert task["billedCredits"] == (8 if complete else 0)
    assert ledger == ["RESERVE", "SETTLE" if complete else "RELEASE"]
    assert after.wallet == ((92, 0) if complete else (100, 0))
    assert report["report"]["completeness"] == ("complete" if complete else "partial")
    replay = _submit(client, actors.sub_headers, key)
    assert replay.status_code == 200 and replay.json()["taskId"] == task_id
    assert diagnosis_effects(route_state, actors.wallet_owner_id) == after
    if complete:
        plan = report["actionPlan"]
        assert plan["status"] == "available" and plan["snapshotVersion"] == 2
        topic = report["report"]["modules"]["topics"]["data"][0]
        draft_path = f"{V2}/creation-drafts"
        draft_id = str(uuid4())
        draft_body = {
            "draftId": draft_id,
            "reportId": report_id,
            "snapshotVersion": 2,
            "kind": "topic",
            "itemId": topic["topicId"],
        }
        old = client.post(
            draft_path, headers=actors.sub_headers, json={**draft_body, "snapshotVersion": 1}
        )
        assert old.status_code == 404
        response = client.post(draft_path, headers=actors.sub_headers, json=draft_body)
        assert response.status_code == 200, response.text
        assert response.json()["topic"]["topicId"] == topic["topicId"]
        confirm_path = f"{draft_path}/{draft_id}/confirm-topic"
        receipt = client.post(confirm_path, headers=actors.sub_headers)
        assert receipt.status_code == 200, receipt.text
        repeated = client.post(confirm_path, headers=actors.sub_headers)
        assert repeated.status_code == 200 and repeated.json() == receipt.json()
        assert receipt.json()["actorId"] == actors.sub_id
        assert receipt.json()["reportId"] == report_id and receipt.json()["snapshotVersion"] == 2
        assert diagnosis_effects(route_state, actors.wallet_owner_id) == after

        peer_ref = next(ref for card in plan["actionCards"] for ref in card["references"])
        response = client.get(
            f"{path}/evidence/{peer_ref['evidenceRef']}/png",
            headers=actors.sub_headers,
            params={"snapshotVersion": 2},
        )
        assert response.status_code == 200 and response.content.startswith(b"\x89PNG")
        reference_id = str(uuid4())
        response = client.post(
            draft_path,
            headers=actors.sub_headers,
            json={
                **draft_body,
                "draftId": reference_id,
                "kind": "reference",
                "itemId": peer_ref["evidenceRef"],
            },
        )
        assert response.status_code == 200, response.text
        reference = response.json()["reference"]
        assert reference["canonicalVideoId"] == peer_ref["canonicalVideoId"]
        confirm_headers = {
            **actors.sub_headers,
            "Idempotency-Key": f"diagnosis-creation:{reference_id}",
        }
        analysis_path = f"/api/projects/{reference['projectId']}/analysis-tasks"
        analysis_body = {"asset_id": reference["assetId"], "reuse_existing": True}
        restricted = client.post(analysis_path, headers=confirm_headers, json=analysis_body)
        assert restricted.status_code == 403, restricted.text
        assert diagnosis_effects(route_state, actors.wallet_owner_id) == after
        actors.set_sub_scope(client, ["account_diagnosis", "analysis"])

        def analysis_effects():
            with psycopg.connect(route_state) as raw:
                wallet = raw.execute(
                    "SELECT available_credits,reserved_credits FROM wallets WHERE user_id=%s",
                    (actors.wallet_owner_id,),
                ).fetchone()
                tasks = raw.execute(
                    "SELECT id,status FROM analysis_tasks WHERE project_id=%s ORDER BY id",
                    (reference["projectId"],),
                ).fetchall()
                bills = raw.execute(
                    "SELECT id,source_id,state,billing_round,reserved_credits "
                    "FROM billing_operations WHERE user_id=%s AND service='analysis' ORDER BY id",
                    (actors.sub_id,),
                ).fetchall()
                ledger = raw.execute(
                    "SELECT t.billing_operation_id,t.type,t.available_delta,t.reserved_delta "
                    "FROM wallet_transactions t JOIN billing_operations b "
                    "ON b.id=t.billing_operation_id "
                    "WHERE t.user_id=%s AND b.user_id=%s AND b.service='analysis' "
                    "ORDER BY t.created_at,t.id",
                    (actors.wallet_owner_id, actors.sub_id),
                ).fetchall()
            return wallet, tasks, bills, ledger

        baseline = analysis_effects()
        first = client.post(analysis_path, headers=confirm_headers, json=analysis_body)
        assert first.status_code == 202, first.text
        task_id = first.json()["id"]
        accepted = analysis_effects()
        assert len(accepted[1]) == len(baseline[1]) + 1
        assert (task_id, "PENDING") in accepted[1]
        assert len(accepted[2]) == len(baseline[2]) + 1
        bill = next(row for row in accepted[2] if row[1] == task_id)
        assert bill[2:4] == ("PENDING", 1)
        credits = bill[4]
        assert credits > 0
        assert accepted[0] == (baseline[0][0] - credits, baseline[0][1] + credits)
        assert len(accepted[3]) == len(baseline[3]) + 1
        assert accepted[3][-1] == (bill[0], "RESERVE", -credits, credits)
        again = client.post(analysis_path, headers=confirm_headers, json=analysis_body)
        assert again.status_code == 202, again.text
        assert again.json()["id"] == task_id
        assert analysis_effects() == accepted
        actors.set_sub_scope(client, ["account_diagnosis"])
        revoked = client.post(analysis_path, headers=confirm_headers, json=analysis_body)
        assert revoked.status_code == 403, revoked.text
        assert revoked.json()["detail"]["code"] == "SUB_ACCOUNT_FEATURE_DISABLED"
        assert analysis_effects() == accepted
        print(
            "AD10_REFERENCE_REPLAY",
            {"task_delta": 1, "operation_delta": 1, "reserve": credits, "revoked": 403},
            flush=True,
        )
        print(
            "RESIDENT_CREATION",
            {"topic": 200, "old_snapshot": 404, "original_png": 200, "analysis": [403, 202, 202]},
            flush=True,
        )


def test_r07_fixed_source_worker_and_png(
    client, route_state, diagnosis_principals, monkeypatch, storage, videos, tmp_path
):
    actors = diagnosis_principals
    worker, fixture = fixed_r07_fixture(client, actors, monkeypatch, storage, videos, tmp_path)
    analyze = paired.analyze_reference_works

    def trace(discovery, **kwargs):
        result = analyze(discovery, **kwargs)
        print(
            "R07 discovery",
            len(discovery.collection.works),
            len(discovery.shortlist.candidates),
            len(kwargs["formats"]),
            [(row.evidence_ref, row.reason) for row in discovery.shortlist.rejections],
            [(work.id.canonical_video_id, work.missing_reasons) for work in result.works],
        )
        return result

    monkeypatch.setattr(paired, "analyze_reference_works", trace)
    manifest, write_manifest, _, transport, calls = fixture
    headers = actors.sub_headers
    submitted = _submit(client, headers, "r07-fixed-ordinary")
    assert submitted.status_code == 202
    task_id, report_id = (submitted.json()[key] for key in ("taskId", "reportId"))
    path = f"{V2}/reports/{report_id}"
    from app import account_diagnosis_r10_worker as r10_worker

    finish = r10_worker.finish_task
    rejected = []

    def test_action_boundary(conn, **kwargs):
        publication = kwargs["report"]
        draft = publication.report
        own = next(
            row.evidenceId
            for row in draft.evidence
            if row.canonicalAccountId == draft.account.canonicalAccountId and row.timeMs is not None
        )
        peer_proof = conn.execute(
            "SELECT checkpoint->'peerEvidence' FROM account_diagnosis_job_phases "
            "WHERE task_id=%s AND position=%s",
            (task_id, PHASES.index("reference_analysis")),
        ).fetchone()[0]
        group_frame = next(
            ref
            for ref, row in peer_proof["frameBindings"].items()
            if row["purpose"] == "group_format"
        )
        for invalid in (own, group_frame):
            forged = draft.model_copy(deep=True)
            forged.modules.actionCards.data[0].referenceEvidenceRefs = [invalid]
            with pytest.raises(ValueError, match="同行作品帧|行动"), conn.raw.transaction():
                finish(conn, **{**kwargs, "report": replace(publication, report=forged)})
            rejected.append(invalid)
        assert client.get(path, headers=headers).json()["snapshotVersion"] == 1
        assert diagnosis_effects(route_state, actors.wallet_owner_id).wallet == (92, 8)
        return finish(conn, **kwargs)

    monkeypatch.setattr(r10_worker, "finish_task", test_action_boundary)
    monkeypatch.setattr(generation_worker, "get_media_storage", lambda conn: storage)
    stopped = []

    def one_round():
        stopped.append(True)
        return len(stopped) > 1

    generation_worker.run_forever_pg(
        worker_id="r07-fixture",
        idle_seconds=0,
        diagnosis_analysis=worker,
        stop_requested=one_round,
    )
    task = client.get(f"{V2}/tasks/{task_id}", headers=headers).json()
    response = client.get(path, headers=headers)
    payload = response.json()
    with psycopg.connect(route_state) as conn:
        phase = conn.execute(
            "SELECT status,processed,checkpoint FROM account_diagnosis_job_phases "
            "WHERE task_id=%s AND position=%s",
            (task_id, PHASES.index("reference_analysis")),
        ).fetchone()
    assert (task["status"], payload["snapshotVersion"], phase[:2]) == (
        "PARTIAL",
        2,
        ("succeeded", 5),
    ), phase
    report = payload["report"]
    assert report["coverage"]["referenceAnalyzed"] == 5 and not transport.requests
    assert len(rejected) == 2
    proof = phase[2]["peerEvidence"]
    assert (proof["actorId"], proof["walletOwnerId"]) == (actors.sub_id, actors.wallet_owner_id)
    assert {
        row["baseline"]["work_count"] for row in proof["derivedMetrics"].values() if row["baseline"]
    } == {5}
    assert len(calls) == 6 and calls.count("asr") == 1
    assert phase[2]["spend"]["model_calls"] == 5
    with psycopg.connect(route_state) as conn:
        audits = conn.execute(
            "SELECT status,audit_ref,result_json FROM account_diagnosis_job_calls "
            "WHERE task_id=%s AND phase_position=%s",
            (task_id, PHASES.index("reference_analysis")),
        ).fetchall()
    assert len(audits) == len(calls)
    assert all(
        status == "succeeded" and audit and result == {"physicalRequests": 1}
        for status, audit, result in audits
    )
    assert len(phase[2]["peerPrivate"]["sources"]) == 2
    assert len(phase[2]["peerPrivate"]["audio"]) == len(phase[2]["peerPrivate"]["asr"]) == 1
    assert {
        ref
        for card in report["modules"]["actionCards"]["data"]
        for ref in card["referenceEvidenceRefs"]
    } == set(proof["actionReferenceRefs"])

    refs = {row["evidenceId"]: row for row in report["evidence"] if row.get("peerProvenance")}
    target_frames = {
        ref: row
        for ref, row in proof["frameBindings"].items()
        if row["purpose"] == "frame" and row["canonicalVideoId"] == "201"
    }
    frame_ref, frame = next(
        (ref, row) for ref, row in target_frames.items() if row["timeMs"] == 2700
    )
    frame_path = f"{path}/evidence/{frame_ref}/png"
    with psycopg.connect(route_state) as witness:
        session_id, short_lease = witness.execute(
            "UPDATE customer_session_state SET lease_until=clock_timestamp() + interval '1 hour' "
            "WHERE user_id=%s RETURNING session_id,lease_until::timestamptz",
            (actors.sub_id,),
        ).fetchone()

    # 在原件读取前停住，见证连接必须读到已提交的续期并能立即锁同一个会话。
    entered, release = Event(), Event()
    read_image = r07.read_peer_image

    def pause_image_read(*args, **kwargs):
        entered.set()
        assert release.wait(20), "PNG 原件读取未获准继续"
        return read_image(*args, **kwargs)

    session_lock_sql = (
        "SELECT lease_until::timestamptz FROM customer_session_state "
        "WHERE session_id=%s AND user_id=%s FOR UPDATE NOWAIT"
    )
    session_key = (session_id, actors.sub_id)
    sqlstate = None
    during_lease = None
    with monkeypatch.context() as gate, ThreadPoolExecutor(max_workers=1) as executor:
        gate.setattr(r07, "read_peer_image", pause_image_read)
        pending = executor.submit(
            client.get, frame_path, headers=headers, params={"snapshotVersion": 2}
        )
        try:
            assert entered.wait(20), "GET 未进入 PNG 原件读取"
            with psycopg.connect(route_state, connect_timeout=5) as witness:
                assert witness.execute(
                    "SELECT id FROM account_diagnosis_jobs WHERE id=%s FOR UPDATE NOWAIT",
                    (task_id,),
                ).fetchone() == (task_id,)
            try:
                with psycopg.connect(route_state, connect_timeout=5) as witness:
                    (during_lease,) = witness.execute(session_lock_sql, session_key).fetchone()
            except psycopg.errors.LockNotAvailable as exc:
                sqlstate = exc.sqlstate
        finally:
            release.set()
        png = pending.result(timeout=30)
    with psycopg.connect(route_state, connect_timeout=5) as witness:
        (after_lease,) = witness.execute(session_lock_sql, session_key).fetchone()
    assert png.status_code == 200 and png.headers["content-type"] == "image/png"
    assert png.headers["cache-control"] == "no-store"
    original = tmp_path / "tcp-real-original.mp4"
    original.write_bytes(videos["talking"])
    assert hashlib.sha256(original.read_bytes()).hexdigest() == frame["originalAsset"]["sha256"]
    expected = _independent_png(
        original, tmp_path / "tcp-real-2700.png", index=27, actual_seconds="2.7"
    )
    assert png.content == expected
    assert (len(expected), hashlib.sha256(expected).hexdigest()) == (
        frame["pngAsset"]["byteLength"],
        frame["pngAsset"]["sha256"],
    )
    print(
        f"PNG GET witness: task lock available, session SQLSTATE during I/O={sqlstate}, "
        f"renewal visible during I/O={during_lease == after_lease}, "
        "session lock available after GET"
    )
    assert sqlstate is None
    assert during_lease == after_lease and after_lease > short_lease
    cover_ref = next(
        ref
        for ref, row in refs.items()
        if row["canonicalVideoId"] == "201" and row["peerProvenance"]["role"] == "cover"
    )
    cover_proof = proof["frameBindings"][cover_ref]
    cover_path = f"{path}/evidence/{cover_ref}/png"
    cover = client.get(cover_path, headers=headers, params={"snapshotVersion": 2})
    assert cover.status_code == 200 and cover_proof["pts"] is None
    assert hashlib.sha256(cover.content).hexdigest() == cover_proof["pngAsset"]["sha256"]
    assert cover_proof["authorization"] != frame["authorization"]
    format_ref, format_proof = next(
        (ref, row)
        for ref, row in proof["frameBindings"].items()
        if row["purpose"] == "group_format" and row["canonicalVideoId"] == "202"
    )
    assert format_proof["timeMs"] == 1200 and format_ref not in proof["actionReferenceRefs"]
    assert format_proof["pts"] == {"value": 12288, "timeBase": "1/10240"}
    assert client.get(frame_path).status_code == 401
    actors.set_sub_scope(client, [])
    assert client.get(frame_path, headers=headers).status_code == 403
    actors.set_sub_scope(client, ["account_diagnosis"])
    assert client.get(frame_path, headers=headers, params={"snapshotVersion": 1}).status_code == 404
    for foreign in (actors.outsider_headers, actors.master_headers):
        assert (
            client.get(frame_path, headers=foreign, params={"snapshotVersion": 2}).status_code
            == 404
        )
    key = frame["pngAsset"]["assetId"]
    storage.put_object(key, b"x" * len(expected), content_type="image/png")
    assert client.get(frame_path, headers=headers).status_code == 404
    storage.delete_object(key)
    assert client.get(frame_path, headers=headers).status_code == 404
    storage.put_object(key, expected, content_type="image/png")
    permit = next(
        row
        for row in manifest["grants"]
        if row["authorization_id"] == frame["authorization"]["authorizationId"]
    )
    for field, invalid in (
        ("actor_id", actors.wallet_owner_id),
        ("asset_version", "wrong-version"),
        ("authorization_id", "wrong-grant"),
        ("authorization_version", "wrong-version"),
        ("revision", "wrong-revision"),
    ):
        previous = permit[field]
        permit[field] = invalid
        write_manifest()
        assert client.get(frame_path, headers=headers).status_code == 404
        permit[field] = previous
    write_manifest()
    assert client.get(frame_path, headers=headers).content == expected
    effects = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert effects.wallet == (100, 0) and [row[0] for row in effects.ledger] == [
        "RESERVE",
        "RELEASE",
    ]
    with pytest.raises(DBAPIError) as failed:
        command.downgrade(
            _alembic_config(route_state), "20261208T1200_diagnosis_profile_corrections"
        )
    assert failed.value.orig.sqlstate == "P0001"
    assert diagnosis_effects(route_state, actors.wallet_owner_id) == effects
    metadata_path = f"{path}/evidence/{frame_ref}"
    metadata = client.get(metadata_path, headers=headers)
    assert metadata.status_code == 200
    with psycopg.connect(route_state) as conn:
        snapshot_id, binding = conn.execute(
            "SELECT id,peer_bindings FROM account_diagnosis_job_reports "
            "WHERE source_task_id=%s AND version=2",
            (task_id,),
        ).fetchone()
        conn.execute(
            "UPDATE account_diagnosis_job_reports SET peer_bindings=NULL WHERE id=%s",
            (snapshot_id,),
        )
    assert client.get(metadata_path, headers=headers).json() == metadata.json()
    assert client.get(frame_path, headers=headers).status_code == 404
    with psycopg.connect(route_state) as conn:
        conn.execute(
            "UPDATE account_diagnosis_job_reports SET peer_bindings=%s WHERE id=%s",
            (Jsonb(binding), snapshot_id),
        )
        # 固定候选只交付部分。本例单独构造可缓存终态，沿用已经提交的真实 PNG 快照。
        conn.execute("UPDATE account_diagnosis_jobs SET status='SUCCEEDED' WHERE id=%s", (task_id,))
    alias = _submit(client, headers, "r07-paid-alias", input_text=ALIAS)
    assert alias.status_code == 202 and alias.json()["isFree"] is False
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        lease = acquire_task(conn, worker_id="r07-alias-fixture")
        assert lease.task_id == alias.json()["taskId"]
        finished = bind_canonical_account(
            conn, lease=lease, canonical_account_id=CANONICAL_ID, account_handle=ALIAS
        )
        assert finished.status == "SUCCEEDED" and finished.billed_credits == 0
        link = raw.execute(
            "SELECT report_snapshot_id FROM account_diagnosis_jobs WHERE id=%s", (lease.task_id,)
        ).fetchone()
        assert link["report_snapshot_id"] == snapshot_id
    alias_frame = f"{V2}/reports/{alias.json()['reportId']}/evidence/{frame_ref}/png"
    assert (
        client.get(alias_frame, headers=headers, params={"snapshotVersion": 2}).content == expected
    )
    assert client.get(alias_frame, headers=actors.master_headers).status_code == 404
    permit["authorization_version"] = "revoked"
    write_manifest()
    assert client.get(alias_frame, headers=headers).status_code == 404
    after = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert after.wallet == effects.wallet
    assert [row[0] for row in after.ledger] == ["RESERVE", "RELEASE", "RESERVE", "RELEASE"]
    print(
        f"R07 bytes: peer_frame timeMs={frame['timeMs']} pts={frame['pts']} "
        f"sha={frame['pngAsset']['sha256']} "
        f"cover sha={cover_proof['pngAsset']['sha256']} calls={calls} wallet={effects.wallet}"
        f" format1200 sha={format_proof['pngAsset']['sha256']} alias=same_source migration=P0001"
    )


@pytest.mark.parametrize(
    "mode",
    (
        "stable",
        "opening-empty",
        "mixed-empty",
        "mixed-confirmed",
        "wrong-range",
        "wrong-retained-actor",
        "audio-lost",
        "audio-changed",
        "audio-revoked",
        "replaced-original",
        "conflict",
    ),
)
def test_r07_fixed_reference_recovery_and_source_boundary(
    client, route_state, diagnosis_principals, monkeypatch, storage, videos, tmp_path, mode
):
    actors = diagnosis_principals
    headers = actors.sub_headers
    worker, fixture = fixed_r07_fixture(
        client,
        actors,
        monkeypatch,
        storage,
        videos,
        tmp_path,
        source_mode=(
            "opening"
            if mode in {"mixed-empty", "opening-empty"}
            else "conflict"
            if mode == "conflict"
            else "whole"
        ),
    )
    manifest, refresh_manifest, _, transport, calls = fixture
    submitted = _submit(client, headers, f"r07-fixed-{mode}")
    assert submitted.status_code == 202
    task_id, report_id = (submitted.json()[key] for key in ("taskId", "reportId"))
    path = f"{V2}/reports/{report_id}"
    phase_key = (task_id, PHASES.index("reference_analysis"))

    def run(analysis):
        return generation_worker.run_pg_worker_once(
            worker_id=f"r07-{mode}",
            storage=storage,
            max_tasks=1,
            diagnosis_analysis=analysis,
        )

    def crash(*args):
        raise RuntimeError("同行阶段提交后中断")

    with monkeypatch.context() as fault:
        if mode != "conflict":
            fault.setattr(paired, "_finish_reference_delivery", crash)
        assert run(worker) == 1
    assert len(calls) == 6 and not transport.requests
    held = diagnosis_effects(route_state, actors.wallet_owner_id)
    basic = client.get(path, headers=headers).json()
    with psycopg.connect(route_state) as conn:
        phase = conn.execute(
            "SELECT status,processed,checkpoint FROM account_diagnosis_job_phases "
            "WHERE task_id=%s AND position=%s",
            phase_key,
        ).fetchone()
        assert phase[:2] == ("succeeded", 5)
        checkpoint = phase[2]
        private = checkpoint["peerPrivate"]
        if mode == "conflict":
            assert not private["sources"] and not private["queries"]
        else:
            assert (basic["snapshotVersion"], held.wallet) == (1, (92, 8))
            queries = private["queries"]
            assert len(queries) == 2
            if mode in {"mixed-empty", "opening-empty"}:
                assert (
                    len(private["sources"]) == 1
                    and len({entry["sha256"] for entry in queries}) == 2
                )
                confirmed = next(iter(private["sources"].values()))["query"]
                empty = next(entry for entry in queries if entry["query"] != confirmed)
                assert empty["revision"] == "authority-1" and empty["sha256"]
                if mode == "mixed-empty":
                    empty["revision"] = "authority-2"
            if mode == "mixed-confirmed":
                assert len(private["sources"]) == 2
                queries[0]["revision"] = "authority-2"
            if mode == "wrong-range":
                queries[1]["sha256"] = queries[0]["sha256"]
            if mode == "wrong-retained-actor":
                queries[1]["query"]["actor_id"] = "different-synthetic-actor"
            if mode in {"mixed-empty", "mixed-confirmed", "wrong-range", "wrong-retained-actor"}:
                conn.execute(
                    "UPDATE account_diagnosis_job_phases SET checkpoint=%s "
                    "WHERE task_id=%s AND position=%s",
                    (Jsonb(checkpoint), *phase_key),
                )
            if mode in {"audio-lost", "audio-changed"}:
                audio = next(iter(private["audio"].values()))
                key = audio["segment"]["asset_key"]
                if mode == "audio-lost":
                    storage.delete_object(key)
                else:
                    storage.put_object(key, b"x" * audio["size"], content_type="audio/mp4")
            if mode == "audio-revoked":
                next(row for row in manifest["grants"] if row["allow_audio"])["allow_audio"] = False
                refresh_manifest()
            if mode == "replaced-original":
                storage.put_object("r07/voice.mp4", videos["silent"], content_type="video/mp4")
            conn.execute(
                "UPDATE account_diagnosis_jobs SET lease_until=now()-interval '1 second' "
                "WHERE id=%s",
                (task_id,),
            )

    def no_replay(*args):
        pytest.fail("同行阶段已提交时不得重做采集和模型调用")

    if mode != "conflict":
        publish = paired._finish_reference_delivery

        def trace_recovery(*args):
            try:
                return publish(*args)
            except ValueError as exc:
                print(f"R07 locked delivery decision: {exc}")
                raise

        monkeypatch.setattr(paired, "_finish_reference_delivery", trace_recovery)
        assert run(replace(worker, collect=no_replay)) == 1
    assert len(calls) == 6 and run(replace(worker, collect=no_replay)) == 0
    envelope = client.get(path, headers=headers).json()
    degraded = {"conflict", "mixed-empty", "mixed-confirmed", "wrong-range"}
    valid = mode in {"stable", "opening-empty", *degraded}
    assert envelope["snapshotVersion"] == (2 if valid else 1)
    assert envelope["report"]["coverage"]["referenceAnalyzed"] == (5 if valid else 0)
    if mode in degraded:
        assert not any(
            "mediaProvenance" in row["coveredFields"] for row in envelope["report"]["evidence"]
        )
        assert envelope["report"]["modules"]["actionCards"]["data"]
        with psycopg.connect(route_state) as conn:
            private = conn.execute(
                "SELECT peer_bindings->'peerPrivate' FROM account_diagnosis_job_reports "
                "WHERE source_task_id=%s AND version=2",
                (task_id,),
            ).fetchone()[0]
        assert not private["sources"]
        assert not private["queries"] and private["images"]
    if not valid:
        assert envelope == basic
    task = client.get(f"{V2}/tasks/{task_id}", headers=headers).json()
    assert (task["status"], task["billedCredits"]) == ("PARTIAL", 0)
    effects = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert effects.wallet == (100, 0)
    assert [row[0] for row in effects.ledger] == ["RESERVE", "RELEASE"]
    print(
        f"{mode}: version={envelope['snapshotVersion']} "
        f"physical={len(calls)} wallet={effects.wallet}"
    )
    if mode == "replaced-original":
        old_original = tmp_path / "seed-voice.mp4"
        new_original = tmp_path / "new-authorized-voice.mp4"
        old_original.write_bytes(videos["talking"])
        _ffmpeg(
            "-i",
            str(old_original),
            "-map",
            "0",
            "-c",
            "copy",
            "-metadata",
            "comment=synthetic second original",
            str(new_original),
        )
        new_bytes = new_original.read_bytes()
        new_sha = hashlib.sha256(new_bytes).hexdigest()
        assert new_sha != hashlib.sha256(videos["talking"]).hexdigest()
        second_fixture = tmp_path / "second-fixture"
        second_fixture.mkdir()
        reproved, (_, _, _, new_transport, new_calls) = fixed_r07_fixture(
            client,
            actors,
            monkeypatch,
            storage,
            {**videos, "talking": new_bytes},
            second_fixture,
            epoch=2,
        )
        resubmitted = _submit(client, headers, "r07-fixed-reauthorized-original")
        assert resubmitted.status_code == 202
        assert run(reproved) == 1 and len(new_calls) == 6 and not new_transport.requests
        new_task, new_report = (resubmitted.json()[key] for key in ("taskId", "reportId"))
        new_path = f"{V2}/reports/{new_report}"
        final = client.get(new_path, headers=headers).json()
        assert (
            final["snapshotVersion"] == 2 and final["report"]["coverage"]["referenceAnalyzed"] == 5
        )
        with psycopg.connect(route_state) as conn:
            current = conn.execute(
                "SELECT peer_bindings FROM account_diagnosis_job_reports "
                "WHERE source_task_id=%s AND version=2",
                (new_task,),
            ).fetchone()[0]
        private = current["peerPrivate"]
        assert {query["revision"] for query in private["queries"]} == {"authority-2"}
        ref, frame = next(
            (ref, row)
            for ref, row in current["peerEvidence"]["frameBindings"].items()
            if row["canonicalVideoId"] == "201" and row["timeMs"] == 2700
        )
        assert frame["originalAsset"]["sha256"] == new_sha
        png = client.get(f"{new_path}/evidence/{ref}/png", headers=headers)
        assert png.content == _independent_png(
            new_original,
            tmp_path / "new-authorized.png",
            index=27,
            actual_seconds="2.7",
        )
        assert diagnosis_effects(route_state, actors.wallet_owner_id).wallet == (100, 0)
        assert client.get(path, headers=headers).json() == basic
        print(f"reauthorized: original={new_sha} authority-2 physical={len(new_calls)}")


@pytest.mark.parametrize("mode", ["fixed", "versioned"])
@pytest.mark.parametrize("changed", ["actor", "proof-report", "query-author"])
def test_r07_recovery_rejects_mismatched_source_identity_before_authority(
    client, route_state, diagnosis_principals, monkeypatch, storage, videos, tmp_path, mode, changed
):
    actors = diagnosis_principals
    worker, (_, _, _, transport, calls) = fixed_r07_fixture(
        client, actors, monkeypatch, storage, videos, tmp_path, versioned=mode == "versioned"
    )
    submitted = _submit(client, actors.sub_headers, "r07-source-identity")
    assert submitted.status_code == 202
    task_id, report_id = (submitted.json()[key] for key in ("taskId", "reportId"))
    phase_key = (task_id, PHASES.index("reference_analysis"))
    path = f"{V2}/reports/{report_id}"

    def run(analysis):
        return generation_worker.run_pg_worker_once(
            worker_id=f"r07-identity-{mode}",
            max_tasks=1,
            storage=storage,
            diagnosis_analysis=analysis,
        )

    def interrupt(*args):
        raise RuntimeError("同行阶段已提交，等待换租")

    with monkeypatch.context() as fault:
        fault.setattr(paired, "_finish_reference_delivery", interrupt)
        assert run(worker) == 1
    basic = client.get(path, headers=actors.sub_headers).json()
    assert basic["snapshotVersion"] == 1
    held = diagnosis_effects(route_state, actors.wallet_owner_id)
    with psycopg.connect(route_state) as conn:
        status, processed, checkpoint = conn.execute(
            "SELECT status,processed,checkpoint FROM account_diagnosis_job_phases "
            "WHERE task_id=%s AND position=%s",
            phase_key,
        ).fetchone()
        assert (status, processed) == ("succeeded", 5)
        private = checkpoint["peerPrivate"]
        assert len(private["queries"]) == len(private["sources"]) == 2
        proof = next(iter(private["sources"].values()))
        stored = next(
            entry["query"] for entry in private["queries"] if entry["query"] == proof["query"]
        )
        assert stored["actor_id"] == actors.sub_id != actors.wallet_owner_id
        if changed == "actor":
            stored["actor_id"] = proof["query"]["actor_id"] = actors.wallet_owner_id
        elif changed == "proof-report":
            proof["evidence"]["scope"]["report_id"] = "different-synthetic-report"
        else:
            assert all(ref in private["images"] for ref, _, _ in stored["frame_points"])
            stored["original"]["work_id"]["canonical_account_id"] = "different-synthetic-author"
        conn.execute(
            "UPDATE account_diagnosis_job_phases SET checkpoint=%s "
            "WHERE task_id=%s AND position=%s",
            (Jsonb(checkpoint), *phase_key),
        )
        conn.execute(
            "UPDATE account_diagnosis_jobs SET lease_until=clock_timestamp()-interval '1 second' "
            "WHERE id=%s",
            (task_id,),
        )

    def unexpected_snapshot(*args):
        pytest.fail("主体或作用域不一致时不能向权威重查")

    monkeypatch.setattr(FixedReferenceAuthority, "snapshot", unexpected_snapshot)
    assert run(ReferenceResume(mode)) == 1
    assert run(ReferenceResume(mode)) == 0
    assert client.get(path, headers=actors.sub_headers).json() == basic
    task = client.get(f"{V2}/tasks/{task_id}", headers=actors.sub_headers).json()
    assert (task["status"], task["billedCredits"]) == ("PARTIAL", 0)
    with psycopg.connect(route_state) as conn:
        physical = conn.execute(
            "SELECT status,result_json->>'physicalRequests' FROM account_diagnosis_job_calls "
            "WHERE task_id=%s AND phase_position=%s",
            phase_key,
        ).fetchall()
    assert physical == [("succeeded", "1")] * 6 and len(calls) == 6 and not transport.requests
    effects = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert effects.snapshots == held.snapshots and effects.free_grants == held.free_grants
    assert effects.wallet == (100, 0)
    assert [row[0] for row in effects.ledger] == ["RESERVE", "RELEASE"]
    print(
        f"{mode}/{changed}: pre-authority rejection, snapshot=1, calls=6, wallet={effects.wallet}"
    )


def test_r07_upgrade_historical_report_without_bindings(monkeypatch):
    """从实际旧头正向升级；不通过删列或回退构造历史数据。"""
    import base64
    import secrets

    from fastapi.testclient import TestClient
    from pg_test_kit import create_test_database, drop_test_database, require_pg_or_explicit_skip
    from test_account_diagnosis_report_writes_pg import _report_and_grants
    from test_customer_center import account

    from app.account_diagnosis_job import DiagnosisLease
    from app.account_link import AccountTarget
    from app.db_pg import close_pg_pool
    from app.main import app

    database = "r07_forward_history_test"
    require_pg_or_explicit_skip()
    dsn = create_test_database(database)
    monkeypatch.setenv(DATABASE_URL_ENV, dsn)
    monkeypatch.delenv(CUSTOMER_PRODUCTION_ENV, raising=False)
    for name in (
        "VIDEO_REPLICA_ACTIVATION_CODE_HMAC_KEY",
        "VIDEO_REPLICA_ADMIN_SESSION_HMAC_KEY",
        "VIDEO_REPLICA_DEVICE_FINGERPRINT_HMAC_KEY",
    ):
        monkeypatch.setenv(name, secrets.token_urlsafe(48))
    for name in (
        "VIDEO_REPLICA_CUSTOMER_IDEMPOTENCY_AEAD_KEY",
        "VIDEO_REPLICA_ACTIVATION_EXPORT_AEAD_KEY",
    ):
        monkeypatch.setenv(
            name, base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
        )

    close_pg_pool()
    try:
        config = _alembic_config(dsn)
        command.upgrade(config, "20261208T1200_diagnosis_profile_corrections")
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            headers, owner = account(client, "r07_history_owner")
            lease = DiagnosisLease(
                "old_job",
                "old_report",
                "fixture",
                "fixture",
                AccountTarget(platform="douyin", sec_uid="fixture_target", unique_id=None),
                owner,
                owner,
                "v2-m1",
                {},
            )
            document, _ = _report_and_grants(lease, "old_report")
            report_json = document.model_dump(mode="json")
            for item in report_json["evidence"]:
                item.pop("peerProvenance", None)
            with psycopg.connect(dsn) as raw:
                raw.execute(
                    "UPDATE wallets SET available_credits=73,reserved_credits=4 WHERE user_id=%s",
                    (owner,),
                )
                raw.execute(
                    "INSERT INTO training_materials "
                    "(id,title,kind,object_key,content_type,file_suffix,size_bytes,sha256,"
                    "created_by_user_id,storage_uri) "
                    "VALUES ('old_material','合成素材','video','fixture/a.mp4','video/mp4',"
                    "'.mp4',64,%s,%s,'cos://fixture/a.mp4')",
                    ("a" * 64, owner),
                )
                raw.execute(
                    "INSERT INTO account_diagnosis_jobs "
                    "(id,report_id,actor_id,wallet_owner_id,platform,schema_version,"
                    "config_version,options_hash,request_options,target_key,status,deadline,"
                    "completed_at,is_free,quoted_credits) "
                    "VALUES ('old_job','old_report',%s,%s,'douyin',2,'v2-m1','fixture',"
                    "'{}'::jsonb,'fixture_target','FAILED',now(),now(),true,0)",
                    (owner, owner),
                )
                raw.execute(
                    "INSERT INTO account_diagnosis_job_reports "
                    "(id,source_task_id,version,kind,report_json) "
                    "VALUES ('old_snapshot','old_job',1,'basic',%s)",
                    (Jsonb(report_json),),
                )
                raw.execute(
                    "UPDATE account_diagnosis_jobs SET report_snapshot_id='old_snapshot' "
                    "WHERE id='old_job'"
                )
            path = f"{V2}/reports/old_report"
            before = client.get(path, headers=headers)
            evidence = client.get(f"{path}/evidence/own-frame?snapshotVersion=1", headers=headers)
            assert before.status_code == evidence.status_code == 200
            assert before.json()["snapshotVersion"] == evidence.json()["snapshotVersion"] == 1

            command.upgrade(config, "head")

            after = client.get(path, headers=headers)
            after_evidence = client.get(
                f"{path}/evidence/own-frame?snapshotVersion=1", headers=headers
            )
            assert after.status_code == after_evidence.status_code == 200
            assert after.json() == before.json() and after_evidence.json() == evidence.json()
            with psycopg.connect(dsn) as raw:
                assert raw.execute("SELECT version_num FROM alembic_version").fetchall() == [
                    ("20261211T1200_r07_cover_merge",)
                ]
                assert raw.execute(
                    "SELECT tgenabled FROM pg_trigger "
                    "WHERE tgrelid='account_diagnosis_job_requests'::regclass "
                    "AND tgname='account_diagnosis_m2_request_origin'"
                ).fetchone() == ("O",)
                assert raw.execute(
                    "SELECT data_type FROM information_schema.columns "
                    "WHERE table_schema='public' AND table_name='account_diagnosis_job_reports' "
                    "AND column_name='peer_bindings'"
                ).fetchone() == ("jsonb",)
                assert raw.execute(
                    "SELECT report_json,peer_bindings FROM account_diagnosis_job_reports "
                    "WHERE id='old_snapshot'"
                ).fetchone() == (report_json, None)
                assert raw.execute(
                    "SELECT available_credits,reserved_credits FROM wallets WHERE user_id=%s",
                    (owner,),
                ).fetchone() == (73, 4)
                assert raw.execute(
                    "SELECT storage_uri FROM training_materials WHERE id='old_material'"
                ).fetchone() == ("cos://fixture/a.mp4",)
    finally:
        close_pg_pool()
        drop_test_database(database)


@pytest.mark.parametrize(
    ("mode", "expected_version", "expected_sources"),
    (
        ("same-view", 2, 2),
        ("empty-other-range", 2, 1),
        ("disjoint-denial", 2, 1),
        ("same-view-denial", 2, 0),
        ("converged", 2, 2),
        ("switch-to-denial", 2, 0),
        ("still-mixed", 2, 0),
        ("unavailable-range", 2, 0),
        ("same-range-changed", 2, 0),
        ("stage-audio-revoked", 2, 2),
        ("resume-converged", 2, 2),
        ("resume-denied", 2, 0),
        ("resume-wrong-actor", 1, 0),
        ("resume-wrong-original", 1, 0),
        ("resume-wrong-license-id", 1, 0),
        ("resume-wrong-license-version", 1, 0),
        ("resume-unavailable", 2, 2),
    ),
)
def test_r07_versioned_authority_and_resume(
    client,
    route_state,
    diagnosis_principals,
    monkeypatch,
    storage,
    videos,
    tmp_path,
    mode,
    expected_version,
    expected_sources,
):
    actors = diagnosis_principals
    headers = actors.sub_headers
    worker, (manifest, write_manifest, _, transport, calls) = fixed_r07_fixture(
        client,
        actors,
        monkeypatch,
        storage,
        videos,
        tmp_path,
        source_mode={
            "empty-other-range": "opening",
            "same-view-denial": "conflict",
            "disjoint-denial": "disjoint",
        }.get(mode, "whole"),
        versioned=True,
    )

    def voice():
        return next(
            row for row in manifest["grants"] if row["video_id"] == "201" and row["kind"] == "video"
        )

    original_receipts = []
    observed_reads = []
    load = paired.read_versioned_source_snapshot

    def load_versioned(query):
        grant = voice()
        original_receipts[:] = original_receipts or grant["receipts"]
        index = len(observed_reads)
        if mode == "converged" and index >= 3:
            grant["revision"] = "authority-2"
        elif mode == "switch-to-denial" and index >= 3:
            grant["revision"] = "authority-2"
            grant["receipts"] = [{"id": "view-two-denial", "kind": "real"}]
        elif mode == "still-mixed" and index >= 2:
            grant["revision"] = f"authority-{2 - index % 2}"
        elif mode == "same-range-changed" and index >= 2:
            grant["receipts"] = [
                *original_receipts,
                {"id": "supplement-same-version", "kind": "ai"},
            ]
        write_manifest()
        if mode == "unavailable-range" and index in {2, 3}:
            observed_reads.append((None, query.frame_points))
            return None
        view = load(query)
        observed_reads.append(
            (view.revision, view.sha256, len(view.receipts), query.frame_points) if view else None
        )
        return view

    monkeypatch.setattr(paired, "read_versioned_source_snapshot", load_versioned)
    if mode == "stage-audio-revoked":
        collect = worker.collect

        def revoke_after_send(*args):
            inputs = collect(*args)
            transcribe = inputs.reference_transcribe

            def revoke(pcm, duration):
                result = transcribe(pcm, duration)
                voice()["allow_audio"] = False
                write_manifest()
                return result

            return replace(inputs, reference_transcribe=revoke)

        worker = replace(worker, collect=revoke_after_send)
    submitted = _submit(client, headers, f"r07-versioned-{mode}")
    assert submitted.status_code == 202
    task_id, report_id = (submitted.json()[key] for key in ("taskId", "reportId"))
    path = f"{V2}/reports/{report_id}"
    resumed = mode.startswith("resume-")

    def crash(*args):
        raise RuntimeError("同行阶段提交后，锁内发布前结束本次租约")

    with monkeypatch.context() as fault:
        if resumed:
            fault.setattr(paired, "_finish_reference_delivery", crash)
        monkeypatch.setattr(generation_worker, "get_media_storage", lambda conn: storage)
        rounds = []

        def stop():
            rounds.append(True)
            return len(rounds) > 1

        generation_worker.run_forever_pg(
            worker_id="r07-versioned-first",
            idle_seconds=0,
            diagnosis_analysis=worker,
            stop_requested=stop,
        )
    assert len(calls) == 6 and not transport.requests
    baseline = client.get(path, headers=headers).json()
    if resumed:
        assert baseline["snapshotVersion"] == 1
        assert diagnosis_effects(route_state, actors.wallet_owner_id).wallet == (92, 8)
        changes = {
            "resume-converged": {"revision": "authority-2"},
            "resume-denied": {
                "revision": "authority-2",
                "receipts": [{"id": "current-same-interval-denial", "kind": "real"}],
            },
            "resume-wrong-actor": {"actor_id": actors.wallet_owner_id},
            "resume-wrong-original": {"asset_id": "different-original"},
            "resume-wrong-license-id": {"authorization_id": "different-grant"},
            "resume-wrong-license-version": {"authorization_version": "replaced-license"},
            "resume-unavailable": {},
        }
        voice().update(changes[mode])
        write_manifest()
        with psycopg.connect(route_state) as conn:
            conn.execute(
                "UPDATE account_diagnosis_jobs SET lease_until=now()-interval '1 second' "
                "WHERE id=%s",
                (task_id,),
            )

        def no_replay(*args):
            pytest.fail("换租后不得重复采集或发送模型请求")

        if mode == "resume-unavailable":
            with monkeypatch.context() as unavailable:
                unavailable.delenv(VERSIONED_AUTHORITY_ENV)
                assert (
                    generation_worker.run_pg_worker_once(
                        worker_id="r07-no-authority",
                        storage=storage,
                        diagnosis_analysis=replace(worker, collect=no_replay),
                    )
                    == 0
                )
                assert client.get(path, headers=headers).json() == baseline
                assert diagnosis_effects(route_state, actors.wallet_owner_id).wallet == (92, 8)
        assert (
            generation_worker.run_pg_worker_once(
                worker_id="r07-versioned-second",
                storage=storage,
                diagnosis_analysis=replace(worker, collect=no_replay),
            )
            == 1
        )
    envelope = client.get(path, headers=headers).json()
    assert envelope["snapshotVersion"] == expected_version, observed_reads
    assert len(calls) == 6
    if expected_version == 1:
        assert envelope == baseline
    else:
        report = envelope["report"]
        assert report["coverage"]["referenceAnalyzed"] == 5
        assert report["modules"]["actionCards"]["data"]
        public_sources = {
            row["evidenceId"]
            for row in report["evidence"]
            if "mediaProvenance" in row["coveredFields"]
        }
        with psycopg.connect(route_state) as conn:
            published = conn.execute(
                "SELECT peer_bindings FROM account_diagnosis_job_reports WHERE source_task_id=%s "
                "AND version=2",
                (task_id,),
            ).fetchone()[0]
            phase = conn.execute(
                "SELECT checkpoint FROM account_diagnosis_job_phases "
                "WHERE task_id=%s AND position=%s",
                (task_id, PHASES.index("reference_analysis")),
            ).fetchone()[0]
        private = published["peerPrivate"]
        assert private["versioned"]
        assert len(public_sources) == expected_sources, (observed_reads, phase["peerPrivate"])
        assert set(private["sources"]) == public_sources
        expected_audio = 0 if mode == "stage-audio-revoked" else 1
        assert len(private["audio"]) == len(private["asr"]) == expected_audio
        if mode in {"converged", "resume-converged"}:
            assert len(private["queries"]) == 2
            assert {item["revision"] for item in private["queries"]} == {"authority-2"}
            assert len({item["sha256"] for item in private["queries"]}) == 2
        if mode == "converged":
            assert len(observed_reads) > 5
        ref, frame = next(
            (ref, row)
            for ref, row in published["peerEvidence"]["frameBindings"].items()
            if row["canonicalVideoId"] == "201" and row["timeMs"] == 2700
        )
        png = client.get(f"{path}/evidence/{ref}/png", headers=headers)
        assert png.status_code == 200 and png.headers["cache-control"] == "no-store"
        assert hashlib.sha256(png.content).hexdigest() == frame["pngAsset"]["sha256"]
    effects = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert effects.wallet == (100, 0)
    assert [row[0] for row in effects.ledger] == ["RESERVE", "RELEASE"]
    task = client.get(f"{V2}/tasks/{task_id}", headers=headers).json()
    assert (task["status"], task["billedCredits"]) == ("PARTIAL", 0)
    with psycopg.connect(route_state) as conn:
        costs = conn.execute(
            "SELECT status,result_json->>'physicalRequests' FROM account_diagnosis_job_calls "
            "WHERE task_id=%s AND phase_position=%s",
            (task_id, PHASES.index("reference_analysis")),
        ).fetchall()
    assert costs == [("succeeded", "1")] * 6
    print(
        f"{mode}: views={observed_reads} version={expected_version} "
        f"sources={expected_sources} physical={len(calls)} wallet={effects.wallet}"
    )


@pytest.mark.parametrize("versioned", [False, True])
@pytest.mark.parametrize("resume", [False, True])
def test_r07_retired_work_discards_only_its_query_scope(
    client,
    route_state,
    diagnosis_principals,
    monkeypatch,
    storage,
    videos,
    tmp_path,
    versioned,
    resume,
):
    actors = diagnosis_principals
    worker, (_, _, _, transport, calls) = fixed_r07_fixture(
        client,
        actors,
        monkeypatch,
        storage,
        videos,
        tmp_path,
        versioned=versioned,
    )
    collect = worker.collect
    snapshot = FixedReferenceAuthority.snapshot
    opening_key = None
    ranges = []

    def watch_model(*args):
        inputs = collect(*args)
        model = inputs.reference_model

        def observe(request):
            nonlocal opening_key
            opening = next(row for row in request.evidence if "opening" in row.covered_fields)
            if opening.work_id.canonical_video_id == "201":
                opening_key = opening.asset_key
            return model(request)

        return replace(inputs, reference_model=observe)

    def retire_on_second_range(authority, query):
        view = snapshot(authority, query)
        if query.original.work_id.canonical_video_id == "201" and len(ranges) < 2:
            ranges.append(query.frame_points)
            if len(ranges) == 2:
                assert view is not None and opening_key
                storage.delete_object(opening_key)
        return view

    monkeypatch.setattr(FixedReferenceAuthority, "snapshot", retire_on_second_range)
    worker = replace(worker, collect=watch_model)
    submitted = _submit(client, actors.sub_headers, "r07-retired-query")
    assert submitted.status_code == 202
    task_id, report_id = (submitted.json()[key] for key in ("taskId", "reportId"))
    path = f"{V2}/reports/{report_id}"
    phase_key = (task_id, PHASES.index("reference_analysis"))

    def run(adapter):
        return generation_worker.run_pg_worker_once(
            worker_id="r07-excluded", storage=storage, max_tasks=1, diagnosis_analysis=adapter
        )

    def interrupted(*args):
        raise RuntimeError("同行阶段已提交，故障发生于锁内发布前")

    with monkeypatch.context() as fault:
        if resume:
            fault.setattr(paired, "_finish_reference_delivery", interrupted)
        assert run(worker) == 1
    assert len(ranges) == 2 and ranges[0] != ranges[1]
    with psycopg.connect(route_state) as conn:
        phase = conn.execute(
            "SELECT status,processed,checkpoint FROM account_diagnosis_job_phases "
            "WHERE task_id=%s AND position=%s",
            phase_key,
        ).fetchone()
        assert phase[:2] == ("succeeded", 4)
        private = phase[2]["peerPrivate"]
        assert not private["queries"] and not private["sources"]
        assert not private["audio"] and not private["asr"]
        frames = phase[2]["peerEvidence"]["frameBindings"]
        assert "201" not in {frame["canonicalVideoId"] for frame in frames.values()}
        if resume:
            conn.execute(
                "UPDATE account_diagnosis_jobs SET lease_until=now()-interval '1 second' "
                "WHERE id=%s",
                (task_id,),
            )
    if resume:
        assert client.get(path, headers=actors.sub_headers).json()["snapshotVersion"] == 1
        assert diagnosis_effects(route_state, actors.wallet_owner_id).wallet == (92, 8)

        def no_recollect(*args):
            pytest.fail("已提交阶段只应继续交付")

        assert run(replace(worker, collect=no_recollect)) == 1
    assert len(calls) == 6 and not transport.requests
    envelope = client.get(path, headers=actors.sub_headers).json()
    assert envelope["snapshotVersion"] == 2
    report = envelope["report"]
    assert report["coverage"]["referenceAnalyzed"] == 4
    assert {work["canonicalVideoId"] for work in report["modules"]["referenceWorks"]["data"]} == {
        "202",
        "203",
        "204",
        "205",
    }
    for row in report["evidence"]:
        if row["canonicalVideoId"] == "201":
            # 退出的是媒体参考，较早独立采集的对标事实仍有自身依据。
            assert row["source"] != "media" and row["timeMs"] is None
            assert "mediaProvenance" not in row["coveredFields"]
    actions = report["modules"]["actionCards"]["data"]
    assert actions and envelope["actionPlan"]
    action_refs = {ref for card in actions for ref in card["referenceEvidenceRefs"]}
    assert len(action_refs) == 4
    for evidence_id in action_refs:
        assert frames[evidence_id]["purpose"] == "frame"
        assert (
            client.get(
                f"{path}/evidence/{evidence_id}/png",
                headers=actors.sub_headers,
                params={"snapshotVersion": 2},
            ).status_code
            == 200
        )
    with psycopg.connect(route_state) as conn:
        costs = conn.execute(
            "SELECT status,result_json->>'physicalRequests' FROM account_diagnosis_job_calls "
            "WHERE task_id=%s AND phase_position=%s",
            phase_key,
        ).fetchall()
    assert costs == [("succeeded", "1")] * 6
    effects = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert effects.wallet == (100, 0)
    assert [row[0] for row in effects.ledger] == ["RESERVE", "RELEASE"]
    task = client.get(f"{V2}/tasks/{task_id}", headers=actors.sub_headers).json()
    assert (task["status"], task["billedCredits"]) == ("PARTIAL", 0)
    print(f"retired=201 mode={versioned} resumed={resume} ranges=0 version=2 works=4 physical=6")


@pytest.mark.parametrize("mode", ["fixed", "versioned"])
def test_r07_committed_stage_only_claimed_by_matching_cli(
    client, route_state, diagnosis_principals, monkeypatch, storage, videos, tmp_path, mode
):
    actors = diagnosis_principals
    monkeypatch.setenv(SETTINGS_KEY_ENV, Fernet.generate_key().decode("ascii"))
    versioned = mode == "versioned"
    authority_env = VERSIONED_AUTHORITY_ENV if versioned else FIXED_AUTHORITY_ENV
    other_env = FIXED_AUTHORITY_ENV if versioned else VERSIONED_AUTHORITY_ENV
    worker, (_, refresh, _, transport, calls) = fixed_r07_fixture(
        client,
        actors,
        monkeypatch,
        storage,
        videos,
        tmp_path,
        versioned=versioned,
    )
    response = _submit(client, actors.sub_headers, f"r07-cli-{mode}")
    assert response.status_code == 202
    task_id, report_id = (response.json()[key] for key in ("taskId", "reportId"))
    path = f"{V2}/reports/{report_id}"
    phase_key = (task_id, PHASES.index("reference_analysis"))

    def interrupt(*args):
        raise RuntimeError("待匹配的 Worker 续租发布")

    with monkeypatch.context() as fault:
        fault.setattr(paired, "_finish_reference_delivery", interrupt)
        assert (
            generation_worker.run_pg_worker_once(
                worker_id="r07-stage", storage=storage, max_tasks=1, diagnosis_analysis=worker
            )
            == 1
        )
    with psycopg.connect(route_state) as conn:
        conn.execute("UPDATE runtime_settings SET active_storage_provider='local' WHERE id=1")
        if not versioned:
            conn.execute(
                "UPDATE account_diagnosis_job_phases SET checkpoint=checkpoint #- "
                "'{peerPrivate,versioned}' WHERE task_id=%s AND position=%s",
                phase_key,
            )
            conn.execute(
                "UPDATE account_diagnosis_job_phases SET "
                "checkpoint=checkpoint-'snapshot'-'canonicalAccountId' "
                "WHERE task_id=%s AND position=0",
                (task_id,),
            )
        phase = conn.execute(
            "SELECT status,processed FROM account_diagnosis_job_phases "
            "WHERE task_id=%s AND position=%s",
            phase_key,
        ).fetchone()
        assert phase == ("succeeded", 5)
    held = diagnosis_effects(route_state, actors.wallet_owner_id)
    baseline = client.get(path, headers=actors.sub_headers).json()
    assert baseline["snapshotVersion"] == 1 and held.wallet == (92, 8)

    def lease_state():
        with psycopg.connect(route_state) as conn:
            return conn.execute(
                "SELECT status,attempts,lease_token,lease_until,deadline "
                "FROM account_diagnosis_jobs WHERE id=%s",
                (task_id,),
            ).fetchone()

    def cli(*options):
        return subprocess.run(
            [sys.executable, "-m", "app.generation_worker", "--once", "--max-tasks", "1", *options],
            env={**os.environ, "PYTHONUTF8": "1"},
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=45,
            check=False,
        )

    live = lease_state()
    assert live[0:2] == ("RUNNING", 1)
    early = cli("--r07-resume", mode)
    assert early.returncode == 0 and "processed 0 task(s)" in early.stderr, early.stderr
    assert lease_state() == live
    with psycopg.connect(route_state) as conn:
        conn.execute(
            "UPDATE account_diagnosis_jobs SET lease_until=now()-interval '1 second' WHERE id=%s",
            (task_id,),
        )
    due = lease_state()
    ordinary = cli()
    assert ordinary.returncode == 0 and "processed 0 task(s)" in ordinary.stderr, ordinary.stderr
    assert lease_state() == due
    ready = lease_state()
    other_mode = "fixed" if versioned else "versioned"
    with monkeypatch.context() as wrong_mode:
        wrong_mode.setenv(other_env, os.environ[authority_env])
        other = cli("--r07-resume", other_mode)
        assert other.returncode == 0 and "processed 0 task(s)" in other.stderr, other.stderr
    with monkeypatch.context() as missing:
        missing.delenv(authority_env)
        result = cli("--r07-resume", mode)
        assert result.returncode == 0 and "processed 0 task(s)" in result.stderr
    bad_authority = tmp_path / "unusable.json"
    bad_authority.write_text("{", encoding="utf-8")
    with monkeypatch.context() as invalid:
        invalid.setenv(authority_env, str(bad_authority))
        result = cli("--r07-resume", mode)
        assert result.returncode == 0 and "processed 0 task(s)" in result.stderr
    assert lease_state() == ready and diagnosis_effects(route_state, actors.wallet_owner_id) == held
    assert client.get(path, headers=actors.sub_headers).json() == baseline
    refresh()

    with subprocess.Popen(
        [sys.executable, "-m", "app.generation_worker", "--once", "--max-tasks", "1"],
        env={**os.environ, "PYTHONUTF8": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
    ) as normal:
        if versioned:
            rounds = []

            @contextmanager
            def stop_after_round():
                def stop():
                    rounds.append(True)
                    return len(rounds) > 1

                yield stop

            monkeypatch.setattr(generation_worker, "_shutdown_signals", stop_after_round)
            monkeypatch.setattr(
                sys,
                "argv",
                ["generation_worker", "--r07-resume", mode, "--concurrency", "2"],
            )
            generation_worker.main()
        else:
            actual = cli("--r07-resume", mode)
            assert actual.returncode == 0 and "processed 1 task(s)" in actual.stderr, actual.stderr
        normal_output, _ = normal.communicate(timeout=45)
        assert normal.returncode == 0 and "processed 0 task(s)" in normal_output, normal_output
    assert lease_state()[0:2] == ("PARTIAL", 2)
    final = client.get(path, headers=actors.sub_headers).json()
    assert final["snapshotVersion"] == 2 and final["report"]["coverage"]["referenceAnalyzed"] == 5
    assert len(calls) == 6 and not transport.requests
    with psycopg.connect(route_state) as conn:
        costs = conn.execute(
            "SELECT status,result_json->>'physicalRequests' FROM account_diagnosis_job_calls "
            "WHERE task_id=%s AND phase_position=%s",
            phase_key,
        ).fetchall()
    assert costs == [("succeeded", "1")] * 6
    effects = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert effects.wallet == (100, 0)
    assert [row[0] for row in effects.ledger] == ["RESERVE", "RELEASE"]
    task = client.get(f"{V2}/tasks/{task_id}", headers=actors.sub_headers).json()
    assert (task["status"], task["billedCredits"]) == ("PARTIAL", 0)
    print(f"resume mode={mode} original=1 terminal=2 attempts=2 physical=6 wallet={effects.wallet}")


@pytest.mark.parametrize("versioned", [False, True])
@pytest.mark.parametrize("resume", [False, True])
def test_r07_audio_only_work_retires_its_source_ranges(
    client,
    route_state,
    diagnosis_principals,
    monkeypatch,
    storage,
    videos,
    tmp_path,
    versioned,
    resume,
):
    actors = diagnosis_principals
    worker, (_, _, _, transport, calls) = fixed_r07_fixture(
        client,
        actors,
        monkeypatch,
        storage,
        videos,
        tmp_path,
        source_mode="conflict",
        versioned=versioned,
    )
    collect = worker.collect
    queried = {}
    snapshot = FixedReferenceAuthority.snapshot

    def track_denial(authority, query):
        view = snapshot(authority, query)
        if query.original.work_id.canonical_video_id == "201":
            assert view is not None
            assert {receipt.kind for receipt in view.receipts} == {"ai", "real"}
            queried[query] = r07.PrivateSourceQuery(
                query=query, revision=view.revision, sha256=view.sha256
            )
        return view

    def voice_source_only(*args):
        inputs = collect(*args)
        model = inputs.reference_model

        def observe(request):
            result = model(request)
            frame = next(row for row in request.evidence if row.kind == "frame")
            if frame.work_id.canonical_video_id == "201":
                result["findings"] = [row for row in result["findings"] if "AI 示意" in row["text"]]
                assert len(result["findings"]) == 2
            return result

        return replace(inputs, reference_model=observe)

    monkeypatch.setattr(FixedReferenceAuthority, "snapshot", track_denial)
    worker = replace(worker, collect=voice_source_only)
    submitted = _submit(client, actors.sub_headers, "r07-audio-only-query")
    assert submitted.status_code == 202
    task_id, report_id = (submitted.json()[key] for key in ("taskId", "reportId"))
    path = f"{V2}/reports/{report_id}"
    phase_key = (task_id, PHASES.index("reference_analysis"))

    def run(adapter):
        return generation_worker.run_pg_worker_once(
            worker_id="r07-audio-only", storage=storage, max_tasks=1, diagnosis_analysis=adapter
        )

    def interrupt(*args):
        raise RuntimeError("同行阶段提交后中断发布")

    with monkeypatch.context() as fault:
        if resume:
            fault.setattr(paired, "_finish_reference_delivery", interrupt)
        assert run(worker) == 1
    with psycopg.connect(route_state) as conn:
        phase = conn.execute(
            "SELECT status,processed,checkpoint FROM account_diagnosis_job_phases "
            "WHERE task_id=%s AND position=%s",
            phase_key,
        ).fetchone()
        assert phase[:2] == ("succeeded", 4)
        assert len({query.frame_points for query in queried}) == 2
        private = phase[2]["peerPrivate"]
        assert not private["sources"] and not private["queries"]
        ((audio_ref, audio),) = private["audio"].items()
        ((transcript_ref, transcript),) = private["asr"].items()
        parent = audio["segment"]
        assert parent["work_id"]["canonical_video_id"] == "201"
        assert transcript["derived_from"] == audio_ref
        assert transcript["work_id"] == parent["work_id"] and transcript["stream_index"] == 1
        audio_bytes = b"".join(storage.iter_object(parent["asset_key"], end=audio["size"] - 1))
        assert len(audio_bytes) == audio["size"]
        assert hashlib.sha256(audio_bytes).hexdigest() == parent["content_sha256"]
        if resume:
            assert any(
                ref not in private["images"]
                for query in queried
                for ref, _, _ in query.frame_points
            )
            # 模拟升级前已经提交的阶段。范围与摘要来自本次真实查询。
            checkpoint = phase[2]
            checkpoint["peerPrivate"]["queries"] = [
                entry.model_dump(mode="json") for entry in queried.values()
            ]
            conn.execute(
                "UPDATE account_diagnosis_job_phases SET checkpoint=%s "
                "WHERE task_id=%s AND position=%s",
                (Jsonb(checkpoint), *phase_key),
            )
            conn.execute(
                "UPDATE account_diagnosis_jobs SET lease_until=now()-interval '1 second' "
                "WHERE id=%s",
                (task_id,),
            )
    if resume:
        assert client.get(path, headers=actors.sub_headers).json()["snapshotVersion"] == 1
        assert diagnosis_effects(route_state, actors.wallet_owner_id).wallet == (92, 8)

        def no_recollect(*args):
            pytest.fail("已提交的四件与原音段应直接恢复")

        assert run(replace(worker, collect=no_recollect)) == 1
    result = client.get(path, headers=actors.sub_headers).json()
    assert result["snapshotVersion"] == 2
    doc = result["report"]
    assert doc["coverage"]["referenceAnalyzed"] == 4
    assert {work["canonicalVideoId"] for work in doc["modules"]["referenceWorks"]["data"]} == {
        "202",
        "203",
        "204",
        "205",
    }
    for ref in (audio_ref, transcript_ref):
        response = client.get(f"{path}/evidence/{ref}", headers=actors.sub_headers)
        assert response.status_code == 200
        assert response.json()["evidence"]["canonicalVideoId"] == "201"
    evidence = {row["evidenceId"]: row for row in doc["evidence"]}
    observed = phase[2]["peerEvidence"]["rawObservations"]
    assert observed
    for ref, row in observed.items():
        assert evidence[ref]["observation"]["values"] == {
            key: value for key, value in row["counts"].items() if value is not None
        }
    actions = doc["modules"]["actionCards"]["data"]
    assert actions and result["actionPlan"]
    action_refs = {ref for card in actions for ref in card["referenceEvidenceRefs"]}
    assert len(action_refs) == 4
    for ref in action_refs:
        assert evidence[ref]["canonicalVideoId"] in {"202", "203", "204", "205"}
        response = client.get(f"{path}/evidence/{ref}/png", headers=actors.sub_headers)
        assert response.status_code == 200
    with psycopg.connect(route_state) as conn:
        published_private = conn.execute(
            "SELECT peer_bindings->'peerPrivate' FROM account_diagnosis_job_reports "
            "WHERE source_task_id=%s AND version=2",
            (task_id,),
        ).fetchone()[0]
        assert not published_private["queries"] and not published_private["sources"]
        physical = conn.execute(
            "SELECT status,result_json->>'physicalRequests' FROM account_diagnosis_job_calls "
            "WHERE task_id=%s AND phase_position=%s",
            phase_key,
        ).fetchall()
    assert physical == [("succeeded", "1")] * 6 and len(calls) == 6 and not transport.requests
    effects = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert effects.wallet == (100, 0) and [row[0] for row in effects.ledger] == [
        "RESERVE",
        "RELEASE",
    ]
    print(
        f"R07 audio-only mode={versioned} resumed={resume} source_ranges=0 version=2 "
        f"refs=4 physical=6 parent_sha={parent['content_sha256']} wallet={effects.wallet}"
    )


@pytest.mark.parametrize(
    ("mode", "unavailable", "first"),
    [
        ("fixed", "empty", "ordinary"),
        ("fixed", "removed", "restart"),
        ("versioned", "empty", "active"),
        ("versioned", "removed", "competing"),
    ],
)
def test_r07_expiry_settles_v1_without_authority(
    client,
    route_state,
    diagnosis_principals,
    monkeypatch,
    storage,
    videos,
    tmp_path,
    mode,
    unavailable,
    first,
):
    actors = diagnosis_principals
    monkeypatch.setenv(SETTINGS_KEY_ENV, Fernet.generate_key().decode("ascii"))
    worker, (manifest, refresh, _, transport, calls) = fixed_r07_fixture(
        client,
        actors,
        monkeypatch,
        storage,
        videos,
        tmp_path,
        versioned=mode == "versioned",
    )
    response = _submit(client, actors.sub_headers, f"r07-expiry-{mode}-{unavailable}")
    assert response.status_code == 202
    task_id, report_id = (response.json()[key] for key in ("taskId", "reportId"))
    path = f"{V2}/reports/{report_id}"
    phase_key = (task_id, PHASES.index("reference_analysis"))

    def interrupt(*args):
        raise RuntimeError("同行检查点已提交，等待受控清理或续租")

    with monkeypatch.context() as fault:
        fault.setattr(paired, "_finish_reference_delivery", interrupt)
        assert (
            generation_worker.run_pg_worker_once(
                worker_id="r07-expiry-first",
                storage=storage,
                max_tasks=1,
                diagnosis_analysis=worker,
            )
            == 1
        )
    original = client.get(path, headers=actors.sub_headers).json()
    assert original["snapshotVersion"] == 1

    def job_state():
        with psycopg.connect(route_state) as conn:
            return conn.execute(
                "SELECT status,attempts,lease_token,lease_until,report_snapshot_id,billed_credits "
                "FROM account_diagnosis_jobs WHERE id=%s",
                (task_id,),
            ).fetchone()

    def cli(*options):
        result = subprocess.run(
            [sys.executable, "-m", "app.generation_worker", "--once", "--max-tasks", "1", *options],
            env={**os.environ, "PYTHONUTF8": "1"},
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=45,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return next(line for line in reversed(result.stderr.splitlines()) if "processed" in line)

    def active_round():
        return generation_worker.run_pg_worker_round(
            worker_id="r07-expiry-live",
            max_tasks=1,
            diagnosis_analysis=ReferenceResume(mode),
        )

    with psycopg.connect(route_state) as conn:
        conn.execute("UPDATE runtime_settings SET active_storage_provider='local' WHERE id=1")
        phase_before = conn.execute(
            "SELECT status,processed,checkpoint FROM account_diagnosis_job_phases "
            "WHERE task_id=%s AND position=%s",
            phase_key,
        ).fetchone()
        assert phase_before[:2] == ("succeeded", 5)
    held = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert held.wallet == (92, 8)
    owned = job_state()
    assert owned[:2] == ("RUNNING", 1)
    if unavailable == "empty":
        manifest["grants"].clear()
        refresh()
    else:
        authority_env = FIXED_AUTHORITY_ENV if mode == "fixed" else VERSIONED_AUTHORITY_ENV
        monkeypatch.delenv(authority_env)
    # 同一个轮次的受控入口也必须保护尚有效的租约。
    assert active_round() == 0 and job_state() == owned

    with psycopg.connect(route_state) as conn:
        conn.execute(
            "UPDATE account_diagnosis_jobs SET deadline=now()-interval '1 second', "
            "lease_until=now()-interval '2 seconds',attempts=3 WHERE id=%s",
            (task_id,),
        )
        conn.execute(
            "INSERT INTO account_diagnosis_job_calls "
            "(task_id,phase_position,sample_key,operation_key,status) "
            "VALUES (%s,%s,'r07-in-flight','r07-in-flight','started')",
            phase_key,
        )
    due = job_state()
    assert active_round() == 0 and job_state() == due
    assert diagnosis_effects(route_state, actors.wallet_owner_id).wallet == (92, 8)
    with psycopg.connect(route_state) as conn:
        conn.execute(
            "DELETE FROM account_diagnosis_job_calls "
            "WHERE task_id=%s AND sample_key='r07-in-flight'",
            (task_id,),
        )
    if first == "ordinary":
        logs = [cli()]
    elif first == "restart":
        logs = [cli("--r07-resume", mode)]
    elif first == "active":
        logs = [f"active round closed {active_round()}"]
        assert logs == ["active round closed 1"]
    else:
        with ThreadPoolExecutor(max_workers=2) as pool:
            regular = pool.submit(cli)
            controlled = pool.submit(cli, "--r07-resume", mode)
            logs = [regular.result(), controlled.result()]
    end = job_state()
    assert end == ("PARTIAL", 3, None, None, owned[4], 0)
    assert client.get(path, headers=actors.sub_headers).json() == original
    assert active_round() == 0
    assert "processed 0 task(s)" in cli("--r07-resume", mode)
    assert "processed 0 task(s)" in cli()
    with psycopg.connect(route_state) as conn:
        phase_after = conn.execute(
            "SELECT status,processed,checkpoint FROM account_diagnosis_job_phases "
            "WHERE task_id=%s AND position=%s",
            phase_key,
        ).fetchone()
        receipts = conn.execute(
            "SELECT status,result_json->>'physicalRequests' FROM account_diagnosis_job_calls "
            "WHERE task_id=%s AND phase_position=%s",
            phase_key,
        ).fetchall()
    assert phase_after == phase_before
    assert receipts == [("succeeded", "1")] * 6 and len(calls) == 6 and not transport.requests
    finished = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert finished.wallet == (100, 0) and finished.free_grants == held.free_grants
    assert finished.snapshots == held.snapshots
    assert [row[0] for row in finished.ledger] == ["RESERVE", "RELEASE"]
    print(f"R07 expiry {mode}/{unavailable}/{first}: v1 preserved, calls=6, reserves=1 release=1")
    print(*logs, sep="\n")


def test_r07_controlled_restart_rejects_non_loopback_dsn_before_connect(monkeypatch):
    local = "postgresql://testuser@127.0.0.1:6543/customer_v3_test"
    monkeypatch.delenv(CUSTOMER_PRODUCTION_ENV, raising=False)
    for env in ("PGSERVICE", "PGHOSTADDR", "PGPORT"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setenv(DATABASE_URL_ENV, local)
    assert reference_loopback_enabled()
    monkeypatch.setenv(DATABASE_URL_ENV, local + "?hostaddr=127.0.0.1")
    assert reference_loopback_enabled()
    monkeypatch.setenv(DATABASE_URL_ENV, "postgresql://localhost/demo?hostaddr=127.0.0.1")
    assert reference_loopback_enabled()
    for value in (
        local + "?hostaddr=192.0.2.1",
        local + "?host=192.0.2.1",
        "postgresql://localhost/demo",
        "postgresql://127.0.0.1,127.0.0.2/demo",
        local + "?service=ambiguous",
    ):
        monkeypatch.setenv(DATABASE_URL_ENV, value)
        assert not reference_loopback_enabled()
    monkeypatch.setenv(DATABASE_URL_ENV, local)
    monkeypatch.setenv("PGSERVICE", "ambiguous")
    assert not reference_loopback_enabled()
    monkeypatch.delenv("PGSERVICE")
    monkeypatch.setenv("PGHOSTADDR", "192.0.2.1")
    assert not reference_loopback_enabled()

    def never_connect():
        pytest.fail("配置守卫必须先于数据库探活")

    monkeypatch.setattr(generation_worker, "check_pg_ready", never_connect)
    monkeypatch.setattr(sys, "argv", ["generation_worker", "--r07-resume", "fixed", "--once"])
    with pytest.raises(SystemExit) as closed:
        generation_worker.main()
    assert closed.value.code == 2
    monkeypatch.delenv("PGHOSTADDR")
    monkeypatch.setenv(CUSTOMER_PRODUCTION_ENV, "1")
    assert not reference_loopback_enabled()


def test_r07_schema_requires_origin_and_peer_bindings(route_state):
    from app.account_diagnosis_schema import diagnosis_schema

    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        assert diagnosis_schema(conn) == "m2"
        raw.execute(
            "ALTER TABLE account_diagnosis_job_requests DISABLE TRIGGER "
            "account_diagnosis_m2_request_origin"
        )
        assert diagnosis_schema(conn) is None
        raw.rollback()
        raw.execute("ALTER TABLE account_diagnosis_job_reports DROP COLUMN peer_bindings")
        assert diagnosis_schema(conn) is None
        raw.rollback()
        raw.execute("UPDATE alembic_version SET version_num='unknown_revision'")
        assert diagnosis_schema(conn) is None
        raw.rollback()


@pytest.mark.parametrize("mode", ("normal", "resume", "normal_revoked", "resume_replaced"))
def test_fixed_delivery_rechecks_own_authority(
    client, route_state, diagnosis_principals, monkeypatch, storage, videos, tmp_path, mode
):
    from types import SimpleNamespace

    from fastapi import Request, Response
    from httpx import Response as HttpResponse
    from test_account_diagnosis_source import _pool_work
    from test_admin_session_routes import _managed_video_source

    from app.account_diagnosis_resident import _lock_authorized_media
    from app.admin_auth_routes import (
        ADMIN_CSRF_HEADER,
        _exchange_response,
        _set_admin_session_cookie,
        create_password_admin_session,
    )
    from app.viral_media_preparation import ViralMediaPreparation

    actors = diagnosis_principals
    worker, (_, _, _, _, calls) = fixed_r07_fixture(
        client, actors, monkeypatch, storage, videos, tmp_path
    )
    collect = worker.collect
    actor_lease = SimpleNamespace(actor_id=actors.sub_id, wallet_owner_id=actors.wallet_owner_id)
    checked = []
    admin_headers = {}
    if mode == "normal_revoked":
        with psycopg.connect(route_state) as raw:
            raw.execute(
                "INSERT INTO users(id,username,display_name,role) "
                "VALUES ('r07-authority-admin','r07-authority-admin','测试管理员','admin')"
            )
        outgoing = client.build_request("POST", "/api/control/admin/session/password")
        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": outgoing.url.path,
                "headers": [(key.lower(), value) for key, value in outgoing.headers.raw],
                "client": ("127.0.0.1", 50000),
                "scheme": outgoing.url.scheme,
                "server": (outgoing.url.host, outgoing.url.port or 80),
            }
        )
        actor, token, csrf, ttl = create_password_admin_session("r07-authority-admin", request)
        response = Response(status_code=201)
        _set_admin_session_cookie(response, token, ttl)
        session = HttpResponse(
            201,
            json=_exchange_response(actor, csrf).model_dump(),
            headers=dict(response.headers),
            request=outgoing,
        )
        client.cookies.extract_cookies(session)
        admin_headers = {ADMIN_CSRF_HEADER: session.json()["csrf_token"]}

    def authorize(conn, versions):
        checked.append(dict(versions))
        _lock_authorized_media(conn, actor_lease, versions)

    def seeded(scope, actor_id, as_of):
        inputs = collect(scope, actor_id, as_of)
        with psycopg.connect(route_state) as raw:
            for work, asset in inputs.media.items():
                if work.canonical_account_id != scope.target_account_id:
                    continue
                raw.execute(
                    "DELETE FROM viral_content_sources WHERE platform=%s AND video_id=%s",
                    (work.platform, work.canonical_video_id),
                )
                raw.execute(
                    "DELETE FROM viral_media_preparations WHERE platform=%s AND video_id=%s",
                    (work.platform, work.canonical_video_id),
                )
                raw.execute(
                    "DELETE FROM viral_videos WHERE platform=%s AND video_id=%s",
                    (work.platform, work.canonical_video_id),
                )
                _pool_work(raw, work.canonical_video_id, owner=actor_id)
                if mode == "normal_revoked" and work.canonical_video_id == "own-1":
                    _managed_video_source(raw, work.canonical_video_id)
                raw.execute(
                    "INSERT INTO viral_media_preparations "
                    "(id,platform,video_id,media_kind,status,storage_uri) "
                    "VALUES (%s,%s,%s,'video','SUCCEEDED',%s)",
                    (
                        f"own-{work.canonical_video_id}",
                        work.platform,
                        work.canonical_video_id,
                        asset.storage_uri,
                    ),
                )
        return inputs

    worker = replace(worker, collect=seeded, authorize_own=authorize)
    submitted = _submit(client, actors.sub_headers, f"own-authority-{mode}")
    assert submitted.status_code == 202
    task_id, report_id = (submitted.json()[key] for key in ("taskId", "reportId"))
    path = f"{V2}/reports/{report_id}"
    delivery = paired._finish_reference_delivery

    def revoke_or_replace():
        if mode == "normal_revoked":
            hidden = client.patch(
                "/api/control/viral/videos/douyin/own-1/availability",
                headers={**admin_headers, "Idempotency-Key": "r07-own-hide"},
                json={"status": "HIDDEN", "confirm": True, "reason": "合成素材下架"},
            )
            assert hidden.status_code == 200, hidden.text
        elif mode == "resume_replaced":
            prepared, cached = ViralMediaPreparation(storage=storage).fetch(
                platform="douyin",
                video_id="own-1",
                kind="video",
                prepare=lambda key, _renew: storage.put_object(
                    key, videos["silent"], content_type="video/mp4"
                ),
            )
            assert not cached and prepared.size > 0

    def intercepted(*args):
        revoke_or_replace()
        return delivery(*args)

    def interrupted(*args):
        raise RuntimeError("合成环境的正常恢复断点")

    with monkeypatch.context() as patch:
        if mode in {"resume", "resume_replaced"}:
            patch.setattr(paired, "_finish_reference_delivery", interrupted)
        elif mode == "normal_revoked":
            patch.setattr(paired, "_finish_reference_delivery", intercepted)
        assert (
            generation_worker.run_pg_worker_once(
                worker_id="authority-test", storage=storage, max_tasks=1, diagnosis_analysis=worker
            )
            == 1
        )
    if mode in {"resume", "resume_replaced"}:
        from app.account_diagnosis_r07_authority import reference_resume_available

        assert client.get(path, headers=actors.sub_headers).json()["snapshotVersion"] == 1
        with psycopg.connect(route_state) as raw:
            assert raw.execute(
                "SELECT status FROM account_diagnosis_job_phases WHERE task_id=%s AND position=%s",
                (task_id, PHASES.index("reference_analysis")),
            ).fetchone() == ("succeeded",)
        assert reference_loopback_enabled() and reference_resume_available("fixed")
        revoke_or_replace()
        with psycopg.connect(route_state) as raw:
            raw.execute(
                "UPDATE account_diagnosis_jobs SET lease_until=now()-interval '1 second' "
                "WHERE id=%s",
                (task_id,),
            )
        assert (
            generation_worker.run_pg_worker_once(
                worker_id="authority-resume",
                storage=storage,
                max_tasks=1,
                diagnosis_analysis=ReferenceResume("fixed"),
            )
            == 1
        )
    expected_version = 1 if mode in {"normal_revoked", "resume_replaced"} else 2
    envelope = client.get(path, headers=actors.sub_headers).json()
    assert envelope["snapshotVersion"] == expected_version
    task = client.get(f"{V2}/tasks/{task_id}", headers=actors.sub_headers).json()
    assert (task["status"], task["billedCredits"]) == ("PARTIAL", 0)
    effects = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert effects.wallet == (100, 0)
    assert [row[0] for row in effects.ledger] == ["RESERVE", "RELEASE"]
    assert checked and len(calls) == 6
    if mode == "normal":
        ref = next(
            row["evidenceId"]
            for row in envelope["report"]["evidence"]
            if (row.get("peerProvenance") or {}).get("hasSnapshotPng")
            and row.get("canonicalVideoId") == "201"
            and row.get("timeMs") == 2700
        )
        png = client.get(
            f"{path}/evidence/{ref}/png", headers=actors.sub_headers, params={"snapshotVersion": 2}
        )
        original = tmp_path / "authority-original.mp4"
        original.write_bytes(videos["talking"])
        expected = _independent_png(
            original, tmp_path / "authority-2700.png", index=27, actual_seconds="2.7"
        )
        assert png.status_code == 200 and png.content == expected


@pytest.mark.parametrize("target", (None, 0, 50000))
def test_fixed_reselection_keeps_follower_observation(
    client, route_state, diagnosis_principals, monkeypatch, storage, videos, tmp_path, target
):
    actors = diagnosis_principals
    fields = {} if target is None else {"follower_count": target}
    worker, _ = fixed_r07_fixture(
        client, actors, monkeypatch, storage, videos, tmp_path, target_fields=fields
    )
    screen = paired.screen_benchmark_candidates
    seen = []

    def capture(collection, **kwargs):
        seen.append(kwargs.get("target_follower_count"))
        return screen(collection, **kwargs)

    monkeypatch.setattr(paired, "screen_benchmark_candidates", capture)
    response = _submit(client, actors.sub_headers, f"follower-{target}")
    assert response.status_code == 202
    assert (
        generation_worker.run_pg_worker_once(
            worker_id="follower-test", storage=storage, max_tasks=1, diagnosis_analysis=worker
        )
        == 1
    )
    assert seen and seen[-1] == target
    report_id = response.json()["reportId"]
    assert (
        client.get(f"{V2}/reports/{report_id}", headers=actors.sub_headers).json()[
            "snapshotVersion"
        ]
        == 2
    )


@pytest.mark.parametrize("exhaust", (False, True))
def test_fixed_physical_attempts_and_task_budget(
    client, route_state, diagnosis_principals, monkeypatch, storage, videos, tmp_path, exhaust
):
    from app import account_diagnosis_job as job

    actors = diagnosis_principals
    worker, _ = fixed_r07_fixture(client, actors, monkeypatch, storage, videos, tmp_path)
    collect = worker.collect
    wire_calls = []
    task_id = ""

    def with_retries(scope, actor_id, as_of):
        inputs = collect(scope, actor_id, as_of)
        model = inputs.reference_model
        assert model is not None

        def attempt(request):
            if not wire_calls:
                with diagnosis_physical_request():
                    wire_calls.append("first")
                if exhaust:
                    with psycopg.connect(route_state) as raw:
                        used = raw.execute(
                            "SELECT count(*) FROM account_diagnosis_job_calls WHERE task_id=%s",
                            (task_id,),
                        ).fetchone()[0]
                    monkeypatch.setattr(job, "_MAX_EXTERNAL_OPERATIONS", used)
            return model(request)

        return replace(inputs, reference_model=attempt)

    worker = replace(worker, collect=with_retries)
    submitted = _submit(client, actors.sub_headers, f"physical-budget-{exhaust}")
    assert submitted.status_code == 202
    task_id, report_id = (submitted.json()[key] for key in ("taskId", "reportId"))
    assert (
        generation_worker.run_pg_worker_once(
            worker_id="physical-budget", storage=storage, max_tasks=1, diagnosis_analysis=worker
        )
        == 1
    )
    path = f"{V2}/reports/{report_id}"
    report = client.get(path, headers=actors.sub_headers).json()
    task = client.get(f"{V2}/tasks/{task_id}", headers=actors.sub_headers).json()
    assert (task["status"], task["billedCredits"]) == ("PARTIAL", 0)
    effects = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert effects.wallet == (100, 0)
    assert [row[0] for row in effects.ledger] == ["RESERVE", "RELEASE"]
    with psycopg.connect(route_state) as raw:
        receipts = raw.execute(
            "SELECT sample_key,status,result_json FROM account_diagnosis_job_calls "
            "WHERE task_id=%s AND phase_position=%s ORDER BY sample_key",
            (task_id, PHASES.index("reference_analysis")),
        ).fetchall()
        phase = raw.execute(
            "SELECT checkpoint FROM account_diagnosis_job_phases WHERE task_id=%s AND position=%s",
            (task_id, PHASES.index("reference_analysis")),
        ).fetchone()[0]
    if exhaust:
        assert report["snapshotVersion"] == 1
        assert len(receipts) == 1 and receipts[0][1] == "failed"
        assert phase["physicalRequests"] == 1
    else:
        assert report["snapshotVersion"] == 2
        assert len(receipts) == 7
        assert sum(row[2].get("physicalRequests", 0) for row in receipts) == 7
        assert phase["spend"]["physical_requests"] == 7
        assert phase["spend"]["attempted"] == 5


@pytest.mark.parametrize("mode", ("initial", "resume", "busy", "budget", "stale"))
def test_r07_default_asr_real_transport_budget_and_recovery(
    client, route_state, diagnosis_principals, monkeypatch, storage, videos, tmp_path, mode
):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from app import account_diagnosis_job as job
    from app import external_calls
    from app.account_diagnosis_media_analysis import inline_media_asr
    from app.asr import AsrConfiguration, DashScopeFunAsr

    monkeypatch.setattr(external_calls, "record_external_call", lambda **_: None)
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            assert b"input_audio" in body
            requests.append("flash")
            payload = json.dumps({"output": {"text": "合成原片的短语"}}).encode()
            self.send_response(503 if mode == "busy" else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        actors = diagnosis_principals
        worker, (_, _, _, _, _) = fixed_r07_fixture(
            client, actors, monkeypatch, storage, videos, tmp_path
        )
        config = AsrConfiguration(
            base_url=f"http://127.0.0.1:{server.server_port}",
            api_key="synthetic",
            model="fake-model",
            flash_model="fake-flash",
            flash_threshold_sec=300,
            poll_interval_sec=0,
            poll_max_attempts=2,
        )
        transcribe = inline_media_asr(DashScopeFunAsr(config))
        collect = worker.collect
        task_id = ""

        def with_default_asr(scope, actor_id, as_of):
            inputs = collect(scope, actor_id, as_of)

            def invoke(audio, seconds):
                if mode == "stale":
                    with psycopg.connect(route_state) as raw:
                        raw.execute(
                            "UPDATE account_diagnosis_jobs "
                            "SET lease_until=now()-interval '1 second' WHERE id=%s",
                            (task_id,),
                        )
                return transcribe(audio, seconds)

            return replace(inputs, reference_transcribe=invoke)

        worker = replace(worker, collect=with_default_asr)
        submitted = _submit(client, actors.sub_headers, f"default-asr-{mode}")
        assert submitted.status_code == 202
        task_id, report_id = (submitted.json()[key] for key in ("taskId", "reportId"))
        begin = paired.begin_external_operation

        def begin_with_budget(conn, *, lease, phase, sample_key):
            if mode == "budget" and phase == "reference_analysis" and sample_key.startswith("asr:"):
                used = conn.execute(
                    "SELECT count(*) FROM account_diagnosis_job_calls WHERE task_id=%s", (task_id,)
                ).fetchone()[0]
                monkeypatch.setattr(job, "_MAX_EXTERNAL_OPERATIONS", used)
            return begin(conn, lease=lease, phase=phase, sample_key=sample_key)

        monkeypatch.setattr(paired, "begin_external_operation", begin_with_budget)

        def interrupt(*_args):
            raise RuntimeError("合成任务在已提交同行检查点后等待恢复")

        with monkeypatch.context() as fault:
            if mode == "resume":
                fault.setattr(paired, "_finish_reference_delivery", interrupt)
            assert (
                generation_worker.run_pg_worker_once(
                    worker_id="default-asr-test",
                    storage=storage,
                    max_tasks=1,
                    diagnosis_analysis=worker,
                )
                == 1
            )
        path = f"{V2}/reports/{report_id}"
        if mode in {"resume", "stale"}:
            assert client.get(path, headers=actors.sub_headers).json()["snapshotVersion"] == 1
            with psycopg.connect(route_state) as raw:
                raw.execute(
                    "UPDATE account_diagnosis_jobs SET lease_until=now()-interval '1 second' "
                    "WHERE id=%s",
                    (task_id,),
                )
            if mode == "resume":
                assert (
                    generation_worker.run_pg_worker_once(
                        worker_id="default-asr-resume",
                        storage=storage,
                        max_tasks=1,
                        diagnosis_analysis=ReferenceResume("fixed"),
                    )
                    == 1
                )
            else:
                # 未确认收据阻止重领，正常对账扫描负责关闭并释放预留。
                assert (
                    generation_worker.run_pg_worker_once(
                        worker_id="default-asr-no-replay",
                        storage=storage,
                        max_tasks=1,
                        diagnosis_analysis=worker,
                    )
                    == 0
                )
                assert diagnosis_effects(route_state, actors.wallet_owner_id).wallet == (92, 8)
                monkeypatch.setattr(generation_worker, "_reconcile_due", lambda: True)
                generation_worker.run_pg_worker_once(
                    worker_id="default-asr-reconcile",
                    storage=storage,
                    max_tasks=1,
                    diagnosis_analysis=worker,
                )
        task = client.get(f"{V2}/tasks/{task_id}", headers=actors.sub_headers).json()
        assert (task["status"], task["billedCredits"]) == ("PARTIAL", 0)
        effects = diagnosis_effects(route_state, actors.wallet_owner_id)
        assert effects.wallet == (100, 0)
        assert [row[0] for row in effects.ledger] == ["RESERVE", "RELEASE"]
        assert len(requests) == (0 if mode in {"budget", "stale"} else 1)
        with psycopg.connect(route_state) as raw:
            rows = raw.execute(
                "SELECT status,result_json FROM account_diagnosis_job_calls "
                "WHERE task_id=%s AND phase_position=%s AND sample_key LIKE 'asr:%%'",
                (task_id, PHASES.index("reference_analysis")),
            ).fetchall()
        if mode in {"initial", "resume"}:
            assert rows == [("succeeded", {"physicalRequests": 1})]
            assert client.get(path, headers=actors.sub_headers).json()["snapshotVersion"] == 2
        elif mode == "busy":
            assert rows == [("uncertain", None)]
        elif mode == "budget":
            assert not rows
        else:
            assert rows == [("uncertain", None)]
    finally:
        server.shutdown()
        thread.join(timeout=10)
        server.server_close()


@pytest.mark.parametrize("recover", (False, True))
def test_r10_r07_public_report_rechecks_authorized_reference(
    client, route_state, diagnosis_principals, monkeypatch, storage, videos, tmp_path, recover
):
    actors = diagnosis_principals
    worker, (manifest, refresh, _, _, calls) = fixed_r07_fixture(
        client, actors, monkeypatch, storage, videos, tmp_path
    )
    submitted = _submit(client, actors.sub_headers, f"shared-r07-r10-{recover}")
    assert submitted.status_code == 202
    task_id, report_id = (submitted.json()[key] for key in ("taskId", "reportId"))
    path = f"{V2}/reports/{report_id}"

    def interrupt(*_args):
        raise RuntimeError("合成同行阶段已提交，等待重领")

    with monkeypatch.context() as fault:
        if recover:
            fault.setattr(paired, "_finish_reference_delivery", interrupt)
        assert (
            generation_worker.run_pg_worker_once(
                worker_id="shared-r07-r10", storage=storage, max_tasks=1, diagnosis_analysis=worker
            )
            == 1
        )
    if recover:
        assert client.get(path, headers=actors.sub_headers).json()["snapshotVersion"] == 1
        with psycopg.connect(route_state) as raw:
            raw.execute(
                "UPDATE account_diagnosis_jobs "
                "SET lease_until=now()-interval '1 second' WHERE id=%s",
                (task_id,),
            )
        assert (
            generation_worker.run_pg_worker_once(
                worker_id="shared-r07-r10-resume",
                storage=storage,
                max_tasks=1,
                diagnosis_analysis=ReferenceResume("fixed"),
            )
            == 1
        )
    assert len(calls) == 6
    response = client.get(path, headers=actors.sub_headers)
    assert response.status_code == 200, response.text
    wire = response.json()
    assert wire["snapshotVersion"] == 2
    plan = wire["actionPlan"]
    assert plan and (plan["reportId"], plan["snapshotVersion"]) == (report_id, 2)
    assert wire["report"]["modules"]["actionCards"]["data"] == [
        {
            key: card[key]
            for key in (
                "evidenceRefs",
                "actionId",
                "priority",
                "problem",
                "possibleCause",
                "steps",
                "before",
                "after",
                "acceptance",
                "referenceEvidenceRefs",
            )
        }
        for card in plan["actionCards"]
    ]
    refs = [ref for card in plan["actionCards"] for ref in card["referenceEvidenceRefs"]]
    assert refs, [(c["actionId"], c["referenceCoverage"]) for c in plan["actionCards"]]
    for card in plan["actionCards"]:
        for own_ref in card["problem"]["evidenceRefs"]:
            own = client.get(
                f"{path}/evidence/{own_ref}",
                headers=actors.sub_headers,
                params={"snapshotVersion": 2},
            )
            assert own.status_code == 200
            assert (
                own.json()["evidence"]["canonicalAccountId"]
                == wire["report"]["account"]["canonicalAccountId"]
            )
        for reference in card["references"]:
            for frame_ref in reference["basisEvidenceRefs"]:
                evidence = client.get(
                    f"{path}/evidence/{frame_ref}",
                    headers=actors.sub_headers,
                    params={"snapshotVersion": 2},
                )
                assert evidence.status_code == 200
                frame = evidence.json()["evidence"]
                assert (frame["canonicalAccountId"], frame["canonicalVideoId"]) == (
                    reference["canonicalAccountId"],
                    reference["canonicalVideoId"],
                )
                assert frame["peerProvenance"]["hasSnapshotPng"] is True
                assert (
                    client.get(
                        f"{path}/evidence/{frame_ref}/png",
                        headers=actors.sub_headers,
                        params={"snapshotVersion": 2},
                    ).status_code
                    == 200
                )
    ref = refs[0]
    if not recover:
        entered, release = Event(), Event()
        read_image = r07.read_peer_image

        def pause_image(*args, **kwargs):
            entered.set()
            assert release.wait(20)
            return read_image(*args, **kwargs)

        with monkeypatch.context() as gate, ThreadPoolExecutor(max_workers=1) as pool:
            gate.setattr(r07, "read_peer_image", pause_image)
            pending = pool.submit(client.get, path, headers=actors.sub_headers)
            try:
                assert entered.wait(20)
                with psycopg.connect(route_state, connect_timeout=5) as witness:
                    assert witness.execute(
                        "SELECT session_id FROM customer_session_state WHERE user_id=%s "
                        "FOR UPDATE NOWAIT",
                        (actors.sub_id,),
                    ).fetchone()
            finally:
                release.set()
            assert pending.result(timeout=30).status_code == 200
    with psycopg.connect(route_state) as raw:
        before = raw.execute(
            "SELECT r.report_json, r.peer_bindings, p.checkpoint FROM account_diagnosis_jobs j "
            "JOIN account_diagnosis_job_reports r ON r.id=j.report_snapshot_id "
            "JOIN account_diagnosis_job_phases p ON p.task_id=j.id AND p.position=%s "
            "WHERE j.id=%s",
            (PHASES.index("action_plan"), task_id),
        ).fetchone()
        binding = before[1]["peerEvidence"]["frameBindings"][ref]
        record = before[2]["r10"]
        assert (record["taskId"], record["actorId"], record["walletOwnerId"]) == (
            task_id,
            actors.sub_id,
            actors.wallet_owner_id,
        )
        assert (record["ownSource"]["reportId"], record["ownSource"]["snapshotVersion"]) == (
            report_id,
            2,
        )
    image = client.get(
        f"{path}/evidence/{ref}/png", headers=actors.sub_headers, params={"snapshotVersion": 2}
    )
    assert image.status_code == 200 and image.content.startswith(b"\x89PNG\r\n\x1a\n")
    assert client.get(path, headers=actors.outsider_headers).status_code == 404
    assert (
        client.get(
            f"{path}/evidence/{ref}/png", headers=actors.sub_headers, params={"snapshotVersion": 1}
        ).status_code
        == 404
    )
    permit = next(
        item
        for item in manifest["grants"]
        if item["authorization_id"] == binding["authorization"]["authorizationId"]
    )
    permit["authorization_version"] = "synthetic-revoked"
    refresh()
    after = client.get(path, headers=actors.sub_headers).json()
    assert after["snapshotVersion"] == 2 and after["actionPlan"]
    assert ref not in [
        v for card in after["actionPlan"]["actionCards"] for v in card["referenceEvidenceRefs"]
    ]
    assert ref not in [
        v
        for card in after["report"]["modules"]["actionCards"]["data"] or []
        for v in card["referenceEvidenceRefs"]
    ]
    assert (
        client.get(
            f"{path}/evidence/{ref}/png", headers=actors.sub_headers, params={"snapshotVersion": 2}
        ).status_code
        == 404
    )
    with psycopg.connect(route_state) as raw:
        final = raw.execute(
            "SELECT r.report_json, r.peer_bindings, p.checkpoint FROM account_diagnosis_jobs j "
            "JOIN account_diagnosis_job_reports r ON r.id=j.report_snapshot_id "
            "JOIN account_diagnosis_job_phases p ON p.task_id=j.id AND p.position=%s "
            "WHERE j.id=%s",
            (PHASES.index("action_plan"), task_id),
        ).fetchone()
    assert final == before
    effects = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert effects.wallet == (100, 0)
    assert [row[0] for row in effects.ledger] == ["RESERVE", "RELEASE"]
    actors.set_sub_scope(client, ["viral_data"])
    assert client.get(path, headers=actors.sub_headers).status_code == 403


def test_r10_source_change_after_action_before_publish_fails_closed(
    client, route_state, diagnosis_principals, monkeypatch, storage, videos, tmp_path
):
    from app import account_diagnosis_r10_worker as r10_worker

    actors = diagnosis_principals
    worker, (manifest, refresh, _, _, _) = fixed_r07_fixture(
        client, actors, monkeypatch, storage, videos, tmp_path, versioned=True
    )
    submitted = _submit(client, actors.sub_headers, "shared-r10-source-change")
    assert submitted.status_code == 202
    task_id, report_id = (submitted.json()[key] for key in ("taskId", "reportId"))
    original = r10_worker.record_r10_delivery
    changes = []

    def change_after_action(conn, **kwargs):
        original(conn, **kwargs)
        assert kwargs["delivery"].action_reference_refs
        grant = next(
            row for row in manifest["grants"] if row["video_id"] == "201" and row["allow_audio"]
        )
        grant["receipts"][0]["kind"] = "real"
        refresh()
        changes.append(True)

    monkeypatch.setattr(r10_worker, "record_r10_delivery", change_after_action)
    assert (
        generation_worker.run_pg_worker_once(
            worker_id="shared-r10-source-change",
            storage=storage,
            max_tasks=1,
            diagnosis_analysis=worker,
        )
        == 1
    )
    assert changes == [True]
    path = f"{V2}/reports/{report_id}"
    report = client.get(path, headers=actors.sub_headers).json()
    assert report["snapshotVersion"] == 1 and report["actionPlan"] is None
    task = client.get(f"{V2}/tasks/{task_id}", headers=actors.sub_headers).json()
    assert (task["status"], task["billedCredits"]) == ("PARTIAL", 0)
    with psycopg.connect(route_state) as raw:
        assert raw.execute(
            "SELECT checkpoint FROM account_diagnosis_job_phases WHERE task_id=%s AND position=%s",
            (task_id, PHASES.index("action_plan")),
        ).fetchone() == (None,)
    effects = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert effects.wallet == (100, 0)
    assert [row[0] for row in effects.ledger] == ["RESERVE", "RELEASE"]
