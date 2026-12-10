"""MiniMax-H3-Image 生图主路径的单元测试：客户端协议、Provider 封装、质检放宽。

生图查询响应体官方未文档化，这里的夹具按视频查询同族形态构造；真实响应
上线后如有出入，以外呼日志（external_call_logs）为准迭代解析层。
"""

from __future__ import annotations

import base64
import json

import pytest

from app.generation import H3ProviderFailed
from app.metaso_image import (
    H3_IMAGE_CONTACT_SHEET_SIZE,
    H3_IMAGE_MODEL,
    H3_IMAGE_VIEW_SIZE,
    MetasoH3ImageClient,
    h3_image_data_uri,
    h3_image_size_for_aspect,
)


class ScriptedTransport:
    """按脚本回放响应的传输层：记录请求，便于断言协议细节。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[tuple[str, str, dict[str, str], bytes | None]] = []

    def request(self, method, url, *, headers, body=None):
        self.requests.append((method, url, dict(headers), body))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _json_body(raw: bytes | None) -> dict:
    assert raw is not None
    return json.loads(raw.decode())


def _png_bytes() -> bytes:
    # 1x1 合法 PNG（IEND 齐全）即可：下载层不做像素校验。
    return bytes.fromhex(
        "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
        "0000000a49444154789c6300010000050001"
        "0d0a2db4"
        "0000000049454e44ae426082"
    )


def _image_input(content: bytes = b"fake-image", content_type: str = "image/png"):
    from app.first_frames import ImageInput

    return ImageInput(content=content, content_type=content_type, filename="ref.png")


def test_h3_image_size_mapping_uses_contact_sheet_and_view_defaults():
    assert h3_image_size_for_aspect("16:9", None) == H3_IMAGE_CONTACT_SHEET_SIZE
    assert h3_image_size_for_aspect("2:3", None) == H3_IMAGE_VIEW_SIZE
    assert h3_image_size_for_aspect(None, "2560x1440") == "2560x1440"
    assert h3_image_size_for_aspect(None, None) == H3_IMAGE_CONTACT_SHEET_SIZE


def test_h3_image_size_rejects_out_of_budget_pixels():
    with pytest.raises(H3ProviderFailed):
        h3_image_size_for_aspect(None, "100x100")
    with pytest.raises(H3ProviderFailed):
        h3_image_size_for_aspect(None, "9999x9999")
    with pytest.raises(H3ProviderFailed):
        h3_image_size_for_aspect(None, "wide")


def test_h3_image_data_uri_encodes_supported_types():
    uri = h3_image_data_uri(_image_input(content=b"abc", content_type="image/png"))
    assert uri == "data:image/png;base64," + base64.b64encode(b"abc").decode()
    with pytest.raises(H3ProviderFailed):
        h3_image_data_uri(_image_input(content=b"gif", content_type="image/gif"))


def test_submit_sends_single_layer_images_and_frozen_prompt():
    transport = ScriptedTransport([json.dumps({"task_id": "img-task-1"}).encode()])
    client = MetasoH3ImageClient(api_key="k", transport=transport)

    task_id = client.submit(
        prompt="五视图合成图",
        images=[_image_input(), _image_input(content=b"b", content_type="image/jpeg")],
        size=H3_IMAGE_CONTACT_SHEET_SIZE,
        output_format="png",
    )

    assert task_id == "img-task-1"
    method, url, headers, body = transport.requests[0]
    assert method == "POST"
    assert url.endswith("/api/minimax/v2/image_generation")
    assert headers["Authorization"] == "Bearer k"
    payload = _json_body(body)
    assert payload["model"] == H3_IMAGE_MODEL
    # 人物链路身份锁契约禁止供应商改写提示词。
    assert payload["enhance_prompt"] is False
    assert payload["output_format"] == "png"
    assert payload["size"] == H3_IMAGE_CONTACT_SHEET_SIZE
    assert isinstance(payload["images"], list)
    assert set(payload["images"][0].keys()) == {"image_url"}
    assert payload["images"][0]["image_url"].startswith("data:image/png;base64,")
    assert payload["images"][1]["image_url"].startswith("data:image/jpeg;base64,")


def test_submit_rejects_bad_prompt_and_too_many_images():
    client = MetasoH3ImageClient(api_key="k", transport=ScriptedTransport([]))
    with pytest.raises(H3ProviderFailed):
        client.submit(prompt="")
    with pytest.raises(H3ProviderFailed):
        client.submit(prompt="x" * 2001)
    with pytest.raises(H3ProviderFailed):
        client.submit(prompt="ok", images=[_image_input() for _ in range(4)])


def test_submit_http_error_propagates_status_for_task_layer_classification():
    from app.generation import UrllibMetasoHttpTransport  # noqa: F401  语义对齐提醒

    class HttpErrorTransport(ScriptedTransport):
        def request(self, method, url, *, headers, body=None):
            self.requests.append((method, url, dict(headers), body))
            raise H3ProviderFailed("H3 provider returned HTTP 402", http_status=402)

    transport = HttpErrorTransport([])
    client = MetasoH3ImageClient(api_key="k", transport=transport)
    with pytest.raises(H3ProviderFailed) as exc_info:
        client.submit(prompt="ok")
    assert exc_info.value.http_status == 402
    assert exc_info.value.provider_task_id is None


def test_query_parses_task_wrapped_and_bare_success_payloads():
    client = MetasoH3ImageClient(
        api_key="k",
        transport=ScriptedTransport(
            [
                json.dumps(
                    {
                        "task": {
                            "status": "succeeded",
                            "content": {"url": "https://files.metaso.cn/a.png"},
                        }
                    }
                ).encode(),
                json.dumps(
                    {"status": "succeeded", "url": "https://files.metaso.cn/b.png"}
                ).encode(),
            ]
        ),
    )
    first = client.query("t1")
    assert first.status == "SUCCEEDED"
    assert first.result_url == "https://files.metaso.cn/a.png"
    second = client.query("t2")
    assert second.status == "SUCCEEDED"
    assert second.result_url == "https://files.metaso.cn/b.png"


def test_query_treats_queued_unknown_and_processing_as_running():
    client = MetasoH3ImageClient(
        api_key="k",
        transport=ScriptedTransport(
            [
                json.dumps({"status": "queued"}).encode(),
                json.dumps({"status": "some_new_state"}).encode(),
            ]
        ),
    )
    assert client.query("t1").status == "RUNNING"
    assert client.query("t2").status == "RUNNING"


def test_query_failed_carries_provider_reason():
    client = MetasoH3ImageClient(
        api_key="k",
        transport=ScriptedTransport(
            [json.dumps({"status": "failed", "error": {"message": "内容审核未通过"}}).encode()]
        ),
    )
    result = client.query("t1")
    assert result.status == "FAILED"
    assert result.failure_reason == "内容审核未通过"


def test_query_file_id_without_url_is_terminal_failure_with_task_id():
    client = MetasoH3ImageClient(
        api_key="k",
        transport=ScriptedTransport(
            [json.dumps({"status": "succeeded", "file_id": "424010985738630"}).encode()]
        ),
    )
    with pytest.raises(H3ProviderFailed) as exc_info:
        client.query("t1")
    assert exc_info.value.provider_task_id == "t1"
    assert exc_info.value.terminal


def test_generate_polls_until_succeeded_then_downloads():
    png = _png_bytes()
    transport = ScriptedTransport(
        [
            json.dumps({"task_id": "img-9"}).encode(),
            json.dumps({"status": "queued"}).encode(),
            json.dumps(
                {"status": "succeeded", "content": {"url": "https://files.metaso.cn/x.png"}}
            ).encode(),
            png,
        ]
    )
    sleeps: list[float] = []
    client = MetasoH3ImageClient(
        api_key="k", transport=transport, sleeper=sleeps.append, poll_interval_seconds=0.5
    )

    content = client.generate(prompt="五视图", size=H3_IMAGE_CONTACT_SHEET_SIZE)

    assert content == png
    # 提交、轮询、轮询、下载四条请求全部发出。
    assert len(transport.requests) == 4
    assert transport.requests[-1][0] == "GET"
    assert sleeps == [0.5]


def test_generate_timeout_keeps_provider_task_id_for_reconciliation():
    transport = ScriptedTransport(
        [json.dumps({"task_id": "img-keep"}).encode()]
        + [json.dumps({"status": "running"}).encode()] * 6
    )
    client = MetasoH3ImageClient(
        api_key="k", transport=transport, sleeper=lambda _s: None, max_poll_attempts=3
    )
    with pytest.raises(H3ProviderFailed) as exc_info:
        client.generate(prompt="ok")
    assert exc_info.value.provider_task_id == "img-keep"


def _provider():
    from app.character_image_provider import MetasoH3ImageCharacterProvider

    transport = ScriptedTransport(
        [
            json.dumps({"task_id": "img-sheet"}).encode(),
            json.dumps(
                {"status": "succeeded", "content": {"url": "https://files.metaso.cn/sheet.png"}}
            ).encode(),
            _png_bytes(),
        ]
    )
    client = MetasoH3ImageClient(api_key="k", transport=transport, sleeper=lambda _s: None)
    return MetasoH3ImageCharacterProvider(client=client), transport


def test_character_provider_edit_returns_png_and_ignores_requested_model_name():
    provider, transport = _provider()

    generated = provider.edit(
        model="gpt-image-2",
        prompt="五视图合成图",
        source_image=_image_input(),
        character_reference_images=[],
        output_count=1,
        aspect_ratio="16:9",
    )

    assert len(generated) == 1
    assert generated[0].content_type == "image/png"
    payload = _json_body(transport.requests[0][3])
    assert payload["model"] == H3_IMAGE_MODEL
    assert payload["size"] == H3_IMAGE_CONTACT_SHEET_SIZE


def test_character_provider_generate_view_validates_model_and_prefixes_task_id():
    from app.character_image_generation import CharacterImageRequest

    provider, transport = _provider()
    request = CharacterImageRequest(
        task_id="task-1",
        character_version_id="version-1",
        view_type="FRONT_FACE",
        candidate_number=1,
        attempt=1,
        model="gpt-image-2",
        source_sha256="a" * 64,
        source_content=b"\x89PNG\r\n\x1a\nsource-bytes",
        persona_snapshot={"name": "祥哥"},
        provider_parameters={},
        template_version=None,
        template_hash=None,
    )

    result = provider.generate_view(request)

    assert result.content_type == "image/png"
    assert result.provider_task_id.startswith("h3img-")
    payload = _json_body(transport.requests[0][3])
    assert payload["size"] == H3_IMAGE_VIEW_SIZE


def test_h3_prompts_stay_within_provider_budget():
    """H3 prompt 上限 2000 字符：三套提示词的长度在此锁定，防止漂移超限。"""
    from app.character_prompt_contract import (
        H3_CONTACT_SHEET_PROMPT,
        H3_IMAGE_PROMPT_MAX_CHARS,
        h3_scene_contact_sheet_prompt,
        h3_view_prompt,
    )

    assert len(H3_CONTACT_SHEET_PROMPT) <= H3_IMAGE_PROMPT_MAX_CHARS
    scene = h3_scene_contact_sheet_prompt(
        scene_description="乡村别墅施工现场",
        costume_description="身穿黑色皮夹克外套",
    )
    assert len(scene) <= H3_IMAGE_PROMPT_MAX_CHARS
    view = h3_view_prompt(
        view_instruction=(
            "View: fully frontal head-and-shoulders close-up, nose and shoulders facing "
            "directly toward the camera, with face and upper chest inside safe margins."
        ),
        persona_lines=[
            "Persona: 祥哥 — 包工头",
            "Scene: 乡村别墅施工现场",
            "Costume: 身穿黑色皮夹克外套",
        ],
    )
    assert len(view) <= H3_IMAGE_PROMPT_MAX_CHARS


def test_h3_scene_prompt_rejects_oversize_user_inputs_before_payment():
    from fastapi import HTTPException

    from app.character_prompt_contract import h3_scene_contact_sheet_prompt

    with pytest.raises(HTTPException) as exc_info:
        h3_scene_contact_sheet_prompt(
            scene_description="超" * 900,
            costume_description="服" * 900,
        )
    assert exc_info.value.status_code == 422
    assert exc_info.value.detail["code"] == "SCENE_LOOK_INPUTS_TOO_LONG"


def test_prepare_generation_switches_default_prompt_by_provider(monkeypatch):
    """H3 主路径默认用精简提示词；Apilio 路径保持原提示词不变。"""
    import types

    import app.simple_character as sc
    from app.character_prompt_contract import H3_CONTACT_SHEET_PROMPT

    captured: dict[str, object] = {}

    def fake_generate(provider, **kwargs):
        captured["prompt"] = kwargs.get("prompt")
        return (b"png-bytes", "image/png", "image_provider")

    monkeypatch.setattr(sc, "_generate_contact_sheet_content", fake_generate)
    monkeypatch.setattr(sc, "validate_simple_character_source", lambda *a, **k: None)

    h3_provider = types.SimpleNamespace(provider_name="metaso_h3_image")
    sc.prepare_simple_character_generation(
        source_content=b"x",
        source_content_type="image/png",
        display_name="祥哥",
        image_provider=h3_provider,
    )
    assert captured["prompt"] == H3_CONTACT_SHEET_PROMPT

    apilio_provider = types.SimpleNamespace(provider_name="apilio")
    sc.prepare_simple_character_generation(
        source_content=b"x",
        source_content_type="image/png",
        display_name="祥哥",
        image_provider=apilio_provider,
    )
    assert captured["prompt"] == sc.SIMPLE_CONTACT_SHEET_PROMPT
