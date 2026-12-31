"""Admin first-frame reconcile endpoint on the real PG lane.

Covers the thin HTTP layer over ``prepare/decision/apply`` in
``app.image_tasks``: admin-writer gating is the tested AdminWriter
dependency, so this suite overrides it and pins routing, status mapping
and state outcomes (RESUME / FAIL / 503 / 409-inconclusive).
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

os.environ.setdefault(
    "VIDEO_REPLICA_ADMIN_SESSION_HMAC_KEY",
    "test-key-for-admin-ff-reconcile-tests-minimum-48-bytes",
)

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pg_test_kit import (
    create_test_database,
    drop_test_database,
    require_pg_or_explicit_skip,
    upgrade_test_database_to_head,
)

from app.admin_auth_routes import AdminActor, get_admin_writer
from app.admin_first_frame_routes import router as admin_first_frame_router
from app.db_pg import DATABASE_URL_ENV, close_pg_pool
from app.first_frames import ApilioImageProvider, RetryableImageProviderFailed

FF_RECONCILE_DB_NAME = "admin_ff_reconcile_test"
_SHA_A = "a" * 64


def _pg_dsn() -> str:
    return os.environ.get(
        "TEST_POSTGRESQL_URL", "postgresql://testuser:testpass@localhost:5433/customer_v3_test"
    )


@pytest.fixture(scope="module")
def reconcile_dsn() -> Iterator[str]:
    require_pg_or_explicit_skip(_pg_dsn())
    dsn = create_test_database(FF_RECONCILE_DB_NAME)
    upgrade_test_database_to_head(dsn)
    try:
        yield dsn
    finally:
        drop_test_database(FF_RECONCILE_DB_NAME)


@pytest.fixture()
def api(
    reconcile_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, dict[str, Any]]]:
    import psycopg

    close_pg_pool()
    monkeypatch.setenv(DATABASE_URL_ENV, reconcile_dsn)
    with psycopg.connect(reconcile_dsn, autocommit=True) as conn:
        # Append-only audit triggers refuse TRUNCATE; the T19 fixture precedent
        # bypasses triggers for the isolated fixture database only.
        conn.execute("SET session_replication_role = replica")
        conn.execute("TRUNCATE audit_logs, first_frame_tasks, projects, users CASCADE")
        conn.execute("SET session_replication_role = DEFAULT")
        conn.execute(
            "INSERT INTO users (id, username, display_name, role) VALUES"
            " ('u1', 'u1', 'User One', 'user'),"
            " ('admin_u', 'admin_u', 'Admin', 'admin')"
        )
        conn.execute("INSERT INTO projects (id, name, owner_user_id) VALUES ('proj-1', 'FF', 'u1')")
    app = FastAPI()
    app.include_router(admin_first_frame_router)
    admin_actor = AdminActor(
        user_id="admin_u",
        username="admin_u",
        display_name="Admin",
        role="admin",
        is_super_admin=False,
        auth_method="password",
        session_id="sess-1",
        session_expires_at="2030-01-01T00:00:00Z",
        last_activity_at="2030-01-01T00:00:00Z",
    )
    app.dependency_overrides[get_admin_writer] = lambda: admin_actor
    stub: dict[str, Any] = {"provider": None}

    def _fake_provider(_conn: object) -> Any:
        return stub["provider"]

    # get_image_provider is called directly inside the route (not a FastAPI
    # dependency), so patch the route module attribute instead.
    monkeypatch.setattr("app.admin_first_frame_routes.get_image_provider", _fake_provider)
    with TestClient(app) as test_client:
        yield test_client, stub
    close_pg_pool()


def _seed_uncertain(
    dsn: str, task_id: str, *, with_receipt: bool, owner: str = "u1", project: str = "proj-1"
) -> None:
    import psycopg

    result_json = "NULL"
    if with_receipt:
        result_json = json.dumps(
            {
                "provider_submission": {
                    "schema_version": 1,
                    "task_id": "vendor-route-1",
                    "account_fingerprint": _SHA_A,
                    "request_hash": _SHA_A,
                    "model": "gpt-image-2",
                    "output_count": 1,
                    "cost_record_id": "cost-route-1",
                },
                "execution": {"provider": "apilio", "model": "gpt-image-2"},
            }
        )
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO first_frame_tasks ("
            " id, created_by_user_id, project_id, idempotency_key, request_hash,"
            " request_json, result_json, status"
            ") VALUES (%s, %s, %s, %s, %s, '{}', %s, 'SUBMISSION_UNCERTAIN')",
            (task_id, owner, project, f"ik-{task_id}", _SHA_A, result_json),
        )


def _task_row(dsn: str, task_id: str) -> dict[str, Any]:
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        return conn.execute(
            "SELECT status, error_code FROM first_frame_tasks WHERE id = %s", (task_id,)
        ).fetchone()


class _StubProvider(ApilioImageProvider):
    """实现继承自 ApilioImageProvider：路由对回执提供方做 isinstance 门。"""

    def __init__(self, outcome: str) -> None:
        self.outcome = outcome

    @property
    def account_fingerprint(self) -> str:
        return _SHA_A

    def poll_edit(self, task_id: str, *, output_count: int) -> list[object] | None:
        if self.outcome == "success":
            return [object() for _ in range(output_count)]
        if self.outcome == "running":
            return None
        if self.outcome == "unavailable":
            raise RetryableImageProviderFailed("Apilio image request failed")
        from fastapi import HTTPException

        raise HTTPException(
            status_code=422,
            detail={"code": "FIRST_FRAME_PROVIDER_REJECTED", "message": "rejected"},
        )


def test_reconcile_route_resumes_alive_provider_task(api, reconcile_dsn: str) -> None:
    client, stub = api
    _seed_uncertain(reconcile_dsn, "ff-route-1", with_receipt=True)
    stub["provider"] = _StubProvider("success")
    response = client.post("/api/control/first-frame-tasks/ff-route-1/reconcile")
    assert response.status_code == 200
    assert response.json()["result"] == "RESUMED"
    row = _task_row(reconcile_dsn, "ff-route-1")
    assert row["status"] == "PENDING"
    assert row["error_code"] == "IMAGE_TASK_RECONCILE_RESUMED"


def test_reconcile_released_or_missing_replica_bill_cannot_start_paid_work(
    api, reconcile_dsn: str
) -> None:
    import psycopg

    client, stub = api
    task_id = "ff-missing-bill"
    _seed_uncertain(reconcile_dsn, task_id, with_receipt=True)
    with psycopg.connect(reconcile_dsn) as conn:
        conn.execute(
            "INSERT INTO replica_pipeline_tasks "
            "(id,owner_user_id,project_id,platform,video_id,request_hash,status,stage,"
            "idempotency_key,next_poll_at,first_frame_task_id,stage_detail) "
            "VALUES ('legacy-missing','u1','proj-1','upload','asset','hash','FIRST_FRAMING',"
            "'first_frame','legacy-receipt',now(),%s,%s)",
            (task_id, json.dumps({"totalAuthorization": {}})),
        )
    stub["provider"] = _StubProvider("success")
    response = client.post(f"/api/control/first-frame-tasks/{task_id}/reconcile")
    assert response.status_code == 200
    assert response.json()["result"] == "FAILED"
    assert response.json()["detail_code"] == "FIRST_FRAME_BILLING_CLOSED"
    assert _task_row(reconcile_dsn, task_id)["status"] == "FAILED"


@pytest.mark.parametrize("pipeline_state", ["unseen", "already-tracked", "legacy"])
def test_reconcile_records_the_uncertain_start_for_the_pipeline(
    api, reconcile_dsn: str, pipeline_state: str
) -> None:
    """流水线在轮询时才登记「这张任务待核对过」的起点；管理员在流水线第一次看到之前
    就核对完，流水线不知道它待核对过，恢复出来的终态被当成普通失败——付费额度已用满
    时直接判整条复刻失败（评审 R6-01）。核对收口的同一事务里替流水线记下起点（任务
    进入待核对的时刻）与任务号：流水线自己已登记的不覆盖，非授权链路的旧流水线不写。"""
    import psycopg

    client, stub = api
    task_id = f"ff-unseen-{pipeline_state}"
    pipeline_id = f"rplc-unseen-{pipeline_state}"
    # 每个用户同一时间只能有一条在途流水线：用独立用户与项目，不碰别的用例留下的行。
    owner, project = f"u-{pipeline_state}", f"proj-{pipeline_state}"
    with psycopg.connect(reconcile_dsn, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO users (id, username, display_name, role) VALUES (%s, %s, %s, 'user')",
            (owner, owner, owner),
        )
        conn.execute(
            "INSERT INTO projects (id, name, owner_user_id) VALUES (%s, %s, %s)",
            (project, project, owner),
        )
    parked = (datetime.now(UTC) - timedelta(minutes=3)).isoformat()
    _seed_uncertain(reconcile_dsn, task_id, with_receipt=True, owner=owner, project=project)
    first_frame: dict[str, Any] = {"substage": "candidates"}
    if pipeline_state == "already-tracked":
        first_frame.update(
            {
                "uncertainSince": "2026-12-30T00:00:00+00:00",
                "uncertainTaskId": task_id,
            }
        )
    detail: dict[str, Any] = {"firstFrame": first_frame}
    if pipeline_state != "legacy":
        detail["totalAuthorization"] = {}
    with psycopg.connect(reconcile_dsn) as conn:
        # 任务 3 分钟前进入待核对：两处写入待核对状态的地方都会写 completed_at。
        conn.execute(
            "UPDATE first_frame_tasks SET completed_at = %s WHERE id = %s",
            (parked, task_id),
        )
        conn.execute(
            "INSERT INTO replica_pipeline_tasks "
            "(id,owner_user_id,project_id,platform,video_id,request_hash,status,stage,"
            "idempotency_key,next_poll_at,first_frame_task_id,stage_detail) "
            "VALUES (%s,%s,%s,'upload','asset','hash','FIRST_FRAMING',"
            "'first_frame',%s,now(),%s,%s)",
            (pipeline_id, owner, project, f"ik-{pipeline_id}", task_id, json.dumps(detail)),
        )
        before = conn.execute(
            "SELECT updated_at FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
        ).fetchone()[0]
    stub["provider"] = _StubProvider("failure")

    response = client.post(f"/api/control/first-frame-tasks/{task_id}/reconcile")

    assert response.status_code == 200, response.text
    assert response.json()["result"] == "FAILED"
    with psycopg.connect(reconcile_dsn) as conn:
        row = conn.execute(
            "SELECT stage_detail, updated_at FROM replica_pipeline_tasks WHERE id = %s",
            (pipeline_id,),
        ).fetchone()
        conn.execute("DELETE FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,))
    # 替流水线记的是内部标记，不算流水线自己走了一步：updated_at 不动（流水线消费
    # 标记时才刷新），免得牵动按 updated_at 比较的标题优先级之类的口径。
    assert row[1] == before
    stored = row[0]["firstFrame"]
    if pipeline_state == "unseen":
        assert stored == {
            "substage": "candidates",
            "uncertainSince": parked,
            "uncertainTaskId": task_id,
        }
    elif pipeline_state == "already-tracked":
        assert stored == {
            "substage": "candidates",
            "uncertainSince": "2026-12-30T00:00:00+00:00",
            "uncertainTaskId": task_id,
        }
    else:
        assert stored == {"substage": "candidates"}


def test_reconcile_route_fails_dead_provider_task(api, reconcile_dsn: str) -> None:
    client, stub = api
    _seed_uncertain(reconcile_dsn, "ff-route-2", with_receipt=True)
    stub["provider"] = _StubProvider("failure")
    response = client.post("/api/control/first-frame-tasks/ff-route-2/reconcile")
    assert response.status_code == 200
    body = response.json()
    assert body["result"] == "FAILED"
    assert body["detail_code"] == "FIRST_FRAME_PROVIDER_REJECTED"
    row = _task_row(reconcile_dsn, "ff-route-2")
    assert row["status"] == "FAILED"


def test_reconcile_route_maps_provider_outage_to_503(api, reconcile_dsn: str) -> None:
    client, stub = api
    _seed_uncertain(reconcile_dsn, "ff-route-3", with_receipt=True)
    stub["provider"] = _StubProvider("unavailable")
    response = client.post("/api/control/first-frame-tasks/ff-route-3/reconcile")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "IMAGE_TASK_RECONCILE_PROVIDER_UNAVAILABLE"
    row = _task_row(reconcile_dsn, "ff-route-3")
    assert row["status"] == "SUBMISSION_UNCERTAIN"


def test_reconcile_route_rejects_non_uncertain_task(api, reconcile_dsn: str) -> None:
    import psycopg

    client, stub = api
    stub["provider"] = _StubProvider("success")
    with psycopg.connect(reconcile_dsn, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO first_frame_tasks ("
            " id, created_by_user_id, project_id, idempotency_key, request_hash,"
            " request_json, status"
            ") VALUES ('ff-route-4', 'u1', 'proj-1', 'ik-4', %s, '{}', 'PENDING')",
            (_SHA_A,),
        )
    response = client.post("/api/control/first-frame-tasks/ff-route-4/reconcile")
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "IMAGE_TASK_NOT_UNCERTAIN"


def test_reconcile_route_fails_closed_without_receipt(api, reconcile_dsn: str) -> None:
    client, stub = api
    _seed_uncertain(reconcile_dsn, "ff-route-5", with_receipt=False)
    stub["provider"] = _StubProvider("success")
    response = client.post("/api/control/first-frame-tasks/ff-route-5/reconcile")
    assert response.status_code == 200
    assert response.json()["result"] == "FAILED"
    row = _task_row(reconcile_dsn, "ff-route-5")
    assert row["status"] == "FAILED"


def test_reconcile_route_fails_when_provider_config_changed(api, reconcile_dsn: str) -> None:
    client, stub = api
    _seed_uncertain(reconcile_dsn, "ff-route-6", with_receipt=True)
    stub["provider"] = object()  # 非 Apilio 配置：回执永远无法从当前提供方轮询
    response = client.post("/api/control/first-frame-tasks/ff-route-6/reconcile")
    assert response.status_code == 200
    body = response.json()
    assert body["result"] == "FAILED"
    assert body["detail_code"] == "IMAGE_TASK_PROVIDER_CHANGED"
    row = _task_row(reconcile_dsn, "ff-route-6")
    assert row["status"] == "FAILED"


@pytest.mark.parametrize("owned", [False, True])
def test_reconcile_must_not_use_another_actors_bill(api, reconcile_dsn: str, owned: bool) -> None:
    import psycopg

    client, stub = api
    _seed_uncertain(reconcile_dsn, "ff-same", with_receipt=True)
    with psycopg.connect(reconcile_dsn) as conn:
        for actor, n in [("admin_u", 2), ("u1", 1)] if owned else [("admin_u", 2)]:
            conn.execute(
                "INSERT INTO billing_operations (id,user_id,service,module,source_id,"
                "billing_round,pricing_snapshot_json,unit,budget_units,reserved_credits)"
                " VALUES (%s,%s,'first_frame','first_frame','ff-same',%s,'{}','image',1,1)",
                (actor, actor, n),
            )
    stub["provider"] = _StubProvider("success")
    response = client.post("/api/control/first-frame-tasks/ff-same/reconcile")
    assert response.status_code == 200
    assert response.json()["result"] == ("RESUMED" if owned else "FAILED")
    with psycopg.connect(reconcile_dsn) as conn:
        assert conn.execute(
            "SELECT state FROM billing_operations WHERE id='admin_u'"
        ).fetchone() == ("PENDING",)
