"""拆解失败必须可诊断：上游拒绝的原话要留下来，且不能泄露签名地址。

生产事故背景：2026-09-20 云端 worker 打出
``Apilio video analysis request failed with HTTP status 400``，桌面端却只
显示「视频拆解服务返回了无法解析的结果，请重试或更换参考视频。」——五条
互不相干的失败路径共用这一句，落库的 ``error_message_redacted`` 存的也是
同一句，于是根因在 UI、数据库、日志三处同时消失。
"""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Mapping
from urllib.error import HTTPError, URLError

import pytest

from app.analysis import (
    HTTP_FAILURE_PHASE,
    RESPONSE_FAILURE_PHASE,
    AnalysisProviderFailed,
    UrllibApilioChatTransport,
    analysis_task_context,
)
from app.analysis_routes import analysis_provider_error

SIGNED_URL = (
    "https://bucket.cos.ap-shanghai.myqcloud.com/verified-uploads/a/b/c.mp4"
    "?q-sign-algorithm=sha1&q-signature=deadbeefcafe&q-key-time=1;2"
)


def _http_error(status: int, body: str) -> HTTPError:
    return HTTPError(
        url="https://api.apilio.ai/v1/chat/completions",
        code=status,
        msg="Bad Request",
        hdrs=None,  # type: ignore[arg-type]
        fp=io.BytesIO(body.encode("utf-8")),
    )


class _RefusingUrlopen:
    """A urlopen stand-in that always raises the given HTTPError."""

    def __init__(self, error: HTTPError) -> None:
        self.error = error

    def __call__(self, request: object, timeout: float) -> object:
        raise self.error


def _post_and_capture(
    monkeypatch: pytest.MonkeyPatch, *, status: int, body: str
) -> AnalysisProviderFailed:
    monkeypatch.setattr("app.analysis.urlopen", _RefusingUrlopen(_http_error(status, body)))
    transport = UrllibApilioChatTransport()
    headers: Mapping[str, str] = {"Authorization": "Bearer secret-key"}
    with pytest.raises(AnalysisProviderFailed) as caught:
        transport.post("https://api.apilio.ai/v1/chat/completions", headers=headers, body=b"{}")
    return caught.value


def test_http_rejection_carries_the_upstream_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """400 的响应体里写着上游为什么拒，必须带出来而不是只留一个状态码。"""
    body = json.dumps({"error": {"message": "model gemini-3.1-pro-preview is not available"}})
    failure = _post_and_capture(monkeypatch, status=400, body=body)

    assert failure.http_status == 400
    assert failure.failure_phase == HTTP_FAILURE_PHASE
    assert "gemini-3.1-pro-preview is not available" in str(failure)


def test_http_rejection_redacts_signed_urls_from_the_upstream_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上游常把请求原样回显，响应体里可能带签名地址；不能落进消息或库。"""
    body = json.dumps({"error": {"message": f"could not fetch {SIGNED_URL}"}})
    failure = _post_and_capture(monkeypatch, status=400, body=body)

    message = str(failure)
    assert "q-signature" not in message
    assert "deadbeefcafe" not in message
    assert "bucket.cos.ap-shanghai.myqcloud.com" not in message


def test_http_rejection_reason_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """上游可能吐回整个请求体；诊断信息不该撑爆日志和 DB 字段。"""
    failure = _post_and_capture(monkeypatch, status=400, body="x" * 10_000)

    assert len(str(failure)) < 600


def test_unreadable_upstream_body_still_reports_the_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """响应体读不出来时要降级，不能让诊断代码自己抛异常盖掉真错误。"""
    failure = _post_and_capture(monkeypatch, status=400, body="")

    assert failure.http_status == 400
    assert "400" in str(failure)


def test_provider_error_surfaces_the_specific_reason_not_the_catch_all() -> None:
    """五条路径不能再共用「返回了无法解析的结果」这一句。"""
    failure = AnalysisProviderFailed(
        "Apilio 拒绝了请求（HTTP 400）：model is not available",
        http_status=400,
        failure_phase=HTTP_FAILURE_PHASE,
    )

    mapped = analysis_provider_error(failure)
    detail = mapped.detail
    assert isinstance(detail, dict)
    assert "model is not available" in str(detail["message"])


def test_provider_error_does_not_tell_users_to_retry_what_cannot_be_retried() -> None:
    """retryable=False 时还说「请重试」，会让用户反复白试。"""
    failure = AnalysisProviderFailed(
        "拆解结果格式无效。",
        failure_phase=RESPONSE_FAILURE_PHASE,
        retryable=False,
    )

    mapped = analysis_provider_error(failure)
    detail = mapped.detail
    assert isinstance(detail, dict)
    assert detail["retryable"] is False
    assert "请重试" not in str(detail["message"])


def test_rate_limited_and_network_failures_keep_their_actionable_wording() -> None:
    """限流的文案本来就可执行，后续改动不能把它弄丢。"""
    limited = analysis_provider_error(
        AnalysisProviderFailed("429", http_status=429, failure_phase=HTTP_FAILURE_PHASE)
    )
    assert isinstance(limited.detail, dict)
    assert "限流" in str(limited.detail["message"])
    assert limited.status_code == 429


def test_network_failure_wording_does_not_blame_the_customer_network() -> None:
    """拆解请求由服务端发起：超时或断连是服务端到上游的问题，与客户网络无关。

    近 30 天 8 个拆解任务因上游 240 秒无响应而失败，文案却让客户「检查网络」，
    客户无从自救。超时与连接失败分开说，都只建议稍后重试。
    """
    timed_out = analysis_provider_error(
        AnalysisProviderFailed(
            "视频分析请求失败（TimeoutError）",
            failure_phase="network",
            retryable=True,
            upstream_diagnostic={"failure_kind": "timeout"},
        )
    )
    assert isinstance(timed_out.detail, dict)
    assert timed_out.detail["code"] == "ANALYSIS_PROVIDER_UNREACHABLE"
    assert timed_out.detail["message"] == "视频拆解服务响应超时，请稍后重试。"
    assert timed_out.status_code == 503

    refused = analysis_provider_error(
        AnalysisProviderFailed(
            "视频分析请求失败（URLError）",
            failure_phase="network",
            retryable=True,
            upstream_diagnostic={"failure_kind": "connect"},
        )
    )
    assert isinstance(refused.detail, dict)
    assert refused.detail["message"] == "暂时无法连接视频拆解服务，请稍后重试。"
    assert refused.status_code == 503


@pytest.mark.parametrize(
    ("http_status", "reason"),
    [
        (413, "openai_error"),
        (
            500,
            "get file data from '[已脱敏地址]' failed: "
            "file size exceeds maximum allowed size: 64MB",
        ),
    ],
)
def test_oversized_reference_video_gets_an_actionable_message(
    http_status: int, reason: str
) -> None:
    """参考视频过大时上游只回状态码或一段技术原因，客户看不出该怎么办。

    生产上 39MB 的参考视频被 413 拒绝、66MB 以上报超过 64MB，成功过的最大体积
    又有 43.6MB——没有可靠阈值，文案不写数字，只引导压缩或剪辑。
    """
    mapped = analysis_provider_error(
        AnalysisProviderFailed(
            f"视频拆解服务拒绝了请求（HTTP {http_status}）：{reason}",
            http_status=http_status,
            failure_phase=HTTP_FAILURE_PHASE,
            upstream_diagnostic={"http_status": http_status, "reason": reason},
        )
    )
    detail = mapped.detail
    assert isinstance(detail, dict)
    assert detail["code"] == "ANALYSIS_PROVIDER_FAILED"
    assert detail["message"] == "参考视频文件过大，云端无法拆解；请压缩或剪辑视频后重试。"


def test_http_rejection_exposes_a_structured_diagnostic_for_persistence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """诊断要能落库：结构化字段随异常携带，而不是只活在日志文本里。"""
    body = json.dumps({"error": {"message": "model gemini-3.8-flash is not available"}})
    failure = _post_and_capture(monkeypatch, status=400, body=body)

    diagnostic = failure.upstream_diagnostic
    assert diagnostic is not None
    assert diagnostic["http_status"] == 400
    assert diagnostic["failure_phase"] == HTTP_FAILURE_PHASE
    assert "gemini-3.8-flash is not available" in diagnostic["reason"]


def test_http_rejection_diagnostic_is_redacted_and_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """落库的诊断同样不许带签名地址，也不能被上游回应撑爆。"""
    body = json.dumps({"error": {"message": f"could not fetch {SIGNED_URL}"}})
    failure = _post_and_capture(monkeypatch, status=403, body=body)

    diagnostic = failure.upstream_diagnostic
    assert diagnostic is not None
    assert "deadbeefcafe" not in diagnostic["reason"]
    assert len(diagnostic["reason"]) <= 320


def test_network_failure_carries_the_network_phase_diagnostic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """断网没有 HTTP 状态码，但仍要有结构化诊断（phase=network）。"""

    def refusing(request: object, timeout: float) -> object:
        raise URLError("connection refused")

    monkeypatch.setattr("app.analysis.urlopen", refusing)
    transport = UrllibApilioChatTransport()
    with pytest.raises(AnalysisProviderFailed) as caught:
        transport.post("https://api.apilio.ai/v1/chat/completions", headers={}, body=b"{}")

    diagnostic = caught.value.upstream_diagnostic
    assert diagnostic is not None
    assert diagnostic["http_status"] is None
    assert diagnostic["failure_phase"] == "network"
    assert diagnostic["reason"] == "URLError"


def test_provider_logs_carry_the_analysis_task_reference(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """provider 层日志必须带 task/project/asset，否则线上无从把失败归位。"""
    body = json.dumps({"error": {"message": "nope"}})
    monkeypatch.setattr("app.analysis.urlopen", _RefusingUrlopen(_http_error(400, body)))
    transport = UrllibApilioChatTransport()

    with caplog.at_level(logging.WARNING, logger="app.analysis"):
        with analysis_task_context(task_id="t-1", project_id="p-1", asset_id="a-1"):
            with pytest.raises(AnalysisProviderFailed):
                transport.post("https://api.apilio.ai/v1/chat/completions", headers={}, body=b"{}")

    assert "task=t-1 project=p-1 asset=a-1" in caplog.text
    assert "HTTP 状态 400" in caplog.text
    assert "Apilio" not in caplog.text


def test_provider_logs_outside_a_task_context_stay_labelled(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """非任务路径（本地探测等）调用也不能丢日志——关联键退化为占位符。"""
    body = json.dumps({"error": {"message": "nope"}})
    monkeypatch.setattr("app.analysis.urlopen", _RefusingUrlopen(_http_error(400, body)))
    transport = UrllibApilioChatTransport()

    with caplog.at_level(logging.WARNING, logger="app.analysis"):
        with pytest.raises(AnalysisProviderFailed):
            transport.post("https://api.apilio.ai/v1/chat/completions", headers={}, body=b"{}")

    assert "task=-" in caplog.text
