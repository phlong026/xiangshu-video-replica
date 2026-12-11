"""经生产阶段、PG 发布与真实 HTTP 路由验收配对结果。"""

# pytest fixtures are imported by parameter name.
# ruff: noqa: F401, F811
import hashlib
import json
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event, Lock
from time import monotonic, sleep
from uuid import uuid4

import psycopg
import pytest
from account_diagnosis_v2_fixtures import diagnosis_effects, diagnosis_principals
from cryptography.fernet import Fernet
from pg_test_kit import password_admin_session
from psycopg.types.json import Jsonb
from test_account_diagnosis_media_analysis import _ffmpeg, _model, storage, videos
from test_account_diagnosis_pg import _FakeClient
from test_account_diagnosis_report_writes_pg import _acquire, _mark_stage, _report_and_grants
from test_account_diagnosis_source import _BENCHMARK_PEERS, _GetTransport, _pool_work, _search_card
from test_account_diagnosis_v2_pg import (
    ACCOUNT_LINK,
    CANONICAL_ID,
    V2,
    _submit,
    client,
    registration_dsn,
    route_state,
)
from test_admin_session_routes import _managed_video_source
from test_customer_registration import client as registration_client

from app import account_diagnosis_basic_worker as basic_worker
from app import account_diagnosis_contract as contract
from app import account_diagnosis_job as diagnosis_job
from app import account_diagnosis_paired_worker as paired
from app import admin_runtime_routes, generation_worker, viral_tikhub
from app.account_diagnosis_benchmark import BenchmarkConfig
from app.account_diagnosis_contract import (
    DiagnosisEvidence,
    DiagnosisEvidenceGrant,
    prepare_report_snapshot,
)
from app.account_diagnosis_job import PHASES, bind_canonical_account, finish_task
from app.account_diagnosis_knowledge import RUBRIC_VERSION
from app.account_diagnosis_media import video_input
from app.account_diagnosis_media_analysis import AuthorizedMedia, analyze_work
from app.account_diagnosis_profile import ProfileWork, WorkFormat, WorkObservation
from app.account_diagnosis_profile_publication import CollectedSegment
from app.account_diagnosis_relative_metrics import RULE_VERSION, RelativeWork, WorkId
from app.admin_auth_routes import ADMIN_CSRF_HEADER
from app.analysis import UrllibApilioChatTransport
from app.asr import TranscriptResult
from app.db_portable import BusinessConnection
from app.generation_worker import run_pg_worker_once
from app.media_tools import resolve_media_binary
from app.settings import SettingsRepository
from app.storage import FakeStorageAdapter
from app.viral_media_preparation import ViralMediaPreparation
from app.viral_tikhub import (
    DOUYIN_GENERAL_SEARCH_PATH,
    DOUYIN_USER_POSTS_PATH,
    DOUYIN_USER_PROFILE_PATH,
    DouyinUserPost,
    DouyinUserPostPage,
    UrllibViralHttpTransport,
    ViralSourceClient,
    ViralSourceHttpStatusError,
)

pytestmark = pytest.mark.pg


def _waiting_for_visibility(dsn, mode):
    deadline = monotonic() + 5
    with psycopg.connect(dsn) as raw:
        while monotonic() < deadline:
            if raw.execute(
                "SELECT 1 FROM pg_locks WHERE locktype='advisory' AND NOT granted AND mode=%s "
                "AND classid=(202609260001::bigint >> 32)::oid "
                "AND objid=(202609260001::bigint & 4294967295)::oid AND objsubid=1",
                (mode,),
            ).fetchone():
                return True
            sleep(0.01)
    return False


@pytest.mark.parametrize(
    "mode",
    [
        "serial",
        "concurrent",
        "unauthorized",
        "unconfigured",
        "budget",
        "resume",
        "uncertain",
        "coarse",
        "coarse_task_limit",
        "coarse_retry_limit",
        "coarse_stage_limit",
        "coarse_uncertain",
        "hide_first",
        "publish_first",
        "receipt_revoked",
        "checkpoint_revoked",
        "checkpoint_resumed",
        "legacy_checkpoint",
        "actor_revoked",
        "version_changed",
    ],
)
def test_resident_m2_round_uses_normal_http_receipts_and_asset_permission(
    client, route_state, diagnosis_principals, monkeypatch, videos, mode
):
    actors = diagnosis_principals
    actors.set_sub_scope(client, ["account_diagnosis"])
    coarse = mode.startswith("coarse")
    competing = mode in {"concurrent", "coarse_task_limit"}
    uses_hide = mode in {"hide_first", "publish_first", "receipt_revoked", "checkpoint_revoked"}
    media_owner = actors.wallet_owner_id if mode == "unauthorized" else actors.sub_id
    seed = uuid4().int % 10**12
    ids = [str(seed * 10 + index) for index in range(6)]
    authored_at = int((datetime.now(UTC) - timedelta(days=7)).timestamp())
    source_calls = []
    model_calls = []
    search_calls = []
    shortlists = []
    contenders = set()
    storage = FakeStorageAdapter(provider="fake", bucket="resident")
    monkeypatch.setenv("VIDEO_REPLICA_SETTINGS_KEY", Fernet.generate_key().decode())
    with psycopg.connect(route_state) as raw:
        raw.execute("DELETE FROM provider_settings WHERE provider IN ('apilio','tikhub')")
        settings = SettingsRepository(BusinessConnection.postgres(raw))
        if mode != "unconfigured":
            settings.save_provider_config(
                "apilio",
                {"api_key": "synthetic-resident-test"},
                actor_user_id=actors.wallet_owner_id,
            )
        if coarse:
            settings.save_provider_config(
                "tikhub", {"api_key": "synthetic-source-test"}, actor_user_id=actors.wallet_owner_id
            )
        for video_id in ids:
            _pool_work(raw, video_id, owner=media_owner)
            if uses_hide:
                _managed_video_source(raw, video_id)
        if uses_hide:
            raw.execute(
                "INSERT INTO users(id,username,display_name,role) "
                "VALUES ('diag-media-admin','diag-media-admin','测试管理员','admin')"
            )
    if uses_hide:
        admin_session = password_admin_session(client, "diag-media-admin")
        assert admin_session.status_code == 201
        admin_headers = {ADMIN_CSRF_HEADER: admin_session.json()["csrf_token"]}

    def hide_media(video_ids=ids):
        for video_id in video_ids:
            hidden = client.patch(
                f"/api/control/viral/videos/douyin/{video_id}/availability",
                headers={**admin_headers, "Idempotency-Key": f"hide-{video_id}"},
                json={"status": "HIDDEN", "confirm": True, "reason": "合成素材下架"},
            )
            assert hidden.status_code == 200, hidden.text

    preparation = ViralMediaPreparation(storage=storage)

    def local_original(key, _renew):
        return storage.put_object(key, videos["talking"], content_type="video/mp4")

    for video_id in ids:
        _, hit = preparation.fetch(
            platform="douyin", video_id=video_id, kind="video", prepare=local_original
        )
        assert not hit

    class Source(_GetTransport):
        def request(self, method, url, *, headers, body=None):
            if DOUYIN_USER_PROFILE_PATH in url:
                source_calls.append("profile")
                self.data = {
                    "user": {
                        "sec_uid": CANONICAL_ID,
                        "follower_count": 3000,
                        "signature": "主营：乡墅设计；角色：设计师；服务范围：湖南",
                    }
                }
            elif DOUYIN_USER_POSTS_PATH in url:
                source_calls.append("posts")
                self.data = {
                    "aweme_list": [
                        {
                            "aweme_id": video_id,
                            "desc": "湖南乡墅户型及建房预算",
                            "author": {"sec_uid": CANONICAL_ID},
                            "create_time": authored_at,
                            "statistics": {
                                "digg_count": (index + 1) * 10,
                                "comment_count": 0,
                                "collect_count": 0,
                                "share_count": 0,
                            },
                        }
                        for index, video_id in enumerate(ids)
                    ]
                }
            elif "xingtu" in url:
                source_calls.append("optional-enhancement")
                self.data = {}
            elif DOUYIN_GENERAL_SEARCH_PATH in url and coarse:
                search_calls.append(url)
                if len(search_calls) == 1 and mode in {"coarse_retry_limit", "coarse_stage_limit"}:
                    raise ViralSourceHttpStatusError(429)
                if mode == "coarse_uncertain":
                    raise RuntimeError("模拟粗筛请求出网后 Worker 中断")
                peers = [
                    _search_card(str(850_001 + index), account=account)
                    for index, account in enumerate(_BENCHMARK_PEERS[:2])
                ]
                for card in peers:
                    post = card["data"]["aweme_info"]
                    post["create_time"] = authored_at
                    post["author"]["follower_count"] = 15_000
                self.data = {"business_data": peers}
            else:
                raise AssertionError("生产执行器没有许可进行其他采集调用")
            return super().request(method, url, headers=headers, body=body)

    def model_post(_transport, _url, *, headers, body):
        request = json.loads(body)["messages"][0]["content"]
        candidates = (
            json.loads(request[-1]["text"]).get("candidates")
            if request[-1]["type"] == "text"
            else None
        )
        if candidates is None:
            model_calls.append("format")
            if mode == "uncertain":
                raise RuntimeError("模拟回包前进程中断")
            if mode == "actor_revoked" and len(model_calls) == 1:
                actors.set_sub_scope(client, [])
            payload = {"format": "case_showcase"}
        else:
            model_calls.append("observations")
            frame = next(item for item in candidates if item["aspect"] == "scene")
            payload = {"confidence": "high", "conflict": False, "findings": [frame]}
        return json.dumps({"choices": [{"message": {"content": json.dumps(payload)}}]}).encode(), {}

    source = Source({})
    if coarse:
        screen = paired.screen_benchmark_candidates

        def record_shortlist(collection, **kwargs):
            shortlist = screen(collection, **kwargs)
            shortlists.append(shortlist)
            return shortlist

        monkeypatch.setattr(paired, "screen_benchmark_candidates", record_shortlist)

        def source_request(_transport, method, url, *, headers, body=None, metadata_only=False):
            return source.request(method, url, headers=headers, body=body)

        monkeypatch.setattr(UrllibViralHttpTransport, "request", source_request)
        monkeypatch.setattr(viral_tikhub, "_retry_backoff_delay", lambda *_: 0)
        if mode == "coarse_stage_limit":
            discover = paired.discover_benchmarks
            monkeypatch.setattr(
                paired,
                "discover_benchmarks",
                lambda conn, **kwargs: discover(
                    conn, config=BenchmarkConfig(search_request_limit=2), **kwargs
                ),
            )
    else:
        monkeypatch.setattr(
            basic_worker,
            "account_diagnosis_client_from_settings",
            lambda _: ViralSourceClient(api_key="fixture-only", transport=source),
        )
    monkeypatch.setattr(UrllibApilioChatTransport, "post", model_post)
    monkeypatch.setattr(generation_worker, "get_media_storage", lambda _: storage)
    monkeypatch.setattr(
        generation_worker, "reclaim_expired_content_objects_throttled", lambda _: None
    )
    monkeypatch.setattr(generation_worker, "dispatch_alert_digest_throttled", lambda: None)
    monkeypatch.setattr(generation_worker, "_recharge_sweep_due", lambda: False)
    monkeypatch.setattr(generation_worker, "_reconcile_due", lambda: False)
    monkeypatch.setattr(generation_worker, "sweep_replica_pipelines", lambda **_: None)
    if competing:
        acquire = basic_worker.acquire_task
        gate = Barrier(2, timeout=10)
        seen = Lock()

        def compete(conn, *, worker_id, **kwargs):
            with seen:
                first_attempt = worker_id not in contenders
                contenders.add(worker_id)
            if first_attempt:
                gate.wait()
            return acquire(conn, worker_id=worker_id, **kwargs)

        monkeypatch.setattr(basic_worker, "acquire_task", compete)
    reply = _submit(client, actors.sub_headers, f"resident-m2-{mode}")
    assert reply.status_code == 202
    task = reply.json()
    from app import account_diagnosis_resident as resident

    if mode in {"coarse_task_limit", "coarse_retry_limit"}:
        invoke = resident._external_receipt

        def last_request(conn, lease, work, sample, request, **kwargs):
            if sample == "coarse-search-v1":
                with psycopg.connect(route_state) as raw:
                    used = raw.execute(
                        "SELECT count(*) FROM account_diagnosis_job_calls WHERE task_id=%s",
                        (task["taskId"],),
                    ).fetchone()[0]
                monkeypatch.setattr(diagnosis_job, "_MAX_EXTERNAL_OPERATIONS", used + 1)
            return invoke(conn, lease, work, sample, request, **kwargs)

        monkeypatch.setattr(resident, "_external_receipt", last_request)
    monkeypatch.delenv("VIDEO_REPLICA_ACCOUNT_DIAGNOSIS_V2_ENABLED")
    assert _submit(client, actors.sub_headers, "new-admission").status_code == 503
    if mode == "budget":
        monkeypatch.setattr(diagnosis_job, "_MAX_EXTERNAL_OPERATIONS", 3)
    if mode in {"resume", "receipt_revoked"}:
        receipt = resident._external_receipt

        def interrupt_after_commit(*args, **kwargs):
            receipt(*args, **kwargs)
            raise RuntimeError("模拟模型成功收据提交后退出")

        with monkeypatch.context() as interrupted:
            interrupted.setattr(resident, "_external_receipt", interrupt_after_commit)
            assert (
                generation_worker.run_pg_worker_round(worker_id="resident-interrupted", max_tasks=1)
                == 1
            )
        assert model_calls == ["format"]
    elif mode in {"checkpoint_revoked", "checkpoint_resumed", "legacy_checkpoint"}:
        with monkeypatch.context() as interrupted:

            def interrupt_after_checkpoint(*args, **kwargs):
                raise RuntimeError("模拟自身阶段检查点提交后退出")

            interrupted.setattr(paired, "discover_benchmarks", interrupt_after_checkpoint)
            assert (
                generation_worker.run_pg_worker_round(worker_id="resident-interrupted", max_tasks=1)
                == 1
            )
        with psycopg.connect(route_state) as raw:
            assert raw.execute(
                "SELECT status FROM account_diagnosis_job_phases WHERE task_id=%s AND position=1",
                (task["taskId"],),
            ).fetchone() == ("succeeded",)
            if mode == "legacy_checkpoint":
                raw.execute(
                    "UPDATE account_diagnosis_job_phases SET checkpoint="
                    "checkpoint #- '{ownAnalysisRecovery,media_versions}' "
                    "WHERE task_id=%s AND position=1",
                    (task["taskId"],),
                )
    elif mode in {"uncertain", "coarse_uncertain"}:
        assert (
            generation_worker.run_pg_worker_round(worker_id="resident-interrupted", max_tasks=1)
            == 1
        )
        if mode == "uncertain":
            assert model_calls == ["format"]
        else:
            assert len(search_calls) == 1
    if mode in {"receipt_revoked", "checkpoint_revoked"}:
        hide_media()
    if mode in {
        "resume",
        "uncertain",
        "receipt_revoked",
        "checkpoint_revoked",
        "checkpoint_resumed",
        "legacy_checkpoint",
        "coarse_uncertain",
    }:
        with psycopg.connect(route_state) as raw:
            raw.execute(
                "UPDATE account_diagnosis_jobs SET lease_until=now()-interval '1 second' "
                "WHERE id=%s",
                (task["taskId"],),
            )
        if mode in {"uncertain", "coarse_uncertain"}:
            monkeypatch.setattr(generation_worker, "_reconcile_due", lambda: True)

    def terminal():
        with psycopg.connect(route_state) as raw:
            state = raw.execute(
                "SELECT status FROM account_diagnosis_jobs WHERE id=%s", (task["taskId"],)
            ).fetchone()
            return state[0] in {"PARTIAL", "FAILED", "SUCCEEDED"}

    def run_worker():
        until = monotonic() + 60
        generation_worker.run_forever_pg(
            worker_id="resident",
            idle_seconds=0.02,
            concurrency=2 if competing else 1,
            stop_requested=lambda: terminal() or monotonic() >= until,
        )

    if mode in {"hide_first", "publish_first", "version_changed"}:
        verify = paired.PairedDiagnosis._verify_own
        with ThreadPoolExecutor(max_workers=2) as workers:
            hidden = []
            changed = Event()
            commit_visibility = Event()

            if mode == "hide_first":
                write = admin_runtime_routes.write_with_idempotency

                def hold_admin_write(request, response, actor, payload, business, **kwargs):
                    def pause(raw, request_id):
                        result = business(raw, request_id)
                        changed.set()
                        assert commit_visibility.wait(12)
                        return result

                    return write(request, response, actor, payload, pause, **kwargs)

                monkeypatch.setattr(
                    admin_runtime_routes, "write_with_idempotency", hold_admin_write
                )

            def verify_with_visibility(stage, conn, *args):
                phase = conn.execute(
                    "SELECT status FROM account_diagnosis_job_phases "
                    "WHERE task_id=%s AND position=1",
                    (task["taskId"],),
                ).fetchone()
                if phase is None or phase[0] != "succeeded":
                    return verify(stage, conn, *args)
                if mode == "hide_first":
                    evidence = args[0]
                    rows = evidence.report.evidence if hasattr(evidence, "report") else evidence
                    victim = next(row.canonicalVideoId for row in rows if row.source == "media")
                    writer = workers.submit(hide_media, [victim])
                    assert changed.wait(8)

                    def release_on_wait():
                        if _waiting_for_visibility(route_state, "ShareLock"):
                            commit_visibility.set()

                    observer = workers.submit(release_on_wait)
                    try:
                        return verify(stage, conn, *args)
                    finally:
                        commit_visibility.set()
                        writer.result(timeout=12)
                        observer.result(timeout=8)
                if mode == "version_changed":
                    for video_id in ids:
                        original = preparation.cached(
                            platform="douyin", video_id=video_id, kind="video"
                        )
                        storage.delete_object(original.key)
                        new, hit = preparation.fetch(
                            platform="douyin",
                            video_id=video_id,
                            kind="video",
                            prepare=local_original,
                        )
                        assert not hit and new.uri != original.uri and new.sha256 == original.sha256
                verify(stage, conn, *args)
                if mode == "publish_first":
                    hidden.append(workers.submit(hide_media))
                    assert _waiting_for_visibility(route_state, "ExclusiveLock")

            monkeypatch.setattr(paired.PairedDiagnosis, "_verify_own", verify_with_visibility)
            run_worker()
            for done in hidden:
                done.result(timeout=10)
    else:
        run_worker()
    assert terminal()
    if competing:
        assert contenders == {"resident-0", "resident-1"}
    path = f"{V2}/reports/{task['reportId']}"
    response = client.get(path, headers=actors.sub_headers)
    if mode == "actor_revoked":
        assert response.status_code in (403, 404)
        actors.set_sub_scope(client, ["account_diagnosis"])
        response = client.get(path, headers=actors.sub_headers)
    assert response.status_code == 200
    doc = response.json()
    assert doc["reportId"] == task["reportId"]
    assert client.get(path, headers=actors.outsider_headers).status_code == 404
    with psycopg.connect(route_state) as raw:
        receipts = raw.execute(
            "SELECT sample_key,status FROM account_diagnosis_job_calls WHERE task_id=%s",
            (task["taskId"],),
        ).fetchall()
        state = raw.execute(
            "SELECT status,error_code,attempts FROM account_diagnosis_jobs WHERE id=%s",
            (task["taskId"],),
        ).fetchone()
    effects = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert effects.wallet == (100, 0) and [row[0] for row in effects.ledger] == [
        "RESERVE",
        "RELEASE",
    ]
    assert source_calls == ["profile", "posts", "optional-enhancement"]
    assert state[0] == "PARTIAL"
    public = next(row for row in doc["report"]["evidence"] if row["source"] == "public")
    assert (
        client.get(
            f"{path}/evidence/{public['evidenceId']}?snapshotVersion={doc['snapshotVersion']}",
            headers=actors.sub_headers,
        ).status_code
        == 200
    )
    if mode in {"budget", "uncertain", "coarse_uncertain"}:
        assert doc["snapshotVersion"] == 1
        assert state[1] == (
            "ACCOUNT_DIAGNOSIS_BUDGET_EXHAUSTED"
            if mode == "budget"
            else "ACCOUNT_DIAGNOSIS_EXTERNAL_UNCERTAIN"
        )
        if mode == "coarse_uncertain":
            assert len(search_calls) == 1 and ("coarse-search-v1", "uncertain") in receipts
    elif mode in {"unauthorized", "unconfigured"}:
        assert not model_calls and doc["report"]["coverage"]["ownAnalyzed"] == 0
        assert not any(row["source"] == "media" for row in doc["report"]["evidence"])
    elif mode in {
        "hide_first",
        "receipt_revoked",
        "checkpoint_revoked",
        "legacy_checkpoint",
        "actor_revoked",
        "version_changed",
    }:
        assert not any(row["source"] == "media" for row in doc["report"]["evidence"])
        if mode != "receipt_revoked":
            assert doc["snapshotVersion"] == 1
        if mode in {"receipt_revoked", "actor_revoked"}:
            assert model_calls == ["format"]
        if mode == "actor_revoked":
            assert all(
                status != "succeeded" for key, status in receipts if key.startswith("format:")
            )
    else:
        assert doc["snapshotVersion"] == 2
        if mode in {"serial", "resume", "checkpoint_resumed"}:
            assert doc["actionPlan"] is not None
            assert (doc["actionPlan"]["reportId"], doc["actionPlan"]["snapshotVersion"]) == (
                task["reportId"],
                2,
            )
        assert state[2] == (2 if mode in {"resume", "checkpoint_resumed"} else 1)
        report = doc["report"]
        evaluation = report["modules"]["contentEvaluation"]["data"]
        assert evaluation and all(row["score"] is None for row in evaluation)
        media_rows = [row for row in report["evidence"] if row["source"] == "media"]
        assert media_rows and all(
            row["canonicalAccountId"] == CANONICAL_ID and row["canonicalVideoId"] in ids
            for row in media_rows
        )
        evidence_path = f"{path}/evidence/{media_rows[0]['evidenceId']}?snapshotVersion=2"
        assert client.get(evidence_path, headers=actors.sub_headers).status_code == 200
        assert client.get(evidence_path, headers=actors.outsider_headers).status_code == 404
        assert model_calls.count("format") == len(ids)
        assert model_calls.count("observations") == report["coverage"]["ownAnalyzed"] >= 2
        assert all(status == "succeeded" for _, status in receipts)
        assert len(receipts) == len(model_calls) + len(source_calls) + len(search_calls)
        if coarse:
            assert 0 < len(search_calls) <= 6
            if mode != "coarse":
                assert len(search_calls) == (2 if mode == "coarse_stage_limit" else 1)
            with psycopg.connect(route_state) as raw:
                metered = raw.execute(
                    "SELECT count(*) FROM billing_attempts a JOIN billing_operations b "
                    "ON a.operation_id=b.id WHERE "
                    "b.api_metadata::jsonb->>'diagnosis_operation_key'="
                    "(SELECT operation_key FROM account_diagnosis_job_calls "
                    "WHERE task_id=%s AND sample_key='coarse-search-v1')",
                    (task["taskId"],),
                ).fetchone()[0]
                assert metered == len(search_calls)
                if mode != "coarse":
                    result = raw.execute(
                        "SELECT result_json FROM account_diagnosis_job_calls "
                        "WHERE task_id=%s AND sample_key='coarse-search-v1'",
                        (task["taskId"],),
                    ).fetchone()[0]["collection"]
                    if mode != "coarse_stage_limit":
                        assert result["search_reason"] == "search_budget_exhausted"
                    assert any(
                        row["reason"] == "search_budget_exhausted"
                        for row in result["search_attempts"]
                    )
                    assert (
                        sum(len(row["physical_attempts"]) for row in result["search_attempts"])
                        == metered
                    )
            [shortlist] = shortlists
            if mode == "coarse_retry_limit":
                assert not shortlist.accounts
            else:
                assert {
                    (account.canonical_account_id, account.size_band)
                    for account in shortlist.accounts
                } == {(account, "growth") for account in _BENCHMARK_PEERS[:2]}
            assert report["coverage"]["benchmarkFound"] == 0  # 粗筛没有同行形式或媒体证明。
            assert ("coarse-search-v1", "succeeded") in receipts
    media = sum(row["source"] == "media" for row in doc["report"]["evidence"])
    print(
        f"{mode}: snapshot={doc['snapshotVersion']} media={media} "
        f"search_transport={len(search_calls)} model_transport={len(model_calls)} "
        f"receipts={len(receipts)} lease_claims={state[2]} wallet={effects.wallet}"
    )


def _prepare_fixture(
    mode, storage, videos, monkeypatch, *, with_subtitle=False, target_fields=None
):
    collected = datetime.now(UTC)
    published = collected - timedelta(days=7)
    if mode == "complete":
        published = published.replace(microsecond=0)
    counts = (0, 10, 20, 30, 40, None) if mode == "public" else (10, 20, 30, 40, 50, 60)

    class AccountCapture(_FakeClient):
        def douyin_user_profile(self, *, sec_user_id):
            signature = "主营：乡墅设计；角色：设计师；服务范围：湖南"
            if target_fields is not None:
                transport = _GetTransport(
                    {"user": {"sec_uid": sec_user_id, "signature": signature, **target_fields}}
                )
                return ViralSourceClient(
                    api_key="fixture-only", transport=transport
                ).douyin_user_profile(sec_user_id=sec_user_id)
            return replace(
                super().douyin_user_profile(sec_user_id=sec_user_id),
                signature=signature,
            )

        def douyin_user_posts(self, **_):
            rows = [
                DouyinUserPost(
                    f"own-{i}",
                    "湖南乡墅户型及预算",
                    int(published.timestamp()),
                    count if count is not None else 0,
                    0,
                    0,
                    0,
                    100 * i * i if mode == "complete" or mode != "public" and i < 6 else None,
                    6000,
                )
                for i, count in enumerate(counts, 1)
            ]
            return DouyinUserPostPage([*rows, rows[0]], None, False)

    monkeypatch.setattr(
        "app.account_diagnosis_basic_worker.account_diagnosis_client_from_settings",
        lambda _: AccountCapture(),
    )
    cards = [
        _search_card(str(200 + i), account=_BENCHMARK_PEERS[i % 2], likes=10 * i)
        for i in range(1, 6)
    ]
    for card in cards:
        card["data"]["aweme_info"]["create_time"] = int(published.timestamp())
    transport = _GetTransport({"business_data": cards})
    monkeypatch.setenv("ACCOUNT_DIAGNOSIS_DISABLED", "0")
    monkeypatch.setattr(
        "app.account_diagnosis_benchmark.account_diagnosis_client_from_settings",
        lambda _: ViralSourceClient(api_key="fixture-only", transport=transport),
    )
    asset = videos["silent"]
    stored = storage.put_object("pairing/synthetic.mp4", asset, content_type="video/mp4")
    media_hash = hashlib.sha256(asset).hexdigest()
    routes = {}

    def observe(request):
        for evidence in request.evidence:
            routes[evidence.work_id] = request.route
        if any(
            row.work_id.canonical_video_id in {"202", "203", "204", "205"}
            for row in request.evidence
        ):
            return {"confidence": "low", "conflict": False, "findings": []}
        result = _model(request)
        if with_subtitle and (
            subtitle := next((row for row in request.candidates if row.aspect == "text_hook"), None)
        ):
            result["findings"] = [*result["findings"], subtitle.model_dump(exclude={"kind"})]
        return result

    def collect(scope, actor_id, as_of):
        assert actor_id != scope.owner_id

        def grant(work_id, identifier, fields, *, media=False, time_ms=100):
            evidence = DiagnosisEvidence(
                evidenceId=identifier,
                platform="douyin",
                canonicalAccountId=work_id.canonical_account_id,
                canonicalVideoId=work_id.canonical_video_id,
                capturedAt=as_of,
                source="media" if media else "public",
                coveredFields=fields,
                timeMs=time_ms if media else None,
            )
            return DiagnosisEvidenceGrant(
                scope.report_id,
                scope.task_id,
                scope.owner_id,
                scope.target_account_id,
                evidence,
            )

        own = [WorkId("douyin", scope.target_account_id, f"own-{i}") for i in range(1, 7)]
        peers = [WorkId("douyin", _BENCHMARK_PEERS[i % 2], str(200 + i)) for i in range(1, 6)]
        if mode == "complete":
            peers = [
                WorkId("douyin", f"synthetic_peer_account_{i % 5}", str(9000000000000000000 + i))
                for i in range(6)
            ]
        media = {
            key: AuthorizedMedia(scope, key, stored.uri, media_hash, as_of, "video")
            for key in [*own, *peers]
        }
        if with_subtitle:
            data = videos["talking"]
            subtitled = storage.put_object("pairing/subtitle.mp4", data, content_type="video/mp4")
            key = own[4]
            media[key] = replace(
                media[key], storage_uri=subtitled.uri, sha256=hashlib.sha256(data).hexdigest()
            )
        profiles = {
            key: ProfileWork(
                key.canonical_video_id,
                published,
                (
                    WorkObservation(
                        "visual",
                        f"format-{key.canonical_video_id}",
                        format=WorkFormat.CASE_SHOWCASE,
                    ),
                ),
            )
            for key in [*own, *peers]
        }
        format_grants = [
            grant(key, f"format-{key.canonical_video_id}", ("format",), media=True) for key in own
        ]
        format_frames = {}
        for key in peers:
            source = analyze_work(
                key, scope=scope, media=media[key], storage=storage, visual_only=True
            )
            frame = next(
                row
                for row in source.evidence
                if row.kind == "frame" and "middle" in row.covered_fields
            )
            ref = f"format-{key.canonical_video_id}"
            format_frames[ref] = replace(frame, authorized_actor_id=actor_id)
            format_grants.append(grant(key, ref, ("format",), media=True, time_ms=frame.time_ms))
        segments = ()
        if mode == "play":
            real = WorkFormat.REAL_PERSON_TALKING
            site = WorkFormat.CONSTRUCTION_FOOTAGE
            for key in own:
                voice_ref = f"voice-{key.canonical_video_id}"
                format_grants.append(grant(key, voice_ref, ("format",), media=True))
                profiles[key] = ProfileWork(
                    key.canonical_video_id,
                    published,
                    (
                        WorkObservation("media_provenance", voice_ref, format=real),
                        WorkObservation(
                            "media_provenance", f"format-{key.canonical_video_id}", format=site
                        ),
                    ),
                )
            key = own[0]
            format_grants.append(grant(key, "shared-own-1", ("format",), media=True))
            profiles[key] = ProfileWork(
                key.canonical_video_id,
                published,
                (
                    WorkObservation(
                        "media_provenance", "shared-own-1", format=real, segment_id="clip-a"
                    ),
                    WorkObservation(
                        "media_provenance", "voice-own-1", format=real, segment_id="clip-a"
                    ),
                    WorkObservation(
                        "media_provenance", "shared-own-1", format=site, segment_id="clip-b"
                    ),
                    WorkObservation(
                        "media_provenance", "shared-own-1", format=WorkFormat.DIGITAL_HUMAN_TALKING
                    ),
                ),
            )
            segments = (
                CollectedSegment("own-1", "clip-a", 0, 400),
                CollectedSegment("own-1", "clip-b", 50, 700),
            )
        works = []
        for i, (key, count) in enumerate(zip(own, counts, strict=True), 1):
            has_play = mode == "complete" or mode != "public" and i < 6
            ref = f"observed-{key.canonical_video_id}"
            row = RelativeWork(
                key,
                published,
                None,
                follower_count=50_000,
                digg_count=count,
                comment_count=0,
                collect_count=0,
                share_count=0,
                play_count=100 * i * i if has_play else None,
                play_definition="fixture_plays_v1" if has_play else None,
                play_evidence_ref=ref if has_play else None,
            )
            fields = ["comments", "favorites", "shares"]
            if count is not None:
                fields.append("likes")
            if has_play:
                fields += ["plays", "playDefinition"]
            works.append(paired.CapturedPerformance(row, grant(key, ref, tuple(fields))))
        works.append(works[0])
        if mode == "play":
            works.extend(
                [
                    paired.CapturedPerformance(
                        replace(works[5].work, play_count=360),
                        grant(
                            own[5],
                            "split-count",
                            ("likes", "comments", "favorites", "shares", "plays"),
                        ),
                    ),
                    paired.CapturedPerformance(
                        replace(works[5].work, play_definition="fixture_plays_v1"),
                        grant(
                            own[5],
                            "split-definition",
                            ("likes", "comments", "favorites", "shares", "playDefinition"),
                        ),
                    ),
                ]
            )
        return paired.PairingInputs(
            works=tuple(works),
            grants=tuple(format_grants),
            profiles=profiles,
            segments=segments,
            media=media,
            model=observe,
            format_frames=format_frames,
        )

    return paired.PairedDiagnosis(storage, collect, external_search_allowed=True), transport, routes


@pytest.mark.parametrize("mode", ("play", "public"))
def test_paired_worker_publishes_actual_stages_and_releases_credits(
    client,
    route_state,
    diagnosis_principals,
    monkeypatch,
    storage,
    videos,
    mode,
):
    actors = diagnosis_principals
    actors.set_sub_scope(client, ["account_diagnosis"])
    analysis, transport, routes = _prepare_fixture(
        mode, storage, videos, monkeypatch, with_subtitle=mode == "public"
    )
    compare = paired.compare_benchmark_works
    checked = []

    def compare_with_frames(discovery, *, verified_formats, trusted_media, media_scope):
        assert discovery.collection.scope.owner_id == actors.sub_id
        assert media_scope.owner_id == actors.wallet_owner_id
        result = compare(
            discovery,
            verified_formats=verified_formats,
            trusted_media=trusted_media,
            media_scope=media_scope,
        )
        checked.append((len(discovery.shortlist.candidates), len(trusted_media), result.coverage))
        return result

    monkeypatch.setattr(paired, "compare_benchmark_works", compare_with_frames)
    response = _submit(client, actors.sub_headers, f"paired-{mode}")
    assert response.status_code == 202, response.text
    submitted = response.json()
    report_path = f"{V2}/reports/{submitted['reportId']}"
    assert diagnosis_effects(route_state, actors.wallet_owner_id).wallet == (92, 8)
    assert (
        run_pg_worker_once(
            worker_id="m2-pair",
            storage=storage,
            max_tasks=1,
            diagnosis_analysis=analysis,
        )
        == 1
    )
    task = client.get(f"{V2}/tasks/{submitted['taskId']}", headers=actors.sub_headers).json()
    assert (task["reportId"], task["status"], task["billedCredits"]) == (
        submitted["reportId"],
        "PARTIAL",
        0,
    )
    progress = {row["name"]: (row["processed"], row["target"]) for row in task["stages"]}
    assert len(checked) == 1, checked
    assert checked[0][:2] == (5, 5), checked
    assert checked[0][2].comparable_works == 5, checked
    assert progress["snapshot"] == (6, 6)
    assert progress["own_analysis"] == (4, 6)
    assert progress["benchmark"] == (2, 5)
    assert progress["reference_analysis"] == (1, 6)
    response = client.get(report_path, headers=actors.sub_headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    report = payload["report"]
    assert payload["snapshotVersion"] == 2
    assert report["completeness"] == "partial" and report["missingReasons"]
    assert report["legacyScore"]["sample_size"] == 6
    assert report["coverage"] == {
        "ownTarget": 6,
        "ownAnalyzed": 4,
        "benchmarkTarget": 5,
        "benchmarkFound": 2,
        "referenceTarget": 6,
        "referenceAnalyzed": 1,
    }
    own = report["modules"]["ownComparison"]["data"]
    selection = own["selection"]
    assert selection["ruleVersion"] == RULE_VERSION
    assert selection["basis"] == (
        "public_interactions" if mode == "public" else "interactions_per_play"
    )
    assert selection["sampleSize"] == 5
    assert selection["limitation"] == "insufficient_comparable_works"
    assert len(set(selection["selectedHigh"] + selection["selectedLow"])) == 4
    assert selection["selectedHigh"] == (
        ["own-5", "own-4"] if mode == "public" else ["own-1", "own-2"]
    )
    assert selection["selectedLow"] == (
        ["own-1", "own-2"] if mode == "public" else ["own-5", "own-4"]
    )
    assert {row["canonicalVideoId"] for row in own["high"] + own["low"]} == set(
        selection["selectedHigh"] + selection["selectedLow"]
    )
    evaluation = report["modules"]["contentEvaluation"]
    assert report["contentRubricVersion"] == RUBRIC_VERSION
    assert evaluation["status"] == "partial"
    ratings = {row["dimension"]: row for row in evaluation["data"]}
    assert all(row["score"] is None and row["sampleSize"] == 4 for row in ratings.values())
    assert ratings["editing"]["status"] == "unknown" and ratings["editing"]["evidenceRefs"] == []
    assert ratings["title"]["status"] == ratings["topic"]["status"] == "qualitative"
    assert set(ratings["title"]["evidenceRefs"]) == {
        f"snapshot-work-{key[-1]}" for key in selection["selectedHigh"] + selection["selectedLow"]
    }
    if mode == "public":
        assert ratings["subtitle"]["status"] == "qualitative"
        (ref,) = ratings["subtitle"]["evidenceRefs"]
        endpoint = f"{report_path}/evidence/{ref}?snapshotVersion=2"
        saved = client.get(endpoint, headers=actors.sub_headers).json()["evidence"]
        assert saved["canonicalVideoId"] == "own-5" and saved["coveredFields"] == ["subtitle"]
        assert client.get(endpoint, headers=actors.outsider_headers).status_code == 404
    else:
        assert ratings["subtitle"]["status"] == "unknown"
    if mode == "play":
        assert selection["playDefinition"] == "fixture_plays_v1"
        assert own["high"][0]["metrics"]["plays"]["value"] == 100
        assert set(selection["evidenceRefs"]) == {f"observed-own-{i}" for i in range(1, 6)}
        own_id = WorkId("douyin", CANONICAL_ID, "own-1")
        assert routes[own_id] == "mixed"
        conflict = next(
            finding for finding in report["findings"] if "无法唯一定位" in finding["text"]
        )
        assert set(conflict["evidenceRefs"]) == {"voice-own-1", "shared-own-1"}
        assert all(
            row["canonicalVideoId"] == "own-1"
            for row in report["evidence"]
            if row["evidenceId"] in conflict["evidenceRefs"]
        )
    else:
        assert own["low"][0]["metrics"]["likes"]["value"] == 0
        assert own["low"][0]["metrics"]["plays"]["status"] == "unknown"
        assert "OWN_INTERACTION_OBSERVATION_UNAVAILABLE" in report["missingReasons"]
    (reference,) = report["modules"]["referenceWorks"]["data"]
    assert reference["canonicalVideoId"] == "201"
    assert reference["performance"]["sampleSize"] == 5
    assert reference["performance"]["median"] == pytest.approx(0.3)
    assert reference["metrics"]["relativeIndex"]["value"] == pytest.approx(1 / 3)
    reference_refs = set(report["modules"]["referenceWorks"]["evidenceRefs"])
    assert {
        row["canonicalVideoId"] for row in report["evidence"] if row["evidenceId"] in reference_refs
    } == {"201", "202", "203", "204", "205"}
    assert transport.requests
    assert client.get(report_path, headers=actors.outsider_headers).status_code == 404
    evidence = next(row for row in report["evidence"] if row["timeMs"] is not None)
    evidence_path = f"{report_path}/evidence/{evidence['evidenceId']}"
    assert (
        client.get(f"{evidence_path}?snapshotVersion=1", headers=actors.sub_headers).status_code
        == 404
    )
    assert (
        client.get(f"{evidence_path}?snapshotVersion=2", headers=actors.sub_headers).json()[
            "evidence"
        ]
        == evidence
    )
    effects = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert effects.wallet == (100, 0)
    assert [row[0] for row in effects.ledger] == ["RESERVE", "RELEASE"]
    assert [row[2] for row in effects.snapshots] == [1, 2]
    assert (
        _submit(client, actors.sub_headers, f"paired-{mode}").json()["taskId"]
        == submitted["taskId"]
    )
    assert diagnosis_effects(route_state, actors.wallet_owner_id) == effects
    print(
        f"{mode}: HTTP final v2; own 4/6; peer 2/5; reference 1/6; wallet (100,0); RESERVE/RELEASE"
    )


@pytest.mark.parametrize(
    ("target_fields", "expected_count", "band", "interruption"),
    [
        ({"follower_count": "5000"}, 5000, "partner", None),
        ({"follower_count": 3000}, 3000, "growth", "profile"),
        ({"follower_count": 0}, 0, "unknown", None),
        ({}, None, "unknown", None),
        ({"follower_count": "1.5万"}, None, "unknown", None),
        (
            {"sec_uid": None, "unique_id": "alternate_display_handle", "follower_count": 3000},
            None,
            "unknown",
            None,
        ),
        ({"follower_count": 3000}, None, "unknown", "old-profile"),
        ({"follower_count": 3000}, 3000, "growth", "snapshot"),
        ({"follower_count": 3000}, None, "unknown", "old-snapshot"),
    ],
    ids=(
        "partner-upper",
        "growth-lower",
        "actual-zero",
        "missing",
        "display-only",
        "requested-id-fallback",
        "old-profile-checkpoint",
        "bound-snapshot",
        "old-snapshot",
    ),
)
def test_paired_uses_only_same_capture_target_followers(
    client,
    route_state,
    diagnosis_principals,
    monkeypatch,
    storage,
    videos,
    target_fields,
    expected_count,
    band,
    interruption,
):
    actors = diagnosis_principals
    actors.set_sub_scope(client, ["account_diagnosis"])
    analysis, transport, _ = _prepare_fixture(
        "play", storage, videos, monkeypatch, target_fields=target_fields
    )
    discover = paired.discover_benchmarks
    calls = []

    def observe(*args, **kwargs):
        result = discover(*args, **kwargs)
        calls.append((kwargs.get("target_follower_count"), kwargs["scope"], kwargs["now"], result))
        return result

    monkeypatch.setattr(paired, "discover_benchmarks", observe)
    response = _submit(client, actors.sub_headers, "m2-target-follower-capture")
    assert response.status_code == 202
    task = response.json()

    def run(executor=analysis):
        return run_pg_worker_once(
            worker_id="target-follower-capture",
            storage=storage,
            max_tasks=1,
            diagnosis_analysis=executor,
        )

    if interruption:

        def interrupt(*args, **kwargs):
            raise RuntimeError("资料提交后中断")

        if interruption.endswith("profile"):
            with monkeypatch.context() as fault:
                fault.setattr(basic_worker, "_collect_basic_snapshot", interrupt)
                assert run() == 1
        else:
            assert run(interrupt) == 1
        assert not calls
        with psycopg.connect(route_state) as pg:
            if interruption.startswith("old-"):
                pg.execute(
                    "UPDATE account_diagnosis_job_phases SET checkpoint="
                    "jsonb_set(checkpoint,'{observedFollowerCount}','3000'::jsonb) "
                    "WHERE task_id=%s AND position=0",
                    (task["taskId"],),
                )
            pg.execute(
                "UPDATE account_diagnosis_jobs SET lease_until=now()-interval '1 second' "
                "WHERE id=%s",
                (task["taskId"],),
            )

        def reject_reload(*args, **kwargs):
            raise AssertionError("已提交资料回执应在换租后复用")

        monkeypatch.setattr(basic_worker, "_load_profile", reject_reload)
    assert run() == 1
    [(count, scope, captured_at, result)] = calls
    assert count == expected_count
    with psycopg.connect(route_state) as pg:
        receipt = pg.execute(
            "SELECT result_json FROM account_diagnosis_job_calls "
            "WHERE task_id=%s AND sample_key='profile'",
            (task["taskId"],),
        ).fetchone()[0]
        checkpoint = pg.execute(
            "SELECT checkpoint FROM account_diagnosis_job_phases WHERE task_id=%s AND position=0",
            (task["taskId"],),
        ).fetchone()[0]
    assert "observed_follower_count" not in receipt
    assert receipt["sec_user_id"] == CANONICAL_ID
    stored_count = 3000 if interruption == "old-snapshot" else expected_count
    assert checkpoint["snapshot"]["observed_follower_count"] == stored_count
    if interruption and interruption.startswith("old-"):
        assert checkpoint["observedFollowerCount"] == 3000
    elif expected_count is not None:
        assert checkpoint["observedFollowerCount"] == {
            "canonicalAccountId": CANONICAL_ID,
            "count": expected_count,
        }
    else:
        assert "observedFollowerCount" not in checkpoint
    assert (scope.owner_id, scope.target_account_id, scope.report_id) == (
        actors.sub_id,
        CANONICAL_ID,
        task["reportId"],
    )
    assert result.collection.scope == scope
    assert {item.size_band for item in result.shortlist.accounts} == {band}
    assert result.collection.search_status == "available" and transport.requests
    path = f"{V2}/reports/{task['reportId']}"
    report = client.get(path, headers=actors.sub_headers).json()["report"]
    assert datetime.fromisoformat(report["account"]["collectedAt"]) == captured_at
    assert report["legacyScore"]["metrics"]["followers"] == receipt["follower_count"]
    assert report["coverage"]["benchmarkFound"] == len(result.shortlist.accounts) == 2
    assert client.get(path, headers=actors.outsider_headers).status_code == 404
    effects = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert effects.wallet == (100, 0)
    assert [row[0] for row in effects.ledger] == ["RESERVE", "RELEASE"]


def _independent_png(source, output, *, index, actual_seconds):
    args = [
        resolve_media_binary("ffmpeg"),
        "-nostdin",
        "-v",
        "info",
        "-xerror",
        "-copyts",
        "-start_at_zero",
        *video_input(source),
        "-threads",
        "2",
        "-i",
        str(source),
        "-map",
        "0:v:0",
        "-an",
        "-sn",
        "-filter_threads",
        "1",
        "-vf",
        f"select='eq(n,{index})',scale='min(768,iw)':'min(768,ih)'"
        ":force_original_aspect_ratio=decrease,setsar=1,showinfo",
        "-frames:v",
        "1",
        "-fps_mode",
        "passthrough",
        "-pix_fmt",
        "rgb24",
        str(output),
    ]
    result = subprocess.run(args, capture_output=True, timeout=30, check=True)
    assert re.search(rb"\bpts_time:" + re.escape(actual_seconds.encode()) + rb"\s", result.stderr)
    print(next(line.decode() for line in result.stderr.splitlines() if b"pts_time:" in line))
    print(
        next(
            line.decode() for line in result.stderr.splitlines() if b"config in time_base:" in line
        )
    )
    return output.read_bytes()


@pytest.mark.parametrize(
    "change",
    (
        "same_source_1200",
        "same_source_redecode",
        "replacement_source",
        "outside_duration",
        "old_100s_replaced",
        "new_source_reproof",
        "other_frame",
        "other_work",
        "wrong_author",
        "wrong_actor",
        "wrong_task",
        "wrong_report",
        "wrong_png_bytes",
        "missing_receipt",
        "nearby_millisecond",
        "fractional_millisecond",
    ),
)
def test_paired_peer_format_requires_actual_supporting_frame(
    client, route_state, diagnosis_principals, monkeypatch, storage, videos, tmp_path, change
):
    actors = diagnosis_principals
    actors.set_sub_scope(client, ["account_diagnosis"])
    paired_analysis, _, _ = _prepare_fixture("public", storage, videos, monkeypatch)
    receipt_ref = "format-201"
    target_receipts = []
    actual_record = []
    positive = change in {"same_source_1200", "same_source_redecode", "new_source_reproof"}

    def receipt_from_video(receipt, source, *, index, seconds, declared_ms):
        data = _independent_png(
            source, source.with_suffix(".png"), index=index, actual_seconds=seconds
        )
        stored = storage.put_object(
            f"pairing/share-{source.stem}.png", data, content_type="image/png"
        )
        assert storage.get_object(stored.key) == data and data.startswith(b"\x89PNG\r\n\x1a\n")
        digest = hashlib.sha256(data).hexdigest()
        print(f"captured declared_ms={declared_ms} png_bytes={len(data)} sha256={digest}")
        return replace(
            receipt,
            evidence_id=f"fixture-frame-{source.stem}",
            asset_key=stored.key,
            time_ms=declared_ms,
            content_sha256=digest,
        )

    def put_original(asset, key, content):
        original = storage.put_object(key, content, content_type="video/mp4")
        return replace(asset, storage_uri=original.uri, sha256=hashlib.sha256(content).hexdigest())

    def collect(scope, actor_id, as_of):
        assert actor_id == actors.sub_id and scope.owner_id == actors.wallet_owner_id
        inputs = paired_analysis.collect(scope, actor_id, as_of)
        receipt = inputs.format_frames[receipt_ref]
        assert receipt.time_ms == 2700
        key = receipt.work_id
        media = dict(inputs.media)
        if change in {"replacement_source", "old_100s_replaced", "new_source_reproof"}:
            media[key] = put_original(
                media[key], "pairing/replacement-source.mp4", videos["talking"]
            )
            assert media[key].sha256 != receipt.original_sha256
            if change == "old_100s_replaced":
                previous = tmp_path / "long-original.mp4"
                _ffmpeg(
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=black:s=128x96:r=10:d=101",
                    "-c:v",
                    "mpeg4",
                    str(previous),
                )
                old_asset = put_original(
                    media[key], "pairing/long-original.mp4", previous.read_bytes()
                )
                receipt = receipt_from_video(
                    replace(
                        receipt,
                        original_uri=old_asset.storage_uri,
                        original_sha256=old_asset.sha256,
                    ),
                    previous,
                    index=1000,
                    seconds="100",
                    declared_ms=100_000,
                )
            elif change == "new_source_reproof":
                original = tmp_path / "replacement.mp4"
                original.write_bytes(videos["talking"])
                receipt = receipt_from_video(
                    replace(
                        receipt,
                        original_uri=media[key].storage_uri,
                        original_sha256=media[key].sha256,
                    ),
                    original,
                    index=12,
                    seconds="1.2",
                    declared_ms=1200,
                )
        elif change in {"same_source_1200", "nearby_millisecond", "fractional_millisecond"}:
            original = tmp_path / "silent.mp4"
            original.write_bytes(videos["silent"])
            actual_seconds = "1.2"
            if change == "fractional_millisecond":
                shifted = tmp_path / "shifted.mp4"
                _ffmpeg(
                    "-i",
                    str(original),
                    "-vf",
                    "settb=1/10000,setpts=PTS+4*gt(N\\,0)",
                    "-enc_time_base",
                    "1:10000",
                    "-video_track_timescale",
                    "10000",
                    "-fps_mode",
                    "passthrough",
                    "-c:v",
                    "mpeg4",
                    str(shifted),
                )
                media[key] = put_original(media[key], "pairing/shifted.mp4", shifted.read_bytes())
                receipt = replace(
                    receipt, original_uri=media[key].storage_uri, original_sha256=media[key].sha256
                )
                original = shifted
                actual_seconds = "1.2004"
            assert hashlib.sha256(original.read_bytes()).hexdigest() == receipt.original_sha256
            receipt = receipt_from_video(
                receipt,
                original,
                index=12,
                seconds=actual_seconds,
                declared_ms=1201 if change == "nearby_millisecond" else 1200,
            )
        elif change == "outside_duration":
            receipt = replace(receipt, time_ms=100_000)
        elif change == "other_frame":
            source = analyze_work(
                key, scope=receipt.scope, media=media[key], storage=storage, visual_only=True
            )
            opening = next(row for row in source.evidence if "opening" in row.covered_fields)
            assert opening.content_sha256 != receipt.content_sha256
            receipt = replace(receipt, content_sha256=opening.content_sha256)
        elif change == "other_work":
            receipt = replace(receipt, work_id=replace(key, canonical_video_id="204"))
        elif change == "wrong_author":
            receipt = replace(
                receipt, work_id=replace(key, canonical_account_id=_BENCHMARK_PEERS[0])
            )
        elif change == "wrong_actor":
            receipt = replace(receipt, authorized_actor_id=actors.wallet_owner_id)
        elif change == "wrong_task":
            receipt = replace(receipt, scope=replace(scope, task_id="other-task"))
        elif change == "wrong_report":
            receipt = replace(receipt, scope=replace(scope, report_id="other-report"))
        elif change == "wrong_png_bytes":
            data = storage.get_object(receipt.asset_key)
            corrupted = data[:-1] + bytes([data[-1] ^ 1])
            storage.put_object(receipt.asset_key, corrupted, content_type="image/png")
            assert storage.get_object(receipt.asset_key) == corrupted
            print(f"receipt_key_png_sha256={hashlib.sha256(corrupted).hexdigest()}")
        elif change == "same_source_redecode":
            frame = storage.get_object(receipt.asset_key)
            assert hashlib.sha256(frame).hexdigest() == receipt.content_sha256
            saved = storage.put_object(
                "pairing/earlier-form-frame.png", frame, content_type="image/png"
            )
            receipt = replace(receipt, asset_key=saved.key, evidence_id="fixture-earlier-frame")
        grants = tuple(
            replace(grant, evidence=grant.evidence.model_copy(update={"timeMs": receipt.time_ms}))
            if grant.evidence.evidenceId == receipt_ref
            else grant
            for grant in inputs.grants
        )
        receipts = {**inputs.format_frames, receipt_ref: receipt}
        if change == "missing_receipt":
            del receipts[receipt_ref]
        target_receipts.append(receipt)
        print(f"authorized_original={media[key].sha256} receipt_original={receipt.original_sha256}")
        return replace(inputs, grants=grants, media=media, format_frames=receipts)

    observed = []
    compare = paired.compare_benchmark_works

    def trace(discovery, *, verified_formats, trusted_media, media_scope):
        comparison = compare(
            discovery,
            verified_formats=verified_formats,
            trusted_media=trusted_media,
            media_scope=media_scope,
        )
        receipt = target_receipts[0]
        selected = next((key for key in verified_formats if key.canonical_video_id == "201"), None)
        baselines = [
            (cohort.baseline.work_count, cohort.baseline.median, cohort.baseline.unavailable_reason)
            for cohort in comparison.cohorts
        ]
        issues = [issue.reason for issue in comparison.issues]
        print(f"{change}: baselines={baselines} issues={issues}")
        assert (selected is not None) == positive
        if selected is not None:
            _, decoded = trusted_media[selected]
            record = next(
                row
                for row in decoded.evidence
                if row.evidence_id == verified_formats[selected].media_evidence_ref
            )
            assert (
                record.time_ms
                == receipt.time_ms
                == (2700 if change == "same_source_redecode" else 1200)
            )
            assert (
                record.asset_key != receipt.asset_key and record.evidence_id != receipt.evidence_id
            )
            png = storage.get_object(record.asset_key)
            assert png == storage.get_object(receipt.asset_key)
            assert hashlib.sha256(png).hexdigest() == receipt.content_sha256
            actual_record.append(record)
            assert any(
                cohort.baseline.median == pytest.approx(0.3) for cohort in comparison.cohorts
            )
            print(
                f"decoded time_ms={record.time_ms} png_bytes={len(png)} "
                f"sha256={record.content_sha256}"
            )
        else:
            assert any(
                issue.id.canonical_video_id == "201" and issue.reason == "unknown_content_form"
                for issue in comparison.issues
            )
            assert baselines and all(
                count == 4 and reason == "insufficient_works" for count, _, reason in baselines
            )
        observed.append(
            (
                comparison.coverage.measured_works,
                comparison.coverage.comparable_works,
                selected is not None,
            )
        )
        return comparison

    monkeypatch.setattr(paired, "compare_benchmark_works", trace)
    response = _submit(client, actors.sub_headers, f"supporting-peer-frame-{change}")
    assert response.status_code == 202
    assert (
        run_pg_worker_once(
            worker_id="supporting-peer-frame",
            storage=storage,
            max_tasks=1,
            diagnosis_analysis=replace(paired_analysis, collect=collect),
        )
        == 1
    )
    submitted = response.json()
    task = client.get(f"{V2}/tasks/{submitted['taskId']}", headers=actors.sub_headers)
    assert task.status_code == 200 and task.json()["status"] == "PARTIAL"
    assert task.json()["billedCredits"] == 0
    assert observed == ([(5, 5, True)] if positive else [(4, 0, False)])
    path = f"{V2}/reports/{submitted['reportId']}"
    authorized = client.get(path, headers=actors.sub_headers)
    forbidden = client.get(path, headers=actors.outsider_headers)
    assert (authorized.status_code, forbidden.status_code) == (200, 404)
    payload = authorized.json()
    report = payload["report"]
    assert payload["snapshotVersion"] == 2 and report["completeness"] == "partial"
    references = report["modules"]["referenceWorks"]["data"]
    if positive:
        (reference,) = references
        assert reference["canonicalVideoId"] == "201"
        assert reference["performance"]["sampleSize"] == 5
        assert reference["performance"]["median"] == pytest.approx(0.3)
        (verified,) = actual_record
        wire = f"{path}/evidence/{verified.evidence_id}?snapshotVersion=2"
        accepted = client.get(wire, headers=actors.sub_headers)
        denied = client.get(wire, headers=actors.outsider_headers)
        assert (accepted.status_code, denied.status_code) == (200, 404)
        assert accepted.json()["evidence"]["timeMs"] == verified.time_ms
        print(
            f"evidence_http={accepted.status_code}/{denied.status_code} time_ms={verified.time_ms}"
        )
    else:
        assert references is None
    effects = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert effects.wallet == (100, 0)
    assert [row[0] for row in effects.ledger] == ["RESERVE", "RELEASE"]
    assert [row[2] for row in effects.snapshots] == [1, 2]
    print(
        f"{change}: measured/comparable/target={observed} reports=partial/v2 "
        f"report_http={authorized.status_code}/{forbidden.status_code} billed=0 "
        f"wallet={effects.wallet} ledger={[row[0] for row in effects.ledger]}"
    )


def test_paired_publication_rejects_wrong_scope_work_and_segment_atomically(
    client,
    route_state,
    diagnosis_principals,
    monkeypatch,
    storage,
    videos,
):
    actors = diagnosis_principals
    actors.set_sub_scope(client, ["account_diagnosis"])
    analysis, _, _ = _prepare_fixture("play", storage, videos, monkeypatch)
    submitted = _submit(client, actors.sub_headers, "rejected-paired").json()
    original = paired.finish_task
    rejected = []

    def invalidate(conn, *, report=None, **kwargs):
        if report is None:
            return original(conn, **kwargs)
        source = next(row for row in report.report.evidence if row.timeMs is not None)
        for change in (
            {"canonicalAccountId": "unrelated-account"},
            {"canonicalVideoId": "unrelated-video"},
            {"timeMs": (source.timeMs or 0) + 1, "endTimeMs": (source.timeMs or 0) + 2},
        ):
            evidence = [
                row.model_copy(update=change) if row == source else row
                for row in report.report.evidence
            ]
            forged = replace(report, report=report.report.model_copy(update={"evidence": evidence}))
            with pytest.raises(ValueError):
                original(conn, report=forged, **kwargs)
            rejected.append(next(iter(change)))
        raise RuntimeError("fixture rejects publication and rolls back final transaction")

    monkeypatch.setattr(paired, "finish_task", invalidate)
    assert (
        run_pg_worker_once(
            worker_id="m2-reject", storage=storage, max_tasks=1, diagnosis_analysis=analysis
        )
        == 1
    )
    assert rejected == ["canonicalAccountId", "canonicalVideoId", "timeMs"]
    effects = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert effects.wallet == (92, 8)
    assert [row[0] for row in effects.ledger] == ["RESERVE"]
    assert [row[2] for row in effects.snapshots] == [1]
    task_path = f"{V2}/tasks/{submitted['taskId']}"
    report_path = f"{V2}/reports/{submitted['reportId']}"
    assert client.get(task_path, headers=actors.sub_headers).json()["status"] == "RUNNING"
    assert client.get(report_path, headers=actors.sub_headers).json()["snapshotVersion"] == 1

    with psycopg.connect(route_state) as conn:
        conn.execute(
            "UPDATE account_diagnosis_jobs SET lease_until=now()-interval '1 second' WHERE id=%s",
            (submitted["taskId"],),
        )
    monkeypatch.setattr(paired, "finish_task", original)
    assert (
        run_pg_worker_once(
            worker_id="m2-reject-retry", storage=storage, max_tasks=1, diagnosis_analysis=analysis
        )
        == 1
    )
    assert client.get(task_path, headers=actors.sub_headers).json()["status"] == "PARTIAL"
    recovered = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert recovered.wallet == (100, 0)
    assert [row[0] for row in recovered.ledger] == ["RESERVE", "RELEASE"]
    assert [row[2] for row in recovered.snapshots] == [1, 2]
    report = client.get(report_path, headers=actors.sub_headers).json()
    assert report["snapshotVersion"] == 2 and report["report"]["coverage"]["ownAnalyzed"] == 4
    assert report["report"]["ownPerformanceProvenance"] is not None
    assert report["report"]["analysisStage"] == "own_analysis"
    assert report["report"]["modules"]["benchmarkAccounts"]["data"] is None
    print("伪造发布失败后保留 v1，重领后用已核验的自身阶段发布 v2，预留释放一次。")


@pytest.mark.parametrize("mode", ("ordinary", "legacy-resume", "invalid-resume"))
def test_paired_pending_speech_requires_committed_media_phase(
    client, route_state, diagnosis_principals, monkeypatch, storage, videos, mode
):
    actors = diagnosis_principals
    headers = actors.sub_headers
    actors.set_sub_scope(client, ["account_diagnosis"])
    resume = mode != "ordinary"
    worker, _, _ = _prepare_fixture("play", storage, videos, monkeypatch)
    asset = storage.put_object(
        "pending/controlled.mp4", videos["talking"], content_type="video/mp4"
    )
    calls = []

    def collect(*args):
        calls.append("collect")
        inputs = worker.collect(*args)
        return replace(
            inputs,
            media={
                work: replace(media, storage_uri=asset.uri, sha256=asset.sha256)
                for work, media in inputs.media.items()
            },
            model=lambda req: {
                "confidence": "high",
                "conflict": False,
                "findings": [
                    row.model_dump(exclude={"kind"})
                    for row in req.candidates
                    if row.kind == "unknown"
                ],
            },
            transcribe=lambda _, seconds: TranscriptResult(
                "口播声称这里曾有人入住。", seconds, "zh"
            ),
        )

    submitted = _submit(client, headers, "own-media-pending-phase")
    assert submitted.status_code == 202
    task_id, report_id = (submitted.json()[key] for key in ("taskId", "reportId"))
    path = f"{V2}/reports/{report_id}"
    key = (task_id, PHASES.index("own_analysis"))
    original_finish = paired.finish_task
    original_serializer = contract.serialize_report_snapshot
    forwarded = []

    def trace(report, **kwargs):
        forwarded.append((kwargs["own_metric_checkpoint"], kwargs["own_media_checkpoint"]))
        return original_serializer(report, **kwargs)

    monkeypatch.setattr(contract, "serialize_report_snapshot", trace)

    class UndoMutation(Exception):
        pass

    def inspect_phase(conn, *, report, **kwargs):
        row = conn.execute(
            "SELECT status,processed,completed_at,checkpoint FROM account_diagnosis_job_phases "
            "WHERE task_id=%s AND position=%s",
            key,
        ).fetchone()
        assert (row["status"], row["processed"]) == ("failed", 0)
        completed, checkpoint = row["completed_at"], row["checkpoint"]
        media = checkpoint["ownMediaEvidence"]
        assert completed is not None and media["pendingSpeech"] and media["frameText"] == []
        assert {entry["placement"] for entry in media["pendingSpeech"]} == {"top"}
        assert "ownMetricEvidence" not in checkpoint
        prior = client.get(path, headers=headers).json()
        held = diagnosis_effects(route_state, actors.wallet_owner_id)
        assert prior["snapshotVersion"] == 1 and held.wallet == (92, 8)
        if resume:
            raise RuntimeError("纯待核已提交，制造中断后模拟历史异常")
        moved = [{**media["pendingSpeech"][0], "placement": "work"}]
        for case, status, stamp, proof in (
            ("failed-frame-text", "failed", completed, {**media, "frameText": [{}]}),
            ("failed-work-placement", "failed", completed, {**media, "pendingSpeech": moved}),
            ("failed-no-speech", "failed", completed, {**media, "pendingSpeech": []}),
            ("failed-uncommitted", "failed", None, media),
            ("pending", "pending", None, media),
            ("running", "running", None, media),
            ("skipped", "skipped", completed, media),
        ):
            with pytest.raises(UndoMutation), conn.raw.transaction():
                conn.execute(
                    "UPDATE account_diagnosis_job_phases "
                    "SET status=%s,completed_at=%s,checkpoint=%s "
                    "WHERE task_id=%s AND position=%s",
                    (status, stamp, Jsonb({**checkpoint, "ownMediaEvidence": proof}), *key),
                )
                with pytest.raises(ValueError, match="缺少已提交的独立阶段依据"):
                    original_finish(conn, report=report, **kwargs)
                assert forwarded[-1] == (None, None)
                raise UndoMutation
            assert client.get(path, headers=headers).json() == prior
            assert diagnosis_effects(route_state, actors.wallet_owner_id) == held
            print(f"{case}: 无可信媒体输入，报告保持 v1，预留保持 {held.wallet}")
        return original_finish(conn, report=report, **kwargs)

    def run(collector):
        return run_pg_worker_once(
            worker_id="own-media-pending-phase",
            storage=storage,
            max_tasks=1,
            diagnosis_analysis=replace(worker, collect=collector),
        )

    with monkeypatch.context() as fault:
        fault.setattr(paired, "finish_task", inspect_phase)
        assert run(collect) == 1
    if resume:
        with psycopg.connect(route_state) as raw:
            if mode == "legacy-resume":
                raw.execute(
                    "UPDATE account_diagnosis_job_phases "
                    "SET checkpoint=checkpoint-'ownMediaEvidence' "
                    "WHERE task_id=%s AND position=%s",
                    key,
                )
            else:
                raw.execute(
                    "UPDATE account_diagnosis_job_phases SET checkpoint=jsonb_set("
                    "checkpoint,'{ownMediaEvidence,pendingSpeech,0,placement}',%s) "
                    "WHERE task_id=%s AND position=%s",
                    (Jsonb("work"), *key),
                )
            raw.execute(
                "UPDATE account_diagnosis_jobs "
                "SET lease_until=now()-interval '1 second' WHERE id=%s",
                (task_id,),
            )

        def no_replay(*args, **kwargs):
            pytest.fail("缺媒体证明时不得重做已提交阶段或外呼")

        monkeypatch.setattr(paired, "analyze_own_works", no_replay)
        monkeypatch.setattr(paired, "discover_benchmarks", no_replay)
        assert run(no_replay) == 1 and forwarded[-1] == (None, None)
    task = client.get(f"{V2}/tasks/{task_id}", headers=headers).json()
    assert (task["status"], task["billedCredits"]) == ("PARTIAL", 0)
    response = client.get(path, headers=headers)
    assert (
        response.status_code,
        client.get(path, headers=actors.outsider_headers).status_code,
    ) == (200, 404)
    payload = response.json()
    assert payload["snapshotVersion"] == (1 if resume else 2)
    report = payload["report"]
    assert report["coverage"]["ownAnalyzed"] == 0 and report["ownPerformanceProvenance"] is None
    quotes = [row for row in report["findings"] if row["text"].startswith("口播声称（内容待核）")]
    assert bool(quotes) is not resume
    for finding in quotes:
        assert finding["kind"] == "unknown"
        records = []
        for ref in finding["evidenceRefs"]:
            detail = client.get(f"{path}/evidence/{ref}?snapshotVersion=2", headers=headers)
            assert detail.status_code == 200
            records.append(detail.json()["evidence"])
        assert len({row["canonicalVideoId"] for row in records}) == 1
        assert {tuple(row["coveredFields"]) for row in records} == {("audio",), ("transcript",)}
    effects = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert effects.wallet == (100, 0) and [row[0] for row in effects.ledger] == [
        "RESERVE",
        "RELEASE",
    ]
    assert [row[2] for row in effects.snapshots] == ([1] if resume else [1, 2])
    assert calls == ["collect"]
    print(f"{mode}; own=0/6, snapshot_version={payload['snapshotVersion']}")


@pytest.mark.parametrize(
    "failure",
    (
        "intact",
        "without-rubric",
        "legacy",
        "foreign-actor",
        "missing-raw",
        "promoted-pending",
        "revoked",
    ),
)
def test_paired_recovery_requires_complete_authorized_stage(
    client, route_state, diagnosis_principals, monkeypatch, storage, videos, failure
):
    actors = diagnosis_principals
    headers = actors.sub_headers
    actors.set_sub_scope(client, ["account_diagnosis"])
    analysis, transport, _ = _prepare_fixture("play", storage, videos, monkeypatch)
    collected = []

    def collect(*args):
        collected.append(True)
        return analysis.collect(*args)

    worker_analysis = replace(analysis, collect=collect)

    def run():
        return run_pg_worker_once(
            worker_id="paired-recovery",
            storage=storage,
            max_tasks=1,
            diagnosis_analysis=worker_analysis,
        )

    answer = _submit(client, headers, f"paired-recovery-{failure}")
    assert answer.status_code == 202, answer.text
    task_id, report_id = (answer.json()[key] for key in ("taskId", "reportId"))
    path = f"{V2}/reports/{report_id}"

    def interrupt(*args, **kwargs):
        raise RuntimeError("自身阶段已提交后中断")

    with monkeypatch.context() as fault:
        fault.setattr(paired, "discover_benchmarks", interrupt)
        assert run() == 1
    original = client.get(path, headers=headers).json()
    assert original["snapshotVersion"] == 1
    with psycopg.connect(route_state) as raw:
        key = (task_id, PHASES.index("own_analysis"))
        record = raw.execute(
            "SELECT status,processed,checkpoint FROM account_diagnosis_job_phases "
            "WHERE task_id=%s AND position=%s",
            key,
        ).fetchone()
        assert record is not None and record[:2] == ("succeeded", 4)
        checkpoint = record[2]
        assert "pending_findings" not in checkpoint["ownAnalysisRecovery"]
        saved_rubric = checkpoint["ownAnalysisRecovery"]["content_evaluation"]
        if failure == "without-rubric":
            checkpoint["ownAnalysisRecovery"].pop("content_evaluation")
            checkpoint["ownAnalysisRecovery"].pop("rubric_version")
        elif failure == "legacy":
            checkpoint.pop("ownAnalysisRecovery")
        elif failure == "foreign-actor":
            checkpoint["ownAnalysisRecovery"]["scope"]["actor_id"] = actors.wallet_owner_id
        elif failure == "missing-raw":
            checkpoint["ownMetricEvidence"]["rawEvidence"].pop()
        elif failure == "promoted-pending":
            saved = checkpoint["ownAnalysisRecovery"]
            evidence = next(row for row in saved["evidence"] if row["source"] == "media")
            saved["pending_findings"] = [
                {
                    "text": "未经独立证实的口播",
                    "kind": "confirmed",
                    "evidenceRefs": [evidence["evidenceId"]],
                }
            ]
        raw.execute(
            "UPDATE account_diagnosis_job_phases SET checkpoint=%s "
            "WHERE task_id=%s AND position=%s",
            (Jsonb(checkpoint), *key),
        )
        raw.execute(
            "UPDATE account_diagnosis_jobs SET lease_until=now()-interval '1 second' WHERE id=%s",
            (task_id,),
        )
    if failure == "revoked":
        actors.set_sub_scope(client, ["viral_data"])
    assert run() == 1
    if failure == "revoked":
        assert client.get(path, headers=headers).status_code == 403
        actors.set_sub_scope(client, ["account_diagnosis"])
    task = client.get(f"{V2}/tasks/{task_id}", headers=headers).json()
    assert (task["status"], task["reportId"], task["billedCredits"]) == ("PARTIAL", report_id, 0)
    recovered = failure in {"intact", "without-rubric"}
    report = client.get(path, headers=headers).json()
    if recovered:
        assert report["snapshotVersion"] == 2
        data = report["report"]
        if failure == "intact":
            assert data["contentRubricVersion"] == RUBRIC_VERSION
            assert data["modules"]["contentEvaluation"] == saved_rubric
        else:
            assert data["contentRubricVersion"] is None
            assert data["modules"]["contentEvaluation"]["data"] is None
    else:
        assert task["errorCode"] == (
            "SUB_ACCOUNT_FEATURE_DISABLED"
            if failure == "revoked"
            else "ACCOUNT_DIAGNOSIS_OWN_RECOVERY_EVIDENCE_UNAVAILABLE"
        )
        assert report == original
    assert collected == [True] and not transport.requests
    effects = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert effects.wallet == (100, 0)
    assert [row[0] for row in effects.ledger] == ["RESERVE", "RELEASE"]
    assert [row[2] for row in effects.snapshots] == ([1, 2] if recovered else [1])
    assert run() == 0 and diagnosis_effects(route_state, actors.wallet_owner_id) == effects


def test_http_corrections_invalidate_complete_cache_but_keep_original_idempotency(
    client,
    route_state,
    diagnosis_principals,
    monkeypatch,
    storage,
    videos,
):
    actors = diagnosis_principals
    headers = actors.master_headers
    _prepare_fixture("play", storage, videos, monkeypatch)
    task = _submit(client, headers, "complete-before-revision").json()

    # 使用既有 M1 完整交付夹具验证收费缓存，M2 部分报告另走真实阶段。
    lease = _acquire(route_state)
    with psycopg.connect(route_state) as raw:
        bind_canonical_account(
            BusinessConnection.postgres(raw), lease=lease, canonical_account_id=CANONICAL_ID
        )
    for phase in PHASES:
        _mark_stage(route_state, lease, phase)
    document, grants = _report_and_grants(lease, task["reportId"], complete=True)
    with psycopg.connect(route_state) as raw:
        finish_task(
            BusinessConnection.postgres(raw),
            lease=lease,
            status="SUCCEEDED",
            report=prepare_report_snapshot(document, grants),
        )
    report_path = f"{V2}/reports/{task['reportId']}"
    old_report = client.get(report_path, headers=headers).json()
    complete = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert complete.wallet == (92, 0)
    assert _submit(client, headers, "cache-before-revision").json()["disposition"] == "cached"
    assert diagnosis_effects(route_state, actors.wallet_owner_id) == complete

    correction_path = f"{report_path}/profile-corrections"
    response = client.patch(correction_path, headers=headers, json={"serviceArea": "湖州市"})
    assert response.status_code == 200, response.text
    saved = response.json()[0]
    assert saved["value"] == "湖州市"
    original = _submit(client, headers, "complete-before-revision").json()
    assert (original["disposition"], original["taskId"]) == ("idempotent", task["taskId"])
    assert diagnosis_effects(route_state, actors.wallet_owner_id) == complete

    fresh = _submit(client, headers, "new-after-revision")
    assert fresh.status_code == 202 and fresh.json()["reportId"] != task["reportId"]
    assert run_pg_worker_once(worker_id="m2-profile", storage=storage, max_tasks=1) == 1
    fresh_path = f"{V2}/reports/{fresh.json()['reportId']}"
    profile = client.get(fresh_path, headers=headers).json()["report"]["modules"]["profile"]["data"]
    assert profile["serviceArea"]["text"] == "湖州市"
    assert profile["serviceArea"]["evidenceRefs"] == [saved["evidenceRef"]]
    assert client.get(report_path, headers=headers).json() == old_report

    inline = client.post(
        f"{V2}/tasks",
        headers={**headers, "Idempotency-Key": "inline-null"},
        json={"input": ACCOUNT_LINK, "maxCredits": 8, "profile": {"serviceArea": None}},
    )
    assert inline.status_code == 202, inline.text
    assert run_pg_worker_once(worker_id="m2-inline", storage=storage, max_tasks=1) == 1
    inline_path = f"{V2}/reports/{inline.json()['reportId']}"
    profile = client.get(inline_path, headers=headers).json()["report"]["modules"]["profile"][
        "data"
    ]
    assert profile["serviceArea"]["kind"] == "unknown"
    assert profile["serviceArea"]["evidenceRefs"] == ["profile-request-service_area"]
    final = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert final.wallet == (92, 0)
    assert [row[0] for row in final.ledger] == [
        "RESERVE",
        "SETTLE",
        "RESERVE",
        "RELEASE",
        "RESERVE",
        "RELEASE",
    ]
    assert client.get(report_path, headers=headers).json() == old_report
    print("Profile update bypassed complete cache, preserved idempotency and billed only once.")


def test_paired_worker_rejects_segment_keys_that_alias_after_trim(
    client,
    route_state,
    diagnosis_principals,
    monkeypatch,
    storage,
    videos,
):
    actors = diagnosis_principals
    actors.set_sub_scope(client, ["account_diagnosis"])
    analysis, transport, routes = _prepare_fixture("play", storage, videos, monkeypatch)
    submit = _submit(client, actors.sub_headers, "segment-key-alias").json()

    def ambiguous_source(scope, actor_id, as_of):
        facts = analysis.collect(scope, actor_id, as_of)
        key = WorkId("douyin", scope.target_account_id, "own-1")
        profile = facts.profiles[key]
        padded = replace(profile.observations[1], segment_id="clip-a ")
        return replace(
            facts,
            profiles={
                **facts.profiles,
                key: replace(profile, observations=(*profile.observations, padded)),
            },
            segments=(*facts.segments, CollectedSegment("own-1", "clip-a ", 90, 800)),
        )

    assert (
        run_pg_worker_once(
            worker_id="m2-segment-keys",
            storage=storage,
            max_tasks=1,
            diagnosis_analysis=replace(analysis, collect=ambiguous_source),
        )
        == 1
    )
    path = f"{V2}/reports/{submit['reportId']}"
    snapshot = client.get(path, headers=actors.sub_headers).json()
    assert snapshot["snapshotVersion"] == 1
    assert snapshot["report"]["completeness"] == "basic_only"
    task = client.get(f"{V2}/tasks/{submit['taskId']}", headers=actors.sub_headers).json()
    assert (task["status"], task["errorCode"], task["billedCredits"]) == (
        "PARTIAL",
        "ACCOUNT_DIAGNOSIS_SEGMENT_KEY_INVALID",
        0,
    )
    assert not transport.requests and not routes
    effects = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert effects.wallet == (100, 0)
    assert [row[0] for row in effects.ledger] == ["RESERVE", "RELEASE"]
    print("Segment alias rejected before analysis. Prior snapshot kept and reserve released once.")
