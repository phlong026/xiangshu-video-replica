"""Create a synthetic R07 report inside the existing customer E2E database.

Only fixture inputs/models are synthetic; report publication uses the real worker.
No pytest database fixture is invoked.
"""

import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "server" / "tests"))
sys.path.insert(0, str(ROOT / "server"))

from app import account_diagnosis_paired_worker as paired
from app import generation_worker
from app.account_diagnosis_job import DEFAULT_CONFIG_VERSION, submit_task
from app.billing_meter import diagnosis_physical_request
from app.db_portable import BusinessConnection
from app.storage import LocalStorageAdapter
from test_account_diagnosis_media_analysis import videos as videos_fixture
from test_account_diagnosis_pg import _seed_package_order, _seed_tariff, _seed_wallet
from test_account_diagnosis_r07_pg import fixed_r07_fixture


def main():
    route_state = os.environ["CUSTOMER_E2E_DATABASE_URL"]
    database = conninfo_to_dict(route_state)
    if database.get("dbname") != "customer_e2e" or database.get("host") not in {
        "127.0.0.1",
        "localhost",
        "::1",
    }:
        raise RuntimeError("合成报告夹具仅允许回环 customer_e2e 数据库")
    os.environ["VIDEO_REPLICA_DATABASE_URL"] = route_state
    tmp_path = Path(os.environ["CUSTOMER_E2E_RUN_DIR"])
    username = sys.argv[1]
    with psycopg.connect(route_state) as raw:
        row = raw.execute(
            "SELECT id, parent_user_id FROM users WHERE username=%s", (username,)
        ).fetchone()
        if not row or not row[1]:
            raise RuntimeError("expected registered synthetic sub-account")
        actor_id, owner_id = map(str, row)
        _seed_tariff(raw)
        _seed_wallet(raw, owner_id, 100)
        _seed_package_order(raw, owner_id)

    class Actors:
        sub_id = actor_id
        wallet_owner_id = owner_id

        def set_sub_scope(self, client, scopes):
            pass  # The browser-created sub-account has unrestricted scope.

    class Paths:
        def mktemp(self, _name):
            result = tmp_path / "synthetic-video"
            result.mkdir(exist_ok=True)
            return result

    diagnosis_principals = Actors()
    client = None
    monkeypatch = pytest.MonkeyPatch()
    storage = LocalStorageAdapter(root=tmp_path / "storage")
    videos = videos_fixture.__wrapped__(Paths())
    import socket
    from time import monotonic

    from app.account_diagnosis_resident import _external_receipt, _lock_authorized_media
    from test_account_diagnosis_source import _pool_work

    connect = socket.socket.connect

    def loopback(sock, address):
        if isinstance(address, tuple) and address[0] not in {
            "127.0.0.1",
            "::1",
            "localhost",
        }:
            raise AssertionError("隔离验收仅允许回环连接")
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", loopback)
    actors = diagnosis_principals
    complete = True
    worker, (manifest, write_manifest, _, _, _calls) = fixed_r07_fixture(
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
    actor = SimpleNamespace(
        actor_id=actors.sub_id, wallet_owner_id=actors.wallet_owner_id
    )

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
                    "VALUES ('analysis',true,2,'ceil') ON CONFLICT (service) DO NOTHING"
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
                replace(self, collect=collect_metered),
                connection,
                lease,
                basic,
                snapshot,
            )

    worker = MeteredFixtureWorker(
        storage,
        collect=seeded,
        fixed_reference=True,
        authorize_own=lambda conn, versions: _lock_authorized_media(
            conn, actor, versions
        ),
    )
    monkeypatch.setattr(generation_worker, "get_media_storage", lambda _: storage)
    monkeypatch.setattr(
        generation_worker, "reclaim_expired_content_objects_throttled", lambda _: None
    )
    monkeypatch.setattr(
        generation_worker, "dispatch_alert_digest_throttled", lambda: None
    )
    monkeypatch.setattr(generation_worker, "_recharge_sweep_due", lambda: False)
    monkeypatch.setattr(generation_worker, "_reconcile_due", lambda: False)
    monkeypatch.setattr(generation_worker, "sweep_replica_pipelines", lambda **_: None)
    with psycopg.connect(route_state) as raw:
        submitted = submit_task(
            BusinessConnection.postgres(raw),
            actor_id=actor_id,
            input_text="https://www.douyin.com/user/synthetic_douyin_account_ad02",
            platform="douyin",
            idempotency_key="customer-topic-e2e",
            config_version=DEFAULT_CONFIG_VERSION,
            max_credits=8,
        ).task
    task_id = submitted.id
    deadline = monotonic() + 120

    def terminal():
        with psycopg.connect(route_state) as raw:
            row = raw.execute(
                "SELECT status FROM account_diagnosis_jobs WHERE id=%s", (task_id,)
            ).fetchone()
            return (
                row[0] in {"PARTIAL", "FAILED", "SUCCEEDED"} or monotonic() > deadline
            )

    generation_worker.run_forever_pg(
        worker_id="customer-topic-fixture",
        idle_seconds=0.05,
        stop_requested=terminal,
        diagnosis_analysis=worker,
    )
    with psycopg.connect(route_state) as raw:
        row = raw.execute(
            "SELECT status, report_id, error_code FROM account_diagnosis_jobs WHERE id=%s",
            (task_id,),
        ).fetchone()
    if row[0] != "SUCCEEDED":
        raise RuntimeError(f"synthetic report failed: {row[0]} {row[2]}")
    print(json.dumps({"actorId": actor_id, "taskId": task_id, "reportId": row[1]}))


if __name__ == "__main__":
    main()
