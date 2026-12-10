"""MiniMax-H3-Image 生图主路径客户端（metaso ``/api/minimax/v2/image_generation``）。

人物五视图/场景造型的付费出图主供应商（2026-12-10 起）。协议要点：

- 提交 ``POST /api/minimax/v2/image_generation``：model 固定 ``MiniMax-H3-Image``；
  prompt 1–2000 字符；多图参考按 images 顺序以 ``<Picture N>`` 引用；images 是
  单层 ``{"image_url": ...}`` 结构（与视频接口的嵌套结构不同）；单张 ≤30 MiB、
  宽高 256–5760px、宽高比 0.4–2.5。
- 尺寸是「宽x高」像素字符串：总像素 655,360–20,000,000、宽高比 1:3–3:1。
- 异步任务：返回 ``task_id``，``GET /api/minimax/v2/query/image_generation/{task_id}``
  轮询；状态词汇与视频查询同族（queued/running/processing/succeeded/failed）。
- ``enhance_prompt`` 固定传 False：人物链路的提示词是冻结的身份锁契约，禁止被
  供应商改写后偏离原意。
- 可选 ``Idempotency-Key``（UUID）：同 key 重试必须参数一致。本链路每次提交都是
  独立新任务，不携带该头，避免把确定性重试误判成幂等重放。

轮询响应体官方未文档化，这里按视频查询同族宽容解析（task 包装 / 裸对象 /
items 列表），结果地址优先 ``content.url``，其次顶层 ``url`` / ``image_url``；
只有 ``file_id`` 时无法直接下载，按终态失败处理并保留供应商任务号供对账。
"""

from __future__ import annotations

import base64
import ipaddress
import json
import socket
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from urllib.parse import quote, urlparse

from app.db_portable import BusinessConnection
from app.external_calls import external_call_model
from app.generation import (
    METASO_BASE_URL,
    H3ProviderFailed,
    MetasoHttpTransport,
    UrllibMetasoHttpTransport,
)

H3_IMAGE_MODEL = "MiniMax-H3-Image"
METASO_IMAGE_CREATE_PATH = "/api/minimax/v2/image_generation"
METASO_IMAGE_QUERY_PATH = "/api/minimax/v2/query/image_generation"

# 与视频查询同族的状态词汇；未知状态按进行中处理，交给轮询超时兜底。
H3_IMAGE_PENDING_STATUSES = {"queued", "running", "processing"}
H3_IMAGE_PROMPT_MAX_CHARS = 2000
H3_IMAGE_MAX_REFERENCE_IMAGES = 3
# H3 官方约束：总像素 655,360–20,000,000、宽高比 1:3–3:1。五视图拼合图与单视角
# 的常用尺寸都落在此区间内；提交前做一次本地校验，把明显越界的尺寸拦在付费前。
H3_IMAGE_MIN_TOTAL_PIXELS = 655_360
H3_IMAGE_MAX_TOTAL_PIXELS = 20_000_000
H3_IMAGE_MIN_ASPECT_RATIO = 1.0 / 3.0
H3_IMAGE_MAX_ASPECT_RATIO = 3.0

# 人物链路的两个出图尺寸：拼合五视图沿用 16:9 合成图契约（2560x1440 与
# apilio gpt-image-2 通道一致），单视角沿用 2:3（1024x1536）。
H3_IMAGE_CONTACT_SHEET_SIZE = "2560x1440"
H3_IMAGE_VIEW_SIZE = "1024x1536"

H3_IMAGE_ASPECT_SIZES: dict[str, str] = {
    "16:9": H3_IMAGE_CONTACT_SHEET_SIZE,
    "9:16": "1440x2560",
    "1:1": "1440x1440",
    "4:3": "2048x1536",
    "3:4": "1536x2048",
    "3:2": "2160x1440",
    "2:3": H3_IMAGE_VIEW_SIZE,
}


@dataclass(frozen=True)
class H3ImageQueryResult:
    status: Literal["SUCCEEDED", "FAILED", "RUNNING"]
    result_url: str | None = None
    failure_reason: str | None = None


class ImageRef(Protocol):
    """参考图最小接口；first_frames.ImageInput 天然满足，避免反向依赖。"""

    @property
    def content(self) -> bytes: ...

    @property
    def content_type(self) -> str: ...


def h3_image_size_for_aspect(aspect_ratio: str | None, size_override: str | None) -> str:
    """把 ImageProvider 协议的尺寸参数折算成 H3 的「宽x高」像素字符串。"""
    if size_override:
        return _validated_h3_image_size(size_override)
    if aspect_ratio:
        mapped = H3_IMAGE_ASPECT_SIZES.get(aspect_ratio.strip())
        if mapped:
            return mapped
    return H3_IMAGE_CONTACT_SHEET_SIZE


def _validated_h3_image_size(size: str) -> str:
    parts = str(size).lower().split("x")
    if len(parts) != 2:
        raise H3ProviderFailed(f"H3 image size must be WIDTHxHEIGHT, got {size!r}")
    try:
        width, height = int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise H3ProviderFailed(f"H3 image size must be WIDTHxHEIGHT, got {size!r}") from exc
    if width <= 0 or height <= 0:
        raise H3ProviderFailed(f"H3 image size must be positive, got {size!r}")
    total = width * height
    ratio = width / height
    if (
        total < H3_IMAGE_MIN_TOTAL_PIXELS
        or total > H3_IMAGE_MAX_TOTAL_PIXELS
        or ratio < H3_IMAGE_MIN_ASPECT_RATIO
        or ratio > H3_IMAGE_MAX_ASPECT_RATIO
    ):
        raise H3ProviderFailed(
            f"H3 image size {width}x{height} is outside the supported pixel budget"
        )
    return f"{width}x{height}"


def h3_image_data_uri(image: ImageRef) -> str:
    """把已加载进内存的参考图编码成 Base64 Data URI（H3 images[].image_url 形态）。"""
    content_type = (image.content_type or "image/png").split(";", 1)[0].strip().lower()
    if content_type not in {"image/jpeg", "image/png", "image/webp"}:
        raise H3ProviderFailed(f"H3 image reference content type is unsupported: {content_type}")
    encoded = base64.b64encode(image.content).decode("ascii")
    return f"data:{content_type};base64,{encoded}"


class MetasoH3ImageClient:
    """提交 + 轮询 + 下载的同步封装，供人物图像 Provider 直接调用。"""

    def __init__(
        self,
        *,
        api_key: str,
        transport: MetasoHttpTransport | None = None,
        poll_interval_seconds: float = 2.0,
        max_poll_attempts: int = 150,
        sleeper: Any = time.sleep,
    ) -> None:
        key = api_key.strip()
        if not key:
            raise H3ProviderFailed("H3 image provider API key is not configured")
        self.api_key = key
        self.transport = transport or UrllibMetasoHttpTransport()
        self.poll_interval_seconds = poll_interval_seconds
        self.max_poll_attempts = max_poll_attempts
        self.sleeper = sleeper

    def _api_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def submit(
        self,
        *,
        prompt: str,
        images: Sequence[ImageRef] | None = None,
        size: str | None = None,
        output_format: Literal["jpeg", "png", "webp"] = "png",
        output_compression: int | None = None,
    ) -> str:
        clean_prompt = (prompt or "").strip()
        if not clean_prompt or len(clean_prompt) > H3_IMAGE_PROMPT_MAX_CHARS:
            raise H3ProviderFailed(
                f"H3 image prompt must be 1-{H3_IMAGE_PROMPT_MAX_CHARS} characters"
            )
        references = list(images or [])
        if len(references) > H3_IMAGE_MAX_REFERENCE_IMAGES:
            raise H3ProviderFailed("H3 image generation accepts at most 3 reference images")
        request: dict[str, Any] = {
            "model": H3_IMAGE_MODEL,
            # 人物链路身份锁契约禁止供应商改写提示词。
            "enhance_prompt": False,
            "output_format": output_format,
        }
        if size:
            request["size"] = _validated_h3_image_size(size)
        if output_compression is not None and output_format in {"jpeg", "webp"}:
            request["output_compression"] = max(0, min(100, int(output_compression)))
        request["prompt"] = clean_prompt
        if references:
            request["images"] = [{"image_url": h3_image_data_uri(image)} for image in references]
        try:
            with external_call_model(H3_IMAGE_MODEL):
                response = self.transport.request(
                    "POST",
                    f"{METASO_BASE_URL}{METASO_IMAGE_CREATE_PATH}",
                    headers=self._api_headers(),
                    body=json.dumps(request, ensure_ascii=True, separators=(",", ":")).encode(),
                )
        except H3ProviderFailed:
            # 402 额度耗尽 / 429 并发满 / 其他 4xx：上游明确拒绝、没有创建任务，
            # 原样带状态码抛出交由任务层分类（definitive / rate_limited）。
            raise
        payload = _image_json_object(response)
        task_id = payload.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise H3ProviderFailed("H3 image create response is missing task_id")
        return task_id

    def query(self, provider_task_id: str) -> H3ImageQueryResult:
        try:
            item = self._query_task(provider_task_id)
        except H3ProviderFailed as exc:
            if exc.provider_task_id is not None:
                raise
            raise H3ProviderFailed(
                str(exc), provider_task_id=provider_task_id
            ) from exc
        status = item.get("status")
        if status == "succeeded":
            return H3ImageQueryResult(
                status="SUCCEEDED",
                result_url=_image_result_url(item, provider_task_id=provider_task_id),
            )
        if status == "failed":
            return H3ImageQueryResult(
                status="FAILED",
                failure_reason=_image_failure_reason(item),
            )
        if status not in H3_IMAGE_PENDING_STATUSES:
            # 未知状态视为进行中：轮询超时与对账兜底，绝不把排队任务误判为终态。
            pass
        return H3ImageQueryResult(status="RUNNING")

    def download(self, url: str) -> bytes:
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise H3ProviderFailed("H3 image result URL must be HTTPS", terminal=True)
        _require_public_https_host(parsed.hostname)
        return self.transport.request("GET", url, headers={})

    def generate(
        self,
        *,
        prompt: str,
        images: Sequence[ImageRef] | None = None,
        size: str | None = None,
        output_format: Literal["jpeg", "png", "webp"] = "png",
        output_compression: int | None = None,
    ) -> bytes:
        """提交 + 同步轮询 + 下载；超时抛出的异常带供应商任务号，可对账续取。"""
        task_id = self.submit(
            prompt=prompt,
            images=images,
            size=size,
            output_format=output_format,
            output_compression=output_compression,
        )
        last = self.query(task_id)
        for attempt in range(self.max_poll_attempts):
            if last.status == "SUCCEEDED":
                if last.result_url is None:
                    raise H3ProviderFailed(
                        "H3 image succeeded task is missing a result URL",
                        provider_task_id=task_id,
                        terminal=True,
                    )
                return self.download(last.result_url)
            if last.status == "FAILED":
                raise H3ProviderFailed(
                    "H3 image task finished with status failed",
                    provider_task_id=task_id,
                    terminal=True,
                    provider_reason=last.failure_reason,
                )
            if attempt < self.max_poll_attempts - 1:
                self.sleeper(self.poll_interval_seconds)
            last = self.query(task_id)
        raise H3ProviderFailed(
            "H3 image task did not complete in the polling budget",
            provider_task_id=task_id,
        )

    def _query_task(self, provider_task_id: str) -> dict[str, Any]:
        url = f"{METASO_BASE_URL}{METASO_IMAGE_QUERY_PATH}/{quote(provider_task_id, safe='')}"
        raw = self.transport.request("GET", url, headers=self._api_headers())
        payload = _image_json_object(raw)
        return _image_task_from_payload(payload, provider_task_id)


def metaso_h3_image_client_from_settings(
    conn: BusinessConnection,
) -> MetasoH3ImageClient | None:
    """读取 H3 生图密钥构造客户端；密钥与 H3 视频共用同一账号池。

    优先 H3 账号池（管理端可管多账号），退回 metaso 单 key 配置；都取不到时
    返回 None，由调用方回退 Apilio 主路径。本函数不做 HTTP 语义。
    """
    api_key = ""
    try:
        from app.h3_account_pool import account_api_key

        api_key = account_api_key(conn) or ""
    except Exception:
        # 账号池不可用（未建表/解密失败）时退回 settings 单 key。
        api_key = ""
    if not api_key.strip():
        try:
            from app.settings import SettingsRepository

            api_key = SettingsRepository(conn).load_provider_config("metaso").get("api_key", "")
        except Exception:
            return None
    if not api_key.strip():
        return None
    return MetasoH3ImageClient(api_key=api_key)


def _image_json_object(content: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise H3ProviderFailed("H3 image provider returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise H3ProviderFailed("H3 image provider returned an invalid response object")
    return payload


def _image_task_from_payload(payload: dict[str, Any], provider_task_id: str) -> dict[str, Any]:
    """宽容解析查询响应：task 包装 / data 包装 / 裸任务对象 / items 列表。

    生图查询响应体官方未文档化，按视频查询同族形态处理；识别失败返回空字典，
    调用方按 RUNNING 继续轮询，由轮询预算兜底。
    """
    for key in ("task", "data"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            return nested
    if isinstance(payload.get("status"), str) or isinstance(payload.get("id"), str):
        return payload
    items = payload.get("items")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and item.get("id") == provider_task_id:
                return item
    return {}


def _image_result_url(item: dict[str, Any], *, provider_task_id: str) -> str | None:
    """按置信度顺序取结果图地址；只有 file_id 没有 URL 时判失败并保留任务号。"""
    content = item.get("content")
    candidates: list[Any] = []
    if isinstance(content, dict):
        candidates.extend((content.get("url"), content.get("image_url")))
    candidates.extend((item.get("url"), item.get("image_url")))
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        parsed = urlparse(candidate.strip())
        if parsed.scheme != "https" or not parsed.hostname:
            continue
        return candidate.strip()
    file_id = None
    if isinstance(content, dict):
        file_id = content.get("file_id")
    file_id = file_id or item.get("file_id")
    if isinstance(file_id, str) and file_id.strip():
        # 结果已生成但只给了 file_id：下载协议未文档化，按终态失败处理，
        # 供应商任务号已在上层异常里保留，管理端可据此人工取回。
        raise H3ProviderFailed(
            "H3 image task returned file_id without a downloadable URL",
            provider_task_id=provider_task_id,
            terminal=True,
        )
    raise H3ProviderFailed(
        "H3 image succeeded task is missing a result URL",
        provider_task_id=provider_task_id,
        terminal=True,
    )


def _image_failure_reason(item: dict[str, Any]) -> str | None:
    error = item.get("error")
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
    for key in ("failure_reason", "message"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _require_public_https_host(hostname: str) -> None:
    """与 generation._require_public_https_host 同源的结果地址 SSRF 防护。

    metaso 自有主机（metaso.cn 及其子域）按契约信任；其余主机必须解析到公网
    地址，防止被攻陷的供应商响应驱动服务端内网请求。
    """
    provider_host = urlparse(METASO_BASE_URL).hostname or ""
    if hostname == provider_host or hostname.endswith(f".{provider_host}"):
        return
    try:
        addresses = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise H3ProviderFailed("H3 image result URL hostname could not be resolved") from exc
    if not addresses:
        raise H3ProviderFailed("H3 image result URL hostname could not be resolved")
    for address in addresses:
        ip = ipaddress.ip_address(address[4][0])
        if not ip.is_global:
            raise H3ProviderFailed(
                "H3 image result URL must resolve to a public address", terminal=True
            )


__all__ = [
    "H3_IMAGE_MODEL",
    "H3_IMAGE_CONTACT_SHEET_SIZE",
    "H3_IMAGE_VIEW_SIZE",
    "H3ImageQueryResult",
    "ImageRef",
    "MetasoH3ImageClient",
    "h3_image_data_uri",
    "h3_image_size_for_aspect",
    "metaso_h3_image_client_from_settings",
]
