from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi import HTTPException

from app.analysis_routes import analysis_task_response, require_async_analysis_route
from app.db_portable import BusinessRow
from app.first_frame_routes import first_frame_task_response, require_async_first_frame_route
from app.generation_routes import (
    generation_reconcile_operation_response,
    script_rewrite_task_response,
)
from app.replica_prompt_routes import replica_prompt_task_response
from app.script_from_audio import script_from_audio_task_response
from app.script_rewrite import _script_rewrite_request_hash
from app.simple_character_routes import (
    character_sheet_task_response,
    require_async_character_regeneration_route,
    require_async_global_character_route,
    require_async_project_character_route,
)
from app.source_frame_routes import source_frame_task_response


@pytest.mark.parametrize(
    ("guard", "args", "replacement"),
    [
        (
            require_async_analysis_route,
            ("project-1",),
            "/api/projects/project-1/analysis-tasks",
        ),
        (
            require_async_first_frame_route,
            ("project-1",),
            "/api/projects/project-1/first-frame-tasks",
        ),
        (
            require_async_global_character_route,
            (),
            "/api/simple-characters/tasks/generate",
        ),
        (
            require_async_project_character_route,
            ("project-1",),
            "/api/simple-characters/tasks/project-1/generate",
        ),
        (
            require_async_character_regeneration_route,
            ("identity-1",),
            "/api/simple-characters/identities/identity-1/regenerate-contact-sheet-task",
        ),
    ],
)
def test_customer_production_rejects_legacy_long_running_routes(
    monkeypatch: pytest.MonkeyPatch,
    guard: Callable[..., None],
    args: tuple[str, ...],
    replacement: str,
) -> None:
    monkeypatch.setenv("VIDEO_REPLICA_CUSTOMER_PRODUCTION", "true")

    with pytest.raises(HTTPException) as exc_info:
        guard(*args)

    assert exc_info.value.status_code == 410
    assert exc_info.value.detail == {
        "code": "ASYNC_TASK_REQUIRED",
        "message": "该旧入口已停用，请通过后台任务接口提交并恢复进度。",
        "replacement": replacement,
    }


def test_internal_compatibility_route_remains_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VIDEO_REPLICA_CUSTOMER_PRODUCTION", raising=False)

    require_async_analysis_route("project-1")


def _task_response_row(message: str | None) -> BusinessRow:
    request = {"text": "原稿"}
    raw = {
        "id": "task",
        "project_id": "project",
        "asset_id": "asset",
        "source_asset_id": "source",
        "task_id": "generation",
        "status": "FAILED",
        "result_status": "PENDING",
        "locked_by": "worker",
        "attempt": 2,
        "error_code": None,
        "error_message_redacted": message,
        "error_message": "内部错误",
        "retryable": 1,
        "created_at": "created",
        "updated_at": "updated",
        "started_at": None,
        "completed_at": "completed",
        "result_version_id": None,
        "failure_phase": "response",
        "request_id": None,
        "identity_id": None,
        "result_identity_id": None,
        "operation": "generate",
        "ip_profile_hash": None,
        "ip_profile_snapshot_json": None,
        "request_json": '{"text":"原稿"}',
        "request_hash": _script_rewrite_request_hash(request),
        "result_json": None,
    }
    return BusinessRow(tuple(raw.values()), tuple(raw))


@pytest.mark.parametrize("message", [None, "", "脱敏提示"])
def test_task_responses_preserve_common_fields_and_domain_payloads(message: str | None) -> None:
    row = _task_response_row(message)
    common = {
        "id": "task",
        "status": "FAILED",
        "attempt": 2,
        "error_code": None,
        "error_message": message,
        "retryable": True,
        "created_at": "created",
        "updated_at": "updated",
        "started_at": None,
        "completed_at": "completed",
    }
    version = {"project_id": "project", "result_version_id": None}
    analysis = {**version, "asset_id": "asset", "failure_phase": "response", "request_id": None}
    for response, fields in (
        (analysis_task_response(row), analysis),
        (replica_prompt_task_response(row), analysis),
        (first_frame_task_response(row), {**version, "stage": "FAILED"}),
        (
            source_frame_task_response(row),
            {**version, "asset_id": "asset", "timestamps_seconds": []},
        ),
        (
            script_from_audio_task_response(row),
            {
                "project_id": "project",
                "source_asset_id": "source",
                "result": None,
                "charged_credits": None,
            },
        ),
        (
            script_rewrite_task_response(row),
            {
                "project_id": "project",
                "identity_id": None,
                "ip_profile_hash": None,
                "ip_profile_snapshot": None,
                "source_asset_id": None,
                "source_text": "原稿",
                "instructions": "",
                "result": None,
            },
        ),
        (
            character_sheet_task_response(row),
            {
                **version,
                "identity_id": None,
                "result_identity_id": None,
                "display_name": "人物",
                "operation": "generate",
                "result": None,
            },
        ),
        (
            generation_reconcile_operation_response(row),
            {"task_id": "generation", "status": "RUNNING"},
        ),
    ):
        assert response.model_dump(mode="json") == {**common, **fields}
