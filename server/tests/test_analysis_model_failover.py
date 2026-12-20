"""视频拆解主模型被限流/下线时，自动切换备选模型重试，而不是整条任务直接失败。

背景：gemini-3.8-flash 是当前拆解主模型，线上频繁 429 限流；任务一旦失败
只能等用户手动重试。另据 2026-09-20 事故复盘，上游下线某个模型时表现为
HTTP 400 全量失败。这两类「换个模型就能活」的失败都不该烧掉一次用户任务。

2026-12-19 起视频入口（带调用预算）在 5xx 与超时后也换备选模型；不带预算的
文本类入口保持「只在明确被拒或模型不可用时切换」。
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from typing import Any, cast

import pytest

from app import analysis_routes
from app.analysis import (
    APILIO_ANALYSIS_FALLBACK_MODELS,
    APILIO_ANALYSIS_MODEL,
    FAILOVER_RETRY_WAIT_SECONDS,
    HTTP_FAILURE_PHASE,
    NETWORK_FAILURE_PHASE,
    REQUEST_FAILURE_PHASE,
    RESPONSE_FAILURE_PHASE,
    SOURCE_REVIEW_HANDOFF_SECONDS,
    AnalysisProviderFailed,
    ApilioGemini,
    UrllibApilioChatTransport,
    VideoCallBudget,
    parse_analysis_fallback_models,
)
from app.settings import validate_provider_config

PRIMARY = "gemini-3.8-flash"
BACKUP = "gemini-3.7-flash"


def _rate_limited() -> AnalysisProviderFailed:
    return AnalysisProviderFailed(
        "视频拆解服务拒绝了请求（HTTP 429）",
        http_status=429,
        failure_phase=HTTP_FAILURE_PHASE,
        retryable=True,
    )


def _model_unavailable(model: str) -> AnalysisProviderFailed:
    return AnalysisProviderFailed(
        f"视频拆解服务拒绝了请求（HTTP 400）：model {model} is not available",
        http_status=400,
        failure_phase=HTTP_FAILURE_PHASE,
        upstream_diagnostic={"reason": f"model {model} is not available"},
    )


def _success_body(content: str = '{"ok": true}') -> bytes:
    return json.dumps({"id": "resp-ok", "choices": [{"message": {"content": content}}]}).encode()


class _ScriptedTransport:
    """按脚本依次返回成功响应或抛出失败，并记录每次请求实际使用的模型名。"""

    def __init__(self, script: list[bytes | Exception]) -> None:
        self._pending = list(script)
        self.requested_models: list[str] = []

    def post(
        self, url: str, *, headers: Mapping[str, str], body: bytes
    ) -> tuple[bytes, Mapping[str, str]]:
        payload = json.loads(body.decode("utf-8"))
        assert isinstance(payload.get("model"), str) and payload["model"]
        self.requested_models.append(payload["model"])
        outcome = self._pending.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome, {}


def _provider(
    script: list[bytes | Exception],
    *,
    model: str = PRIMARY,
    fallback_models: tuple[str, ...] = (BACKUP,),
    pause: Any = None,
) -> tuple[ApilioGemini, _ScriptedTransport]:
    transport = _ScriptedTransport(script)
    provider = ApilioGemini(
        api_key="k",
        model=model,
        fallback_models=fallback_models,
        transport=transport,
        failover_pause=(lambda _seconds: None) if pause is None else pause,
    )
    return provider, transport


def _budgeted_provider(
    script: list[bytes | Exception],
    *,
    budget: VideoCallBudget,
) -> tuple[ApilioGemini, _ScriptedTransport]:
    """带调用预算的 provider——视频任务工厂领取租约后走的就是这条路径。"""
    transport = _ScriptedTransport(script)
    provider = ApilioGemini(
        api_key="k",
        model=PRIMARY,
        fallback_models=(BACKUP,),
        transport=transport,
        failover_pause=lambda _seconds: None,
        video_call_budget=budget,
    )
    return provider, transport


def test_budgeted_primary_rate_limited_three_times_still_reaches_backup() -> None:
    """带预算时主模型连续 3 次 429，备选模型仍须拿到一次请求。

    2026-12-18 生产事故：源片复核预留一次调用后，主流程上限（4−1=3）恰好等于
    主模型「首发 + 2 次同模型重试」，主模型持续限流时预算被它自己耗尽，备选
    模型一次请求都没发出，当天 24 个拆解任务全部失败——而备选模型当时可用。
    """
    provider, transport = _budgeted_provider(
        [_rate_limited(), _rate_limited(), _rate_limited(), _success_body()],
        budget=VideoCallBudget(attempt_deadline=float("inf"), source_review_timeout_seconds=120),
    )

    response = provider.analyze(
        video_uri="https://example.com/reference.mp4", duration_seconds=15.0
    )

    assert transport.requested_models == [PRIMARY, PRIMARY, PRIMARY, BACKUP]
    assert response.raw["model"] == BACKUP


def _storyboard_lane_budget(monkeypatch: pytest.MonkeyPatch) -> VideoCallBudget:
    """长视频分镜车道的真实预算（同样预留源片复核，主备与拆解车道相反）。"""
    from unittest.mock import Mock

    from app import replica_prompt

    monkeypatch.setenv(replica_prompt.REPLICA_PROMPT_TIMEOUT_ENV, "99999")
    monkeypatch.setattr(
        replica_prompt, "get_video_analysis_provider", lambda conn, **kwargs: kwargs
    )
    built = replica_prompt.build_long_video_provider(Mock(), mode="storyboard")
    return cast(VideoCallBudget, built["video_call_budget"])


@pytest.mark.parametrize("lane", ["analysis", "storyboard"])
def test_production_lane_budgets_reach_backup_after_three_rate_limits(
    lane: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """两条预留源片复核的生产车道，拿各自的真实预算：主模型连续 3 次 429 后备选须轮得到。

    预算是车道工厂构造的，这里不手搭预算，防止将来有人在工厂里把上限改回去。
    """
    budget = (
        analysis_routes.analysis_call_budget()
        if lane == "analysis"
        else (_storyboard_lane_budget(monkeypatch))
    )
    provider, transport = _budgeted_provider(
        [_rate_limited(), _rate_limited(), _rate_limited(), _success_body()],
        budget=budget,
    )

    response = provider.analyze(
        video_uri="https://example.com/reference.mp4", duration_seconds=15.0
    )

    assert transport.requested_models == [PRIMARY, PRIMARY, PRIMARY, BACKUP]
    assert response.raw["model"] == BACKUP


def test_budget_exhausted_before_backup_request_does_not_claim_backup_was_tried() -> None:
    """预算在备选模型发出请求前耗尽时，失败备注不得谎称已尝试备选模型。

    对外文案「已自动依次尝试模型 A、B，均未成功」是客户判断「换过模型吗」的
    唯一依据；12-18 的失败卡片据此误导了排障与客户。同模型重试挤不掉备选模型
    的调用机会，所以要造「预算连备选的一次都放不下」，主流程只能剩一次调用。
    """
    provider, transport = _budgeted_provider(
        [_rate_limited(), _rate_limited(), _rate_limited()],
        budget=VideoCallBudget(
            attempt_deadline=float("inf"), max_provider_calls=2, source_review_timeout_seconds=120
        ),
    )

    with pytest.raises(AnalysisProviderFailed) as caught:
        provider.analyze(video_uri="https://example.com/reference.mp4", duration_seconds=15.0)

    assert transport.requested_models == [PRIMARY]
    assert BACKUP not in str(caught.value)
    assert caught.value.failover_note is None


def test_budgeted_retry_leaves_the_last_call_to_the_backup_when_count_is_short() -> None:
    """主流程只剩 3 次调用时：主模型重试一次后就把最后机会让给备选模型，不再自己
    用光（12-18 的事故形态：主模型持续限流，备选一次都没发出）。"""
    provider, transport = _budgeted_provider(
        [_rate_limited(), _rate_limited(), _success_body()],
        budget=VideoCallBudget(
            attempt_deadline=float("inf"), max_provider_calls=4, source_review_timeout_seconds=120
        ),
    )

    response = provider.analyze(
        video_uri="https://example.com/reference.mp4", duration_seconds=15.0
    )

    assert transport.requested_models == [PRIMARY, PRIMARY, BACKUP]
    assert response.raw["model"] == BACKUP


def test_rate_limited_primary_falls_over_to_the_backup_model() -> None:
    """429 限流不终结任务：备选模型接着上，结果与溯源都来自备选。"""
    provider, transport = _provider([_rate_limited(), _success_body()])

    response = provider.analyze(
        video_uri="https://example.com/reference.mp4", duration_seconds=15.0
    )

    assert transport.requested_models == [PRIMARY, BACKUP]
    assert response.text == '{"ok": true}'
    assert response.raw["model"] == BACKUP


def test_h3_context_path_falls_over_too() -> None:
    """生产任务走 analyze_with_context（H3 上下文注入），故障转移必须同样生效。"""
    provider, transport = _provider([_rate_limited(), _success_body()])

    response = provider.analyze_with_context(
        video_uri="https://example.com/reference.mp4",
        duration_seconds=15.0,
        context={"mode": None, "generation_assets": [], "issues": [], "media_info": {}},
        media=[],
    )

    assert transport.requested_models == [PRIMARY, BACKUP]
    assert response.raw["model"] == BACKUP


def test_retired_model_http_400_falls_over() -> None:
    """复刻 2026-09-20 事故：上游下线模型表现为 HTTP 400，换模型就能活。

    视频入口固定发 json_object（2026-11-20 撤掉信封 schema，见 app.analysis
    里的长注释），不存在「json_schema 400 → 降级重发」的中间路径，400 直接
    按换道规则处理。
    """
    provider, transport = _provider([_model_unavailable(PRIMARY), _success_body()])

    provider.analyze(video_uri="https://example.com/reference.mp4", duration_seconds=15.0)

    assert transport.requested_models == [PRIMARY, BACKUP]


def test_retired_model_http_404_falls_over() -> None:
    failure = AnalysisProviderFailed(
        "model not found",
        http_status=404,
        failure_phase=HTTP_FAILURE_PHASE,
        upstream_diagnostic={"reason": f"models/{PRIMARY} is not found"},
    )
    provider, transport = _provider([failure, _success_body()])

    provider.analyze(video_uri="https://example.com/reference.mp4", duration_seconds=15.0)

    assert transport.requested_models == [PRIMARY, BACKUP]


def test_all_models_failing_raises_the_last_failure_with_a_failover_note() -> None:
    """全部模型都失败时抛最后一次的原始失败，消息注明已尝试过哪些模型。"""
    provider, transport = _provider([_rate_limited(), _rate_limited()])

    with pytest.raises(AnalysisProviderFailed) as caught:
        provider.analyze(video_uri="https://example.com/reference.mp4", duration_seconds=15.0)

    assert transport.requested_models == [PRIMARY, BACKUP]
    assert PRIMARY in str(caught.value) and BACKUP in str(caught.value)
    assert caught.value.http_status == 429
    assert caught.value.retryable is True


def test_auth_failure_does_not_waste_backup_attempts() -> None:
    """401/403 是密钥问题，换模型救不了；不应再烧备选请求。"""
    auth_failed = AnalysisProviderFailed(
        "视频拆解服务拒绝了请求（HTTP 401）",
        http_status=401,
        failure_phase=HTTP_FAILURE_PHASE,
    )
    provider, transport = _provider([auth_failed])

    with pytest.raises(AnalysisProviderFailed) as caught:
        provider.analyze(video_uri="https://example.com/reference.mp4", duration_seconds=15.0)

    assert transport.requested_models == [PRIMARY]
    # 只尝试过一个模型时不得宣称「已依次尝试全部模型」。
    assert BACKUP not in str(caught.value)


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (400, "invalid video URL"),
        (404, "route not found"),
        (500, "server error"),
        (400, f"model {PRIMARY} response_format unsupported"),
        (400, "model input is unavailable because the signed video URL expired"),
    ],
)
def test_non_model_http_failure_does_not_try_backup(status: int, reason: str) -> None:
    """不带预算的入口里，非模型类 400/404/500 不换道，也不降级重发（视频入口本就发 json_object）。

    视频入口（带预算）的 5xx 换道见 test_budgeted_primary_server_error_reaches_backup。
    """
    failure = AnalysisProviderFailed(
        reason,
        http_status=status,
        failure_phase=HTTP_FAILURE_PHASE,
        retryable=status >= 500,
        upstream_diagnostic={"reason": reason},
    )
    provider, transport = _provider([failure, failure])

    with pytest.raises(AnalysisProviderFailed) as caught:
        provider.analyze(video_uri="https://example.com/reference.mp4", duration_seconds=15.0)

    assert caught.value is failure
    # 单次请求：换道只看 429/模型下线；格式降级通道已随信封 schema 一起撤掉。
    assert transport.requested_models == [PRIMARY]


def test_network_timeout_does_not_repeat_ambiguous_paid_call() -> None:
    """不带调用预算的入口（文本类）保持原行为：超时后不重发、不换道。"""
    failure = AnalysisProviderFailed("upstream timeout", failure_phase="network", retryable=True)
    provider, transport = _provider([failure, _success_body()])

    with pytest.raises(AnalysisProviderFailed) as caught:
        provider.analyze(video_uri="https://example.com/reference.mp4", duration_seconds=15.0)

    assert caught.value is failure
    assert transport.requested_models == [PRIMARY]


def _server_error() -> AnalysisProviderFailed:
    return AnalysisProviderFailed(
        "视频拆解服务拒绝了请求（HTTP 500）：server error",
        http_status=500,
        failure_phase=HTTP_FAILURE_PHASE,
        retryable=True,
        upstream_diagnostic={
            "http_status": 500,
            "failure_phase": HTTP_FAILURE_PHASE,
            "reason": "server error",
        },
    )


def _network_failure(kind: str, reason: str) -> AnalysisProviderFailed:
    return AnalysisProviderFailed(
        f"视频分析请求失败（{reason}）",
        failure_phase=NETWORK_FAILURE_PHASE,
        retryable=True,
        upstream_diagnostic={
            "http_status": None,
            "failure_phase": NETWORK_FAILURE_PHASE,
            "reason": reason,
            "failure_kind": kind,
        },
    )


def test_budgeted_primary_server_error_reaches_backup() -> None:
    """视频入口主模型 5xx：同模型重试用尽后换备选模型（2026-12-19 用户拍板）。

    5xx 是上游明确报错、没有产出结果，换道不会叠加一次结果不确定的付费调用。
    """
    provider, transport = _budgeted_provider(
        [_server_error(), _server_error(), _server_error(), _success_body()],
        budget=VideoCallBudget(attempt_deadline=float("inf")),
    )

    response = provider.analyze(
        video_uri="https://example.com/reference.mp4", duration_seconds=15.0
    )

    assert transport.requested_models == [PRIMARY, PRIMARY, PRIMARY, BACKUP]
    assert response.raw["model"] == BACKUP


def test_budgeted_primary_timeout_switches_straight_to_backup() -> None:
    """视频入口主模型超时：不在同模型上重发，直接换备选模型（2026-12-19 用户拍板）。

    超时那一次可能已被上游受理，换道等于接受「平台多付一次」来换任务不整条
    失败；客户仍只结算一次。
    """
    provider, transport = _budgeted_provider(
        [_network_failure("timeout", "TimeoutError"), _success_body()],
        budget=VideoCallBudget(attempt_deadline=float("inf")),
    )

    response = provider.analyze(
        video_uri="https://example.com/reference.mp4", duration_seconds=15.0
    )

    assert transport.requested_models == [PRIMARY, BACKUP]
    assert response.raw["model"] == BACKUP


def test_budgeted_connect_failure_does_not_switch_models() -> None:
    """连接失败（断连、拒绝连接）不是超时：请求未必送达、结果未知，沿用不自动重发。"""
    provider, transport = _budgeted_provider(
        [_network_failure("connect", "RemoteDisconnected"), _success_body()],
        budget=VideoCallBudget(attempt_deadline=float("inf")),
    )

    with pytest.raises(AnalysisProviderFailed) as caught:
        provider.analyze(video_uri="https://example.com/reference.mp4", duration_seconds=15.0)

    assert transport.requested_models == [PRIMARY]
    assert BACKUP not in str(caught.value)


def test_budget_exhausted_after_timeout_does_not_claim_backup_was_tried() -> None:
    provider, transport = _budgeted_provider(
        [_network_failure("timeout", "TimeoutError"), _success_body()],
        budget=VideoCallBudget(attempt_deadline=float("inf"), max_provider_calls=1),
    )

    with pytest.raises(AnalysisProviderFailed) as caught:
        provider.analyze(video_uri="https://example.com/reference.mp4", duration_seconds=15.0)

    assert transport.requested_models == [PRIMARY]
    assert caught.value.failover_note is None


class _SlowModelTransport:
    """按模型各排一份脚本的传输：每次调用把单调时钟往前拨一个超时周期，模拟慢响应。"""

    timeout_seconds = 240.0

    def __init__(self, scripts: dict[str, list[bytes | Exception]], clock: list[float]) -> None:
        self._scripts = {model: list(items) for model, items in scripts.items()}
        self._clock = clock
        self.requested_models: list[str] = []

    def post(
        self, url: str, *, headers: Mapping[str, str], body: bytes
    ) -> tuple[bytes, Mapping[str, str]]:
        payload = json.loads(body.decode("utf-8"))
        model = str(payload["model"])
        self.requested_models.append(model)
        self._clock[0] += self.timeout_seconds
        outcome = self._scripts[model].pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome, {}


def _budgeted(transport: Any, budget: VideoCallBudget) -> ApilioGemini:
    return ApilioGemini(
        api_key="k",
        model=PRIMARY,
        fallback_models=(BACKUP,),
        transport=transport,
        failover_pause=lambda _seconds: None,
        video_call_budget=budget,
    )


def test_budgeted_slow_server_error_switches_before_retries_starve_backup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """主模型 5xx 来得慢（每次拖到快超时才报错）：同模型重试会吃光剩余时间，
    换道判定成立也发不出请求（2026-12-20 评审）。拿主拆解链路的真实预算。"""
    clock = [time.monotonic()]
    monkeypatch.setattr("app.analysis.time.monotonic", lambda: clock[0])
    transport = _SlowModelTransport(
        {PRIMARY: [_server_error(), _server_error()], BACKUP: [_success_body()]}, clock
    )
    provider = _budgeted(transport, analysis_routes.analysis_call_budget())

    response = provider.analyze(
        video_uri="https://example.com/reference.mp4", duration_seconds=15.0
    )

    assert transport.requested_models == [PRIMARY, BACKUP]
    assert response.raw["model"] == BACKUP


def test_budgeted_fast_server_error_still_retries_same_model_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """5xx 来得快时顺序不变：预算够「重试 + 备选一次完整调用」，仍先同模型重试。"""
    clock = [1000.0]
    monkeypatch.setattr("app.analysis.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("app.analysis.FAILOVER_RETRY_WAIT_SECONDS", 0.0)
    transport = _ScriptedTransport(
        [_server_error(), _server_error(), _server_error(), _success_body()]
    )
    transport.timeout_seconds = 240.0
    provider = _budgeted(
        transport, VideoCallBudget(attempt_deadline=1600.0, retry_backoff_seconds=(0.0, 0.0))
    )

    response = provider.analyze(
        video_uri="https://example.com/reference.mp4", duration_seconds=15.0
    )

    assert transport.requested_models == [PRIMARY, PRIMARY, PRIMARY, BACKUP]
    assert response.raw["model"] == BACKUP


def test_budgeted_retry_is_kept_when_backup_cannot_start_either(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """备选模型此刻也接不上时，不为它放弃重试——那一次重试仍可能成功。"""
    clock = [time.monotonic()]
    monkeypatch.setattr("app.analysis.time.monotonic", lambda: clock[0])
    # 换道等待拉长到备选模型一次完整调用都放不下。
    monkeypatch.setattr("app.analysis.FAILOVER_RETRY_WAIT_SECONDS", 600.0)
    transport = _SlowModelTransport(
        {PRIMARY: [_server_error(), _success_body()], BACKUP: [_success_body()]}, clock
    )
    provider = _budgeted(transport, analysis_routes.analysis_call_budget())

    response = provider.analyze(
        video_uri="https://example.com/reference.mp4", duration_seconds=15.0
    )

    assert transport.requested_models == [PRIMARY, PRIMARY]
    assert response.raw["model"] == PRIMARY


def _empty_completion() -> AnalysisProviderFailed:
    return AnalysisProviderFailed(
        "视频拆解服务返回了空结果；请重试或更换参考视频。",
        retryable=True,
        upstream_diagnostic={
            "http_status": None,
            "failure_phase": RESPONSE_FAILURE_PHASE,
            "reason": "empty_completion",
        },
    )


def test_budgeted_slow_empty_completion_keeps_its_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """空结果只允许同模型重试、不允许换道：重试是唯一的补救，不能为了让位给
    备选模型而放弃。"""
    clock = [time.monotonic()]
    monkeypatch.setattr("app.analysis.time.monotonic", lambda: clock[0])
    transport = _SlowModelTransport(
        {PRIMARY: [_empty_completion(), _success_body()], BACKUP: [_success_body()]}, clock
    )
    provider = _budgeted(transport, analysis_routes.analysis_call_budget())

    response = provider.analyze(
        video_uri="https://example.com/reference.mp4", duration_seconds=15.0
    )

    assert transport.requested_models == [PRIMARY, PRIMARY]
    assert response.raw["model"] == PRIMARY


@pytest.mark.parametrize("mode", ["prompt", "storyboard"])
def test_long_video_lanes_keep_same_model_retries_for_fast_failures(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """长视频两条车道（超时近 15 分钟、预算 1380 秒）按设计只有快速失败才在同模型上
    重试；「给备选留一次完整调用」按本次失败的实际耗时估，不能把这类重试挤掉。"""
    from unittest.mock import Mock

    from app import replica_prompt

    monkeypatch.setenv(replica_prompt.REPLICA_PROMPT_TIMEOUT_ENV, "99999")
    monkeypatch.setattr(
        replica_prompt, "get_video_analysis_provider", lambda conn, **kwargs: kwargs
    )
    built = replica_prompt.build_long_video_provider(Mock(), mode=mode)
    transport = _ScriptedTransport(
        [_rate_limited(), _rate_limited(), _rate_limited(), _success_body()]
    )
    transport.timeout_seconds = built["transport"].timeout_seconds
    provider = _budgeted(transport, cast(VideoCallBudget, built["video_call_budget"]))

    response = provider.analyze(
        video_uri="https://example.com/reference.mp4", duration_seconds=15.0
    )

    assert transport.requested_models == [PRIMARY, PRIMARY, PRIMARY, BACKUP]
    assert response.raw["model"] == BACKUP


def test_production_budget_leaves_room_for_a_timeout_then_the_backup() -> None:
    """拿主拆解链路的真实预算：主模型一次外呼超时后，剩余时间要够备选模型再发一次完整调用。

    租约 10 分钟时主流程截止线只有 375 秒，一次 240 秒的超时之后不够再发一次，
    「超时换道」永远发不出去。
    """
    budget = analysis_routes.analysis_call_budget()
    main_flow_seconds = (
        budget.attempt_deadline
        - time.monotonic()
        - (budget.source_review_timeout_seconds + SOURCE_REVIEW_HANDOFF_SECONDS)
    )
    one_call = UrllibApilioChatTransport().timeout_seconds
    # 60 秒留给 ffprobe、场景检测与签名等预处理。
    assert main_flow_seconds >= 2 * one_call + 60


def test_request_phase_failure_does_not_try_backups() -> None:
    """非 HTTPS 地址等请求阶段失败对任何模型都一样，不做无意义的备选调用。"""
    refused = AnalysisProviderFailed(
        "参考视频没有可用的 HTTPS 签名地址",
        failure_phase=REQUEST_FAILURE_PHASE,
    )
    provider, transport = _provider([refused])

    with pytest.raises(AnalysisProviderFailed):
        provider.analyze(video_uri="http://example.com/reference.mp4", duration_seconds=15.0)

    assert transport.requested_models == []


def test_pause_runs_before_each_backup_attempt() -> None:
    """切换备选前留出间隔，给限流窗口一点恢复时间；间隔可注入便于测试。"""
    waits: list[float] = []
    provider, _ = _provider(
        [_rate_limited(), _rate_limited()],
        fallback_models=(BACKUP,),
        pause=waits.append,
    )

    with pytest.raises(AnalysisProviderFailed):
        provider.analyze(video_uri="https://example.com/reference.mp4", duration_seconds=15.0)

    assert waits == [FAILOVER_RETRY_WAIT_SECONDS]


def test_multiple_fallbacks_are_rejected_before_paid_call() -> None:
    with pytest.raises(ValueError, match="只能配置一个备选视频分析模型"):
        _provider([_success_body()], fallback_models=(BACKUP, "gemini-3.5-flash"))


def test_duplicate_and_blank_models_are_dropped_from_the_chain() -> None:
    """设置里的手误（重复、空串、与主模型同名）不得变成无效请求。"""
    transport = _ScriptedTransport([_success_body()])
    provider = ApilioGemini(
        api_key="k",
        model=PRIMARY,
        fallback_models=(PRIMARY, " ", BACKUP, BACKUP),
        transport=transport,
    )

    assert provider.fallback_models == (BACKUP,)


def test_default_construction_keeps_single_model_behavior() -> None:
    """不传备选链时保持原行为（提示词优化等复用方不受影响）。"""
    provider, transport = _provider([_rate_limited()], fallback_models=())

    with pytest.raises(AnalysisProviderFailed):
        provider.analyze(video_uri="https://example.com/reference.mp4", duration_seconds=15.0)

    assert transport.requested_models == [PRIMARY]


# ---- 设置层接线：get_video_analysis_provider ----


def _provider_for(monkeypatch: pytest.MonkeyPatch, config: dict[str, str]) -> ApilioGemini:
    from unittest.mock import Mock

    repository = Mock()
    repository.load_provider_config.side_effect = lambda provider: (
        config if provider == "apilio" else {}
    )
    monkeypatch.setattr(analysis_routes, "SettingsRepository", lambda conn: repository)
    provider = analysis_routes.get_video_analysis_provider(Mock())
    assert isinstance(provider, ApilioGemini)
    return provider


def test_provider_ships_the_default_backup_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _provider_for(monkeypatch, {"analysis_api_key": "k"})

    assert provider.model == APILIO_ANALYSIS_MODEL
    assert provider.fallback_models == APILIO_ANALYSIS_FALLBACK_MODELS


def test_configured_fallback_list_overrides_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _provider_for(
        monkeypatch,
        {
            "analysis_api_key": "k",
            "analysis_model": "m-primary",
            "analysis_model_fallbacks": "m-a, m-a",
        },
    )

    assert provider.model == "m-primary"
    assert provider.fallback_models == ("m-a",)


def test_disabled_fallback_setting_reaches_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _provider_for(
        monkeypatch,
        {"analysis_api_key": "k", "analysis_model_fallbacks": "disabled"},
    )

    assert provider.fallback_models == ()


def test_parse_fallback_models_blank_uses_shipped_default() -> None:
    assert parse_analysis_fallback_models(None) == APILIO_ANALYSIS_FALLBACK_MODELS
    assert parse_analysis_fallback_models("   ") == APILIO_ANALYSIS_FALLBACK_MODELS


def test_explicit_disabled_value_turns_off_failover() -> None:
    assert parse_analysis_fallback_models("disabled") == ()
    assert parse_analysis_fallback_models("disabled,disabled") == ()
    validate_provider_config("apilio", {"analysis_model_fallbacks": "disabled"})


def test_disabled_cannot_be_mixed_with_a_model() -> None:
    with pytest.raises(ValueError, match="disabled 不能与模型名混用"):
        parse_analysis_fallback_models("disabled, m-a")


def test_parse_fallback_models_supports_mixed_separators() -> None:
    assert parse_analysis_fallback_models("a, a；a，a a") == ("a",)


def test_multiple_configured_fallbacks_are_rejected() -> None:
    with pytest.raises(ValueError, match="只能配置一个备选视频分析模型"):
        parse_analysis_fallback_models("a, b")
    with pytest.raises(ValueError, match="只能配置一个备选视频分析模型"):
        validate_provider_config("apilio", {"analysis_model_fallbacks": "a, b"})
