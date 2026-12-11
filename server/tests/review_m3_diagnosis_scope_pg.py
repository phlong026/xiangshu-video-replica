"""独占合成库中的普通首帧来源约束；不调用生成服务。"""

from __future__ import annotations

import base64
import json
import os
import secrets
from collections.abc import Iterator
from contextlib import ExitStack
from uuid import uuid4

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict

from app.activation_code_service import (
    activation_code_hmac_key,
    compute_code_digest,
    encrypt_code_package,
    generate_activation_code,
    highest_code_hmac_key_version,
    mask_activation_code,
)
from app.customer_auth_routes import router as customer_auth_router
from app.db_pg import close_pg_pool
from app.db_portable import BusinessConnection
from app.first_frame_routes import router
from app.first_frames import resolve_project_appearance_spec


@pytest.fixture
def scope_case(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[tuple[TestClient, str, dict[str, str]]]:
    dsn = os.environ.get("M3_DIAG_SCOPE_TEST_DSN")
    system_id = os.environ.get("M3_DIAG_SCOPE_PG_SYSTEM_IDENTIFIER")
    port = os.environ.get("M3_DIAG_SCOPE_PG_PORT")
    server_address = os.environ.get("M3_DIAG_SCOPE_PG_SERVER_ADDRESS")
    marker = os.environ.get("M3_DIAG_SCOPE_PG_MARKER")
    assert dsn and system_id and server_address and marker and port and port.isdecimal()
    assert port not in {"5432", "5433"}
    assert os.environ.get("VIDEO_REPLICA_DATABASE_URL") == dsn
    info = conninfo_to_dict(dsn)
    assert info.get("host") == "127.0.0.1" and info.get("port") == port
    assert info.get("dbname") == "m3_diagnosis_scope_test"
    assert info.get("user") == "m3scope_test"
    assert not any(key in info for key in ("hostaddr", "service", "options"))
    assert not any(
        os.environ.get(key) for key in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE", "PGOPTIONS")
    )
    suffix = uuid4().hex
    ids = {
        key: f"m109-{key}-{suffix}"
        for key in (
            "user",
            "project",
            "video",
            "source",
            "source_candidates",
            "source_selection",
            "character",
            "main",
            "analysis_a",
            "analysis_b",
            "candidate_a",
            "candidate_old",
            "candidate_b",
            "frame_a",
            "frame_old",
            "frame_b",
            "task_a",
            "task_b",
        )
    }
    ids["user"] = f"m109-{suffix[:20]}"
    close_pg_pool()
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
    monkeypatch.delenv("VIDEO_REPLICA_CUSTOMER_PRODUCTION", raising=False)
    app = FastAPI()
    app.include_router(customer_auth_router)
    app.include_router(router)
    stack = ExitStack()
    client = stack.enter_context(TestClient(app))
    request.addfinalizer(close_pg_pool)
    request.addfinalizer(stack.close)
    with psycopg.connect(dsn) as raw:
        with raw.transaction():
            raw.execute("SET TRANSACTION READ ONLY")
            identity = raw.execute(
                "SELECT current_database(), host(inet_server_addr()), inet_server_port(), "
                "current_setting('server_version_num')::int, system_identifier::text "
                "FROM pg_control_system()"
            ).fetchone()
            assert identity is not None
            assert identity[:3] == ("m3_diagnosis_scope_test", server_address, 5432)
            assert 160000 <= identity[3] < 170000 and identity[4] == system_id
            assert raw.execute("SELECT token FROM public.m3_diagnosis_scope_marker").fetchall() == [
                (marker,)
            ]
            assert raw.execute("SELECT version_num FROM alembic_version").fetchall() == [
                ("20261211T1200_r07_cover_merge",)
            ]
            assert raw.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_trigger WHERE "
                "tgrelid=to_regclass('account_diagnosis_job_requests') AND "
                "tgname='account_diagnosis_m2_request_origin' AND tgenabled='O'), "
                "EXISTS (SELECT 1 FROM pg_attribute WHERE "
                "attrelid=to_regclass('account_diagnosis_job_reports') AND "
                "attname='peer_bindings' AND NOT attisdropped AND atttypid='jsonb'::regtype), "
                "to_regclass('versions') IS NOT NULL AND "
                "to_regclass('first_frame_tasks') IS NOT NULL AND "
                "to_regclass('analysis_tasks') IS NOT NULL"
            ).fetchone() == (True, True, True)
        code = generate_activation_code()
        license_id = str(uuid4())
        ciphertext, _ = encrypt_code_package(
            [code], key=secrets.token_bytes(32), batch_id=license_id
        )
        raw.execute(
            "INSERT INTO software_licenses (id,masked_code,code_digest,ciphertext,"
            "export_key_version,activation_expires_at,authorization_years) "
            "VALUES (%s,%s,%s,%s,1,now() + interval '7 days',1)",
            (
                license_id,
                mask_activation_code(code),
                compute_code_digest(
                    code, key=activation_code_hmac_key(highest_code_hmac_key_version())
                ),
                ciphertext,
            ),
        )
        raw.commit()
        password = secrets.token_urlsafe(24)
        registered = client.post(
            "/api/customer/register",
            json={"username": ids["user"], "password": password, "activation_code": code},
        )
        assert registered.status_code == 201
        login = client.post(
            "/api/customer/login",
            headers={"Idempotency-Key": str(uuid4())},
            json={
                "username": ids["user"],
                "password": password,
                "device_fingerprint": f"m109-device-{suffix}",
            },
        )
        assert login.status_code == 200
        ids["user"] = str(registered.json()["user_id"])
        client.headers["Authorization"] = "Bearer " + login.json()["session_token"]
        raw.execute(
            "INSERT INTO projects (id,owner_user_id,name) VALUES (%s,%s,'合成项目')",
            (ids["project"], ids["user"]),
        )
        for key, kind in (
            ("video", "reference_video"),
            ("source", "source_frame"),
            ("frame_a", "first_frame"),
            ("frame_old", "first_frame"),
            ("frame_b", "first_frame"),
        ):
            raw.execute(
                "INSERT INTO assets (id,project_id,kind,storage_uri,sha256,size_bytes,"
                "content_type,created_by_user_id) VALUES (%s,%s,%s,%s,%s,1,%s,%s)",
                (
                    ids[key],
                    ids["project"],
                    kind,
                    f"local://synthetic/{ids[key]}",
                    "a" * 64,
                    "video/mp4" if key == "video" else "image/png",
                    ids["user"],
                ),
            )

        def version(key: str, kind: str, number: int, asset: str, payload: dict) -> None:
            raw.execute(
                "INSERT INTO versions (id,project_id,asset_id,kind,version_number,"
                "payload_json,created_by_user_id) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (
                    ids[key],
                    ids["project"],
                    ids[asset],
                    kind,
                    number,
                    json.dumps(payload),
                    ids["user"],
                ),
            )

        body = {"analysis": {"shots": [{"start_time": 0, "end_time": 2}]}}
        version("analysis_b", "analysis", 1, "video", body)
        version("analysis_a", "analysis", 2, "video", body)
        for key in ("analysis_a", "analysis_b"):
            raw.execute(
                "INSERT INTO analysis_tasks (id,project_id,asset_id,created_by_user_id,"
                "duration_seconds,status,result_version_id) VALUES (%s,%s,%s,%s,8,'SUCCEEDED',%s)",
                (ids[key] + "-task", ids["project"], ids["video"], ids["user"], ids[key]),
            )
        version(
            "source_candidates",
            "source_frame_candidates",
            1,
            "video",
            {
                "source_asset_id": ids["video"],
                "candidates": [{"asset_id": ids["source"], "timestamp_seconds": 0.5}],
            },
        )
        version(
            "source_selection",
            "source_frame_selection",
            1,
            "source",
            {
                "source_frame_candidates_version_id": ids["source_candidates"],
                "source_frame_asset_id": ids["source"],
                "timestamp_seconds": 0.5,
            },
        )
        raw.execute(
            "INSERT INTO characters (id,name,is_active,created_by_user_id) "
            "VALUES (%s,'合成人物',1,%s)",
            (ids["character"], ids["user"]),
        )
        version(
            "main",
            "main_character",
            1,
            "source",
            {"character_id": ids["character"], "character_snapshot": {}},
        )
        raw.execute(
            "INSERT INTO project_main_characters "
            "(project_id,version_id,character_id,selected_by_user_id) VALUES (%s,%s,%s,%s)",
            (ids["project"], ids["main"], ids["character"], ids["user"]),
        )
        conn = BusinessConnection.postgres(raw)
        for key, frame, analysis, number in (
            ("candidate_old", "frame_old", "analysis_a", 1),
            ("candidate_a", "frame_a", "analysis_a", 2),
            ("candidate_b", "frame_b", "analysis_b", 3),
        ):
            appearance = resolve_project_appearance_spec(
                conn,
                project_id=ids["project"],
                source_timestamp_seconds=0.5,
                analysis_id=None if analysis == "analysis_a" else ids[analysis],
            )
            version(
                key,
                "first_frame_candidates",
                number,
                "source",
                {
                    "source_frame_selection_version_id": ids["source_selection"],
                    "main_character_version_id": ids["main"],
                    "project_appearance": appearance.as_payload(),
                    "candidates": [{"asset_id": ids[frame]}],
                    **({"diagnosis_analysis_id": ids[analysis]} if key == "candidate_b" else {}),
                },
            )
        for task, analysis, number in (("task_a", "analysis_a", 1), ("task_b", "analysis_b", 2)):
            request = {"source_frame_selection_version_id": ids["source_selection"]}
            if task == "task_b":
                request["analysis_id"] = ids[analysis]
                request["source_analysis_version_id"] = ids[analysis]
            raw.execute(
                "INSERT INTO first_frame_tasks (id,created_by_user_id,project_id,idempotency_key,"
                "request_hash,request_json,status,result_version_id,created_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    ids[task],
                    ids["user"],
                    ids["project"],
                    ids[task],
                    str(number) * 64,
                    json.dumps(request),
                    "SUCCEEDED" if task == "task_a" else "PENDING",
                    ids["candidate_a"] if task == "task_a" else None,
                    f"2030-01-0{number}T00:00:00Z",
                ),
            )

    yield client, f"/api/projects/{ids['project']}", ids


def test_ordinary_first_frame_reads_and_confirms_current_analysis(
    scope_case: tuple[TestClient, str, dict[str, str]],
) -> None:
    client, root, ids = scope_case
    assert client.get(f"{root}/first-frames/latest").json()["id"] == ids["candidate_a"]
    assert [row["id"] for row in client.get(f"{root}/first-frames/history").json()] == [
        ids["candidate_a"],
        ids["candidate_old"],
    ]
    scope = {
        "analysis_id": ids["analysis_b"],
        "source_frame_selection_version_id": ids["source_selection"],
    }
    assert (
        client.get(f"{root}/first-frames/latest", params=scope).json()["id"] == ids["candidate_b"]
    )
    selected_a = client.post(
        f"{root}/first-frames/confirm",
        json={
            "first_frame_candidates_version_id": ids["candidate_old"],
            "first_frame_asset_id": ids["frame_old"],
        },
    )
    assert selected_a.status_code == 200
    selected_b = client.post(
        f"{root}/first-frames/confirm",
        json={
            **scope,
            "first_frame_candidates_version_id": ids["candidate_b"],
            "first_frame_asset_id": ids["frame_b"],
        },
    )
    assert selected_b.status_code == 200
    assert (
        client.get(f"{root}/first-frames/selection/latest").json()["id"] == selected_a.json()["id"]
    )
    assert (
        client.get(f"{root}/first-frames/selection/latest", params=scope).json()["id"]
        == selected_b.json()["id"]
    )


def test_ordinary_first_frame_restores_matching_task_and_linked_history(
    scope_case: tuple[TestClient, str, dict[str, str]],
) -> None:
    client, root, ids = scope_case
    scope = {
        "analysis_id": ids["analysis_b"],
        "source_frame_selection_version_id": ids["source_selection"],
    }
    assert client.get(f"{root}/first-frame-tasks/active-or-latest").json()["id"] == ids["task_a"]
    assert (
        client.get(f"{root}/first-frame-tasks/active-or-latest", params=scope).json()["id"]
        == ids["task_b"]
    )
    assert (
        client.post(
            f"{root}/first-frames/confirm",
            json={
                "first_frame_candidates_version_id": ids["candidate_old"],
                "first_frame_asset_id": ids["frame_old"],
            },
        ).status_code
        == 200
    )
    assert (
        client.get(f"{root}/first-frames/selection/latest").json()["payload"][
            "first_frame_candidates_version_id"
        ]
        == ids["candidate_old"]
    )


def test_ordinary_reads_exclude_same_analysis_diagnosis_marker(
    scope_case: tuple[TestClient, str, dict[str, str]],
) -> None:
    client, root, ids = scope_case
    dsn = os.environ["M3_DIAG_SCOPE_TEST_DSN"]
    with psycopg.connect(dsn) as raw:
        row = raw.execute(
            "SELECT payload_json FROM versions WHERE id=%s", (ids["candidate_a"],)
        ).fetchone()
        assert row is not None
        payload = json.loads(row[0])
        payload["diagnosis_analysis_id"] = ids["analysis_a"]
        raw.execute(
            "UPDATE versions SET payload_json=%s WHERE id=%s",
            (json.dumps(payload), ids["candidate_a"]),
        )
        raw.execute(
            "UPDATE first_frame_tasks SET result_version_id=NULL WHERE id=%s", (ids["task_a"],)
        )
    assert client.get(f"{root}/first-frames/latest").json()["id"] == ids["candidate_old"]
    assert [row["id"] for row in client.get(f"{root}/first-frames/history").json()] == [
        ids["candidate_old"]
    ]
    scoped = {
        "analysis_id": ids["analysis_a"],
        "source_frame_selection_version_id": ids["source_selection"],
    }
    assert (
        client.get(f"{root}/first-frames/latest", params=scoped).json()["id"] == ids["candidate_a"]
    )
    rejected = client.post(
        f"{root}/first-frames/confirm",
        json={
            "first_frame_candidates_version_id": ids["candidate_a"],
            "first_frame_asset_id": ids["frame_a"],
        },
    )
    assert rejected.status_code == 409


def test_unscoped_legacy_payload_without_analysis_remains_eligible() -> None:
    from app.first_frames import ordinary_first_frame_payload_matches

    payload = {"source_frame_selection_version_id": "legacy-selection"}
    assert ordinary_first_frame_payload_matches(payload, None, None)
    assert ordinary_first_frame_payload_matches(payload, ["legacy-selection"], None)
    assert not ordinary_first_frame_payload_matches(payload, [], None)
    assert not ordinary_first_frame_payload_matches(
        {**payload, "diagnosis_analysis_id": "analysis"}, None, None
    )


def test_ordinary_linked_history_survives_new_analysis(
    scope_case: tuple[TestClient, str, dict[str, str]],
) -> None:
    client, root, ids = scope_case
    dsn = os.environ["M3_DIAG_SCOPE_TEST_DSN"]
    with psycopg.connect(dsn) as raw:
        row = raw.execute(
            "SELECT request_json FROM first_frame_tasks WHERE id=%s", (ids["task_b"],)
        ).fetchone()
        assert row is not None
        request = json.loads(row[0])
        request.pop("analysis_id")
        candidate = raw.execute(
            "SELECT payload_json FROM versions WHERE id=%s", (ids["candidate_b"],)
        ).fetchone()
        assert candidate is not None
        candidate_payload = json.loads(candidate[0])
        candidate_payload.pop("diagnosis_analysis_id")
        raw.execute(
            "UPDATE versions SET payload_json=%s WHERE id=%s",
            (json.dumps(candidate_payload), ids["candidate_b"]),
        )
        raw.execute(
            "UPDATE first_frame_tasks SET request_json=%s,status='SUCCEEDED',result_version_id=%s "
            "WHERE id=%s",
            (json.dumps(request), ids["candidate_b"], ids["task_b"]),
        )
    assert client.get(f"{root}/first-frames/latest").json()["id"] == ids["candidate_a"]
    assert [row["id"] for row in client.get(f"{root}/first-frames/history").json()] == [
        ids["candidate_b"],
        ids["candidate_a"],
        ids["candidate_old"],
    ]
    selected = client.post(
        f"{root}/first-frames/confirm",
        json={
            "first_frame_candidates_version_id": ids["candidate_b"],
            "first_frame_asset_id": ids["frame_b"],
        },
    )
    assert selected.status_code == 200
    assert client.get(f"{root}/first-frames/selection/latest").json()["id"] == selected.json()["id"]


def test_diagnosis_scope_does_not_consume_unmarked_ordinary_candidates(
    scope_case: tuple[TestClient, str, dict[str, str]],
) -> None:
    client, root, ids = scope_case
    scope = {
        "analysis_id": ids["analysis_a"],
        "source_frame_selection_version_id": ids["source_selection"],
    }
    assert client.get(f"{root}/first-frames/latest", params=scope).json() is None
    assert client.get(f"{root}/first-frames/history", params=scope).json() == []
    assert (
        client.post(
            f"{root}/first-frames/confirm",
            json={
                **scope,
                "first_frame_candidates_version_id": ids["candidate_old"],
                "first_frame_asset_id": ids["frame_old"],
            },
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"{root}/first-frames/confirm",
            json={
                "first_frame_candidates_version_id": ids["candidate_old"],
                "first_frame_asset_id": ids["frame_old"],
            },
        ).status_code
        == 200
    )


def test_ordinary_history_survives_reference_change(
    scope_case: tuple[TestClient, str, dict[str, str]],
) -> None:
    client, root, ids = scope_case
    with psycopg.connect(os.environ["M3_DIAG_SCOPE_TEST_DSN"]) as raw:
        raw.execute(
            "INSERT INTO assets (id,project_id,kind,storage_uri,sha256,size_bytes,"
            "content_type,created_by_user_id,created_at) "
            "VALUES (%s,%s,'reference_video',%s,%s,1,'video/mp4',%s,'2099-01-01')",
            (
                ids["video"] + "-replacement",
                ids["project"],
                "local://synthetic/replacement",
                "a" * 64,
                ids["user"],
            ),
        )
    assert client.get(f"{root}/first-frames/latest").json() is None
    assert [row["id"] for row in client.get(f"{root}/first-frames/history").json()] == [
        ids["candidate_a"],
        ids["candidate_old"],
    ]
    for version, asset in (("candidate_a", "frame_a"), ("candidate_old", "frame_old")):
        assert (
            client.post(
                f"{root}/first-frames/confirm",
                json={
                    "first_frame_candidates_version_id": ids[version],
                    "first_frame_asset_id": ids[asset],
                },
            ).status_code
            == 200
        )


@pytest.fixture
def source_opening_case(
    scope_case: tuple[TestClient, str, dict[str, str]],
) -> tuple[TestClient, str, dict[str, str], str]:
    client, root, ids = scope_case
    candidate_id = ids["candidate_a"] + "-opening"
    selection_id = ids["candidate_a"] + "-selection"
    pipeline_id = ids["candidate_a"] + "-pipeline"
    with psycopg.connect(os.environ["M3_DIAG_SCOPE_TEST_DSN"]) as raw:
        raw.execute(
            "INSERT INTO versions(id,project_id,asset_id,kind,version_number,payload_json,"
            "created_by_user_id) VALUES (%s,%s,%s,'first_frame_candidates',4,%s,%s)",
            (
                candidate_id,
                ids["project"],
                ids["source"],
                json.dumps(
                    {
                        "reconstruction_mode": "source_opening.v1",
                        "source_frame_selection_version_id": ids["source_selection"],
                        "source_frame_asset_id": ids["source"],
                        "project_appearance": {"shot_card_version_id": "old-shot"},
                        "candidates": [{"asset_id": ids["source"]}],
                    }
                ),
                ids["user"],
            ),
        )
        raw.execute(
            "INSERT INTO versions(id,project_id,asset_id,kind,version_number,payload_json,"
            "created_by_user_id) VALUES (%s,%s,%s,'first_frame_selection',1,%s,%s)",
            (
                selection_id,
                ids["project"],
                ids["source"],
                json.dumps(
                    {
                        "first_frame_candidates_version_id": candidate_id,
                        "first_frame_asset_id": ids["source"],
                        "review_mode": "SOURCE_OPENING",
                    }
                ),
                ids["user"],
            ),
        )
        detail = {
            "firstFrame": {
                "preservedOpening": True,
                "firstFrameSelectionVersionId": selection_id,
                "firstFrameAssetId": ids["source"],
                "sourceFrameSelectionVersionId": ids["source_selection"],
            }
        }
        raw.execute(
            "INSERT INTO replica_pipeline_tasks(id,owner_user_id,project_id,platform,video_id,"
            "request_hash,status,stage,idempotency_key,next_poll_at,stage_detail) "
            "VALUES (%s,%s,%s,'upload',%s,'synthetic','DELIVERED','deliver',%s,now(),%s::jsonb)",
            (
                pipeline_id,
                ids["user"],
                ids["project"],
                ids["video"],
                pipeline_id,
                json.dumps(detail),
            ),
        )
        raw.execute(
            "UPDATE versions SET payload_json=(payload_json::jsonb || %s::jsonb)::text WHERE id=%s",
            (json.dumps({"timestamp_seconds": 0.25}), ids["source_selection"]),
        )
    return client, root, ids, selection_id


def test_authorized_source_opening_selection_remains_readable(
    source_opening_case: tuple[TestClient, str, dict[str, str], str],
) -> None:
    client, root, _, selection_id = source_opening_case
    response = client.get(f"{root}/first-frames/selection/latest")
    assert response.status_code == 200 and response.json()["id"] == selection_id


def test_authorized_historical_opening_explicit_selection_after_reference_change(
    source_opening_case: tuple[TestClient, str, dict[str, str], str],
) -> None:
    from fastapi import HTTPException

    from app.generation import require_confirmed_first_frame

    client, root, ids, selection_id = source_opening_case
    assert client.get(f"{root}/first-frames/selection/latest").status_code == 200
    with psycopg.connect(os.environ["M3_DIAG_SCOPE_TEST_DSN"]) as raw:
        raw.execute(
            "INSERT INTO assets(id,project_id,kind,storage_uri,sha256,size_bytes,"
            "content_type,created_by_user_id,created_at) "
            "VALUES (%s,%s,'reference_video',%s,%s,1,'video/mp4',%s,'2099-01-01')",
            (ids["video"] + "-new", ids["project"], "local://synthetic/new", "a" * 64, ids["user"]),
        )
        conn = BusinessConnection.postgres(raw)
        with pytest.raises(HTTPException) as expired:
            require_confirmed_first_frame(
                conn, project_id=ids["project"], first_frame_asset_id=ids["source"]
            )
        assert expired.value.status_code == 409
        result = require_confirmed_first_frame(
            conn,
            project_id=ids["project"],
            first_frame_asset_id=ids["source"],
            selection_version_id=selection_id,
        )
        assert result["id"] == selection_id
        with pytest.raises(HTTPException):
            require_confirmed_first_frame(
                conn,
                project_id=ids["project"],
                first_frame_asset_id=ids["frame_a"],
                selection_version_id=selection_id,
            )
