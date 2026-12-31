"""M7 全自动复刻路由：端点注册、总开关与人物预检（真库单测）.

路由是薄壳（参数校验 → 核心服务 → HTTP 映射）：核心状态机/资金闸门已在
test_replica_pipeline_* 套件覆盖。本套件验证三层：
- 六个端点已挂载到主应用（POST 发起 / GET 状态 / confirm / cancel /
  regenerate / accept-partial）；
- 总开关（runtime_settings.replica_pipeline_enabled，默认关）门禁新发起；
- 人物预检：归属链校验失败在**收费拆解之前**拒绝（方案 §0 拍板）。
"""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from pg_test_kit import (
    create_test_database,
    drop_test_database,
    require_pg_or_explicit_skip,
    upgrade_test_database_to_head,
)

from app import replica_pipeline as rp
from app.db_portable import BusinessConnection

DATABASE = "rplc_pipeline_routes_test"


def _scene_option() -> SimpleNamespace:
    return SimpleNamespace(
        persona_snapshot_json={
            "name": "工地",
            "appearance_constraints_json": {"appearance_type": "scene"},
        }
    )


def _seed_user(conn: BusinessConnection, user_id: str) -> None:
    conn.execute(
        "INSERT INTO users (id, username, display_name, role) VALUES (%s, %s, %s, 'customer') "
        "ON CONFLICT (id) DO NOTHING",
        (user_id, user_id, user_id),
    )


def _seed_pipeline_list_item(
    conn: BusinessConnection,
    *,
    owner: str,
    suffix: str,
    status: str = "FAILED",
    detail: dict[str, object] | None = None,
    source_filename: str | None = None,
) -> str:
    _seed_user(conn, owner)
    project_id = f"list-project-{suffix}"
    pipeline_id = f"list-pipeline-{suffix}"
    conn.execute(
        "INSERT INTO projects (id, owner_user_id, name) VALUES (%s, %s, %s)",
        (project_id, owner, "普通项目名"),
    )
    video_id = f"catalog-{suffix}"
    platform = "wechat_channels"
    if source_filename is not None:
        video_id = f"list-asset-{suffix}"
        platform = "upload"
        conn.execute(
            """
            INSERT INTO assets (id, project_id, kind, storage_uri, sha256, size_bytes,
                content_type, created_by_user_id, metadata_json)
            VALUES (%s, %s, 'VIDEO', %s, %s, 10, 'video/mp4', %s, %s)
            """,
            (
                video_id,
                project_id,
                f"cos://test/projects/{project_id}/uploads/{video_id}/{source_filename}",
                f"sha-{suffix}",
                owner,
                json.dumps({"original_filename": source_filename}),
            ),
        )
    conn.execute(
        """
        INSERT INTO replica_pipeline_tasks (
            id, owner_user_id, project_id, platform, video_id, request_hash,
            status, stage, character_version_id, project_fingerprint,
            idempotency_key, next_poll_at, stage_detail
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'character', %s, %s, now(), %s)
        """,
        (
            pipeline_id,
            owner,
            project_id,
            platform,
            video_id,
            f"hash-{suffix}",
            status,
            "first_frame:failed" if status == "FAILED" else "delivered",
            f"fingerprint-{suffix}",
            f"{owner}:key-{suffix}",
            json.dumps(detail or {}),
        ),
    )
    return pipeline_id


@pytest.fixture(scope="module", autouse=True)
def _require_pg() -> None:
    require_pg_or_explicit_skip()


@pytest.fixture(scope="module")
def dsn() -> Iterator[str]:
    dsn = create_test_database(DATABASE)
    upgrade_test_database_to_head(dsn)
    try:
        yield dsn
    finally:
        drop_test_database(DATABASE)


@pytest.fixture()
def biz(dsn: str) -> Iterator[BusinessConnection]:
    with psycopg.connect(dsn) as raw:
        yield BusinessConnection.postgres(raw)


def test_routes_registered_on_main_app() -> None:
    """六个端点挂在主应用上（方法+路径契约）.

    主应用的 include_router 是 lazy wrapper（_IncludedRouter），直接遍历
    app.routes 看不到子路由——用 OpenAPI schema 断言注册结果。
    """
    from app.main import app

    paths = app.openapi()["paths"]
    assert "post" in paths["/api/viral/replica-total-quote"]
    assert "post" in paths["/api/viral/replica-guide/seen"]
    assert "post" in paths["/api/viral/replica-pipelines"]
    assert "post" in paths["/api/viral/replica-pipelines/upload"]
    assert "get" in paths["/api/viral/replica-pipelines"]
    assert "get" in paths["/api/viral/replica-pipelines/active"]
    assert "get" in paths["/api/viral/replica-pipelines/{pipeline_id}"]
    assert "get" in paths["/api/control/replica-pipelines"]
    assert "patch" in paths["/api/viral/replica-pipelines/{pipeline_id}/title"]
    for suffix in ("confirm", "cancel", "regenerate", "accept-partial"):
        entry = paths[f"/api/viral/replica-pipelines/{{pipeline_id}}/{suffix}"]
        assert "post" in entry


def test_pipeline_read_contract_describes_shared_progress_and_optional_delivery() -> None:
    from app.main import app

    spec = app.openapi()
    schemas = spec["components"]["schemas"]
    for suffix, name in (("", "ReplicaPage"), ("/{pipeline_id}", "ReplicaDetail")):
        response = spec["paths"]["/api/viral/replica-pipelines" + suffix]["get"]["responses"]["200"]
        assert (
            response["content"]["application/json"]["schema"]["$ref"]
            == f"#/components/schemas/{name}"
        )
    assert schemas["ReplicaPage"]["properties"]["items"]["items"]["$ref"].endswith(
        "/ReplicaSummary"
    )
    summary = schemas["ReplicaSummary"]
    detail = schemas["ReplicaDetail"]
    for field in ("progress", "firstFrame", "failure", "projectId", "batchId"):
        assert summary["properties"][field] == detail["properties"][field]
    assert "deliverableCount" not in summary["required"]
    assert "stageDetail" not in summary["properties"] and "stageDetail" in detail["properties"]
    assert "feeSummary" not in summary["properties"] and "feeSummary" in detail["properties"]
    assert "delivery" not in summary["properties"] and "delivery" not in detail["required"]
    assert detail["properties"]["delivery"]["$ref"].endswith("/BatchDelivery")


def test_pipeline_list_is_owner_scoped_paginated_and_uses_source_filename(
    biz: BusinessConnection,
) -> None:
    from app.auth import CurrentUser
    from app.replica_pipeline_routes import list_replica_pipelines

    owner = "pipeline-list-owner"
    other = "pipeline-list-other"
    first_id = _seed_pipeline_list_item(
        biz,
        owner=owner,
        suffix="filename-a",
        detail={"sourceDurationMs": 15_000},
        source_filename="一家四口参观乡墅.mp4",
    )
    second_id = _seed_pipeline_list_item(
        biz,
        owner=owner,
        suffix="filename-b",
        detail={
            "sourceTitle": "受理时冻结标题",
            "totalAuthorization": {"durationSeconds": 24},
        },
    )
    _seed_pipeline_list_item(biz, owner=other, suffix="hidden")
    actor = CurrentUser(id=owner, username=owner, display_name=owner, role="customer")

    first_page = list_replica_pipelines(biz, actor, limit=1)
    assert first_page["total"] == 2
    assert len(first_page["items"]) == 1
    assert first_page["nextCursor"]
    second_page = list_replica_pipelines(biz, actor, limit=1, cursor=str(first_page["nextCursor"]))
    returned = [first_page["items"][0], second_page["items"][0]]
    assert {item["id"] for item in returned} == {first_id, second_id}
    assert {item["title"] for item in returned} == {
        "一家四口参观乡墅",
        "受理时冻结标题",
    }
    assert all(item["progress"]["total"] == 5 for item in returned)
    assert {item["durationSeconds"] for item in returned} == {15, 24}
    assert second_page["nextCursor"] is None


def test_pipeline_list_and_detail_carry_the_bound_character_version(
    biz: BusinessConnection,
) -> None:
    """一键失败转手动要沿用一键选定的角色：列表与详情都把角色版本带回去。

    一键要到首帧阶段才把角色写到项目上，在拆解阶段失败的管线从没写过；
    不带回去，手动页就不知道该沿用谁（2026-12-19 生产样本）。
    """
    from app.auth import CurrentUser
    from app.replica_pipeline_routes import (
        list_replica_pipelines,
        read_replica_pipeline,
    )

    owner = "pipeline-character-owner"
    pipeline_id = _seed_pipeline_list_item(biz, owner=owner, suffix="character")
    actor = CurrentUser(id=owner, username=owner, display_name=owner, role="customer")

    listed = list_replica_pipelines(biz, actor)["items"][0]
    detail = read_replica_pipeline(pipeline_id, biz, actor)
    assert listed["characterVersionId"] == "character"
    assert detail["characterVersionId"] == "character"


def test_pipeline_list_can_be_scoped_to_one_project(
    biz: BusinessConnection,
) -> None:
    """复刻页按项目查一键记录，拿它冻结的角色版本来沿用：只返回该项目的管线。

    以库为准，不靠导航带过来的一次性意图——客户刷新页面或隔天从项目列表
    再进来，同一项目照样能沿用。
    """
    from app.auth import CurrentUser
    from app.replica_pipeline_routes import list_replica_pipelines

    owner = "pipeline-scope-owner"
    _seed_pipeline_list_item(biz, owner=owner, suffix="scope-a")
    second_id = _seed_pipeline_list_item(biz, owner=owner, suffix="scope-b")
    actor = CurrentUser(id=owner, username=owner, display_name=owner, role="customer")

    scoped = list_replica_pipelines(biz, actor, project_id="list-project-scope-b")
    assert [item["id"] for item in scoped["items"]] == [second_id]
    assert scoped["total"] == 1
    assert list_replica_pipelines(biz, actor)["total"] == 2


def test_pipeline_list_rejects_cursor_with_invalid_timestamp(
    biz: BusinessConnection,
) -> None:
    from fastapi import HTTPException

    from app.auth import CurrentUser
    from app.replica_pipeline_routes import list_replica_pipelines

    owner = "pipeline-list-invalid-cursor"
    _seed_user(biz, owner)
    cursor = (
        base64.urlsafe_b64encode(json.dumps(["not-a-timestamp", "pipeline-id"]).encode())
        .decode()
        .rstrip("=")
    )
    actor = CurrentUser(id=owner, username=owner, display_name=owner, role="customer")

    with pytest.raises(HTTPException) as rejected:
        list_replica_pipelines(biz, actor, cursor=cursor)
    assert rejected.value.status_code == 422
    assert rejected.value.detail["code"] == "REPLICA_PIPELINE_CURSOR_INVALID"


def test_pipeline_list_and_detail_expose_safe_first_frame_failure(
    biz: BusinessConnection,
) -> None:
    from app.auth import CurrentUser
    from app.replica_pipeline_routes import list_replica_pipelines, read_replica_pipeline

    owner = "pipeline-first-frame-owner"
    pipeline_id = _seed_pipeline_list_item(
        biz,
        owner=owner,
        suffix="quality",
        detail={
            "sourceTitle": "多人开场参考视频",
            "failureCode": "FIRST_FRAME_QUALITY_REJECTED",
            "failureMessage": "首帧候选未通过质检。",
            "retryable": False,
            "firstFrame": {
                "substage": "candidates",
                "sourceFrameAssetId": "opening-quality",
                "expectedPersonCount": 4,
            },
        },
    )
    biz.execute(
        "INSERT INTO viral_videos (platform, video_id, title, cover_key) "
        "VALUES ('wechat_channels', 'catalog-quality', '原片', 'viral/test-cover.jpg')"
    )
    project_id = "list-project-quality"
    version_id = "list-first-frame-version"
    task_id = "list-first-frame-task"
    candidate_payload = {
        "candidates": [
            {
                "asset_id": "candidate-rejected",
                "provider_task_id": "must-not-leak",
                "quality": {
                    "passed": False,
                    "issue_codes": [
                        "PERSON_COUNT_INVALID",
                        "OUTFIT_MISMATCH",
                        "OTHER_PEOPLE_CHANGED",
                    ],
                    "inspection": {"person_count": 3, "notes": ["内部识别细节不对外"]},
                },
            },
            {"asset_id": "candidate-unchecked", "quality": {}},
        ]
    }
    biz.execute(
        """
        INSERT INTO versions (
            id, project_id, kind, version_number, payload_json, created_by_user_id
        )
        VALUES (%s, %s, 'first_frame_candidates', 1, %s, %s)
        """,
        (version_id, project_id, json.dumps(candidate_payload), owner),
    )
    biz.execute(
        """
        INSERT INTO first_frame_tasks (id, created_by_user_id, idempotency_key,
            request_hash, request_json, status, project_id, result_version_id)
        VALUES (%s, %s, %s, %s, '{}', 'SUCCEEDED', %s, %s)
        """,
        (task_id, owner, "first-frame-key", "first-frame-hash", project_id, version_id),
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET first_frame_task_id = %s WHERE id = %s",
        (task_id, pipeline_id),
    )
    actor = CurrentUser(id=owner, username=owner, display_name=owner, role="customer")

    item = list_replica_pipelines(biz, actor)["items"][0]
    detail = read_replica_pipeline(pipeline_id, biz, actor)
    for payload in (item, detail):
        assert payload["title"] == "多人开场参考视频"
        assert payload["sourceFrameAssetId"] == "opening-quality"
        assert payload["coverUrl"] == "/api/viral/covers/wechat_channels/catalog-quality"
        assert payload["progress"] == {"step": 3, "total": 5, "label": "待处理 · 首帧未通过"}
        assert payload["failure"] == {
            "code": "FIRST_FRAME_QUALITY_REJECTED",
            "message": "首帧候选未通过质检。",
            "retryable": False,
        }
        assert payload["firstFrame"]["generatedCount"] == 2
        assert payload["firstFrame"]["checkedCount"] == 1
        assert payload["firstFrame"]["passedCount"] == 0
        candidates = payload["firstFrame"]["candidates"]
        assert candidates[0] == {
            "assetId": "candidate-rejected",
            "state": "rejected",
            "issueCodes": [
                "PERSON_COUNT_INVALID",
                "OUTFIT_MISMATCH",
                "OTHER_PEOPLE_CHANGED",
            ],
            "issues": [
                "画面人数与原镜头不一致（原片 4 人，候选 3 人）",
                "目标人物服装不符",
                "其他人物的数量、外观或位置发生变化",
            ],
        }
        assert "provider_task_id" not in str(payload)
        assert "内部识别细节" not in str(payload)

    # 用户在原项目重新选图后，复刻卡片只能显示当前可选的那一批。
    biz.execute(
        "INSERT INTO versions (id, project_id, kind, version_number, "
        "payload_json, created_by_user_id) "
        "VALUES ('new-pool', %s, 'first_frame_candidates', 2, %s, %s)",
        (
            project_id,
            json.dumps(
                {
                    "candidates": [
                        {"asset_id": "new-choice", "quality": {"passed": True}},
                        {"asset_id": "excluded", "quality": {"passed": True}},
                    ]
                }
            ),
            owner,
        ),
    )
    for allowed in (["new-choice"], []):
        review = {"candidatesVersionId": "new-pool", "assetIds": allowed}
        biz.execute(
            "UPDATE replica_pipeline_tasks SET status='FIRST_FRAMING', "
            "next_poll_at=now() + interval '1 day', "
            "stage_detail=jsonb_set(stage_detail, '{firstFrame,review}', %s::jsonb) WHERE id=%s",
            (json.dumps(review), pipeline_id),
        )
        for item in (
            list_replica_pipelines(biz, actor)["items"][0],
            read_replica_pipeline(pipeline_id, biz, actor),
        ):
            frame = item["firstFrame"]
            assert frame["candidatesVersionId"] == "new-pool"
            assert [candidate["assetId"] for candidate in frame["candidates"]] == allowed
            assert frame["generatedCount"] == frame["passedCount"] == len(allowed)


def test_first_frame_issue_messages_explain_review_band_and_overlay_text():
    """身份分 0.70~0.78 是「待人工确认」而非身份不符；文字问题只指叠加字幕。"""
    from app.replica_pipeline_routes import _FIRST_FRAME_ISSUE_MESSAGES

    assert "人工确认" in _FIRST_FRAME_ISSUE_MESSAGES["IDENTITY_REVIEW"]
    assert "字幕" in _FIRST_FRAME_ISSUE_MESSAGES["TEXT_DETECTED"]
    assert "标识" not in _FIRST_FRAME_ISSUE_MESSAGES["TEXT_DETECTED"]


@pytest.mark.parametrize(
    ("stage", "expected_step"),
    [
        ("import:failed", 1),
        ("analyze:failed", 2),
        ("script:failed", 2),
        ("first_frame:failed", 3),
        ("compose:failed", 3),
        ("confirm:failed", 3),
        ("generate:failed", 4),
        ("deliver:failed", 5),
        ("unknown:failed", 0),
    ],
)
def test_failed_progress_uses_last_known_pipeline_stage(stage: str, expected_step: int) -> None:
    from app.replica_pipeline_routes import _failed_progress

    assert _failed_progress(stage, None) == (expected_step, "待处理")
    assert _failed_progress(stage, "FIRST_FRAME_QUALITY_REJECTED") == (
        3,
        "待处理 · 首帧未通过",
    )


def _seed_pipeline_waiting_for_first_frame_choice(
    biz: BusinessConnection, *, suffix: str, review: dict[str, object]
) -> tuple[str, str]:
    owner = f"pipeline-choice-owner-{suffix}"
    pipeline_id = _seed_pipeline_list_item(
        biz,
        owner=owner,
        suffix=suffix,
        status=rp.STATUS_FIRST_FRAMING,
        detail={"sourceTitle": "等待选首帧的原片", "firstFrame": {"substage": "candidates"}},
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail = stage_detail || %s::jsonb WHERE id = %s",
        (json.dumps({"firstFrame": {"review": review}}), pipeline_id),
    )
    # firstFrame 细节只在首帧任务已回填时对外暴露。
    task_id = f"choice-first-frame-task-{suffix}"
    biz.execute(
        "INSERT INTO first_frame_tasks (id, created_by_user_id, idempotency_key, "
        "request_hash, request_json, status, project_id) "
        "VALUES (%s, %s, %s, %s, '{}', 'SUCCEEDED', %s)",
        (task_id, owner, f"choice-key-{suffix}", "choice-hash", f"list-project-{suffix}"),
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET first_frame_task_id = %s WHERE id = %s",
        (task_id, pipeline_id),
    )
    # 这两条只用来读状态摘要：不让 worker 领取，免得干扰本文件后面的领取类用例。
    biz.execute(
        "UPDATE replica_pipeline_tasks SET next_poll_at = now() + interval '1 day', "
        "locked_until = now() + interval '1 day' WHERE id = %s",
        (pipeline_id,),
    )
    return pipeline_id, owner


def test_pipeline_waiting_for_first_frame_choice_tells_customer_to_pick(
    biz: BusinessConnection,
) -> None:
    """轮到客户选首帧时，进度文案要明说；输入变化后提示需要重新选定。"""
    from app.auth import CurrentUser
    from app.replica_pipeline_routes import read_replica_pipeline

    pipeline_id, owner = _seed_pipeline_waiting_for_first_frame_choice(
        biz,
        suffix="pick",
        review={"candidatesVersionId": "cands-1", "assetIds": ["a-1", "a-2"]},
    )
    # 自动重试叫停过：候选卡片要说明为什么不再自动生成，否则客户以为流水线卡住。
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail = jsonb_set(stage_detail, "
        "'{firstFrame,autoRetryStopped}', %s::jsonb) WHERE id = %s",
        ('"STRUCTURAL_QUALITY_FAILURE"', pipeline_id),
    )
    payload = read_replica_pipeline(
        pipeline_id, biz, CurrentUser(id=owner, username=owner, display_name=owner, role="customer")
    )
    assert payload["progress"] == {"step": 3, "total": 5, "label": "请选择首帧"}
    assert payload["stageDetail"]["firstFrame"]["review"]["assetIds"] == ["a-1", "a-2"]
    assert payload["needsAction"] == "first_frame_choice"
    assert payload["firstFrame"]["autoRetryStopped"] == "STRUCTURAL_QUALITY_FAILURE"

    stale_id, stale_owner = _seed_pipeline_waiting_for_first_frame_choice(
        biz,
        suffix="stale",
        review={"candidatesVersionId": "cands-1", "assetIds": [], "inputsChanged": True},
    )
    payload = read_replica_pipeline(
        stale_id,
        biz,
        CurrentUser(
            id=stale_owner, username=stale_owner, display_name=stale_owner, role="customer"
        ),
    )
    assert payload["progress"] == {"step": 3, "total": 5, "label": "等待重新选定首帧"}
    assert payload["stageDetail"]["firstFrame"]["review"]["inputsChanged"] is True
    assert payload["needsAction"] == "first_frame_choice"
    assert "autoRetryStopped" not in payload["firstFrame"]
    biz.execute(
        "DELETE FROM replica_pipeline_tasks WHERE owner_user_id = ANY(%s)",
        ([owner, stale_owner],),
    )


def test_pipeline_first_frame_pending_reconcile_is_not_a_customer_todo(
    biz: BusinessConnection,
) -> None:
    """首帧任务结果待核对期间不带选图待办：等待标记是观察期满时写下的，卡片此时
    显示的是待核对状态、没有选图入口，客户收到提醒也做不了（评审 F08）。"""
    from app.auth import CurrentUser
    from app.replica_pipeline_routes import read_replica_pipeline

    owner = "pipeline-choice-owner-reconcile"
    pipeline_id, _ = _seed_pipeline_waiting_for_first_frame_choice(
        biz,
        suffix="reconcile",
        review={"candidatesVersionId": "cands-1", "assetIds": ["a-1"]},
    )

    def payload() -> dict[str, object]:
        return read_replica_pipeline(
            pipeline_id,
            biz,
            CurrentUser(id=owner, username=owner, display_name=owner, role="customer"),
        )

    assert payload()["needsAction"] == "first_frame_choice"
    biz.execute(
        "UPDATE first_frame_tasks SET status = 'SUBMISSION_UNCERTAIN' WHERE id = %s",
        ("choice-first-frame-task-reconcile",),
    )
    uncertain = payload()
    assert "needsAction" not in uncertain
    assert uncertain["firstFrame"]["reviewState"] == "submission_uncertain"
    assert uncertain["progress"]["label"] == "首帧结果待核对"

    biz.execute(
        "UPDATE first_frame_tasks SET status = 'SUCCEEDED' WHERE id = %s",
        ("choice-first-frame-task-reconcile",),
    )
    assert payload()["needsAction"] == "first_frame_choice"
    biz.execute("DELETE FROM replica_pipeline_tasks WHERE owner_user_id = %s", (owner,))


def test_pipeline_temporary_wait_after_watch_timeout_is_never_a_customer_todo(
    biz: BusinessConnection,
) -> None:
    """观察超时留下的等待是临时的：首帧任务还在待核对时不算待办；管理员恢复核对后、
    流水线重新裁决之前（子任务已经有了新状态、review 还在）也不能变成待办——否则
    客户刚按提醒选了图，随后的自动裁决会把它盖掉。详情里同样不暴露 review，卡片
    就不会摆出候选；真正的裁决转人工（不带来源）后才开放（评审 R3-02）。"""
    from app.auth import CurrentUser
    from app.replica_pipeline_routes import (
        _FIRST_FRAME_PUBLIC_KEYS,
        _pipeline_summary_select,
        read_replica_pipeline,
    )

    pipeline_id, owner = _seed_pipeline_waiting_for_first_frame_choice(
        biz,
        suffix="tempwait",
        # 候选版本号必须是真实存在的版本：摘要 SQL 直接按库里的 review.candidatesVersionId
        # 关联版本载荷，只摘掉投影里的 review 挡不住它把旧候选摆出来（评审 R5-05）。版本里
        # 也得真有候选——空载荷的版本会让「摘要不摆候选」的断言形同虚设（评审 R6-04）。
        review={"candidatesVersionId": "cands-tempwait", "assetIds": ["a-1"]},
    )
    task_id = "choice-first-frame-task-tempwait"
    biz.execute(
        "INSERT INTO versions (id, project_id, kind, version_number, payload_json, "
        "created_by_user_id) VALUES ('cands-tempwait', %s, 'first_frame_candidates', 1, %s, %s)",
        (
            "list-project-tempwait",
            json.dumps(
                {
                    "candidates": [
                        {
                            "asset_id": "a-1",
                            "quality": {"passed": False, "issue_codes": ["OUTFIT_MISMATCH"]},
                        }
                    ]
                }
            ),
            owner,
        ),
    )
    # jsonb 的 || 是浅合并，合并 firstFrame 会把 review 整个替换掉：按键写入。
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail = jsonb_set(jsonb_set(stage_detail, "
        "'{firstFrame,reviewReason}', to_jsonb(%s::text)), '{firstFrame,reviewSince}', "
        "to_jsonb(%s::text)) WHERE id = %s",
        (rp.FIRST_FRAME_REVIEW_REASON_UNCERTAIN_TIMEOUT, "2026-12-01T00:00:00+00:00", pipeline_id),
    )

    def payload() -> dict[str, object]:
        return read_replica_pipeline(
            pipeline_id,
            biz,
            CurrentUser(id=owner, username=owner, display_name=owner, role="customer"),
        )

    def set_task_status(status: str) -> None:
        biz.execute("UPDATE first_frame_tasks SET status = %s WHERE id = %s", (status, task_id))

    def joined_version() -> object:
        """摘要 SQL 实际关联到的候选版本：临时等待时应在 SQL 层就不关联（评审 R6-03）。"""
        row = biz.execute(_pipeline_summary_select("p.id = %s"), (pipeline_id,)).fetchone()
        return row["first_frame_result_version_id"]

    def set_review(review: dict[str, object]) -> None:
        biz.execute(
            "UPDATE replica_pipeline_tasks SET stage_detail = jsonb_set(stage_detail, "
            "'{firstFrame,review}', %s::jsonb) WHERE id = %s",
            (json.dumps(review), pipeline_id),
        )

    set_task_status("SUBMISSION_UNCERTAIN")
    during_watch = payload()
    assert "needsAction" not in during_watch
    assert during_watch["progress"]["label"] == "首帧结果待核对"
    assert "review" not in during_watch["stageDetail"]["firstFrame"]
    assert not during_watch["firstFrame"]["candidates"]
    assert during_watch["firstFrame"]["candidatesVersionId"] is None
    assert joined_version() is None

    # 管理员核对结束、流水线还没跑到下一轮：子任务已经不是待核对，旧的等待标记还在。
    for status in ("FAILED", "SUCCEEDED", "PENDING", "RUNNING"):
        set_task_status(status)
        gap = payload()
        assert "needsAction" not in gap, status
        assert gap["progress"]["label"] not in ("请选择首帧", "等待重新选定首帧"), status
        exposed = gap["stageDetail"]["firstFrame"]
        assert "review" not in exposed, status
        assert "reviewSince" not in exposed, status
        # 摘要也不按临时等待摆候选：核对出了新结果（子任务 SUCCEEDED）的那一瞬间也一样。
        assert not gap["firstFrame"]["candidates"], status
        assert gap["firstFrame"]["candidatesVersionId"] is None, status
        assert joined_version() is None, status

    # 只经子任务自己的 result_version_id 命中候选版本（review 里没有版本号）：临时等待
    # 同样不读。
    biz.execute(
        "UPDATE first_frame_tasks SET status = 'SUCCEEDED', result_version_id = 'cands-tempwait' "
        "WHERE id = %s",
        (task_id,),
    )
    set_review({"assetIds": ["a-1"]})
    via_result = payload()
    assert not via_result["firstFrame"]["candidates"]
    assert via_result["firstFrame"]["candidatesVersionId"] is None
    assert joined_version() is None

    # 流水线跑过恢复那一轮、任务重新在途：临时等待已清，裁决标记只留在库里，详情对外
    # 一概不给（评审 R4-03）；首帧编排状态（预算计数、叫停补发标记、问题码、任务号、
    # 转人工的确认起点……）同样只留在库里——对外按白名单给字段（评审 R5-04）。源画面的
    # 展示信息（开场镜头说明、时间点、是否沿用原开场）是卡片实际读取的，必须还在
    # （评审 R6-02：白名单漏一个就是展示回归）。
    row = biz.execute(
        "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
    ).fetchone()
    resumed = row["stage_detail"]["firstFrame"]
    resumed["uncertainWaitResolvedSince"] = resumed.pop("reviewSince")
    resumed.pop("review", None)
    resumed.pop("reviewReason", None)
    resumed.update(
        {
            "substage": "candidates",
            "sourceFrameAssetId": "source-frame-asset",
            "sourceFrameTimeSeconds": 1.5,
            "openingShot": {"scene": "乡墅前庭", "subject": "讲解者", "action": "走向镜头"},
            "preservedOpening": False,
            "candidateGuidance": "修正要求原文",
            "selectionNotBefore": "2026-12-01T00:00:00+00:00",
            "compensatedRetried": True,
            "candidateTaskCompensated": True,
            "lastIssueCodes": ["OUTFIT_MISMATCH"],
            "structuralRejections": 2,
            "paidCandidateTasks": 3,
            "freeCandidateTasks": 1,
            "candidateTaskId": task_id,
            "uncertainSince": "2026-12-01T00:00:00+00:00",
            "uncertainTaskId": task_id,
            "qualityAvailable": True,
            "expectedPersonCount": 2,
            "candidatesVersionId": "cands-tempwait",
            "reviewRequired": False,
            "sourceFrameTaskId": "source-task",
            "sourceFrameSelectionVersionId": "source-selection",
        }
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail = %s WHERE id = %s",
        (json.dumps(row["stage_detail"]), pipeline_id),
    )
    set_task_status("PENDING")
    after_resume = payload()
    assert "needsAction" not in after_resume
    exposed = after_resume["stageDetail"]["firstFrame"]
    assert exposed == {
        "substage": "candidates",
        "sourceFrameAssetId": "source-frame-asset",
        "sourceFrameTimeSeconds": 1.5,
        "openingShot": {"scene": "乡墅前庭", "subject": "讲解者", "action": "走向镜头"},
        "preservedOpening": False,
    }
    assert set(exposed) <= set(_FIRST_FRAME_PUBLIC_KEYS)

    # 正向对照（评审 R6-04）：真正的裁决转人工不带来源，这时才轮到客户——候选来自真实
    # 版本载荷，带质检原话，证明夹具里的版本确实能被摘要 SQL 关联到。
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail = jsonb_set(stage_detail, "
        "'{firstFrame,reviewReason}', 'null'::jsonb) WHERE id = %s",
        (pipeline_id,),
    )
    set_review({"candidatesVersionId": "cands-tempwait", "assetIds": ["a-1"]})
    set_task_status("FAILED")
    real_wait = payload()
    assert real_wait["needsAction"] == "first_frame_choice"
    assert real_wait["progress"]["label"] == "请选择首帧"
    assert joined_version() == "cands-tempwait"
    assert real_wait["firstFrame"]["candidates"] == [
        {
            "assetId": "a-1",
            "state": "rejected",
            "issueCodes": ["OUTFIT_MISMATCH"],
            "issues": ["目标人物服装不符"],
        }
    ]
    # review 里没有版本号时经子任务自己的 result_version_id 关联：同一份真实载荷。
    biz.execute(
        "UPDATE first_frame_tasks SET result_version_id = 'cands-tempwait' WHERE id = %s",
        (task_id,),
    )
    set_review({"assetIds": ["a-1"]})
    via_result = payload()
    assert via_result["firstFrame"]["candidatesVersionId"] == "cands-tempwait"
    assert via_result["firstFrame"]["candidates"][0]["issues"] == ["目标人物服装不符"]
    biz.execute("DELETE FROM replica_pipeline_tasks WHERE owner_user_id = %s", (owner,))


@pytest.mark.parametrize(
    ("status", "detail", "expected"),
    [
        (rp.STATUS_ANALYZING, {"storyboardReview": {"issues": []}}, "storyboard_review"),
        (rp.STATUS_ANALYZING, {}, None),
        (rp.STATUS_AWAIT_CONFIRM, {}, "confirm_quote"),
        (rp.STATUS_FIRST_FRAMING, {"firstFrame": {"substage": "candidates"}}, None),
        (rp.STATUS_GENERATING, {}, None),
    ],
)
def test_summary_flags_only_the_waits_that_need_the_customer(
    biz: BusinessConnection, status: str, detail: dict[str, object], expected: str | None
) -> None:
    """needsAction 只标「客户不动就一直等」的三种等待；机器自己在跑的等待不算，
    任务中心与消息中心据此区分「待你处理」和「处理中」。"""
    from app.auth import CurrentUser
    from app.replica_pipeline_routes import read_replica_pipeline

    owner = f"needs-action-owner-{status}-{expected or 'none'}"
    pipeline_id = _seed_pipeline_list_item(
        biz,
        owner=owner,
        suffix=f"needs-{status}-{expected or 'none'}",
        status=status,
        detail=detail,
    )
    payload = read_replica_pipeline(
        pipeline_id, biz, CurrentUser(id=owner, username=owner, display_name=owner, role="customer")
    )
    if expected is None:
        assert "needsAction" not in payload
    else:
        assert payload["needsAction"] == expected
    biz.execute("DELETE FROM replica_pipeline_tasks WHERE owner_user_id = %s", (owner,))


def test_confirming_first_frame_wakes_pipeline_waiting_for_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """人工选定首帧的接口要唤醒等选图的编排任务；流水线自己的自动选定不唤醒。"""
    from contextlib import contextmanager
    from types import SimpleNamespace

    from app import first_frame_routes as routes
    from app.first_frame_routes import ConfirmFirstFrameRequest

    woken: list[str] = []
    monkeypatch.setattr(
        rp,
        "wake_first_frame_review",
        lambda conn, *, project_id: woken.append(project_id) or 1,
    )
    monkeypatch.setattr(routes.VersionResponse, "from_row", lambda row: {"id": row["id"]})

    class _FakeDb:
        @contextmanager
        def write(self):
            yield object(), SimpleNamespace(id="u-1")

    def _confirm(review_mode: str) -> dict[str, object]:
        selection = {
            "id": f"sel-{review_mode}",
            "payload_json": json.dumps({"review_mode": review_mode}),
        }
        monkeypatch.setattr(routes, "confirm_first_frame", lambda conn, **kwargs: selection)
        return routes.confirm_project_first_frame(
            "proj-wake",
            ConfirmFirstFrameRequest(first_frame_asset_id="a-1"),
            _FakeDb(),
        )

    assert _confirm("HUMAN_CONFIRMATION") == {"id": "sel-HUMAN_CONFIRMATION"}
    assert woken == ["proj-wake"]
    assert _confirm("AUTO_PIPELINE") == {"id": "sel-AUTO_PIPELINE"}
    assert woken == ["proj-wake"]


def test_task_reference_route_covers_replica_pipeline() -> None:
    """客户错误编号接口覆盖编排任务：类型与归属列已登记。"""
    from typing import get_args

    from app.task_diagnostic_routes import SOURCES, TaskType

    assert "REPLICA_PIPELINE" in get_args(TaskType)
    assert SOURCES["REPLICA_PIPELINE"] == ("replica_pipeline_tasks task", "task.owner_user_id")


def test_admin_replica_pipeline_list_filters_searches_and_paginates(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """管理端编排任务只读列表：状态筛选、关键词检索、分页与非法状态拒绝。"""
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.admin_replica_pipeline_routes import list_admin_replica_pipelines
    from app.db_pg import DATABASE_URL_ENV, close_pg_pool

    owner = "admin-pipeline-owner"
    # 管理端端点自开事务：种子行用自动提交连接写入，确保对新连接可见。
    with psycopg.connect(dsn, autocommit=True) as raw:
        seed = BusinessConnection.postgres(raw)
        failed = _seed_pipeline_list_item(
            seed,
            owner=owner,
            suffix="admin-failed",
            status="FAILED",
            detail={
                "sourceTitle": "管理端可见的失败任务",
                "failureCode": "FIRST_FRAME_OPENING_UNVERIFIED",
                "failureMessage": "请标明人物。",
                "retryable": False,
            },
        )
        delivered = _seed_pipeline_list_item(
            seed,
            owner=owner,
            suffix="admin-delivered",
            status="DELIVERED",
            detail={"sourceTitle": "管理端可见的交付任务"},
        )
    actor = SimpleNamespace(id="admin_u", role="admin")
    close_pg_pool()
    monkeypatch.setenv(DATABASE_URL_ENV, dsn)
    try:
        page = list_admin_replica_pipelines(actor, status=None, q=owner, limit=50, offset=0)
        assert page["total"] == 2
        assert {item["id"] for item in page["items"]} == {failed, delivered}
        assert page["statusCounts"]["FAILED"] >= 1 and page["statusCounts"]["DELIVERED"] >= 1
        by_id = {item["id"]: item for item in page["items"]}
        assert by_id[failed]["ownerUsername"] == owner
        assert by_id[failed]["title"] == "管理端可见的失败任务"
        assert by_id[failed]["failureCode"] == "FIRST_FRAME_OPENING_UNVERIFIED"
        assert by_id[failed]["failureMessage"] == "请标明人物。"
        assert by_id[failed]["status"] == "FAILED"
        assert by_id[delivered]["failureCode"] is None

        only_failed = list_admin_replica_pipelines(
            actor, status="FAILED", q=owner, limit=50, offset=0
        )
        assert [item["id"] for item in only_failed["items"]] == [failed]

        second = list_admin_replica_pipelines(actor, status=None, q=owner, limit=1, offset=1)
        assert second["total"] == 2 and len(second["items"]) == 1

        with pytest.raises(HTTPException) as invalid:
            list_admin_replica_pipelines(actor, status="NOT_A_STATUS", q=owner, limit=50, offset=0)
        assert invalid.value.status_code == 422
        assert invalid.value.detail["code"] == "REPLICA_PIPELINE_STATUS_INVALID"
    finally:
        close_pg_pool()


def test_admin_replica_pipeline_list_shows_first_frame_budget_and_wait(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-12-30：一条复刻连做 5 张首帧后等客户选图三个多小时，管理端列表只显示
    「准备首帧」——看不出预算已烧完、自动重试已叫停，也看不出等了多久。"""
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from app.admin_replica_pipeline_routes import list_admin_replica_pipelines
    from app.db_pg import DATABASE_URL_ENV, close_pg_pool

    owner = "admin-first-frame-owner"
    since = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    with psycopg.connect(dsn, autocommit=True) as raw:
        seed = BusinessConnection.postgres(raw)
        waiting = _seed_pipeline_list_item(
            seed,
            owner=owner,
            suffix="admin-waiting",
            status=rp.STATUS_FIRST_FRAMING,
            detail={
                "sourceTitle": "等客户选首帧",
                "firstFrame": {
                    "substage": "candidates",
                    "paidCandidateTasks": 3,
                    "freeCandidateTasks": 2,
                    "structuralRejections": 2,
                    "autoRetryStopped": "STRUCTURAL_QUALITY_FAILURE",
                    "reviewSince": since,
                    "review": {"candidatesVersionId": "c-1", "assetIds": ["a-1"]},
                },
            },
        )
        progressing = _seed_pipeline_list_item(
            seed,
            owner=f"{owner}-2",
            suffix="admin-progressing",
            status=rp.STATUS_FIRST_FRAMING,
            detail={
                "sourceTitle": "还在出图",
                "firstFrame": {
                    "substage": "candidates",
                    "paidCandidateTasks": 1,
                    "reviewSince": since,
                },
            },
        )
        # 等待期间超过执行期限失败：失败收口按 JSONB 合并写入，等待标记与起点都
        # 会残留在 stage_detail 里，但客户已经无从选图。
        failed = _seed_pipeline_list_item(
            seed,
            owner=f"{owner}-3",
            suffix="admin-expired-wait",
            status=rp.STATUS_FAILED,
            detail={
                "sourceTitle": "等选图时超时失败",
                "failureCode": "REPLICA_EXECUTION_DEADLINE",
                "firstFrame": {
                    "substage": "candidates",
                    "paidCandidateTasks": 3,
                    "reviewSince": since,
                    "review": {"candidatesVersionId": "c-1", "assetIds": ["a-1"]},
                    "structuralRejections": 2,
                    "autoRetryStopped": "STRUCTURAL_QUALITY_FAILURE",
                },
            },
        )
        # 观察超时留下的临时等待：管理员恢复核对只改子任务，流水线下一轮才重新裁决；
        # 在那之前不报「等客户选图」，等待起点也不展示（评审 R3-02）。
        temp_wait = _seed_pipeline_list_item(
            seed,
            owner=f"{owner}-4",
            suffix="admin-temp-wait",
            status=rp.STATUS_FIRST_FRAMING,
            detail={
                "sourceTitle": "观察超时留下的临时等待",
                "firstFrame": {
                    "substage": "candidates",
                    "paidCandidateTasks": 2,
                    "reviewSince": since,
                    "review": {"candidatesVersionId": "c-1", "assetIds": ["a-1"]},
                    "reviewReason": rp.FIRST_FRAME_REVIEW_REASON_UNCERTAIN_TIMEOUT,
                },
            },
        )
    actor = SimpleNamespace(id="admin_u", role="admin")
    close_pg_pool()
    monkeypatch.setenv(DATABASE_URL_ENV, dsn)
    try:
        page = list_admin_replica_pipelines(actor, status=None, q=owner, limit=50, offset=0)
    finally:
        close_pg_pool()
    assert {item["id"] for item in page["items"]} == {
        waiting,
        progressing,
        failed,
        temp_wait,
    }
    by_id = {item["id"]: item for item in page["items"]}
    assert by_id[waiting]["needsAction"] == "first_frame_choice"
    assert by_id[waiting]["firstFrame"] == {
        "paidCandidateTasks": 3,
        "freeCandidateTasks": 2,
        "structuralRejections": 2,
        "autoRetryStopped": "STRUCTURAL_QUALITY_FAILURE",
        "awaitingChoiceSince": since,
    }
    # 还没轮到客户：即使 stage_detail 里残留起点，也不报「等选图」。
    assert by_id[progressing]["needsAction"] is None
    assert by_id[progressing]["firstFrame"] == {
        "paidCandidateTasks": 1,
        "freeCandidateTasks": 0,
        "structuralRejections": 0,
        "autoRetryStopped": None,
        "awaitingChoiceSince": None,
    }
    # 已失败的任务：等待标记残留也不显示「等客户选图」（评审 F09）；连击与「已叫停」
    # 也只在首帧阶段才算现状，终态不展示（评审 R2-05）。
    assert by_id[failed]["needsAction"] is None
    assert by_id[failed]["firstFrame"] == {
        "paidCandidateTasks": 3,
        "freeCandidateTasks": 0,
        "structuralRejections": 0,
        "autoRetryStopped": None,
        "awaitingChoiceSince": None,
    }
    # 临时等待：review 与起点都在，但不等客户、也不报等待时长。
    assert by_id[temp_wait]["needsAction"] is None
    assert by_id[temp_wait]["firstFrame"] == {
        "paidCandidateTasks": 2,
        "freeCandidateTasks": 0,
        "structuralRejections": 0,
        "autoRetryStopped": None,
        "awaitingChoiceSince": None,
    }
    # 四条种子都是可领取的首帧行：必须清掉，否则会被本文件后面的领取类用例领走。
    with psycopg.connect(dsn, autocommit=True) as raw:
        raw.execute(
            "DELETE FROM replica_pipeline_tasks WHERE owner_user_id = ANY(%s)",
            ([owner, f"{owner}-2", f"{owner}-3", f"{owner}-4"],),
        )


def test_pipeline_rename_is_owner_scoped_and_syncs_existing_batch(
    biz: BusinessConnection,
) -> None:
    from contextlib import contextmanager
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.replica_pipeline_routes import ReplicaPipelineRenameRequest, rename_replica_pipeline

    owner = "pipeline-rename-owner"
    pipeline_id = _seed_pipeline_list_item(
        biz,
        owner=owner,
        suffix="rename",
        status="DELIVERED",
        detail={"sourceTitle": "原视频标题"},
    )
    batch_id = "pipeline-rename-batch"
    biz.execute(
        """
        INSERT INTO generation_batches (id, project_id, created_by_user_id, idempotency_key,
            request_hash, request_snapshot_json, status, display_name)
        VALUES (%s, %s, %s, %s, %s, '{"prompt_version_id":"prompt-rename"}',
            'SUCCEEDED', %s)
        """,
        (
            batch_id,
            "list-project-rename",
            owner,
            "rename-batch-key",
            "rename-batch-hash",
            "旧批次名",
        ),
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET batch_id = %s WHERE id = %s",
        (batch_id, pipeline_id),
    )

    @contextmanager
    def write(user_id: str):
        yield biz, SimpleNamespace(id=user_id)

    response = rename_replica_pipeline(
        pipeline_id,
        ReplicaPipelineRenameRequest(title="  客户改名后的视频  "),
        SimpleNamespace(write=lambda: write(owner)),
    )
    assert response == {"id": pipeline_id, "title": "客户改名后的视频"}
    stored = biz.execute(
        """
        SELECT p.stage_detail, b.display_name
        FROM replica_pipeline_tasks p JOIN generation_batches b ON b.id = p.batch_id
        WHERE p.id = %s
        """,
        (pipeline_id,),
    ).fetchone()
    assert stored is not None
    assert stored["stage_detail"]["sourceTitle"] == "原视频标题"
    assert stored["stage_detail"]["customTitle"] == "客户改名后的视频"
    assert stored["display_name"] == "客户改名后的视频"
    from app.auth import CurrentUser
    from app.generation import list_generation_batches
    from app.replica_pipeline_routes import read_replica_pipeline

    actor = CurrentUser(id=owner, username=owner, display_name=owner, role="customer")
    detail = read_replica_pipeline(pipeline_id, biz, actor)
    assert detail["title"] == "客户改名后的视频"
    assert "delivery" not in detail
    biz.execute(
        "INSERT INTO generation_tasks (id, batch_id, provider, model, status, archive_status, "
        "prompt_snapshot_json) VALUES ('ready', %s, 'fake_h3', 'm', 'SUCCEEDED', 'DIRECT', "
        """'{"private":true}'), ('failed', %s, 'fake_h3', 'm', 'FAILED', 'PENDING', NULL)""",
        (batch_id, batch_id),
    )
    statements: list[str] = []
    biz.set_trace_callback(statements.append)
    try:
        snapshot = read_replica_pipeline(pipeline_id, biz, actor, include_delivery=True)
    finally:
        biz.set_trace_callback(None)
    assert not any("prompt_snapshot_json" in sql for sql in statements)
    delivery = snapshot.pop("delivery")
    assert snapshot == detail
    assert isinstance(delivery, dict)
    assert set(delivery) == {"id", "quantity", "progress", "credits", "tasks"}
    assert delivery["id"] == batch_id and delivery["quantity"] == 2
    assert delivery["progress"]["counts"]["succeeded"] == 1
    assert delivery["credits"] == {"charged_credits": 0, "refunded_credits": 0}
    for task in delivery["tasks"]:
        assert set(task) == {
            "status",
            "superseded_by_task_id",
            "result_asset_id",
            "direct_result_available",
        }
    batch = list_generation_batches(biz, actor=actor).items[0]
    assert batch.id == batch_id
    assert batch.replica_pipeline_id == pipeline_id
    biz.execute(
        "UPDATE generation_batches SET display_name = '后来在成片列表改名', "
        "updated_at = now() + interval '1 second' WHERE id = %s",
        (batch_id,),
    )
    detail = read_replica_pipeline(pipeline_id, biz, actor)
    assert detail["title"] == "后来在成片列表改名"
    with pytest.raises(HTTPException) as forbidden:
        rename_replica_pipeline(
            pipeline_id,
            ReplicaPipelineRenameRequest(title="越权改名"),
            SimpleNamespace(write=lambda: write("someone-else")),
        )
    assert forbidden.value.status_code == 404


def test_fee_summary_scopes_same_number_and_retry_history(biz: BusinessConnection) -> None:
    from app.auth import CurrentUser
    from app.replica_pipeline_routes import read_replica_pipeline

    owner = "fee-owner"
    _seed_user(biz, "fee-other")
    pipeline_id = _seed_pipeline_list_item(
        biz,
        owner=owner,
        suffix="fee",
        source_filename="source.mp4",
        detail={"history": ["old", "old", "current", "foreign", "missing", "ambiguous"]},
    )
    biz.execute(
        """
        INSERT INTO analysis_tasks(id,project_id,asset_id,created_by_user_id,
            duration_seconds,status)
        VALUES ('current','list-project-fee','list-asset-fee','fee-owner',8,'SUCCEEDED');
        INSERT INTO analysis_tasks(id,project_id,asset_id,created_by_user_id,
            duration_seconds,status)
        VALUES ('ambiguous','list-project-fee','list-asset-fee','fee-owner',8,'FAILED');
        INSERT INTO first_frame_tasks(id,created_by_user_id,project_id,idempotency_key,
            request_hash,request_json,status)
        SELECT id,actor,'list-project-fee',id,id,'{}','FAILED'
        FROM (VALUES ('current','fee-owner'),('old','fee-owner'),
            ('foreign','fee-other'),('ambiguous','fee-owner')) t(id,actor);
        UPDATE replica_pipeline_tasks SET analysis_task_id='current',first_frame_task_id='current'
        WHERE id='list-pipeline-fee';
        INSERT INTO billing_operations(id,user_id,service,module,source_id,pricing_snapshot_json,
            unit,budget_units,reserved_credits,charged_credits,state,completed_at)
        SELECT id,actor,service,service,source,'{}','call',1,credits,
            CASE WHEN pending THEN 0 ELSE credits END,
            CASE WHEN pending THEN 'PENDING' ELSE 'SUCCEEDED' END,
            CASE WHEN pending THEN NULL ELSE now() END
        FROM (VALUES
            ('a','fee-owner','analysis','current',3,false),
            ('f','fee-owner','first_frame','current',2,true),
            ('retry','fee-owner','first_frame','old',6,false),
            ('other','fee-other','analysis','current',19,false),
            ('wrong','fee-owner','character','current',20,true),
            ('wrong-type','fee-owner','analysis','old',21,false),
            ('foreign','fee-owner','first_frame','foreign',22,false),
            ('ambiguous','fee-owner','analysis','ambiguous',23,false),
            ('platform',NULL,'first_frame','current',0,false)
        ) t(id,actor,service,source,credits,pending)
        """
    )
    actor = CurrentUser(id=owner, username=owner, display_name=owner, role="customer")
    detail = read_replica_pipeline(pipeline_id, biz, actor)
    assert detail["feeSummary"] == {"settledCredits": 9, "reservedCredits": 2, "newCredits": 0}
    biz.execute(
        "INSERT INTO replica_prompt_tasks(id,project_id,asset_id,created_by_user_id,"
        "duration_seconds,status) VALUES ('current','list-project-fee','list-asset-fee',"
        "'fee-owner',8,'FAILED')"
    )
    detail = read_replica_pipeline(pipeline_id, biz, actor)
    assert detail["feeSummary"] == {"settledCredits": 6, "reservedCredits": 2, "newCredits": 0}


def test_review_material_uses_explicit_history_in_its_own_project(biz: BusinessConnection) -> None:
    from app.auth import CurrentUser
    from app.replica_pipeline_routes import read_replica_pipeline

    owner = "review-owner"
    actor = CurrentUser(id=owner, username=owner, display_name=owner, role="customer")
    pipeline_id = _seed_pipeline_list_item(
        biz,
        owner=owner,
        suffix="review",
        detail={"promptVersionId": "old-prompt", "scriptVersionId": "old-script"},
    )
    _seed_pipeline_list_item(biz, owner=owner, suffix="other-project")
    for version_id, kind, number, body in (
        ("old-prompt", "prompt", 1, {"prompt_text": "原提示词"}),
        ("current-prompt", "prompt", 2, {"prompt_text": "新提示词"}),
        ("old-script", "script", 1, {"full_text": "", "text": "旧版文案"}),
        ("current-script", "script", 2, {"full_text": "新文案"}),
    ):
        biz.execute(
            "INSERT INTO versions (id, project_id, kind, version_number, payload_json, "
            "created_by_user_id) VALUES (%s, 'list-project-review', %s, %s, %s, %s)",
            (version_id, kind, number, json.dumps(body), owner),
        )
    detail = read_replica_pipeline(pipeline_id, biz, actor)
    assert detail["promptText"] == "原提示词"
    assert detail["scriptText"] == "旧版文案"
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail=%s WHERE id=%s",
        (
            json.dumps({"promptVersionId": "old-prompt", "scriptVersionId": "current-script"}),
            pipeline_id,
        ),
    )
    detail = read_replica_pipeline(pipeline_id, biz, actor)
    assert detail["scriptText"] == "新文案"
    assert "promptText" not in read_replica_pipeline("list-pipeline-other-project", biz, actor)
    biz.execute(
        "UPDATE replica_pipeline_tasks SET stage_detail=%s WHERE id=%s",
        (
            json.dumps({"promptVersionId": "old-prompt", "scriptVersionId": "old-script"}),
            "list-pipeline-other-project",
        ),
    )
    foreign = read_replica_pipeline("list-pipeline-other-project", biz, actor)
    assert "promptText" not in foreign and "scriptText" not in foreign


def test_source_frame_projection_preserves_owned_history_and_missing_frame(
    biz: BusinessConnection,
) -> None:
    from app.auth import CurrentUser
    from app.replica_pipeline_routes import list_replica_pipelines, read_replica_pipeline

    owner = "source-frame-owner"
    actor = CurrentUser(id=owner, username=owner, display_name=owner, role="customer")
    historical = _seed_pipeline_list_item(
        biz,
        owner=owner,
        suffix="historical",
        detail={"firstFrame": {"substage": "candidates", "sourceFrameAssetId": "opening"}},
    )
    unbound = _seed_pipeline_list_item(biz, owner=owner, suffix="unbound")
    items = list_replica_pipelines(biz, actor)["items"]
    assert isinstance(items, list)
    listed = {item["id"]: item for item in items}
    for payload in (listed[historical], read_replica_pipeline(historical, biz, actor)):
        assert payload["sourceFrameAssetId"] == "opening"
    for payload in (listed[unbound], read_replica_pipeline(unbound, biz, actor)):
        assert payload["projectId"] == "list-project-unbound"
        assert payload["videoId"] == "catalog-unbound"
        assert "sourceFrameAssetId" not in payload


def test_corrupt_cross_owner_links_do_not_leak_or_modify_foreign_records(
    biz: BusinessConnection,
) -> None:
    from contextlib import contextmanager
    from types import SimpleNamespace

    from app.auth import CurrentUser
    from app.replica_pipeline_routes import (
        ReplicaPipelineRenameRequest,
        list_replica_pipelines,
        read_replica_pipeline,
        rename_replica_pipeline,
    )

    owner = "pipeline-corrupt-owner"
    foreign = "pipeline-corrupt-foreign"
    pipeline_id = _seed_pipeline_list_item(
        biz,
        owner=owner,
        suffix="corrupt-links",
        status="DELIVERED",
        detail={
            "sourceTitle": "自有任务冻结标题",
            "sourceAssetId": "foreign-source-asset",
            "promptVersionId": "foreign-prompt-version",
            "scriptVersionId": "foreign-script-version",
            "history": ["foreign-analysis-task", "foreign-first-frame-task"],
            "firstFrame": {
                "substage": "candidates",
                "firstFrameAssetId": "foreign-frame-asset",
                "sourceFrameAssetId": "foreign-opening-asset",
                "review": {"assetIds": ["foreign-frame-asset"]},
            },
        },
    )
    _seed_user(biz, foreign)
    biz.execute(
        "INSERT INTO projects (id, owner_user_id, name) VALUES "
        "('foreign-corrupt-project', %s, '外人私密项目名')",
        (foreign,),
    )
    biz.execute(
        """
        INSERT INTO assets (id, project_id, kind, storage_uri, sha256, size_bytes,
            content_type, created_by_user_id, metadata_json)
        VALUES ('foreign-source-asset', 'foreign-corrupt-project', 'reference_video',
            'cos://private/foreign-source.mp4', 'foreign-sha', 10, 'video/mp4', %s,
            '{"original_filename":"外人原文件名.mp4"}')
        """,
        (foreign,),
    )
    for version_number, (version_id, payload) in enumerate(
        (
            ("foreign-prompt-version", {"prompt_text": "外人私密提示词"}),
            ("foreign-script-version", {"full_text": "外人私密文案"}),
            (
                "foreign-candidates-version",
                {"candidates": [{"asset_id": "foreign-frame-asset", "quality": True}]},
            ),
        ),
        start=1,
    ):
        biz.execute(
            "INSERT INTO versions (id, project_id, kind, version_number, payload_json, "
            "created_by_user_id) VALUES (%s, 'foreign-corrupt-project', "
            "'first_frame_candidates', %s, %s, %s)",
            (version_id, version_number, json.dumps(payload), foreign),
        )
    biz.execute(
        """
        INSERT INTO analysis_tasks (id, project_id, asset_id, created_by_user_id,
            duration_seconds, status)
        VALUES ('foreign-analysis-task', 'foreign-corrupt-project', 'foreign-source-asset',
            %s, 8, 'SUCCEEDED')
        """,
        (foreign,),
    )
    biz.execute(
        """
        INSERT INTO first_frame_tasks (id, created_by_user_id, idempotency_key,
            request_hash, request_json, status, project_id, result_version_id)
        VALUES ('foreign-first-frame-task', %s, 'foreign-ff-key', 'foreign-ff-hash',
            '{}', 'SUCCEEDED', 'foreign-corrupt-project', 'foreign-candidates-version')
        """,
        (foreign,),
    )
    biz.execute(
        """
        INSERT INTO generation_batches (id, project_id, created_by_user_id, idempotency_key,
            request_hash, request_snapshot_json, status, display_name)
        VALUES ('foreign-corrupt-batch', 'foreign-corrupt-project', %s, 'foreign-batch-key',
            'foreign-batch-hash', '{"prompt_version_id":"foreign-prompt-version"}',
            'SUCCEEDED', '外人私密批次名')
        """,
        (foreign,),
    )
    biz.execute(
        "INSERT INTO billing_operations (id, user_id, service, module, source_id, "
        "pricing_snapshot_json, unit, budget_units, actual_units, reserved_credits, "
        "charged_credits, state, completed_at) VALUES ('foreign-corrupt-charge', %s, "
        "'first_frame', 'replica', 'foreign-first-frame-task', '{}', 'image', 1, 1, "
        "9, 9, 'SUCCEEDED', now())",
        (foreign,),
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET project_id='foreign-corrupt-project', "
        "platform='upload', video_id='foreign-source-asset', "
        "analysis_task_id='foreign-analysis-task', "
        "first_frame_task_id='foreign-first-frame-task', "
        "prompt_version_id='foreign-prompt-version', "
        "script_version_id='foreign-script-version', batch_id='foreign-corrupt-batch' "
        "WHERE id=%s",
        (pipeline_id,),
    )
    actor = CurrentUser(id=owner, username=owner, display_name=owner, role="customer")

    listed = list_replica_pipelines(biz, actor)["items"][0]
    detail = read_replica_pipeline(pipeline_id, biz, actor)
    expanded = read_replica_pipeline(pipeline_id, biz, actor, include_delivery=True)
    assert "delivery" not in expanded and expanded == detail
    for payload in (listed, detail):
        assert payload["title"] == "自有任务冻结标题"
        assert payload["projectId"] is None
        assert payload["videoId"] is None
        assert payload["batchId"] is None
        assert "firstFrame" not in payload
        assert "sourceFrameAssetId" not in payload
        assert "外人私密" not in str(payload)
    assert detail["feeSummary"]["settledCredits"] == 0
    stage = detail["stageDetail"]
    assert isinstance(stage, dict)
    assert "sourceAssetId" not in stage
    assert "promptVersionId" not in stage
    assert "history" not in stage
    assert "firstFrame" not in stage

    @contextmanager
    def write():
        yield biz, SimpleNamespace(id=owner)

    assert rename_replica_pipeline(
        pipeline_id,
        ReplicaPipelineRenameRequest(title="仅改自有任务标题"),
        SimpleNamespace(write=write),
    ) == {"id": pipeline_id, "title": "仅改自有任务标题"}
    foreign_state = biz.execute(
        "SELECT p.name, b.display_name FROM projects p JOIN generation_batches b "
        "ON b.project_id=p.id WHERE p.id='foreign-corrupt-project'"
    ).fetchone()
    assert foreign_state is not None
    assert (foreign_state["name"], foreign_state["display_name"]) == (
        "外人私密项目名",
        "外人私密批次名",
    )


def test_pipeline_list_marks_uncertain_first_frame_as_review_only(
    biz: BusinessConnection,
) -> None:
    from app.auth import CurrentUser
    from app.replica_pipeline_routes import list_replica_pipelines

    owner = "pipeline-uncertain-owner"
    pipeline_id = _seed_pipeline_list_item(
        biz,
        owner=owner,
        suffix="uncertain",
        status="FIRST_FRAMING",
        detail={"sourceTitle": "等待回执的复刻", "firstFrame": {"substage": "candidates"}},
    )
    task_id = "list-uncertain-first-frame"
    biz.execute(
        """
        INSERT INTO first_frame_tasks (id, created_by_user_id, idempotency_key,
            request_hash, request_json, status, project_id)
        VALUES (%s, %s, %s, %s, '{}', 'SUBMISSION_UNCERTAIN', %s)
        """,
        (
            task_id,
            owner,
            "uncertain-first-frame-key",
            "uncertain-first-frame-hash",
            "list-project-uncertain",
        ),
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET first_frame_task_id = %s WHERE id = %s",
        (task_id, pipeline_id),
    )
    actor = CurrentUser(id=owner, username=owner, display_name=owner, role="customer")

    item = list_replica_pipelines(biz, actor)["items"][0]
    assert item["progress"] == {"step": 3, "total": 5, "label": "首帧结果待核对"}
    assert item["firstFrame"]["reviewState"] == "submission_uncertain"
    assert item["firstFrame"]["generatedCount"] == 0
    checkpoint = {"checkpoint": {"candidates": [{"quality": {"passed": True}}, {}]}}
    biz.execute(
        "UPDATE first_frame_tasks SET result_json = %s WHERE id = %s",
        (json.dumps(checkpoint), task_id),
    )
    item = list_replica_pipelines(biz, actor)["items"][0]
    assert item["progress"]["label"] == "首帧结果待核对"
    assert item["firstFrame"]["checkedCount"] == 1
    assert item["firstFrame"]["generatedCount"] == 2
    biz.execute(
        "UPDATE replica_pipeline_tasks SET status = 'FAILED', stage = 'first_frame:failed' "
        "WHERE id = %s",
        (pipeline_id,),
    )
    item = list_replica_pipelines(biz, actor)["items"][0]
    assert item["progress"]["label"] == "待处理"
    assert "reviewState" not in item["firstFrame"]


@pytest.mark.parametrize("status", ["GENERATING", "NEEDS_REVIEW"])
def test_uncertain_generation_is_visible_until_resolved(
    biz: BusinessConnection, status: str
) -> None:
    from app.auth import CurrentUser
    from app.replica_pipeline_routes import list_replica_pipelines, read_replica_pipeline

    owner = f"generation-review-{status}"
    actor = CurrentUser(id=owner, username=owner, display_name=owner, role="customer")
    pipeline_id = _seed_pipeline_list_item(
        biz, owner=owner, suffix=owner, status=status, detail={"uncertain": True}
    )
    for item in (
        list_replica_pipelines(biz, actor)["items"][0],
        read_replica_pipeline(pipeline_id, biz, actor),
    ):
        assert item["progress"] == {"step": 4, "total": 5, "label": "成片结果待核对"}
        assert item["reviewState"] == "submission_uncertain"
    biz.execute("UPDATE replica_pipeline_tasks SET status='DELIVERED' WHERE id=%s", (pipeline_id,))
    delivered = read_replica_pipeline(pipeline_id, biz, actor)
    assert delivered["progress"]["label"] == "已交付"
    assert "reviewState" not in delivered


def test_settled_pipeline_regeneration_matches_all_current_tasks(biz: BusinessConnection) -> None:
    from app.auth import CurrentUser
    from app.replica_pipeline_routes import list_replica_pipelines, read_replica_pipeline

    owner = "settled-regeneration"
    actor = CurrentUser(id=owner, username=owner, display_name=owner, role="customer")
    pipeline_id = _seed_pipeline_list_item(
        biz, owner=owner, suffix=owner, status=rp.STATUS_NEEDS_REVIEW_SETTLED
    )
    biz.execute(
        "INSERT INTO generation_batches (id, project_id, created_by_user_id, idempotency_key, "
        "request_hash, request_snapshot_json, status, created_at, updated_at) "
        "VALUES ('can-regen', %s, %s, 'regen-key', 'h', '{}', 'COMPLETED_WITH_FAILURES', "
        "now(), now())",
        (f"list-project-{owner}", owner),
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET batch_id='can-regen', quote_snapshot='{}' WHERE id=%s",
        (pipeline_id,),
    )

    def can_regenerate() -> object:
        return read_replica_pipeline(pipeline_id, biz, actor)["canRegenerate"]

    assert can_regenerate() is False
    biz.execute(
        "INSERT INTO generation_tasks (id, batch_id, provider, model, status, archive_status, "
        "created_at, updated_at) VALUES ('regen-ready', 'can-regen', 'fake_h3', 'stub', "
        "'SUCCEEDED', 'DIRECT', now(), now()), ('regen-failed', 'can-regen', 'fake_h3', "
        "'stub', 'FAILED', 'PENDING', now(), now())"
    )
    assert can_regenerate() is False
    biz.execute("UPDATE generation_tasks SET submitted_at=now() WHERE id='regen-failed'")
    # 归档已恢复，但主任务还没收到下一次轮询。此时不得诱导再次付费。
    for item in (
        list_replica_pipelines(biz, actor)["items"][0],
        read_replica_pipeline(pipeline_id, biz, actor),
    ):
        assert item["quantity"] == item["deliverableCount"] == 1
        assert item["canRegenerate"] is False
        assert item["progress"]["label"] == "成片已恢复，正在同步"
    biz.execute(
        "UPDATE replica_pipeline_tasks SET quote_snapshot=%s WHERE id=%s",
        (json.dumps({"quantity": 2}), pipeline_id),
    )
    assert can_regenerate() is True
    assert list_replica_pipelines(biz, actor)["items"][0]["canRegenerate"] is True
    biz.execute(
        "UPDATE generation_tasks SET superseded_by_task_id='regen-ready' WHERE id='regen-failed'"
    )
    assert can_regenerate() is False
    biz.execute("UPDATE replica_pipeline_tasks SET status='CANCELLED' WHERE id=%s", (pipeline_id,))


def test_pipeline_list_projects_running_first_frame_checkpoint_counts(
    biz: BusinessConnection,
) -> None:
    from app.auth import CurrentUser
    from app.replica_pipeline_routes import list_replica_pipelines

    owner = "pipeline-checkpoint-owner"
    pipeline_id = _seed_pipeline_list_item(
        biz,
        owner=owner,
        suffix="checkpoint",
        status="FIRST_FRAMING",
        detail={"sourceTitle": "正在检查首帧", "firstFrame": {"substage": "candidates"}},
    )
    task_id = "list-checkpoint-first-frame"
    checkpoint = {
        "checkpoint": {
            "schema_version": 1,
            "candidates": [
                {"asset_id": "archived-a", "quality": {"passed": True}},
                {"asset_id": "archived-b", "quality": {"passed": False}},
                {"asset_id": "archived-c", "quality": None},
            ],
        }
    }
    biz.execute(
        """
        INSERT INTO first_frame_tasks (id, created_by_user_id, idempotency_key,
            request_hash, request_json, result_json, status, project_id)
        VALUES (%s, %s, %s, %s, '{}', %s, 'RUNNING', %s)
        """,
        (
            task_id,
            owner,
            "checkpoint-first-frame-key",
            "checkpoint-first-frame-hash",
            json.dumps(checkpoint),
            "list-project-checkpoint",
        ),
    )
    biz.execute(
        "UPDATE replica_pipeline_tasks SET first_frame_task_id = %s WHERE id = %s",
        (task_id, pipeline_id),
    )
    actor = CurrentUser(id=owner, username=owner, display_name=owner, role="customer")

    item = list_replica_pipelines(biz, actor)["items"][0]
    biz.execute(
        "UPDATE replica_pipeline_tasks SET status = 'FAILED', stage = 'first_frame:failed' "
        "WHERE id = %s",
        (pipeline_id,),
    )
    assert item["progress"] == {"step": 3, "total": 5, "label": "首帧已检查 2/3"}
    assert item["firstFrame"] == {
        "substage": "candidates",
        "generatedCount": 3,
        "checkedCount": 2,
        "passedCount": 1,
        "candidatesVersionId": None,
        "candidates": [],
    }
    assert "archived-a" not in str(item)
    checkpoint["checkpoint"]["candidates"][2]["quality"] = {}
    biz.execute(
        "UPDATE first_frame_tasks SET result_json = %s WHERE id = %s",
        (json.dumps(checkpoint), task_id),
    )
    item_with_empty_quality = list_replica_pipelines(biz, actor)["items"][0]
    assert item_with_empty_quality["firstFrame"]["checkedCount"] == 2
    assert item_with_empty_quality["firstFrame"]["passedCount"] == 1

    biz.execute("UPDATE first_frame_tasks SET result_json = 'truncated' WHERE id = %s", (task_id,))
    retained = list_replica_pipelines(biz, actor)["items"][0]
    assert retained["id"] == item["id"]
    assert retained["firstFrame"]["checkedCount"] == 0


def test_replica_guide_is_claimed_once_per_account_and_preserves_preferences(
    biz: BusinessConnection,
) -> None:
    from contextlib import contextmanager
    from types import SimpleNamespace

    from app.replica_pipeline_routes import ReplicaGuideSeenRequest, mark_replica_guide_seen

    _seed_user(biz, "guide-new")
    _seed_user(biz, "guide-legacy")
    biz.execute(
        "INSERT INTO studio_notification_preferences (user_id, prefs_json) VALUES (%s, %s)",
        ("guide-new", json.dumps({"enabled": False, "receipts": {"task": "saved"}})),
    )

    @contextmanager
    def write(user_id: str):
        yield biz, SimpleNamespace(id=user_id)

    new = SimpleNamespace(write=lambda: write("guide-new"))
    legacy = SimpleNamespace(write=lambda: write("guide-legacy"))
    assert mark_replica_guide_seen(ReplicaGuideSeenRequest(), new) == {"show": True}
    assert mark_replica_guide_seen(ReplicaGuideSeenRequest(), new) == {"show": False}
    assert mark_replica_guide_seen(ReplicaGuideSeenRequest(previously_seen=True), legacy) == {
        "show": False
    }
    assert mark_replica_guide_seen(ReplicaGuideSeenRequest(), legacy) == {"show": False}
    prefs = biz.execute(
        "SELECT prefs_json FROM studio_notification_preferences WHERE user_id = %s",
        ("guide-new",),
    ).fetchone()
    assert prefs is not None
    assert json.loads(str(prefs["prefs_json"])) == {
        "enabled": False,
        "receipts": {"task": "saved"},
        "replica_guide_seen": True,
    }


def test_switch_defaults_off_and_gates_new_initiation(biz: BusinessConnection) -> None:
    """总开关默认关闭：require_pipeline_enabled 拒绝新发起（方案 §6/§8）."""
    # 迁移默认 false；确保测试库单行存在。
    biz.execute("INSERT INTO runtime_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING")
    biz.execute("UPDATE runtime_settings SET replica_pipeline_enabled = false WHERE id = 1")
    assert rp.pipeline_enabled(biz) is False
    with pytest.raises(rp.ReplicaPipelineError) as excinfo:
        rp.require_pipeline_enabled(biz)
    assert excinfo.value.code == "REPLICA_PIPELINE_DISABLED"
    biz.execute("UPDATE runtime_settings SET replica_pipeline_enabled = true WHERE id = 1")
    assert rp.pipeline_enabled(biz) is True
    rp.require_pipeline_enabled(biz)  # 不抛
    biz.execute("UPDATE runtime_settings SET replica_pipeline_enabled = false WHERE id = 1")


def _seed_character_chain(
    conn: BusinessConnection,
    *,
    owner: str,
    character_version_id: str,
    identity_status: str = "ACTIVE",
) -> None:
    """造归属链：character_versions → character_personas → person_identities."""
    _seed_user(conn, owner)
    conn.execute(
        "INSERT INTO person_identities (id, owner_user_id, display_name, status, "
        "authorization_status, authorization_scope, created_by) "
        "VALUES (%s, %s, 't', %s, 'AUTHORIZED', 'replica', %s) ON CONFLICT (id) DO NOTHING",
        (f"pi-{character_version_id}", owner, identity_status, owner),
    )
    conn.execute(
        "INSERT INTO character_personas (id, identity_id, name) VALUES (%s, %s, 'p') "
        "ON CONFLICT (id) DO NOTHING",
        (f"persona-{character_version_id}", f"pi-{character_version_id}"),
    )
    conn.execute(
        "INSERT INTO characters (id, name, is_active, created_by_user_id) "
        "VALUES (%s, 'c', 1, %s) ON CONFLICT (id) DO NOTHING",
        (f"char-{character_version_id}", owner),
    )
    conn.execute(
        "INSERT INTO character_versions (id, persona_id, version_number, status, "
        "persona_snapshot_json, published_at, publication_snapshot_json, publication_hash) "
        "VALUES (%s, %s, 1, 'PUBLISHED', '{\"name\": \"x\"}', '2026-11-01T00:00:00Z', "
        "'{}', '" + "a" * 64 + "') ON CONFLICT (id) DO NOTHING",
        (character_version_id, f"persona-{character_version_id}"),
    )


def test_suspension_resume_restores_pickability(biz: BusinessConnection) -> None:
    """关闭→挂起→重开→恢复（评审 B-r1#2）：挂起行原设计不被领取，
    重开后必须由恢复扫描清屏障并重新可领."""
    from app import replica_pipeline_confirm as confirm_module

    _seed_user(biz, "u-sus")
    biz.execute(
        "INSERT INTO projects (id, owner_user_id, name) VALUES ('p-sus','u-sus','t') "
        "ON CONFLICT (id) DO NOTHING"
    )
    biz.execute(
        "INSERT INTO replica_pipeline_tasks (id, owner_user_id, project_id, platform, "
        "video_id, request_hash, status, stage, character_version_id, project_fingerprint, "
        "idempotency_key, next_poll_at) "
        "VALUES ('rplc-sus','u-sus','p-sus','douyin','v1','h','ENQUEUED','initiated',"
        "'char-1','fp','idem-sus', now() - interval '1 minute') ON CONFLICT (id) DO NOTHING"
    )
    # 模拟关闭后的挂起（drive 的挂起分支）。
    biz.execute("UPDATE replica_pipeline_tasks SET suspended_at = now() WHERE id = 'rplc-sus'")
    assert rp.acquire_replica_pipeline(biz, worker_id="w1") is None  # 挂起行不可领
    # 重开：恢复扫描清屏障并累计挂起时长。
    resumed = confirm_module.resume_suspended_pipelines(biz)
    assert resumed == 1
    row = biz.execute(
        "SELECT suspended_at, suspended_seconds_total FROM replica_pipeline_tasks "
        "WHERE id = 'rplc-sus'"
    ).fetchone()
    assert row is not None
    assert row["suspended_at"] is None and int(row["suspended_seconds_total"]) >= 0
    lease = rp.acquire_replica_pipeline(biz, worker_id="w2")  # 恢复后可领
    assert lease is not None and lease.id == "rplc-sus"


def test_worker_sweep_resumes_only_when_switch_on(biz: BusinessConnection) -> None:
    """worker 维护扫描（评审 B-r2#2）：开关关闭只过期不恢复；开启才唤醒挂起行.

    sweep 的自建事务连接注入为 biz（同一事务可见），worker 真实调用点由
    源码断言钉死（run_pg_worker_once 每轮维护段调用）。
    """
    import inspect

    from app import generation_worker as worker_module

    source = inspect.getsource(worker_module.run_pg_worker_once)
    assert "sweep_replica_pipelines(" in source
    _seed_user(biz, "u-sweep")
    biz.execute(
        "INSERT INTO projects (id, owner_user_id, name) VALUES ('p-sweep','u-sweep','t') "
        "ON CONFLICT (id) DO NOTHING"
    )
    biz.execute(
        "INSERT INTO replica_pipeline_tasks (id, owner_user_id, project_id, platform, "
        "video_id, request_hash, status, stage, character_version_id, "
        "project_fingerprint, idempotency_key, next_poll_at, suspended_at) "
        "VALUES ('rplc-sweep','u-sweep','p-sweep','douyin','v1','h','ENQUEUED',"
        "'initiated','char-1','fp','idem-sweep', now(), now()) "
        "ON CONFLICT (id) DO NOTHING"
    )
    biz.execute("INSERT INTO runtime_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING")
    biz.execute("UPDATE runtime_settings SET replica_pipeline_enabled = false WHERE id = 1")
    worker_module._last_replica_pipeline_sweep_at = 0.0
    result = worker_module.sweep_replica_pipelines(storage=None, conn=biz)  # type: ignore[arg-type]
    assert result.get("resumed", 0) == 0
    biz.execute("UPDATE runtime_settings SET replica_pipeline_enabled = true WHERE id = 1")
    worker_module._last_replica_pipeline_sweep_at = 0.0
    result = worker_module.sweep_replica_pipelines(storage=None, conn=biz)  # type: ignore[arg-type]
    assert result.get("resumed", 0) == 1
    row = biz.execute(
        "SELECT suspended_at FROM replica_pipeline_tasks WHERE id = 'rplc-sweep'"
    ).fetchone()
    assert row is not None and row["suspended_at"] is None
    worker_module._last_replica_pipeline_sweep_at = 0.0


@pytest.mark.parametrize("upload", [False, True])
def test_initiation_guards_and_replay(
    dsn: str, uploaded_source: dict[str, str], monkeypatch: pytest.MonkeyPatch, upload: bool
) -> None:
    from typing import cast

    from fastapi import HTTPException
    from test_replica_pipeline_single_confirmation_e2e import _RouteDb

    from app.auth import CurrentUser
    from app.customer_fence import BusinessDb
    from app.permissions import AuditedSecurityDenial
    from app.replica_pipeline_routes import (
        ReplicaPipelineInitiateRequest,
        UploadedReplicaPipelineRequest,
        initiate_replica_pipeline,
        initiate_uploaded_replica_pipeline,
    )

    owner = uploaded_source["owner"]
    actor = CurrentUser(id=owner, username=owner, display_name="测试", role="customer")
    auditor = CurrentUser(id=owner, username=owner, display_name="测试", role="auditor")
    source_id = uploaded_source["asset"]
    project = uploaded_source["project"]
    calls: list[str] = []
    available = False

    def available_versions(*args: Any, **kwargs: Any) -> list[object]:
        assert kwargs["actor"] == actor and kwargs["character_version_id"] == "person"
        calls.append(kwargs["project_id"])
        return [_scene_option()] if available else []

    monkeypatch.setattr(
        "app.project_character_selection.list_available_project_character_versions",
        available_versions,
    )
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "INSERT INTO viral_videos (platform, video_id, title, duration_ms) "
            "VALUES ('douyin', %s, '素材标题', 8000)",
            (source_id,),
        )

    def start(user: CurrentUser = actor, **changes: Any) -> dict[str, object]:
        db = cast(BusinessDb, _RouteDb(dsn, user))
        data = {
            "character_version_id": "person",
            "idempotency_key": "attempt-one",
            "preprocess_acknowledged": True,
            **changes,
        }
        if upload:
            return initiate_uploaded_replica_pipeline(
                UploadedReplicaPipelineRequest(
                    project_id=project, source_asset_id=source_id, **data
                ),
                db,
            )
        return initiate_replica_pipeline(
            ReplicaPipelineInitiateRequest(platform="douyin", video_id=source_id, **data), db
        )

    with pytest.raises(AuditedSecurityDenial) as denied:
        start(auditor, preprocess_acknowledged=False)
    audit = denied.value.audit
    assert (audit.entity_type, audit.entity_id) == (
        ("project", project) if upload else ("viral_video", f"douyin:{source_id}")
    )
    assert json.loads(audit.metadata_json)["attempted_action"] == "replica_pipeline.initiate"
    with pytest.raises(HTTPException) as declined:
        start(preprocess_acknowledged=False)
    assert declined.value.detail["code"] == "REPLICA_PREPROCESS_NOT_ACKNOWLEDGED"
    assert calls == []
    with pytest.raises(HTTPException) as unavailable:
        start()
    assert unavailable.value.status_code == 422
    assert unavailable.value.detail["code"] == "REPLICA_CHARACTER_NOT_FOUND"
    assert len(calls) == 1
    with psycopg.connect(dsn) as raw:
        assert raw.execute(
            "SELECT id FROM projects WHERE owner_user_id = %s", (owner,)
        ).fetchall() == [(project,)]
        assert (
            raw.execute(
                "SELECT id FROM replica_pipeline_tasks WHERE owner_user_id = %s", (owner,)
            ).fetchall()
            == []
        )
        raw.execute("UPDATE runtime_settings SET replica_pipeline_enabled = false WHERE id=1")
    with pytest.raises(HTTPException) as disabled:
        start()
    assert disabled.value.status_code == 422
    assert disabled.value.detail["code"] == "REPLICA_PIPELINE_DISABLED"
    assert len(calls) == 1
    with psycopg.connect(dsn) as raw:
        raw.execute("UPDATE runtime_settings SET replica_pipeline_enabled = true WHERE id=1")
    available = True
    result = start()
    assert result["replay"] is False and calls[-1] == result["projectId"]
    with psycopg.connect(dsn) as raw:
        raw.execute("UPDATE runtime_settings SET replica_pipeline_enabled = false WHERE id=1")
        raw.execute("DELETE FROM viral_videos WHERE video_id=%s", (source_id,))
    assert start() == {**result, "replay": True}
    with pytest.raises(HTTPException) as conflict:
        start(character_version_id="other")
    assert conflict.value.detail["code"] == "REPLICA_PIPELINE_IDEMPOTENCY_CONFLICT"
    with pytest.raises(AuditedSecurityDenial):
        start(auditor)
    assert len(calls) == 2


def test_active_lookup_is_owner_and_video_scoped(biz: BusinessConnection) -> None:
    """重进页面只找回本账号本视频在途任务，不暴露他人任务或重放旧终态。"""
    from app.auth import CurrentUser
    from app.replica_pipeline_routes import find_active_replica_pipeline

    for owner, video, key in [("lookup-owner", "v1", "a"), ("lookup-other", "v1", "b")]:
        _seed_user(biz, owner)
        rp.enqueue_replica_pipeline(
            biz,
            owner_user_id=owner,
            platform="douyin",
            video_id=video,
            character_version_id="cv",
            idempotency_key=f"lookup-key-{key}",
            request_hash=key,
            pipeline_id=f"lookup-{owner}",
        )
    actor = CurrentUser(
        id="lookup-owner", username="lookup-owner", display_name="测试", role="customer"
    )
    found = find_active_replica_pipeline("douyin", "v1", biz, actor)
    assert found["pipelineId"] == "lookup-lookup-owner"
    for platform, video_id in (("xiaohongshu", "v1"), ("douyin", "v2")):
        assert find_active_replica_pipeline(platform, video_id, biz, actor) == {
            "pipelineId": None,
            "blockingPipelineId": found["pipelineId"],
        }
    biz.execute(
        "UPDATE replica_pipeline_tasks SET status = 'FAILED' WHERE owner_user_id = %s", (actor.id,)
    )
    assert find_active_replica_pipeline("douyin", "v1", biz, actor) == {"pipelineId": None}


def test_initiation_checks_thirty_second_price_before_work_and_preserves_replay(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实受理/事务与价目；不访问人物素材、生成供应商或真实钱包。"""
    from contextlib import contextmanager
    from typing import cast

    from cryptography.fernet import Fernet
    from fastapi import HTTPException

    from app.auth import CurrentUser
    from app.customer_fence import BusinessDb
    from app.replica_pipeline_routes import (
        ReplicaPipelineInitiateRequest,
        initiate_replica_pipeline,
    )

    owner = "u-range"
    actor = CurrentUser(id=owner, username=owner, display_name="测试", role="customer")

    class RouteDb:
        @contextmanager
        def write(self) -> Iterator[tuple[BusinessConnection, CurrentUser]]:
            with psycopg.connect(dsn) as raw:
                yield BusinessConnection.postgres(raw), actor

    monkeypatch.setattr(
        "app.project_character_selection.list_available_project_character_versions",
        lambda *args, **kwargs: [_scene_option()],
    )
    test_cipher = Fernet(Fernet.generate_key())
    monkeypatch.setattr("app.quote_contracts._cipher", lambda: test_cipher)

    def seed(enabled: bool) -> None:
        with psycopg.connect(dsn) as raw:
            conn = BusinessConnection.postgres(raw)
            _seed_user(conn, owner)
            conn.execute(
                "INSERT INTO runtime_settings (id, replica_pipeline_enabled) VALUES (1, true) "
                "ON CONFLICT (id) DO UPDATE SET replica_pipeline_enabled = true"
            )
            conn.execute(
                "INSERT INTO billing_tariffs (service, enabled, unit_credits, unit_rounding) "
                "VALUES ('video_768p_long', %s, 2, 'ceil') "
                "ON CONFLICT (service) DO UPDATE SET enabled = EXCLUDED.enabled",
                (enabled,),
            )
            for video_id, duration_ms in [
                ("zero", 0),
                ("short", 3999),
                ("fraction-tier", 15001),
                ("fraction-161", 16100),
                ("fraction-165", 16500),
                ("fraction-294", 29400),
                ("edge", 30000),
                ("long", 30001),
            ]:
                conn.execute(
                    "INSERT INTO viral_videos (platform, video_id, title, duration_ms) "
                    "VALUES ('douyin', %s, '测试视频', %s) ON CONFLICT DO NOTHING",
                    (video_id, duration_ms),
                )

    def start(video_id: str) -> dict[str, object]:
        return initiate_replica_pipeline(
            ReplicaPipelineInitiateRequest(
                platform="douyin",
                video_id=video_id,
                character_version_id="test-person",
                idempotency_key=f"range-{video_id}-001",
                preprocess_acknowledged=True,
            ),
            cast(BusinessDb, RouteDb()),
        )

    seed(False)
    for video_id, code in [
        ("unknown", "SOURCE_TOO_SHORT_FOR_GENERATION"),
        ("zero", "SOURCE_TOO_SHORT_FOR_GENERATION"),
        ("short", "SOURCE_TOO_SHORT_FOR_GENERATION"),
        ("long", "SOURCE_TOO_LONG_FOR_GENERATION"),
        ("fraction-tier", "LONG_DURATION_TIER_DISABLED"),
        ("fraction-161", "LONG_DURATION_TIER_DISABLED"),
        ("fraction-165", "LONG_DURATION_TIER_DISABLED"),
        ("fraction-294", "LONG_DURATION_TIER_DISABLED"),
        ("edge", "LONG_DURATION_TIER_DISABLED"),
    ]:
        with pytest.raises(HTTPException) as rejected:
            start(video_id)
        assert rejected.value.status_code == 422 and rejected.value.detail["code"] == code
    with psycopg.connect(dsn) as raw:
        assert (
            raw.execute("SELECT id FROM projects WHERE owner_user_id = %s", (owner,)).fetchall()
            == []
        )

    seed(True)
    original = start("edge")
    assert original["status"] == rp.STATUS_ENQUEUED and original["replay"] is False
    seed(False)
    with psycopg.connect(dsn) as raw:
        raw.execute("DELETE FROM viral_videos WHERE platform = 'douyin' AND video_id = 'edge'")
    replay = start("edge")
    assert replay["replay"] is True and replay["id"] == original["id"]


@pytest.mark.parametrize(
    ("shared_duration_ms", "personal_duration_ms", "expected_code"),
    [
        (0, 6000, None),
        (6000, 20000, "LONG_DURATION_TIER_DISABLED"),
        (6000, 31000, "SOURCE_TOO_LONG_FOR_GENERATION"),
        (6000, None, None),
    ],
)
def test_personal_resolution_controls_pipeline_preflight_without_changing_catalog(
    dsn: str,
    monkeypatch: pytest.MonkeyPatch,
    shared_duration_ms: int,
    personal_duration_ms: int | None,
    expected_code: str | None,
) -> None:
    from contextlib import contextmanager
    from typing import cast

    from fastapi import HTTPException

    from app.auth import CurrentUser
    from app.customer_fence import BusinessDb
    from app.replica_pipeline_routes import (
        ReplicaPipelineInitiateRequest,
        initiate_replica_pipeline,
    )

    suffix = uuid4().hex[:12]
    owner, other, video_id = f"owner-{suffix}", f"other-{suffix}", f"video-{suffix}"
    actor = CurrentUser(id=owner, username=owner, display_name="本人", role="customer")

    class RouteDb:
        @contextmanager
        def write(self) -> Iterator[tuple[BusinessConnection, CurrentUser]]:
            with psycopg.connect(dsn) as raw:
                yield BusinessConnection.postgres(raw), actor

    monkeypatch.setattr(
        "app.project_character_selection.list_available_project_character_versions",
        lambda *args, **kwargs: [_scene_option()],
    )
    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        _seed_user(conn, owner)
        _seed_user(conn, other)
        conn.execute(
            "INSERT INTO runtime_settings (id, replica_pipeline_enabled) VALUES (1, true) "
            "ON CONFLICT (id) DO UPDATE SET replica_pipeline_enabled = true"
        )
        conn.execute(
            "INSERT INTO billing_tariffs (service, enabled, unit_credits, unit_rounding) "
            "VALUES ('video_768p_long', false, 2, 'ceil') "
            "ON CONFLICT (service) DO UPDATE SET enabled = false"
        )
        conn.execute(
            "INSERT INTO viral_videos (platform, video_id, title, duration_ms) "
            "VALUES ('douyin', %s, '运营标题', %s)",
            (video_id, shared_duration_ms),
        )
        receipts = [
            (other, "SUCCEEDED", "douyin", video_id, 31000),
            (owner, "FAILED_SAFE", "douyin", video_id, 31000),
            (owner, "SUCCEEDED", "xiaohongshu", video_id, 31000),
            (owner, "SUCCEEDED", "douyin", f"other-{video_id}", 31000),
        ]
        if personal_duration_ms is not None:
            receipts.insert(0, (owner, "SUCCEEDED", "douyin", video_id, personal_duration_ms))
        for index, (user_id, status, platform, receipt_video_id, duration) in enumerate(receipts):
            receipt_id = f"receipt-{suffix}-{index}"
            conn.execute(
                "INSERT INTO viral_link_resolution_receipts (id, owner_user_id, "
                "idempotency_key, normalized_url, purpose, request_hash, status, "
                "lease_owner, lease_expires_at, response_json, updated_at) "
                "VALUES (%s, %s, %s, 'https://example.com/video', 'replica', 'hash', "
                "%s, 'test', now(), %s, now() + %s * interval '1 second')",
                (
                    receipt_id,
                    user_id,
                    receipt_id,
                    status,
                    json.dumps(
                        {
                            "item": {
                                "platform": platform,
                                "videoId": receipt_video_id,
                                "title": "本次解析标题",
                                "durationMs": duration,
                            }
                        }
                    ),
                    index,
                ),
            )
    request = ReplicaPipelineInitiateRequest(
        platform="douyin",
        video_id=video_id,
        character_version_id="test-person",
        idempotency_key=f"start-{suffix}",
        preprocess_acknowledged=True,
    )
    if expected_code is None:
        result = initiate_replica_pipeline(request, cast(BusinessDb, RouteDb()))
        assert result["status"] == rp.STATUS_ENQUEUED
    else:
        with pytest.raises(HTTPException) as rejected:
            initiate_replica_pipeline(request, cast(BusinessDb, RouteDb()))
        assert rejected.value.status_code == 422
        assert rejected.value.detail["code"] == expected_code
    with psycopg.connect(dsn) as raw:
        assert raw.execute(
            "SELECT title, duration_ms FROM viral_videos WHERE platform='douyin' AND video_id=%s",
            (video_id,),
        ).fetchone() == ("运营标题", shared_duration_ms)
        count = raw.execute(
            "SELECT count(*) FROM replica_pipeline_tasks WHERE owner_user_id=%s", (owner,)
        ).fetchone()[0]
        assert count == (1 if expected_code is None else 0)
        if expected_code is None:
            frozen = raw.execute(
                """
                SELECT p.name, r.stage_detail->>'sourceTitle'
                FROM replica_pipeline_tasks r JOIN projects p ON p.id = r.project_id
                WHERE r.owner_user_id = %s
                """,
                (owner,),
            ).fetchone()
            expected_title = "本次解析标题" if personal_duration_ms is not None else "运营标题"
            assert frozen == (expected_title, expected_title)


@pytest.fixture
def uploaded_source(dsn: str, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    from cryptography.fernet import Fernet

    suffix = uuid4().hex[:12]
    source = {
        "owner": f"upload-owner-{suffix}",
        "project": f"upload-project-{suffix}",
        "asset": f"upload-asset-{suffix}",
    }
    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        _seed_user(conn, source["owner"])
        conn.execute(
            "INSERT INTO projects (id, owner_user_id, name, status) "
            "VALUES (%s, %s, '原上传项目', 'REFERENCE_READY')",
            (source["project"], source["owner"]),
        )
        conn.execute(
            "INSERT INTO assets (id, project_id, kind, storage_uri, sha256, size_bytes, "
            "content_type, metadata_json, created_by_user_id) "
            "VALUES (%s, %s, 'reference_video', %s, 'test-hash', 100, 'video/mp4', %s, %s)",
            (
                source["asset"],
                source["project"],
                f"local://test/{source['asset']}.mp4",
                json.dumps(
                    {
                        "duration_seconds": 8,
                        "upload_status": "COMPLETE",
                        "original_filename": "上传参考视频.mp4",
                    }
                ),
                source["owner"],
            ),
        )
        conn.execute(
            "INSERT INTO runtime_settings (id, replica_pipeline_enabled) VALUES (1, true) "
            "ON CONFLICT (id) DO UPDATE SET replica_pipeline_enabled = true"
        )
        conn.execute(
            "INSERT INTO billing_tariffs (service, enabled, unit_credits, unit_rounding) "
            "VALUES ('video_768p_long', true, 2, 'ceil') ON CONFLICT (service) "
            "DO UPDATE SET enabled = true, unit_credits = 2"
        )
    monkeypatch.setattr(
        "app.project_character_selection.list_available_project_character_versions",
        lambda *args, **kwargs: [_scene_option()],
    )
    cipher = Fernet(Fernet.generate_key())
    monkeypatch.setattr("app.quote_contracts._cipher", lambda: cipher)
    return source


def _start_uploaded_pipeline(dsn: str, source: dict[str, str], **changes: Any) -> dict[str, object]:
    from contextlib import contextmanager
    from typing import cast

    from app.auth import CurrentUser
    from app.customer_fence import BusinessDb
    from app.replica_pipeline_routes import (
        UploadedReplicaPipelineRequest,
        initiate_uploaded_replica_pipeline,
    )

    actor = CurrentUser(
        id=source["owner"], username=source["owner"], display_name="测试", role="customer"
    )

    class RouteDb:
        @contextmanager
        def write(self) -> Iterator[tuple[BusinessConnection, CurrentUser]]:
            with psycopg.connect(dsn) as raw:
                yield BusinessConnection.postgres(raw), actor

    payload = {
        "project_id": source["project"],
        "source_asset_id": source["asset"],
        "character_version_id": "test-person",
        "idempotency_key": "upload-request-one",
        "preprocess_acknowledged": True,
        **changes,
    }
    return initiate_uploaded_replica_pipeline(
        UploadedReplicaPipelineRequest.model_validate(payload), cast(BusinessDb, RouteDb())
    )


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("foreign-project", "PROJECT_NOT_FOUND"),
        ("foreign-asset", "ASSET_NOT_FOUND"),
        ("other-own-project", "ASSET_PROJECT_MISMATCH"),
        ("pending", "REFERENCE_VIDEO_NOT_READY"),
        ("audio", "ANALYSIS_ASSET_NOT_REFERENCE_VIDEO"),
        ("unknown", "ANALYSIS_DURATION_UNAVAILABLE"),
        ("short", "SOURCE_TOO_SHORT_FOR_GENERATION"),
        ("zero", "SOURCE_TOO_SHORT_FOR_GENERATION"),
        ("long", "SOURCE_TOO_LONG_FOR_GENERATION"),
        ("long-tier-disabled", "LONG_DURATION_TIER_DISABLED"),
        ("unacknowledged", "REPLICA_PREPROCESS_NOT_ACKNOWLEDGED"),
        ("character-unavailable", "REPLICA_CHARACTER_NOT_FOUND"),
    ],
)
def test_uploaded_pipeline_rejects_invalid_source_without_side_effects(
    dsn: str,
    uploaded_source: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    code: str,
) -> None:
    from fastapi import HTTPException

    changes: dict[str, Any] = {}
    source = uploaded_source
    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        if case in {"foreign-project", "foreign-asset", "other-own-project"}:
            other_owner = source["owner"] + "-other"
            _seed_user(conn, other_owner)
            other_project = source["project"] + "-other"
            conn.execute(
                "INSERT INTO projects (id, owner_user_id, name) VALUES (%s, %s, '其他项目')",
                (
                    other_project,
                    source["owner"] if case == "other-own-project" else other_owner,
                ),
            )
            if case == "foreign-asset":
                conn.execute(
                    "UPDATE assets SET project_id = %s WHERE id = %s",
                    (other_project, source["asset"]),
                )
            else:
                changes["project_id"] = other_project
        elif case == "pending":
            conn.execute(
                "UPDATE assets SET sha256 = '', size_bytes = 0 WHERE id = %s", (source["asset"],)
            )
        elif case == "audio":
            conn.execute(
                "UPDATE assets SET kind = 'reference_audio', content_type = 'audio/mpeg' "
                "WHERE id = %s",
                (source["asset"],),
            )
        elif case in {"unknown", "short", "zero", "long", "long-tier-disabled"}:
            durations = {"short": 3.9995, "zero": 0, "long": 30.001, "long-tier-disabled": 15.001}
            metadata = {} if case == "unknown" else {"duration_seconds": durations[case]}
            conn.execute(
                "UPDATE assets SET metadata_json = %s WHERE id = %s",
                (json.dumps(metadata), source["asset"]),
            )
            if case == "long-tier-disabled":
                conn.execute(
                    "UPDATE billing_tariffs SET enabled = false WHERE service = 'video_768p_long'"
                )
        elif case == "unacknowledged":
            changes["preprocess_acknowledged"] = False
        elif case == "character-unavailable":
            monkeypatch.setattr(
                "app.project_character_selection.list_available_project_character_versions",
                lambda *args, **kwargs: [],
            )
    with pytest.raises(HTTPException) as rejected:
        _start_uploaded_pipeline(dsn, source, **changes)
    assert rejected.value.detail["code"] == code
    with psycopg.connect(dsn) as raw:
        for table, owner_column in (
            ("replica_pipeline_tasks", "owner_user_id"),
            ("analysis_tasks", "created_by_user_id"),
            ("viral_import_tasks", "owner_user_id"),
        ):
            assert (
                raw.execute(
                    f"SELECT count(*) FROM {table} WHERE {owner_column} = %s", (source["owner"],)
                ).fetchone()[0]
                == 0
            )
        assert (
            raw.execute("SELECT name FROM projects WHERE id = %s", (source["project"],)).fetchone()[
                0
            ]
            == "原上传项目"
        )
        assert raw.execute("SELECT id FROM assets WHERE id = %s", (source["asset"],)).fetchone()


@pytest.mark.parametrize("seconds", [4.0, 16.1, 30.0])
def test_uploaded_pipeline_reuses_source_and_replays_without_new_work(
    dsn: str,
    uploaded_source: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    seconds: float,
) -> None:
    from app.auth import CurrentUser
    from app.replica_pipeline_routes import find_active_replica_pipeline

    source = uploaded_source
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "UPDATE assets SET metadata_json = %s WHERE id = %s",
            (json.dumps({"duration_seconds": seconds}), source["asset"]),
        )
    original = _start_uploaded_pipeline(dsn, source)
    assert original["projectId"] == source["project"] and original["replay"] is False
    with psycopg.connect(dsn) as raw:
        conn = BusinessConnection.postgres(raw)
        row = conn.execute(
            "SELECT stage_detail FROM replica_pipeline_tasks WHERE id = %s", (original["id"],)
        ).fetchone()
        assert row is not None
        assert row["stage_detail"]["sourceAssetId"] == source["asset"]
        assert row["stage_detail"]["sourceDurationMs"] == seconds * 1000
        assert row["stage_detail"]["sourceTitle"] == "原上传项目"
        actor = CurrentUser(id=source["owner"], username="u", display_name="u", role="customer")
        assert find_active_replica_pipeline("upload", source["asset"], conn, actor) == {
            "pipelineId": original["id"]
        }
        conn.execute("UPDATE runtime_settings SET replica_pipeline_enabled = false WHERE id = 1")
        conn.execute("UPDATE billing_tariffs SET enabled = false WHERE service = 'video_768p_long'")
        conn.execute("UPDATE assets SET metadata_json = '{}' WHERE id = %s", (source["asset"],))

    def do_not_revalidate(*args: Any, **kwargs: Any) -> None:
        pytest.fail("同键重放不得重新检查已经受理的人物")

    monkeypatch.setattr(
        "app.project_character_selection.list_available_project_character_versions",
        do_not_revalidate,
    )
    replay = _start_uploaded_pipeline(dsn, source)
    assert replay["replay"] is True and replay["id"] == original["id"]
    with psycopg.connect(dsn) as raw:
        assert (
            raw.execute(
                "SELECT count(*) FROM projects WHERE owner_user_id = %s", (source["owner"],)
            ).fetchone()[0]
            == 1
        )
        assert (
            raw.execute(
                "SELECT count(*) FROM replica_pipeline_tasks WHERE owner_user_id = %s",
                (source["owner"],),
            ).fetchone()[0]
            == 1
        )
        assert (
            raw.execute(
                "SELECT count(*) FROM analysis_tasks WHERE created_by_user_id = %s",
                (source["owner"],),
            ).fetchone()[0]
            == 0
        )


def test_uploaded_pipeline_freezes_request_filename_and_replay_does_not_overwrite(
    dsn: str,
    uploaded_source: dict[str, str],
) -> None:
    source = uploaded_source
    with psycopg.connect(dsn) as raw:
        raw.execute(
            "UPDATE assets SET metadata_json = %s WHERE id = %s",
            (
                json.dumps({"duration_seconds": 8, "original_filename": "资产初次名.mp4"}),
                source["asset"],
            ),
        )

    original = _start_uploaded_pipeline(
        dsn,
        source,
        source_filename="  本次   客户上传．MP4  ",
        idempotency_key="upload-filename-replay",
    )
    replay = _start_uploaded_pipeline(
        dsn,
        source,
        source_filename="重试时的另一个名字.mov",
        idempotency_key="upload-filename-replay",
    )

    assert replay["replay"] is True and replay["id"] == original["id"]
    with psycopg.connect(dsn) as raw:
        row = raw.execute(
            "SELECT stage_detail->>'sourceTitle' FROM replica_pipeline_tasks WHERE id = %s",
            (original["id"],),
        ).fetchone()
        metadata = raw.execute(
            "SELECT metadata_json FROM assets WHERE id = %s", (source["asset"],)
        ).fetchone()[0]
    assert row == ("本次 客户上传",)
    assert json.loads(str(metadata))["original_filename"] == "资产初次名.mp4"


@pytest.mark.parametrize(
    ("change", "error_code"),
    [
        ("key", "QUOTE_MISMATCH"),
        ("character", "QUOTE_MISMATCH"),
        ("cap", "QUOTE_LIMIT_EXCEEDED"),
        ("expiry", "QUOTE_EXPIRED"),
        ("tariff", "QUOTE_MISMATCH"),
        ("funds", "INSUFFICIENT_CREDITS"),
        ("token", "QUOTE_INVALID"),
        ("payer", "QUOTE_MISMATCH"),
        ("quota", "SUB_ACCOUNT_QUOTA_EXCEEDED"),
        ("success", None),
    ],
)
def test_single_total_upload_contract(
    dsn: str,
    uploaded_source: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    change: str,
    error_code: str | None,
) -> None:
    from contextlib import contextmanager
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.auth import CurrentUser
    from app.replica_pipeline_routes import (
        ReplicaTotalQuoteRequest,
        quote_replica_total,
        read_replica_pipeline,
    )

    source = uploaded_source
    actor = CurrentUser(id=source["owner"], username="u", display_name="测试", role="customer")

    @contextmanager
    def write():
        with psycopg.connect(dsn) as raw:
            yield BusinessConnection.postgres(raw), actor

    with write() as (conn, _):
        conn.execute(
            "INSERT INTO billing_tariffs (service, enabled, unit_credits, unit_rounding) "
            "VALUES ('analysis', true, 3, 'ceil') ON CONFLICT (service) "
            "DO UPDATE SET enabled = true, unit_credits = 3"
        )
        conn.execute(
            "INSERT INTO wallets (user_id, available_credits) VALUES (%s, 1000) "
            "ON CONFLICT (user_id) DO UPDATE SET available_credits = 1000",
            (actor.id,),
        )
        if change == "quota":
            parent = actor.id + "-payer"
            _seed_user(conn, parent)
            conn.execute(
                "UPDATE users SET parent_user_id=%s, account_type='SUB' WHERE id=%s",
                (parent, actor.id),
            )
            conn.execute(
                "INSERT INTO sub_account_quotas (user_id, monthly_credits) VALUES (%s,1)",
                (actor.id,),
            )
    key = "total-attempt-key"
    quote = quote_replica_total(
        ReplicaTotalQuoteRequest(
            platform="upload",
            project_id=source["project"],
            video_id=source["asset"],
            character_version_id="test-person",
            idempotency_key=key,
        ),
        SimpleNamespace(write=write),
    )
    total = quote["totalCredits"]
    assert quote["firstFrameQuantity"] == 3 and total >= 3
    assert total == sum(
        quote[k] for k in ["analysisCredits", "firstFrameCredits", "generationCredits"]
    )
    with write() as (conn, _):
        assert (
            conn.execute(
                "SELECT count(*) FROM replica_pipeline_tasks WHERE owner_user_id=%s", (actor.id,)
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT available_credits FROM wallets WHERE user_id=%s", (actor.id,)
            ).fetchone()[0]
            == 1000
        )
        if change == "funds":
            conn.execute("UPDATE wallets SET available_credits=0 WHERE user_id=%s", (actor.id,))
        if change == "tariff":
            conn.execute("UPDATE billing_tariffs SET unit_credits=4 WHERE service='analysis'")
        if change == "payer":
            parent = actor.id + "-payer"
            _seed_user(conn, parent)
            conn.execute(
                "UPDATE users SET parent_user_id=%s, account_type='SUB' WHERE id=%s",
                (parent, actor.id),
            )
    options = dict(
        total_quote_token=quote["quoteToken"], max_total_credits=total, idempotency_key=key
    )
    if change == "key":
        options["idempotency_key"] += "-other"
    if change == "character":
        options["character_version_id"] = "different"
    if change == "token":
        options["total_quote_token"] = "invalid"
    if change == "cap":
        options["max_total_credits"] += 1
    if change == "expiry":
        monkeypatch.setattr("app.quote_contracts._now", lambda _: quote["quoteExpiresAt"] + 1)
    if change != "success":
        with pytest.raises(HTTPException) as exc:
            _start_uploaded_pipeline(dsn, source, **options)
        assert exc.value.detail["code"] == error_code
        with write() as (conn, _):
            assert (
                conn.execute(
                    "SELECT count(*) FROM replica_pipeline_tasks WHERE owner_user_id=%s",
                    (actor.id,),
                ).fetchone()[0]
                == 0
            )
        return
    result = _start_uploaded_pipeline(dsn, source, **options)
    monkeypatch.setattr("app.quote_contracts._now", lambda _: quote["quoteExpiresAt"] + 1)
    replay = _start_uploaded_pipeline(dsn, source, **options)
    assert replay["replay"] and replay["id"] == result["id"]
    with pytest.raises(HTTPException) as conflict:
        _start_uploaded_pipeline(dsn, source, idempotency_key=key)
    assert conflict.value.detail["code"] == "REPLICA_PIPELINE_IDEMPOTENCY_CONFLICT"
    with write() as (conn, _):
        status = read_replica_pipeline(result["id"], conn, actor)
        assert status["totalQuoteConfirmed"] and "totalAuthorization" not in status["stageDetail"]
        from app.replica_pipeline_routes import find_active_replica_pipeline

        conn.execute(
            "UPDATE replica_pipeline_tasks SET status='DELIVERED' WHERE id=%s", (result["id"],)
        )
        attempt = find_active_replica_pipeline(
            "upload", source["asset"], conn, actor, attempt_key=key
        )
        assert attempt["pipelineId"] == result["id"]
        assert status["acceptedAttempt"] == {"key": key, "characterVersionId": "test-person"}
        assert (
            conn.execute(
                "SELECT available_credits FROM wallets WHERE user_id=%s", (actor.id,)
            ).fetchone()[0]
            == 1000
        )
