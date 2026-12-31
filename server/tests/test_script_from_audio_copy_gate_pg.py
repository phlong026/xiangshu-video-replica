"""爆款任务接口契约回归：正文随任务直出 + 首页时钟窗口（2026-11-11 极简化后）.

TEST-PG：复用 test_customer_pricing 的夹具链（module 级建库 → alembic head →
每用例清理）。新转写正文随任务返回；带旧归档标记的历史任务必须有
成功 ASR 或旧交付结算才能读取正文。claim 端点退役，不撤销已购权益。

- 首页展示下发服务端时钟与下一个窗口边界；
- 普通任务正文直出，旧任务按权益返回，两个 GET 均保持项目权限隔离。

"""

# Imported pytest fixtures are injected by parameter name.
# ruff: noqa: F811, F401

import json

import psycopg
import pytest
from test_customer_pricing import (  # noqa: F401
    account,
    client,
    registration_client,
    registration_dsn,
    route_state,
)

_COPY_TEXT = "任务接口里必须被门禁住的一段共享文案"


@pytest.mark.parametrize(
    ("service", "foreign_round"), [("rewrite", 1), ("rewrite", 2), ("asr", 2), ("asr_evidence", 2)]
)
def test_script_billing_uses_task_owner(gate_client, route_state, service, foreign_round):
    from decimal import Decimal

    from fastapi import HTTPException

    from app.asr import TranscriptResult
    from app.billing_evidence import record_evidence
    from app.db_portable import BusinessConnection
    from app.script_from_audio import (
        acquire_script_from_audio_task,
        complete_script_from_audio_task,
        mark_script_from_audio_submission_started,
    )
    from app.script_rewrite import (
        ScriptRewriteResult,
        acquire_script_rewrite_task,
        complete_script_rewrite_task,
        mark_script_rewrite_submission_started,
    )
    from app.usage_billing import accept_operation

    _, owner = account(gate_client, "scope_owner")
    _, other = account(gate_client, "scope_other")
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        _seed_task(raw, owner, task_id="audio", project_id="project")
        raw.execute(
            "INSERT INTO script_rewrite_tasks "
            "(id,project_id,created_by_user_id,idempotency_key,request_hash,request_json) "
            "VALUES ('rewrite','project',%s,'key','hash','{}')",
            (owner,),
        )
        raw.execute(
            "UPDATE wallets SET available_credits=100 WHERE user_id IN (%s,%s)", (owner, other)
        )
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES ('asr',true,2,1),('rewrite',true,2,1) "
            "ON CONFLICT(service) DO UPDATE SET enabled=true,unit_credits=2"
        )
        source = "rewrite" if service == "rewrite" else "audio"
        kind = "rewrite" if source == "rewrite" else "asr"
        own = accept_operation(conn, user_id=owner, service=kind, source_id=source, units=3)
        foreign = accept_operation(
            conn,
            user_id=other,
            service=kind,
            source_id=source,
            units=9,
            billing_round=foreign_round,
        )
        if service == "asr_evidence":
            raw.execute("UPDATE script_from_audio_tasks SET result_json='{}' WHERE id='audio'")
            evidence = dict(actor_id=owner, reference="probe", reason="duration", units=Decimal(2))
            with pytest.raises(HTTPException) as rejected:
                record_evidence(conn, operation_id=foreign, **evidence)
            assert rejected.value.status_code == 409
            record_evidence(conn, operation_id=own, **evidence)
        elif service == "rewrite":
            lease = acquire_script_rewrite_task(conn, worker_id="worker")
            assert lease is not None
            if foreign_round == 2:
                # 跨人重试无法仅凭创建人判定归属。核实当前轮绑定后才可提交。
                with pytest.raises(RuntimeError, match="Ambiguous rewrite"), raw.transaction():
                    mark_script_rewrite_submission_started(conn, lease=lease)
                assert raw.execute("SELECT count(*) FROM billing_attempts").fetchone()[0] == 0
                raw.execute(
                    "UPDATE script_rewrite_tasks SET billing_operation_id=%s WHERE id='rewrite'",
                    (own,),
                )
            mark_script_rewrite_submission_started(conn, lease=lease)
            complete_script_rewrite_task(
                conn,
                lease=lease,
                result=ScriptRewriteResult(rewritten_text="稿", provider="p", model="m"),
            )
        else:
            raw.execute("UPDATE script_from_audio_tasks SET status='PENDING' WHERE id='audio'")
            audio_lease = acquire_script_from_audio_task(conn, worker_id="worker")
            assert audio_lease is not None
            mark_script_from_audio_submission_started(conn, lease=audio_lease)
            complete_script_from_audio_task(
                conn, lease=audio_lease, result=TranscriptResult("稿", None, "zh")
            )
        rows = raw.execute(
            "SELECT id,state,charged_credits FROM billing_operations WHERE source_id=%s",
            (source,),
        ).fetchall()
        assert len(rows) == 2
        assert {row[0]: (row[1], row[2]) for row in rows} == {
            own: ("SUCCEEDED", {"asr": 6, "rewrite": 2, "asr_evidence": 4}[service]),
            foreign: ("PENDING", 0),
        }
        if service != "asr_evidence":
            assert [row[0] for row in raw.execute("SELECT operation_id FROM billing_attempts")] == [
                own
            ]


@pytest.fixture()
def gate_client(client):
    """任务路由与爆款列表路由都不在精简 app 的默认路由表里，显式挂上."""
    from app.script_from_audio_routes import router as script_router
    from app.viral_routes import router as viral_router

    client.app.include_router(viral_router)
    client.app.include_router(script_router)
    yield client
    client.app.dependency_overrides.clear()


def _seed_viral_video(raw, uid: str, *, video_id: str) -> None:
    """明确的运营视频和可用余额，只服务首页时钟窗口用例。"""
    raw.execute(
        "INSERT INTO viral_videos (platform, video_id, title, author, native_json) "
        "VALUES ('douyin', %s, 'T', 'A', '{}') ON CONFLICT (platform, video_id) "
        "DO UPDATE SET deleted_at = NULL",
        (video_id,),
    )
    raw.execute(
        "INSERT INTO viral_content_sources(batch_id,source_kind,platform,video_id,keyword) "
        "VALUES('homepage-clock','admin_link_import','douyin',%s,'') ON CONFLICT DO NOTHING",
        (video_id,),
    )
    raw.execute(
        "UPDATE wallets SET available_credits=50, reserved_credits=0 WHERE user_id=%s", (uid,)
    )


def _seed_task(
    raw,
    uid: str,
    *,
    task_id: str,
    project_id: str,
) -> None:
    """直接落一条 SUCCEEDED 任务行：正文躺在任务里，接口是否下发由契约决定."""
    raw.execute(
        "INSERT INTO projects (id, owner_user_id, name) VALUES (%s, %s, '文案门禁项目')",
        (project_id, uid),
    )
    raw.execute(
        "INSERT INTO script_from_audio_tasks ("
        "id, project_id, source_asset_id, created_by_user_id, idempotency_key, "
        "request_hash, request_json, status, result_json, completed_at, "
        "created_at, updated_at) VALUES ("
        "%s, %s, 'asset-1', %s, 'idem-1', 'hash-1', %s, 'SUCCEEDED', %s, "
        "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
        (
            task_id,
            project_id,
            uid,
            json.dumps({"source_asset_id": "asset-1"}),
            json.dumps(
                {"text": _COPY_TEXT, "duration_sec": 12.5, "language": "zh"},
                ensure_ascii=False,
            ),
        ),
    )


def test_homepage_http_returns_server_clock_and_next_window_boundary(gate_client, route_state):
    from datetime import datetime

    headers, uid = account(gate_client, "gate_home_clock")
    with psycopg.connect(route_state) as raw:
        _seed_viral_video(raw, uid, video_id="clock-video")
        raw.execute(
            "UPDATE viral_videos SET homepage_featured=1,collection_published=1,pushed_at=now(),"
            "homepage_ends_at=date_trunc('second',now()+interval '1 day')"
            "+interval '0.123450 seconds' "
            "WHERE video_id='clock-video'"
        )
        raw.execute(
            "INSERT INTO viral_media_preparations"
            " (id,platform,video_id,media_kind,status,storage_uri) "
            "VALUES('clock-media','douyin','clock-video','video','SUCCEEDED','fake://clock.mp4')"
        )
    reply = gate_client.get("/api/viral/videos?featured_only=true", headers=headers)
    assert reply.status_code == 200, reply.text
    result = reply.json()
    assert len(result["items"]) == 1
    # SQL JSON removes trailing fractional zeros; ISO timestamps permit either
    # precision. Compare timezone-aware instants, including the persisted value.
    item_end = datetime.fromisoformat(result["items"][0]["homepageEndsAt"])
    server_time = datetime.fromisoformat(result["serverTime"])
    boundary = datetime.fromisoformat(result["nextChangeAt"])
    assert "T" in result["nextChangeAt"] and "T" in result["serverTime"]
    assert item_end == boundary
    assert server_time.utcoffset() is not None and boundary.utcoffset() is not None
    with psycopg.connect(route_state) as raw:
        persisted_end, database_now = raw.execute(
            "SELECT homepage_ends_at,clock_timestamp() FROM viral_videos "
            "WHERE video_id='clock-video'"
        ).fetchone()
    assert boundary == persisted_end
    assert abs((server_time - database_now).total_seconds()) < 10
    assert server_time < boundary


def test_public_video_search_respects_publication_and_scopes_cursor(gate_client, route_state):
    headers, uid = account(gate_client, "gate_published_search")
    videos = (
        ("search-1", "青瓦乡墅", True),
        ("search-2", "青瓦庭院", True),
        ("search-private", "青瓦私人素材", False),
        ("search-other", "白墙乡墅", True),
    )
    with psycopg.connect(route_state) as raw:
        for video_id, title, published in videos:
            _seed_viral_video(raw, uid, video_id=video_id)
            raw.execute(
                "UPDATE viral_videos SET title=%s,collection_published=%s,"
                "pushed_at=CASE WHEN %s THEN now() ELSE NULL END WHERE video_id=%s",
                (title, int(published), published, video_id),
            )
            raw.execute(
                "INSERT INTO viral_media_preparations "
                "(id,platform,video_id,media_kind,status,storage_uri) "
                "VALUES(%s,'douyin',%s,'video','SUCCEEDED','fake://search.mp4')",
                (video_id, video_id),
            )
    params = {"keyword": "青瓦", "limit": 1}
    first = gate_client.get("/api/viral/videos", params=params, headers=headers)
    assert first.status_code == 200, first.text
    page = first.json()
    assert page["total"] == 2 and page["hasMore"]
    cursor = page["nextCursor"]
    second = gate_client.get(
        "/api/viral/videos",
        params={**params, "cursor": cursor},
        headers=headers,
    )
    assert second.status_code == 200, second.text
    assert {page["items"][0]["videoId"], second.json()["items"][0]["videoId"]} == {
        "search-1",
        "search-2",
    }
    wrong = gate_client.get(
        "/api/viral/videos",
        params={"keyword": "白墙", "cursor": cursor},
        headers=headers,
    )
    assert wrong.status_code == 400


def test_plain_task_still_returns_text(gate_client, route_state) -> None:
    """普通上传任务不属于爆款零售链路：正文照常随任务接口下发.

    新生产爆款任务同样直出正文（历史共享任务仍校验权益），且响应里不再有
    viral_source / copy_claim_required 字段——本用例顺带固定住字段确实消失。
    """
    headers, uid = account(gate_client, "gate_plain")
    task_id = "task-gate-plain"
    project_id = "proj-gate-plain"
    with psycopg.connect(route_state) as raw:
        _seed_task(raw, uid, task_id=task_id, project_id=project_id)
        raw.commit()

    body = gate_client.get(f"/api/script-from-audio-tasks/{task_id}", headers=headers).json()
    assert body["status"] == "SUCCEEDED"
    assert "viral_source" not in body
    assert "copy_claim_required" not in body
    assert body["result"]["text"] == _COPY_TEXT

    latest = gate_client.get(
        f"/api/projects/{project_id}/script-from-audio-tasks/latest", headers=headers
    ).json()
    assert "viral_source" not in latest
    assert "copy_claim_required" not in latest
    assert latest["result"]["text"] == _COPY_TEXT


@pytest.mark.parametrize("paid", [True, False])
def test_legacy_task_http_entitlement_and_project_isolation(gate_client, route_state, paid):
    """真实登录后的两个读取口均保护旧成果，其他账号不得借已付费任务越权。"""
    from app.db_portable import BusinessConnection
    from app.usage_billing import accept_operation, finish_source

    headers, uid = account(gate_client, "legacy_http_owner")
    other_headers, _ = account(gate_client, "legacy_http_other")
    task_id, project_id = "legacy-http-task", "legacy-http-project"
    with psycopg.connect(route_state) as raw:
        _seed_task(raw, uid, task_id=task_id, project_id=project_id)
        raw.execute(
            "UPDATE script_from_audio_tasks SET request_json=%s WHERE id=%s",
            (
                json.dumps(
                    {
                        "viral_archive_sha256": "a" * 64,
                        "viral_source": ["douyin", "legacy-http-video"],
                    }
                ),
                task_id,
            ),
        )
        if paid:
            raw.execute("UPDATE wallets SET available_credits=100 WHERE user_id=%s", (uid,))
            raw.execute(
                "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
                "VALUES ('asr',true,2,1) ON CONFLICT (service) DO UPDATE SET enabled=true"
            )
            conn = BusinessConnection.postgres(raw)
            accept_operation(conn, user_id=uid, service="asr", source_id=task_id, units=1)
            finish_source(conn, task_id, units=1, succeeded=True, service="asr")
    for path in (
        f"/api/script-from-audio-tasks/{task_id}",
        f"/api/projects/{project_id}/script-from-audio-tasks/latest",
    ):
        response = gate_client.get(path, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["result"]["text"] == (_COPY_TEXT if paid else None)
        denied = gate_client.get(path, headers=other_headers)
        # 项目权限以 404 隐藏资源存在性，不改成可枚举的 403。
        assert denied.status_code == 404, denied.text
        assert denied.json()["detail"]["code"] == "PROJECT_NOT_FOUND"
        assert _COPY_TEXT not in denied.text


@pytest.mark.parametrize(
    "retry_role",
    [
        "customer",
        "admin",
        "reconcile",
        "reopen",
        "bound_reopen",
        "legacy_admin",
        "legacy_reconcile",
        "legacy_reopen",
        "legacy_ambiguous",
        "chain_admin",
        "chain_reconcile",
        "chain_reopen",
        "chain_handoff",
        "chain_duplicate",
        "chain_gap",
        "chain_customer",
        "chain_demoted",
        "race_admin",
        "race_same",
        "race_conflict",
    ],
)
def test_rewrite_retry_binds_current_operation(gate_client, route_state, monkeypatch, retry_role):
    from app import script_rewrite as rewrite
    from app.auth import CurrentUser
    from app.db_portable import BusinessConnection
    from app.usage_billing import accept_operation, finish_operation

    monkeypatch.setattr(rewrite, "load_script_text_route", lambda *a, **kw: (None, ("", "", "")))
    _, owner_id = account(gate_client, "retry_owner")
    owner = CurrentUser(id=owner_id, username="retry_owner", display_name="Owner", role="customer")
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        raw.execute(
            "INSERT INTO users(id,username,display_name,role) "
            "VALUES ('admin','admin','Admin','admin')"
        )
        raw.execute("INSERT INTO wallets(user_id,available_credits) VALUES ('admin',100)")
        raw.execute("UPDATE wallets SET available_credits=100 WHERE user_id=%s", (owner_id,))
        raw.execute(
            "INSERT INTO projects(id,owner_user_id,name) VALUES('project',%s,'项目')", (owner_id,)
        )
        raw.execute(
            "INSERT INTO billing_tariffs(service,enabled,unit_credits,unit_cost_fen) "
            "VALUES ('rewrite',true,2,1) ON CONFLICT(service) DO UPDATE SET "
            "enabled=true,unit_credits=2"
        )
        retry_actor = (
            owner
            if retry_role == "customer"
            else CurrentUser(id="admin", username="admin", display_name="Admin", role="admin")
        )
        args = dict(project_id="project", source_text="同一篇口播文案", idempotency_key="retry-key")
        if retry_role.startswith("race_"):
            from fastapi import HTTPException

            raw.commit()
            execute = BusinessConnection.execute
            winner_actor = retry_actor if retry_role == "race_same" else owner

            def insert_winner(connection, sql, params=()):
                # 让第二条连接在首个请求查完空项目、执行 INSERT 之前提交。
                if connection is conn and "INSERT INTO script_rewrite_tasks" in sql:
                    with psycopg.connect(route_state, options="-c lock_timeout=3000") as winner:
                        rewrite.enqueue_script_rewrite_task(
                            BusinessConnection.postgres(winner), actor=winner_actor, **args
                        )
                return execute(connection, sql, params)

            monkeypatch.setattr(BusinessConnection, "execute", insert_winner)
            if retry_role == "race_conflict":
                with pytest.raises(HTTPException) as rejected:
                    rewrite.enqueue_script_rewrite_task(
                        conn, actor=retry_actor, **{**args, "source_text": "另一篇文案"}
                    )
                assert rejected.value.status_code == 409
            else:
                row = rewrite.enqueue_script_rewrite_task(conn, actor=retry_actor, **args)
                assert row["created_by_user_id"] == winner_actor.id
            bills = raw.execute("SELECT user_id,state FROM billing_operations")
            assert [tuple(bill) for bill in bills] == [(winner_actor.id, "PENDING")]
            return
        initial = rewrite.enqueue_script_rewrite_task(conn, actor=owner, **args)
        lease = rewrite.acquire_script_rewrite_task(conn, worker_id="first")
        assert lease is not None
        rewrite.mark_script_rewrite_submission_started(conn, lease=lease)
        rewrite.fail_script_rewrite_task(
            conn, lease=lease, cause=RuntimeError("retry"), submission_started=True
        )
        chain = retry_role.startswith("chain_")
        legacy = chain or retry_role.startswith("legacy_")
        retry_role = retry_role.removeprefix("legacy_").removeprefix("chain_")
        if legacy:
            # 旧版仅重置任务并按全源最大轮+1受理，升级时没有账单外键。
            retry = raw.execute(
                "UPDATE script_rewrite_tasks SET status='PENDING',retryable=0,"
                "provider_started_at=NULL,completed_at=NULL,error_code=NULL,"
                "error_message_redacted=NULL WHERE id=%s AND status='FAILED' AND retryable=1 "
                "RETURNING *",
                (initial["id"],),
            ).fetchone()
            assert retry["billing_operation_id"] is None
            operation = accept_operation(
                conn,
                user_id="admin",
                service="rewrite",
                source_id=initial["id"],
                units=1,
                billing_round=2,
            )
            if chain:
                finish_operation(conn, operation_id=operation, units=0, succeeded=False)
                raw.execute(
                    "UPDATE script_rewrite_tasks SET attempt=2 WHERE id=%s", (initial["id"],)
                )
                if retry_role in {"handoff", "demoted"}:
                    raw.execute(
                        "INSERT INTO users(id,username,display_name,role) "
                        "VALUES ('next','next','Next','admin')"
                    )
                    raw.execute(
                        "INSERT INTO wallets(user_id,available_credits) VALUES ('next',100)"
                    )
                    retry_actor = CurrentUser(
                        id="next", username="next", display_name="Next", role="admin"
                    )
                if retry_role == "duplicate":
                    duplicate = accept_operation(
                        conn,
                        user_id=owner_id,
                        service="rewrite",
                        source_id=initial["id"],
                        units=1,
                        billing_round=2,
                    )
                    finish_operation(conn, operation_id=duplicate, units=0, succeeded=False)
                accept_operation(
                    conn,
                    user_id=retry_actor.id,
                    service="rewrite",
                    source_id=initial["id"],
                    units=1,
                    billing_round=4 if retry_role == "gap" else 3,
                )
                if retry_role in {"customer", "demoted"}:
                    raw.execute("UPDATE users SET role='customer' WHERE id='admin'")
            raw.commit()
        else:
            retry = rewrite.enqueue_script_rewrite_task(conn, actor=retry_actor, **args)
        assert retry["id"] == initial["id"] and retry["request_hash"] == initial["request_hash"]
        if retry_role in {"ambiguous", "bound_reopen"}:
            accept_operation(
                conn,
                user_id="admin",
                service="rewrite",
                source_id=initial["id"],
                units=1,
                billing_round=3,
            )
        invalid_chain = chain and retry_role in {"duplicate", "gap", "customer", "demoted"}
        if invalid_chain or retry_role in {"reconcile", "reopen", "bound_reopen", "ambiguous"}:
            from app.uncertain_auto_reopen import reopen_uncertain_script_rewrite_tasks
            from app.usage_billing import reconcile_operations

            raw.execute(
                "UPDATE script_rewrite_tasks SET status='SUBMISSION_UNCERTAIN',"
                "completed_at=now()-interval '2 hours'"
            )
            if invalid_chain or retry_role == "ambiguous":
                assert reconcile_operations(conn) == 0
                assert (
                    reopen_uncertain_script_rewrite_tasks(
                        conn, threshold_minutes=10, max_reopens=2
                    )["deferred"]
                    == 1
                )
                bills = raw.execute(
                    "SELECT billing_round,state FROM billing_operations ORDER BY billing_round"
                )
                if invalid_chain:
                    assert [tuple(bill) for bill in bills if bill["state"] == "PENDING"] == [
                        (4 if retry_role == "gap" else 3, "PENDING")
                    ]
                    return
                assert [tuple(bill) for bill in bills] == [
                    (1, "FAILED"),
                    (2, "PENDING"),
                    (3, "PENDING"),
                ]
                return
            if retry_role == "reconcile":
                assert reconcile_operations(conn) == 1
                assert reconcile_operations(conn) == 0
                assert raw.execute(
                    "SELECT count(*) FROM billing_operations WHERE state='FAILED'"
                ).fetchone()[0] == (3 if chain else 2)
                assert (
                    raw.execute(
                        "SELECT count(*) FROM wallets WHERE reserved_credits<>0"
                    ).fetchone()[0]
                    == 0
                )
                return
            assert (
                reopen_uncertain_script_rewrite_tasks(conn, threshold_minutes=10, max_reopens=2)[
                    "reopened"
                ]
                == 1
            )
        lease = rewrite.acquire_script_rewrite_task(conn, worker_id="retry")
        assert lease is not None
        rewrite.mark_script_rewrite_submission_started(conn, lease=lease)
        rewrite.complete_script_rewrite_task(
            conn,
            lease=lease,
            result=rewrite.ScriptRewriteResult(
                rewritten_text="新文案", provider="test", model="test"
            ),
        )
        assert lease.created_by_user_id == owner_id
        operations = [
            tuple(r)
            for r in raw.execute(
                "SELECT user_id,billing_round,state,charged_credits FROM billing_operations "
                "ORDER BY billing_round"
            )
        ]
        expected = [(owner.id, 1, "FAILED", 0)]
        if chain:
            expected.append(("admin", 2, "FAILED", 0))
        if retry_role in {"reopen", "bound_reopen"}:
            expected.append((retry_actor.id, len(expected) + 1, "FAILED", 0))
            if retry_role == "bound_reopen":
                expected.append((retry_actor.id, 3, "PENDING", 0))
            retry_actor = owner
        expected.append((retry_actor.id, len(expected) + 1, "SUCCEEDED", 2))
        assert operations == expected
        assert (
            raw.execute(
                "SELECT count(*) FROM billing_attempts a JOIN billing_operations o "
                "ON o.id=a.operation_id "
                "WHERE o.state='SUCCEEDED' AND o.user_id=%s",
                (retry_actor.id,),
            ).fetchone()[0]
            == 1
        )
