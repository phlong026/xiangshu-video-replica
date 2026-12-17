from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

from app.replica_result_review import (
    replica_expectations,
    review_generated_replica,
    unavailable_replica_review,
)


def expectations() -> dict:
    return {
        "shots": [
            {
                "shot_id": "s1",
                "start_time": 0,
                "end_time": 2,
                "segment_kind": "ACTION_BEAT",
                "action": "人物走向门口并做手势",
                "motion": {"subject_motion_state": "WALKING+GESTURING_ONLY"},
                "camera_motion": "固定机位",
                "scene": "源场景庭院",
            },
            {
                "shot_id": "s2",
                "start_time": 2,
                "end_time": 4,
                "segment_kind": "SHOT_CUT",
                "action": "人物原地静止",
                "motion": {"subject_motion_state": "STATIC"},
                "camera_motion": "固定机位",
                "scene": "源场景石桌",
            },
        ],
        "source_duration_seconds": 4,
        "output_duration_seconds": 8,
        "opening_action": "",
        "replace_scene": False,
        "script_text": "看看院子",
        "prompt_text": "最终确认：先走向门口，再原地介绍庭院；台词：看看院子。",
    }


def observation(start: float, end: float) -> dict:
    return {
        "status": "MATCH",
        "observed": "已对照连续画面观察到对应过程",
        "timestamps": [start, end],
    }


def result_payload() -> dict:
    return {
        "shots": [
            {
                "shot_id": shot_id,
                **{key: observation(start, end) for key in ("action", "camera", "timing")},
            }
            for shot_id, start, end in [("s1", 0.1, 3.9), ("s2", 4.1, 7.9)]
        ],
        "speech": {**observation(0.1, 7.9), "observed": "实际台词为看看院子，没有额外人声"},
        "pronunciation": {
            **observation(0.1, 7.9),
            "source": "ORIGINAL_AUDIO",
            "word": "院",
            "observed": "原音中“院”字去声清楚，“子”读轻声。",
        },
    }


class Provider:
    def __init__(self, payload: object = None, *, error: Exception | None = None):
        self.payload = result_payload() if payload is None else payload
        self.error = error
        self.calls = []

    def review_generated_replica(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(text=json.dumps(self.payload))


def review(provider: object, expected: dict | None = None, *, prompt_text: str | None = None):
    expected = expectations() if expected is None else expected
    return review_generated_replica(
        provider=provider,
        video_url="https://example.test/result.mp4",
        expectations=expected,
        prompt_text=prompt_text or expected.get("prompt_text", "最终稿"),
        output_duration_seconds=8,
    )


def context(provider: Provider) -> dict:
    return json.loads(provider.calls[0]["instructions"].split("REVIEW_CONTEXT_JSON=", 1)[1])


def test_only_new_compiled_snapshots_opt_into_review_and_bad_data_is_not_exempt():
    assert replica_expectations({"prompt_snapshot_json": '{"final_composition":true}'}) is None
    assert replica_expectations({"prompt_snapshot_json": "broken-json"}) == {}
    assert replica_expectations({"prompt_snapshot_json": '{"replica_expectations":null}'}) == {}
    assert replica_expectations({"prompt_snapshot_json": '{"replica_expectations":[]}'}) == {}
    expected = expectations()
    assert (
        replica_expectations(
            {"prompt_snapshot_json": json.dumps({"replica_expectations": expected})}
        )
        == expected
    )


def test_complete_observed_matches_pass_once_with_scaled_segment_times():
    provider = Provider()
    expected = expectations()
    original = copy.deepcopy(expected)
    result = review(provider, expected)
    assert result.quality_status == "REPLICA_REVIEW_PASSED"
    assert result.issue_codes == []
    assert len(provider.calls) == 1
    assert provider.calls[0]["video_uri"] == "https://example.test/result.mp4"
    assert provider.calls[0]["duration_seconds"] == 8
    segments = context(provider)["segments"]
    assert [(s["start_time"], s["end_time"]) for s in segments] == [(0, 4), (4, 8)]
    assert segments[0]["motion"]["subject_motion_state"] == "WALKING+GESTURING_ONLY"
    assert expected == original


@pytest.mark.parametrize("dimension", ["action", "camera", "timing"])
def test_observed_mismatches_identify_the_shot(dimension: str):
    payload = result_payload()
    payload["shots"][0][dimension]["status"] = "MISMATCH"
    result = review(Provider(payload))
    assert result.quality_status == "REPLICA_REVIEW_REQUIRED"
    assert result.issue_codes == [f"REPLICA_{dimension.upper()}_MISMATCH:s1"]


def test_extra_speech_in_a_silent_script_is_a_mismatch():
    expected = expectations()
    expected["script_text"] = ""
    expected["prompt_text"] = "无口播，不添加台词或人声旁白。"
    payload = result_payload()
    payload["speech"].update(status="MISMATCH", observed="实际出现了未经要求的人声台词")
    provider = Provider(payload)
    result = review(provider, expected)
    assert "REPLICA_SPEECH_MISMATCH" in result.issue_codes
    assert context(provider)["confirmed_script"] == ""
    assert "无台词" in provider.calls[0]["instructions"]


@pytest.mark.parametrize(
    "bad_kind",
    [
        "unknown",
        "invalid_status_type",
        "unobserved",
        "empty_observation",
        "missing_dimension",
        "missing_shot",
        "duplicate_shot",
        "foreign_shot",
        "outside_segment",
        "outside_video",
        "reversed_times",
        "one_time",
        "boolean_time",
        "nan_time",
        "missing_speech",
        "not_an_object",
    ],
)
def test_unobserved_or_incomplete_evidence_never_passes(bad_kind: str):
    payload = result_payload()
    action = payload["shots"][0]["action"]
    if bad_kind == "unknown":
        action["status"] = "UNKNOWN"
    elif bad_kind == "invalid_status_type":
        action["status"] = ["MATCH"]
    elif bad_kind == "unobserved":
        action["observed"] = "无法观察人物是否移动"
    elif bad_kind == "empty_observation":
        action["observed"] = "  "
    elif bad_kind == "missing_dimension":
        del payload["shots"][0]["camera"]
    elif bad_kind == "missing_shot":
        payload["shots"].pop()
    elif bad_kind == "duplicate_shot":
        payload["shots"][1]["shot_id"] = "s1"
    elif bad_kind == "foreign_shot":
        payload["shots"][1]["shot_id"] = "s9"
    elif bad_kind == "outside_segment":
        action["timestamps"] = [0.1, 6]
    elif bad_kind == "outside_video":
        payload["speech"]["timestamps"] = [0.1, 8.1]
    elif bad_kind == "reversed_times":
        action["timestamps"] = [2, 1]
    elif bad_kind == "one_time":
        action["timestamps"] = [1]
    elif bad_kind == "boolean_time":
        action["timestamps"] = [False, 1]
    elif bad_kind == "nan_time":
        action["timestamps"] = [0.1, float("nan")]
    elif bad_kind == "missing_speech":
        del payload["speech"]
    else:
        payload = []
    result = review(Provider(payload))
    assert result.quality_status == "REPLICA_REVIEW_REQUIRED"
    assert "REPLICA_REVIEW_INCOMPLETE" in result.issue_codes


@pytest.mark.parametrize(
    "observed",
    [
        "未观看视频，但根据预期应该符合",
        "未能获取视频，按提示词推测一致",
        "没有看过视频，按描述推测一致",
        "I have not watched the video; inferred from the prompt.",
        "仅根据提示词推测人物在行走",
        "Inferred from the prompt; no actual footage was inspected.",
    ],
)
def test_claimed_match_without_watching_or_only_by_inference_is_incomplete(observed: str):
    payload = result_payload()
    payload["shots"][0]["action"]["observed"] = observed
    result = review(Provider(payload))

    assert result.quality_status == "REPLICA_REVIEW_REQUIRED"
    assert result.issue_codes == ["REPLICA_REVIEW_INCOMPLETE"]


@pytest.mark.parametrize(
    "observed",
    [
        "已查看成片：人物没有停下，连续走向门口；固定背景未改变。",
        "I watched the generated video: the person did not stand still and walked forward.",
    ],
)
def test_observed_negative_action_is_not_confused_with_not_watching(observed: str):
    payload = result_payload()
    payload["shots"][0]["action"]["observed"] = observed

    assert review(Provider(payload)).quality_status == "REPLICA_REVIEW_PASSED"


def test_first_frame_opening_override_replaces_stale_first_motion():
    expected = expectations()
    expected["opening_action"] = "从确认首帧的坐姿开始，坐着转头看向庭院"
    provider = Provider()
    review(provider, expected)
    first = context(provider)["segments"][0]
    assert first["action"] == expected["opening_action"]
    assert "motion" not in first
    assert "camera_motion" not in first


def facts_expectations() -> dict:
    expected = expectations()
    expected["shots"][0]["facts"] = {
        "schema_version": "storyboard.facts.v1",
        "camera_shot_id": "camera-1",
        "entry_boundary": "VIDEO_START",
        "subjects": [
            {"subject_id": "p1", "label": "主讲人", "kind": "PERSON", "visibility": "VISIBLE"}
        ],
        "primary_subject_id": "p1",
        "actions": [
            {
                "subject_id": "p1",
                "translation": "MOVING",
                "gait": "WALKING",
                "turning": "NONE",
                "gesture": "GESTURING",
                "direction": "away_from_camera",
                "path": "从院子走向门口",
                "hand_detail": "右手指向门口",
                "description": "主讲人边走边做手势",
            }
        ],
        "camera": {"motion": "STATIC", "detail": ""},
        "relative_motion": "主讲人逐渐远离固定机位",
        "evidence": [
            {
                "source": "VIDEO",
                "fields": ["actions"],
                "start_time": 0,
                "end_time": 2,
                "observation": "这是源视频的动作证据，不是成片证据",
            }
        ],
    }
    expected["shots"][0]["motion"] = {"subject_motion_state": "STATIC"}
    expected["shots"][0]["action"] = "过期文字：人物静止"
    return expected


def test_result_review_uses_subject_facts_but_never_supplies_source_evidence_as_observation():
    expected = facts_expectations()
    before = copy.deepcopy(expected)
    provider = Provider()
    assert review(provider, expected).quality_status == "REPLICA_REVIEW_PASSED"
    first = context(provider)["segments"][0]
    assert first["motion"]["subject_motion_state"] == "WALKING+GESTURING_ONLY"
    assert "过期文字" not in first["action"]
    assert first["expected_facts"]["actions"][0]["subject_id"] == "p1"
    assert "evidence" not in first["expected_facts"]
    assert "这是源视频的动作证据" not in provider.calls[0]["instructions"]
    assert expected == before


@pytest.mark.parametrize("override", ["opening", "revised"])
def test_result_review_drops_stale_facts_after_user_overrides(override: str):
    expected = facts_expectations()
    provider = Provider()
    if override == "opening":
        expected["opening_action"] = "坐在院子里抬头看向门口"
        result = review(provider, expected)
    else:
        result = review(provider, expected, prompt_text="全程坐着做手势，无行走。")
    assert result.quality_status == "REPLICA_REVIEW_PASSED"
    first = context(provider)["segments"][0]
    assert "expected_facts" not in first and "motion" not in first
    assert "过期文字" not in provider.calls[0]["instructions"]


def test_result_review_does_not_silently_ignore_invalid_facts():
    expected = facts_expectations()
    expected["shots"][0]["facts"]["actions"][0]["subject_id"] = "missing-person"
    provider = Provider()
    result = review(provider, expected)
    assert result.issue_codes == ["REPLICA_REVIEW_INCOMPLETE"]
    assert not provider.calls


def test_replaced_scene_does_not_require_old_scene_objects():
    expected = expectations()
    expected["replace_scene"] = True
    provider = Provider()
    review(provider, expected)
    data = context(provider)
    assert data["scene_replaced"] is True
    assert all("scene" not in item for item in data["segments"])
    assert "不得要求恢复源场景" in provider.calls[0]["instructions"]


@pytest.mark.parametrize("marked_revised", [True, False])
def test_actual_final_prompt_takes_precedence_over_old_motion_and_timing(marked_revised: bool):
    expected = expectations()
    final_text = "最终确认：全程坐着讲解，不行走；台词：看看院子。"
    if marked_revised:
        expected.update(prompt_revised=True, prompt_text=final_text)
    provider = Provider()
    review(provider, expected, prompt_text=final_text)
    data = context(provider)
    assert data["final_prompt"] == final_text
    assert data["prompt_revised"] is True
    assert data["confirmed_script"] is None
    assert all(item["start_time"] == 0 and item["end_time"] == 8 for item in data["segments"])
    assert all("action" not in item and "motion" not in item for item in data["segments"])


@pytest.mark.parametrize(
    "bad_expected",
    [
        {},
        {"shots": []},
        {**expectations(), "output_duration_seconds": 30},
        {**expectations(), "shots": [None]},
    ],
)
def test_invalid_expectations_do_not_call_provider(bad_expected: dict):
    provider = Provider()
    result = review(provider, bad_expected)
    assert result.quality_status == "REPLICA_REVIEW_REQUIRED"
    assert result.issue_codes == ["REPLICA_REVIEW_INCOMPLETE"]
    assert not provider.calls


def test_provider_unavailability_is_safe_and_never_retried():
    provider = Provider(error=RuntimeError("provider unavailable"))
    assert review(provider) == unavailable_replica_review()
    assert len(provider.calls) == 1
    assert review(object()) == unavailable_replica_review()


def test_invalid_json_is_incomplete_not_a_positive_verdict():
    class InvalidProvider:
        def review_generated_replica(self, **kwargs):
            return SimpleNamespace(text="not JSON")

    result = review(InvalidProvider())
    assert result.issue_codes == ["REPLICA_REVIEW_INCOMPLETE"]


@pytest.mark.parametrize(
    "change",
    [
        None,
        {"status": "UNKNOWN"},
        {"source": "ASR"},
        {"source": None},
        {"timestamps": [2, 2]},
        {"timestamps": [0.5, 9]},
        {"word": "错词"},
        {"observed": "全片标准普通话"},
        {"observed": "仅核对字幕，“院”字应该是去声。"},
        {"observed": "听不出“院”的声调。"},
        {"observed": "“院”声调正确，四川口音明显。"},
        {"observed": "“院”字的韵母听不清。"},
        {"observed": "没法分辨口音，“院”是去声。"},
    ],
)
def test_transcription_match_cannot_stand_in_for_listening(change):
    payload = result_payload()
    if change is None:
        payload.pop("pronunciation")
    else:
        payload["pronunciation"].update(change)
    provider = Provider(payload)
    result = review(provider)
    assert len(provider.calls) == 1
    assert context(provider)["pronunciation_required"] is True
    assert result.quality_status == "REPLICA_REVIEW_REQUIRED"
    assert "REPLICA_PRONUNCIATION_UNVERIFIED" in result.issue_codes


def test_regional_accent_with_correct_words_never_passes_or_causes_a_second_call():
    payload = result_payload()
    payload["speech"]["observed"] = "实际按字说了看看院子，但发音带明显的四川口音"
    payload["pronunciation"].update(status="MISMATCH", observed="院字声调有明显地方口音")
    provider = Provider(payload)
    result = review(provider)
    assert result.issue_codes == ["REPLICA_PRONUNCIATION_MISMATCH"]
    assert len(provider.calls) == 1
    payload["pronunciation"] = result_payload()["pronunciation"]
    assert review(Provider(payload)).quality_status == "REPLICA_REVIEW_REQUIRED"


def test_silence_does_not_require_pronunciation_evidence():
    expected = expectations()
    expected.update(script_text="", prompt_text="无口播")
    payload = result_payload()
    payload.pop("pronunciation")
    payload["speech"]["observed"] = "全片只有环境声，没有人声。"
    provider = Provider(payload)
    assert review(provider, expected).quality_status == "REPLICA_REVIEW_PASSED"
    assert context(provider)["pronunciation_required"] is False


@pytest.mark.parametrize(
    "heard",
    [
        "实听‘川’的声母读错，典型四川腔。",
        "‘川’的声母平翘不分，川普。",
        "‘川’的声调明显错误。",
        "‘川’的声母清晰，平翘舌不分。",
        "‘川’的声调不符合普通话。",
        "‘川’使用重庆腔，声母有偏差。",
        "‘川’的声调是根据分镜猜的。",
    ],
)
def test_a_quoted_character_must_not_erase_an_accent_observation(heard):
    expected = expectations()
    expected["script_text"] = "到四川看院子，咱们上楼。"
    payload = result_payload()
    payload["pronunciation"].update(word="川", observed=heard)
    assert review(Provider(payload), expected).quality_status == "REPLICA_REVIEW_REQUIRED"
    payload["pronunciation"]["observed"] = "实听‘川’翘舌声母准确，未听到地方口音。"
    assert review(Provider(payload), expected).quality_status == "REPLICA_REVIEW_PASSED"


@pytest.mark.parametrize("heard", ["仅有字幕，未听到声音。", "ASR 正确", "整段无人说话。"])
def test_speech_must_not_contradict_original_voice(heard):
    payload = result_payload()
    payload["speech"]["observed"] = heard
    assert review(Provider(payload)).quality_status == "REPLICA_REVIEW_REQUIRED"


def test_no_narration_must_not_exempt_a_revised_spoken_prompt_or_extra_voice():
    expected = expectations()
    expected.update(script_text="", prompt_text="无口播")
    payload = result_payload()
    payload["speech"]["observed"] = "听到一声“来这里”。"
    assert review(Provider(payload), expected).quality_status == "REPLICA_REVIEW_REQUIRED"
    provider = Provider(payload)
    result = review(provider, expected, prompt_text="<d>[Mandarin] 今天出门 </d>")
    assert result.quality_status == "REPLICA_REVIEW_REQUIRED"
    assert provider.calls == []


def test_listening_evidence_covers_each_spoken_interval_and_never_just_silence():
    expected = expectations()
    first, last = expected["shots"]
    first.update(spoken_text="看看", end_time=1)
    last.update(spoken_text="院子")
    expected["shots"].insert(1, {"shot_id": "silent", "start_time": 1, "end_time": 2})
    payload = result_payload()
    payload["shots"][0].update(dict.fromkeys(("action", "camera", "timing"), observation(0.1, 1.9)))
    payload["shots"].insert(
        1,
        {
            "shot_id": "silent",
            **dict.fromkeys(("action", "camera", "timing"), observation(2.1, 3.9)),
        },
    )
    for points in ([2.2, 2.8], [0.1, 1.8], [0.1, 2.5, 5.5]):
        payload["pronunciation"]["timestamps"] = points
        assert review(Provider(payload), expected).quality_status == "REPLICA_REVIEW_REQUIRED"
    payload["pronunciation"]["timestamps"] = [0.1, 5.5]
    provider = Provider(payload)
    assert review(provider, expected).quality_status == "REPLICA_REVIEW_PASSED"
    assert context(provider)["spoken_ranges"] == [[0, 2], [4, 8]]


def test_a_punctuation_mark_cannot_substitute_for_a_spoken_word():
    expected = expectations()
    expected["script_text"] += "。"
    payload = result_payload()
    payload["pronunciation"].update(word="。", observed="声调清楚。")
    assert review(Provider(payload), expected).quality_status == "REPLICA_REVIEW_REQUIRED"
