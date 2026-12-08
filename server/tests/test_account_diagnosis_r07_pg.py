"""受控固定来源用真实工作线程、PG 发布和已鉴权的同版 PNG。"""

# ruff: noqa: F401, F811
import hashlib
import json
from dataclasses import replace
from io import BytesIO

import psycopg
import pytest
from account_diagnosis_v2_fixtures import diagnosis_effects, diagnosis_principals
from alembic import command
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
from app import generation_worker
from app.account_diagnosis_content import ReferenceMedia
from app.account_diagnosis_job import PHASES, acquire_task, bind_canonical_account
from app.account_diagnosis_media_analysis import AuthorizedMedia, analyze_work
from app.account_diagnosis_profile import ProfileWork, WorkFormat, WorkObservation
from app.account_diagnosis_r07_authority import FIXED_AUTHORITY_ENV, VERSIONED_AUTHORITY_ENV
from app.asr import TranscriptResult
from app.db_portable import BusinessConnection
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
):
    actors.set_sub_scope(client, ["account_diagnosis"])
    worker, transport, _ = _prepare_fixture("play", storage, videos, monkeypatch)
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
        seeds = _discovery(count=5).collection.works
        peers = sorted(key for key in media if key.canonical_account_id != scope.target_account_id)
        cover = BytesIO()
        Image.new("RGB", (84, 44), "white").save(cover, format="PNG")
        manifest["grants"].clear()
        for seed, key in zip(seeds, peers, strict=True):
            is_voice = key.canonical_video_id == "201"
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
        )

    def model(request):
        calls.append("review" if request.review else "visual")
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
    finish = paired.finish_task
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

    monkeypatch.setattr(paired, "finish_task", test_action_boundary)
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
    png = client.get(frame_path, headers=headers, params={"snapshotVersion": 2})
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
            assert not private["sources"]
            assert len(private["queries"]) == 2
            assert {entry["revision"] for entry in private["queries"]} == {"authority-1"}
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
            if mode in {"mixed-empty", "mixed-confirmed", "wrong-range"}:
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
        if mode != "conflict":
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


def test_r07_upgrade_historical_report_without_bindings(
    client, route_state, diagnosis_principals, monkeypatch, storage, videos
):
    actors = diagnosis_principals
    actors.set_sub_scope(client, ["account_diagnosis"])
    _prepare_fixture("play", storage, videos, monkeypatch)
    headers = actors.sub_headers
    submitted = _submit(client, headers, "r07-historical")
    assert submitted.status_code == 202
    report_id = submitted.json()["reportId"]
    assert generation_worker.run_pg_worker_once(worker_id="r07-historical", storage=storage) == 1
    path = f"{V2}/reports/{report_id}"
    response = client.get(path, headers=headers)
    assert response.status_code == 200
    before = response.json()
    ref = before["report"]["evidence"][0]["evidenceId"]
    metadata = client.get(f"{path}/evidence/{ref}", headers=headers)
    assert metadata.status_code == 200
    con = _alembic_config(route_state)
    command.downgrade(con, "20261208T1200_diagnosis_profile_corrections")
    try:
        with psycopg.connect(route_state) as conn:
            assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (
                "20261208T1200_diagnosis_profile_corrections",
            )
            assert conn.execute(
                "SELECT count(*) FROM account_diagnosis_job_reports"
            ).fetchone() == (1,)
        assert client.get(path, headers=headers).json() == before
    finally:
        command.upgrade(con, "head")
    with psycopg.connect(route_state) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "20261208T1300_diagnosis_peer_bindings",
        )
        assert conn.execute(
            "SELECT peer_bindings FROM account_diagnosis_job_reports"
        ).fetchone() == (None,)
    assert client.get(path, headers=headers).json() == before
    assert client.get(f"{path}/evidence/{ref}", headers=headers).json() == metadata.json()
    assert client.get(f"{path}/evidence/{ref}/png", headers=headers).status_code == 404
    print("T1200 → T1300: 历史快照及元数据一致，私有绑定为空")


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
        ("resume-unavailable", 1, 0),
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
        if mode == "resume-unavailable":
            monkeypatch.delenv(VERSIONED_AUTHORITY_ENV)
        with psycopg.connect(route_state) as conn:
            conn.execute(
                "UPDATE account_diagnosis_jobs SET lease_until=now()-interval '1 second' "
                "WHERE id=%s",
                (task_id,),
            )

        def no_replay(*args):
            pytest.fail("换租后不得重复采集或发送模型请求")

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
