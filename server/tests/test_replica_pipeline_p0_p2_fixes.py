from __future__ import annotations

from unittest.mock import MagicMock, patch

from app.first_frames import (
    ApilioImageProvider,
    ImageProviderResultUnusable,
    ProjectAppearanceSpec,
    normalize_prompt,
)
from app.image_tasks import _frame_parameters
from app.replica_pipeline_routes import pipeline_awaiting_action
from app.source_frames import REPLICA_OPENING_FALLBACK_TIMESTAMPS
from app.storyboard_consistency import storyboard_consistency_issues
from app.storyboard_facts import auto_reconcile_storyboard_facts


def _scene_appearance(*, subject: str, expected_person_count: int = 1) -> ProjectAppearanceSpec:
    return ProjectAppearanceSpec(
        category="person",
        scene="乡墅院子",
        subject=subject,
        outfit_description="深色POLO衫与休闲长裤",
        selection_reason="user_selected_scene_look",
        fingerprint="fp-test-1",
        appearance_source="SCENE_LOOK",
        source_analysis_version_id="ver-1",
        source_timestamp_seconds=0.3,
        expected_person_count=expected_person_count,
    )


def test_normalize_prompt_strips_workwear_for_single_person_only() -> None:
    single = normalize_prompt(
        None,
        character_name="张工",
        project_appearance=_scene_appearance(
            subject="戴红色安全帽穿荧光绿反光背心的男子", expected_person_count=1
        ),
    )
    assert "安全帽" in single  # Removal rule explains to drop helmet if absent from scene ref.
    assert "承担“男子”角色" in single
    assert "戴红色安全帽" not in single

    multi = normalize_prompt(
        None,
        character_name="张工",
        project_appearance=_scene_appearance(
            subject="戴红色安全帽穿荧光绿反光背心的男子", expected_person_count=2
        ),
    )
    assert "承担“戴红色安全帽穿荧光绿反光背心的男子”角色" in multi


def test_normalize_prompt_applies_quality_retry_guidance_in_scene_look_mode() -> None:
    retried = normalize_prompt(
        None,
        character_name="张工",
        project_appearance=_scene_appearance(subject="男子", expected_person_count=1),
        quality_issue_codes=["OUTFIT_MISMATCH", "HEAD_ONLY_REPLACEMENT"],
        quality_attempt=2,
    )
    assert "自动质检未通过，第 2 次生成必须修正以下问题：" in retried
    assert "服装必须完整符合指定造型" in retried
    assert "禁止只换脸或只覆盖头部" in retried


def test_first_frame_pool_binding_ignores_quality_retry_suffix() -> None:
    from app.first_frames import _first_frame_pool_binding

    appearance = _scene_appearance(subject="男子", expected_person_count=1)
    base_prompt = normalize_prompt(None, character_name="张工", project_appearance=appearance)
    retried_prompt = normalize_prompt(
        None,
        character_name="张工",
        project_appearance=appearance,
        quality_issue_codes=["PERSON_COUNT_INVALID"],
        quality_attempt=2,
    )
    retried_again = normalize_prompt(
        None,
        character_name="张工",
        project_appearance=appearance,
        quality_issue_codes=["PERSON_COUNT_INVALID", "OUTFIT_MISMATCH"],
        quality_attempt=3,
    )
    changed_prompt = f"{base_prompt}\n\n用户补充要求：\n换一个角度拍摄"

    def payload(prompt: str) -> dict[str, object]:
        return {
            "source_frame_selection_version_id": "sf-1",
            "main_character_version_id": "mc-1",
            "character_reference_asset_ids": ["ref-1"],
            "character_reference_asset_roles": ["scene_look"],
            "model": "gpt-image-2",
            "aspect_ratio": "9:16",
            "replace_scene": False,
            "prompt": prompt,
            "project_appearance": {"fingerprint": "fp-1"},
        }

    assert _first_frame_pool_binding(payload(base_prompt)) == _first_frame_pool_binding(
        payload(retried_prompt)
    )
    assert _first_frame_pool_binding(payload(base_prompt)) == _first_frame_pool_binding(
        payload(retried_again)
    )
    assert _first_frame_pool_binding(payload(base_prompt)) != _first_frame_pool_binding(
        payload(changed_prompt)
    )


def test_frame_parameters_preserves_legacy_keys_and_adds_quality_retry() -> None:
    legacy = _frame_parameters(
        {
            "model": "gpt-image-2",
            "quantity": 1,
            "prompt": None,
            "character_version_id": "cv-1",
            "character_reference_selection_id": "crs-1",
            "quality_issue_codes": [],
        }
    )
    assert "quality_issue_codes" not in legacy
    assert "quality_attempt" not in legacy

    retried = _frame_parameters(
        {
            "model": "gpt-image-2",
            "quantity": 1,
            "prompt": None,
            "character_version_id": "cv-1",
            "character_reference_selection_id": "crs-1",
            "quality_issue_codes": ["OUTFIT_MISMATCH", "OUTFIT_MISMATCH", "HEAD_ONLY_REPLACEMENT"],
            "quality_attempt": 3,
        }
    )
    assert retried["quality_issue_codes"] == ["OUTFIT_MISMATCH", "HEAD_ONLY_REPLACEMENT"]
    assert retried["quality_attempt"] == 3


def test_apilio_parse_response_records_parse_error_on_empty_output() -> None:
    provider = ApilioImageProvider(api_key="test-key", transport=MagicMock())
    with patch("app.first_frames.record_external_call") as recorder:
        try:
            provider._parse_response(
                b'{"data": []}',
                output_count=1,
                endpoint="images/output/poll",
                method="GET",
            )
        except ImageProviderResultUnusable:
            pass
        else:
            raise AssertionError("Expected ImageProviderResultUnusable")
    recorder.assert_called_once()
    kwargs = recorder.call_args.kwargs
    assert kwargs["provider"] == "apilio"
    assert kwargs["endpoint"] == "images/output/poll"
    assert kwargs["method"] == "GET"
    assert kwargs["outcome"] == "PARSE_ERROR"
    assert kwargs["http_status"] == 200


def test_auto_reconcile_storyboard_facts_resolves_contradiction_without_fabricating_motion() -> (
    None
):
    shots = [
        {
            "shot_id": "s1",
            "start_time": 0,
            "end_time": 4,
            "action": "主角向前走并挥手讲解",
            "camera_motion": "固定机位",
            "facts": {
                "schema_version": "storyboard.facts.v1",
                "camera_shot_id": "c1",
                "entry_boundary": "VIDEO_START",
                "subjects": [
                    {
                        "subject_id": "p1",
                        "label": "主角",
                        "kind": "PERSON",
                        "visibility": "VISIBLE",
                    }
                ],
                "primary_subject_id": "p1",
                "actions": [
                    {
                        "subject_id": "p1",
                        "description": "主角朝镜头走近并挥手讲解",
                        "path": "从远处向前走到近处",
                        "hand_detail": "右手挥手示意",
                        "translation": "STATIONARY",
                        "gait": "NONE",
                        "turning": "NONE",
                        "gesture": "NONE",
                        "direction": "toward_camera",
                    }
                ],
                "camera": {
                    "motion": "STATIC",
                    "detail": "机位缓步推近跟随主角",
                },
                "relative_motion": "人物向镜头靠近",
                "evidence": [
                    {
                        "source": "VIDEO",
                        "fields": [
                            "subjects",
                            "actions",
                            "camera",
                            "entry_boundary",
                            "relative_motion",
                        ],
                        "start_time": 0,
                        "end_time": 4,
                        "observation": "主角朝镜头走近并挥手；机位缓步推近。",
                    }
                ],
            },
        }
    ]
    assert storyboard_consistency_issues(shots, None)
    reconciled, changed = auto_reconcile_storyboard_facts(shots)
    assert changed is True
    action = reconciled[0]["facts"]["actions"][0]
    assert action["translation"] == "UNKNOWN"
    assert action["gait"] == "UNKNOWN"
    assert action["gesture"] == "UNKNOWN"
    assert reconciled[0]["facts"]["camera"]["motion"] == "UNKNOWN"
    assert storyboard_consistency_issues(reconciled, None) == []


def test_opening_fallback_timestamps_extend_to_1_45s() -> None:
    assert REPLICA_OPENING_FALLBACK_TIMESTAMPS == (0.3, 0.55, 0.85, 1.15, 1.45)


def test_pipeline_awaiting_action_mapping() -> None:
    assert pipeline_awaiting_action("AWAIT_CONFIRM", {}) == "confirm_quote"
    assert (
        pipeline_awaiting_action("ANALYZING", {"storyboardReview": {"issues": []}})
        == "storyboard_review"
    )
    assert (
        pipeline_awaiting_action(
            "FIRST_FRAMING", {"firstFrame": {"review": {"candidatesVersionId": "v1"}}}
        )
        == "first_frame_choice"
    )
    assert pipeline_awaiting_action("FIRST_FRAMING", {"firstFrame": {}}) is None
    assert pipeline_awaiting_action("DELIVERED", {}) is None
