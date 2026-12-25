"""爆款视频共享媒体管线。

每周采集或用户主动解析链接时，通过服务端临时文件分块下载，然后归档到主
存储。视频号有两条取流路径：关键词采集条目走详情接口的加密流（仅解密前
128 KiB 校验，逐块解密落盘），链接导入条目走解析通道的明文直链（带站点
Referer 直下）。PG 租约协调跨进程的不可变对象发布。
列表播放和项目导入使用 cached_only，只读取已归档对象并生成新签名。
项目持有独立副本；临时文件退出即清理，共享云对象不自动删除。
"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import logging
import socket
import ssl
import struct
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from typing import Protocol, cast
from urllib.parse import quote, urlencode, urljoin, urlsplit

from app.net_safety import FAKE_IP_NETWORK
from app.storage import DownloadIntent, StorageAdapter, StoredObject
from app.viral_decrypt import decrypt_chunks, is_encrypted_mp4
from app.viral_link import ViralLinkError
from app.viral_media_preparation import ViralMediaPreparation
from app.viral_resource_metering import ResourceMeasurement, measured_chunks, stored_resource
from app.viral_tikhub import (
    PLATFORM_DOUYIN,
    PLATFORM_WECHAT,
    PLATFORM_XIAOHONGSHU,
    ViralSourceClient,
    ViralSourceError,
    ViralVideo,
    WechatVideoDetail,
)
from app.viral_wechat_link import WechatLinkClient

VIRAL_STORAGE_PREFIX = "viral"
VIRAL_MEDIA_URL_TTL = timedelta(hours=6)
_DEFAULT_FETCH_TIMEOUT_SECONDS = 60.0
_USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"
# 单文件下载上限：短视频/封面远超此值的必然是异常响应，防止把响应体整读进
# 内存时被恶意或异常源站打爆 API 进程。
_MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
_PUBLIC_DNS_HOST = "cloudflare-dns.com"
_PUBLIC_DNS_IPS = ("1.1.1.1", "1.0.0.1")
_MAX_DNS_RESPONSE_BYTES = 16 * 1024

logger = logging.getLogger(__name__)
_MEDIA_LOCKS = tuple(threading.Lock() for _ in range(32))


@contextmanager
def _closing_chunks(chunks: Iterator[bytes]) -> Iterator[Iterator[bytes]]:
    try:
        yield chunks
    finally:
        close = getattr(chunks, "close", None)
        if callable(close):
            close()


class ViralMediaError(ViralSourceError):
    """爆款媒体获取失败（文案中性，不含供应商名称）。"""


class ViralMediaDNSUnavailable(ViralMediaError):
    """Network resolution failed before any media request was sent."""


@dataclass(frozen=True)
class ViralMediaResult:
    kind: str  # "audio" | "video"
    storage_uri: str
    url: str
    size: int
    content_type: str
    cache_hit: bool
    sha256: str = ""


def _storage_video_id(video_id: str) -> str:
    """保留历史合法 key；仅把含危险路径段的 opaque ID 映射为稳定名称。"""
    parts = video_id.split("/")
    if (
        "\\" not in video_id
        and "\x00" not in video_id
        and all(part not in {"", ".", ".."} for part in parts)
    ):
        return video_id
    digest = hashlib.sha256(video_id.encode("utf-8")).hexdigest()
    return f"unsafe-{digest}"


def viral_media_key(platform: str, video_id: str, kind: str) -> str:
    extension = "mp3" if kind == "audio" else "mp4"
    if platform == PLATFORM_DOUYIN and kind == "video":
        extension = "browser.mp4"
    return f"{VIRAL_STORAGE_PREFIX}/{platform}/{_storage_video_id(video_id)}.{extension}"


def viral_cover_key(platform: str, video_id: str) -> str:
    return f"{VIRAL_STORAGE_PREFIX}/cover/{platform}/{_storage_video_id(video_id)}"


class ViralStorage(Protocol):
    """媒体管线需要的最小存储面（``StorageAdapter`` 的结构子集）."""

    def head_object(self, key: str) -> StoredObject | None: ...

    def put_object(self, key: str, content: bytes, *, content_type: str) -> StoredObject: ...

    def put_file(self, key: str, path: Path, *, content_type: str) -> StoredObject: ...

    def get_object(self, key: str) -> bytes: ...

    def iter_object(
        self, key: str, *, start: int = 0, end: int | None = None, chunk_size: int = 1024 * 1024
    ) -> Iterator[bytes]: ...

    def create_download_intent(
        self, key: str, *, expires_in: timedelta, can_read: bool
    ) -> DownloadIntent: ...


class UrlFetcher:
    """下载远端媒体字节（可注入以便测试）.

    上游返回的媒体/封面 URL 属于半可信输入：真实视频号 CDN 链接就是
    ``http://``，因此不能强制 https，但必须拒绝非 http(s) 协议与解析到
    私网/环回/链路本地的地址（``file://``、云元数据 169.254.169.254 等），
    否则被污染的数据源响应可以驱动服务端 SSRF。连接固定到本次校验得到的
    公网 IP；HTTPS 仍使用原主机名做 SNI 与证书校验，每次重定向重新校验。
    """

    def __init__(
        self,
        *,
        timeout_seconds: float = _DEFAULT_FETCH_TIMEOUT_SECONDS,
        max_bytes: int = _MAX_DOWNLOAD_BYTES,
        connection_factory: Callable[[str, str, int, str, float], http.client.HTTPConnection]
        | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.max_bytes = max_bytes
        self.last_content_type: str | None = None
        self._connection_factory = connection_factory or _pinned_connection

    def fetch(self, url: str, *, extra_headers: Mapping[str, str] | None = None) -> bytes:
        return b"".join(self.iter_fetch(url, extra_headers=extra_headers))

    def iter_fetch(
        self, url: str, *, extra_headers: Mapping[str, str] | None = None
    ) -> Iterator[bytes]:
        self.last_content_type = None
        current_url = url
        for _redirect in range(6):
            scheme, hostname, port, connect_ip = _resolve_public_http_url(current_url)
            parsed = urlsplit(current_url)
            target = parsed.path or "/"
            if parsed.query:
                target += f"?{parsed.query}"
            host_header = f"[{hostname}]" if ":" in hostname else hostname
            if port != (443 if scheme == "https" else 80):
                host_header = f"{host_header}:{port}"
            connection = self._connection_factory(
                scheme, hostname, port, connect_ip, self.timeout_seconds
            )
            try:
                request_headers = {"Host": host_header, "User-Agent": _USER_AGENT}
                if extra_headers:
                    request_headers.update(extra_headers)
                connection.request(
                    "GET",
                    target,
                    headers=request_headers,
                )
                response = connection.getresponse()
                if response.status in {301, 302, 303, 307, 308}:
                    location = response.headers.get("Location")
                    if not location:
                        raise ViralMediaError("媒体地址重定向无效")
                    next_url = urljoin(current_url, location)
                    if scheme == "https" and urlsplit(next_url).scheme != "https":
                        raise ViralMediaError("媒体地址禁止降级到不安全连接")
                    current_url = next_url
                    continue
                if response.status < 200 or response.status >= 300:
                    raise ViralMediaError("媒体地址返回异常状态")
                yield from self._iter_response(response)
                return
            finally:
                connection.close()
        raise ViralMediaError("媒体地址重定向次数过多")

    def _read_response(self, response: http.client.HTTPResponse) -> bytes:
        return b"".join(self._iter_response(response))

    def _iter_response(self, response: http.client.HTTPResponse) -> Iterator[bytes]:
        self.last_content_type = response.headers.get("Content-Type")
        declared = response.headers.get("Content-Length")
        try:
            declared_size = int(declared) if declared is not None else None
            if declared_size is not None and (declared_size < 0 or declared_size > self.max_bytes):
                raise ViralMediaError("媒体文件超出可下载大小上限")
        except ValueError as exc:
            raise ViralMediaError("媒体地址返回无效文件长度") from exc
        total = 0
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > self.max_bytes:
                raise ViralMediaError("媒体文件超出可下载大小上限")
            yield chunk
        if declared_size is not None and total != declared_size:
            raise ViralMediaError("媒体地址返回不完整文件")
        if total == 0:
            raise ViralMediaError("媒体地址返回空文件")


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, connect_ip: str, timeout: float) -> None:
        super().__init__(host, port=port, timeout=timeout)
        self._connect_ip = connect_ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._connect_ip, self.port), self.timeout)
        _verify_peer(self.sock, self._connect_ip)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, connect_ip: str, timeout: float) -> None:
        tls_context = ssl.create_default_context()
        super().__init__(host, port=port, timeout=timeout, context=tls_context)
        self._connect_ip = connect_ip
        self._tls_context = tls_context

    def connect(self) -> None:
        sock = socket.create_connection((self._connect_ip, self.port), self.timeout)
        _verify_peer(sock, self._connect_ip)
        try:
            self.sock = self._tls_context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


def _verify_peer(sock: socket.socket, expected_ip: str) -> None:
    try:
        actual_ip = str(sock.getpeername()[0])
        if ipaddress.ip_address(actual_ip) != ipaddress.ip_address(expected_ip):
            raise ViralMediaError("媒体连接地址与已验证地址不一致")
    except BaseException:
        sock.close()
        raise


def _pinned_connection(
    scheme: str, hostname: str, port: int, connect_ip: str, timeout: float
) -> http.client.HTTPConnection:
    if scheme == "https":
        return _PinnedHTTPSConnection(hostname, port, connect_ip, timeout)
    return _PinnedHTTPConnection(hostname, port, connect_ip, timeout)


# Public alias (finding C16): ``first_frames`` imports this name instead of
# reaching for the private ``_pinned_connection`` across modules. The private
# name is kept for the in-module call site and the existing tests.
#
# Binding-time snapshot, not a live indirection: ``first_frames`` copies the
# function object into its own ``_pinned_connection`` at import, and the
# in-module call site resolves the private name directly. Tests that need to
# fake the pinned connection must patch ``viral_media._pinned_connection``
# (in-module lane) or ``first_frames._pinned_connection`` (cross-module lane) —
# patching this public alias alone changes neither call path.
pinned_connection = _pinned_connection


def _resolve_fake_ip_domain(hostname: str) -> list[str]:
    """Resolve proxy synthetic DNS via authenticated DoH, without the media URL.

    Only called for non-literal hosts whose system answers are all 198.18/15.
    Resolver connections use fixed public IPs, original SNI and certificate checks.
    No redirects or system DNS are used for the resolver itself.
    """
    query = urlencode({"name": hostname, "type": "A"})
    for resolver_ip in _PUBLIC_DNS_IPS:
        connection = _PinnedHTTPSConnection(_PUBLIC_DNS_HOST, 443, resolver_ip, 5.0)
        try:
            connection.request(
                "GET",
                f"/dns-query?{query}",
                headers={"Host": _PUBLIC_DNS_HOST, "Accept": "application/dns-json"},
            )
            response = connection.getresponse()
            if response.status != 200:
                continue
            body = response.read(_MAX_DNS_RESPONSE_BYTES + 1)
            if len(body) > _MAX_DNS_RESPONSE_BYTES:
                continue
            payload = json.loads(body)
            if not isinstance(payload, dict) or payload.get("Status") != 0 or payload.get("TC"):
                continue
            questions = payload.get("Question")
            if not isinstance(questions, list) or not any(
                isinstance(question, dict)
                and question.get("type") == 1
                and str(question.get("name", "")).lower().rstrip(".")
                == hostname.lower().rstrip(".")
                for question in questions
            ):
                continue
            answers = payload.get("Answer")
            if not isinstance(answers, list):
                continue
            ips = [
                str(ipaddress.IPv4Address(answer["data"]))
                for answer in answers
                if isinstance(answer, dict) and answer.get("type") == 1 and "data" in answer
            ]
            if ips:
                return ips
        except (OSError, http.client.HTTPException, ValueError, TypeError):
            continue
        finally:
            connection.close()
    raise ViralMediaDNSUnavailable("媒体域名无法解析到公网地址，请检查代理或 DNS 设置。")


def _resolve_public_http_url(url: str) -> tuple[str, str, int, str]:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"}:
        raise ViralMediaError("媒体地址协议不受支持")
    hostname = parsed.hostname
    if not hostname:
        raise ViralMediaError("媒体地址缺少主机名")
    if parsed.username is not None or parsed.password is not None:
        raise ViralMediaError("媒体地址不得包含凭据")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise ViralMediaError("媒体地址端口无效") from exc
    expected_port = 443 if parsed.scheme == "https" else 80
    if port != expected_port:
        raise ViralMediaError("媒体地址端口不受支持")
    try:
        addresses = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ViralMediaError("媒体地址无法解析") from exc
    if not addresses:
        raise ViralMediaError("媒体地址无法解析")
    resolved_ips = [ipaddress.ip_address(str(address[4][0])) for address in addresses]
    try:
        ipaddress.ip_address(hostname)
        literal_host = True
    except ValueError:
        literal_host = False
    if not literal_host and all(ip in FAKE_IP_NETWORK for ip in resolved_ips):
        resolved_ips = [ipaddress.ip_address(value) for value in _resolve_fake_ip_domain(hostname)]
    if not resolved_ips:
        raise ViralMediaDNSUnavailable("媒体域名无法解析到公网地址，请检查代理或 DNS 设置。")
    public_ips: list[str] = []
    for ip in resolved_ips:
        if not ip.is_global:
            raise ViralMediaError("媒体地址必须指向公网主机")
        ip_text = str(ip)
        if ip_text not in public_ips:
            public_ips.append(ip_text)
    return parsed.scheme, hostname, port, public_ips[0]


def guess_image_content_type(content: bytes, url: str = "") -> str:
    """按魔数判定图片类型，扩展名兜底（部分源站 URL 无扩展名）."""
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return "image/webp"
    if content.startswith(b"\x89PNG"):
        return "image/png"
    if content.startswith(b"GIF8"):
        return "image/gif"
    from mimetypes import guess_type

    guessed = guess_type(urlsplit(url).path)[0]
    return guessed if guessed and guessed.startswith("image/") else "image/jpeg"


def _fetch_or_raise(fetcher: UrlFetcher, url: str) -> bytes:
    try:
        return fetcher.fetch(url)
    except ViralSourceError:
        raise
    except Exception as exc:  # noqa: BLE001 - 远端 CDN 可能抛出任意异常
        logger.warning("Viral media download failed: %s", type(exc).__name__)
        raise ViralMediaError("该视频素材暂时无法获取，请稍后重试") from exc


class CoverEnricher:
    """把数据源封面落成自有存储的长期副本（源站签名链接会过期）.

    每个封面只下载一次（head 去重）；下载失败保留源站链接兜底。
    """

    def __init__(
        self, *, storage: ViralStorage, fetcher: UrlFetcher, metered: bool = False
    ) -> None:
        self._storage = storage
        self._fetcher = fetcher
        self._metered = metered

    @staticmethod
    def stable_url(platform: str, video_id: str) -> str:
        return f"/api/viral/covers/{platform}/{quote(video_id, safe='')}"

    def enrich(self, video: ViralVideo) -> ViralVideo:
        if not video.cover_url:
            return video
        key = viral_cover_key(video.platform, video.video_id)
        try:
            if self._storage.head_object(key) is None:
                download = ResourceMeasurement(
                    enabled=self._metered,
                    platform=video.platform,
                    video_id=video.video_id,
                    kind="download",
                )
                try:
                    content = _fetch_or_raise(self._fetcher, video.cover_url)
                    download.quantity = len(content)
                except BaseException:
                    download.finish("FAILED")
                    raise
                download.finish("SUCCEEDED")
                upload = ResourceMeasurement(
                    enabled=self._metered,
                    platform=video.platform,
                    video_id=video.video_id,
                    kind="upload",
                )
                try:
                    stored = self._storage.put_object(
                        key,
                        content,
                        content_type=guess_image_content_type(content, video.cover_url),
                    )
                    upload.quantity = len(content)
                except BaseException:
                    upload.finish("FAILED")
                    raise
                upload.finish("SUCCEEDED")
                if self._metered:
                    stored_resource(
                        enabled=True,
                        platform=video.platform,
                        video_id=video.video_id,
                        namespace=str(getattr(self._storage, "cache_namespace", "unknown")),
                        key=stored.key,
                        size=stored.size,
                    )
        except Exception as exc:
            logger.warning(
                "Viral cover unavailable for %s/%s: %s",
                video.platform,
                video.video_id,
                type(exc).__name__,
            )
            return video
        return replace(
            video,
            cover_key=key,
            cover_url=self.stable_url(video.platform, video.video_id),
        )


def _probe_video_duration_ms(path: Path) -> int | None:
    """用 ffprobe 探测本地视频时长（毫秒）；失败返回 None，不阻塞归档."""
    from app.media import FFprobeVideoProbe, VideoProbeFailed, VideoProbeUnavailable

    try:
        metadata = FFprobeVideoProbe().probe_file(path)
    except (VideoProbeFailed, VideoProbeUnavailable, OSError) as exc:
        logger.warning("Viral media duration probe failed: %s", type(exc).__name__)
        return None
    if metadata.duration_seconds <= 0:
        return None
    return round(metadata.duration_seconds * 1000)


_RANGE_INITIAL_BYTES = 256 * 1024
_RANGE_MAX_BYTES = 4 * 1024 * 1024
_RANGE_TIMEOUT_SECONDS = 5.0
_MAX_MS_DURATION = 24 * 60 * 60 * 1000


def _parse_content_range_total(header: str | None, expected_start: int) -> int | None:
    if not header:
        return None
    parts = header.strip().split()
    if len(parts) != 2 or parts[0].lower() != "bytes" or "/" not in parts[1]:
        return None
    span, total_raw = parts[1].split("/", 1)
    if "-" not in span or not total_raw.isdigit():
        return None
    start_raw, end_raw = span.split("-", 1)
    if not start_raw.isdigit() or not end_raw.isdigit():
        return None
    start_val, end_val, total_val = int(start_raw), int(end_raw), int(total_raw)
    if start_val != expected_start or end_val < start_val or total_val <= end_val:
        return None
    return total_val


def _fetch_byte_range(
    url: str,
    *,
    start: int,
    end: int,
    extra_headers: Mapping[str, str] | None,
    timeout_seconds: float,
    max_bytes: int,
    connection_factory: Callable[[str, str, int, str, float], http.client.HTTPConnection],
) -> tuple[bytes, int | None, str] | None:
    if start < 0 or end < start or max_bytes <= 0:
        return None
    limit = min(end - start + 1, max_bytes)
    effective_end = start + limit - 1
    current_url = url
    for _redirect in range(6):
        scheme, hostname, port, connect_ip = _resolve_public_http_url(current_url)
        parsed = urlsplit(current_url)
        target = parsed.path or "/"
        if parsed.query:
            target += f"?{parsed.query}"
        host_header = f"[{hostname}]" if ":" in hostname else hostname
        if port != (443 if scheme == "https" else 80):
            host_header = f"{host_header}:{port}"
        connection = connection_factory(scheme, hostname, port, connect_ip, timeout_seconds)
        try:
            headers = {
                "Host": host_header,
                "User-Agent": _USER_AGENT,
                "Range": f"bytes={start}-{effective_end}",
            }
            if extra_headers:
                headers.update(extra_headers)
            connection.request("GET", target, headers=headers)
            response = connection.getresponse()
            if response.status in {301, 302, 303, 307, 308}:
                location = response.headers.get("Location")
                if not location:
                    return None
                next_url = urljoin(current_url, location)
                if scheme == "https" and urlsplit(next_url).scheme != "https":
                    return None
                current_url = next_url
                continue
            if response.status not in {200, 206}:
                return None
            total_size: int | None = None
            if response.status == 206:
                total_size = _parse_content_range_total(
                    response.headers.get("Content-Range"), start
                )
            elif start != 0:
                # 源站忽略 Range 从 0 返回时，后续切片请求无意义，直接放弃。
                return None
            else:
                declared = response.headers.get("Content-Length")
                if declared and declared.isdigit():
                    total_size = int(declared)
            buf = bytearray()
            while len(buf) < limit:
                chunk = response.read(min(64 * 1024, limit - len(buf)))
                if not chunk:
                    break
                buf.extend(chunk)
            if not buf:
                return None
            return bytes(buf), total_size, current_url
        finally:
            connection.close()
    return None


def _iter_mp4_boxes(data: bytes, *, start: int = 0) -> Iterator[tuple[int, int | None, int, bytes]]:
    """逐个枚举 MP4 box；返回 ``(offset, box_size_or_None, header_size, box_type)``."""
    offset = start
    length = len(data)
    while offset + 8 <= length:
        size32, box_type = struct.unpack_from(">I4s", data, offset)
        header_size = 8
        box_size: int | None
        if size32 == 1:
            if offset + 16 > length:
                return
            box_size = struct.unpack_from(">Q", data, offset + 8)[0]
            header_size = 16
        elif size32 == 0:
            box_size = None
        else:
            box_size = size32
        if box_size is not None and box_size < header_size:
            return
        yield offset, box_size, header_size, box_type
        if box_size is None:
            return
        offset += box_size


def _parse_mvhd_duration_ms(moov_bytes: bytes) -> int | None:
    """从完整 ``moov`` box 内解析 ``mvhd`` 电影头时长（毫秒）."""
    if len(moov_bytes) < 16 or moov_bytes[4:8] != b"moov":
        return None
    size32 = struct.unpack_from(">I", moov_bytes, 0)[0]
    header_size = 16 if size32 == 1 else 8
    for offset, box_size, child_header, box_type in _iter_mp4_boxes(moov_bytes, start=header_size):
        if box_type != b"mvhd":
            continue
        payload_start = offset + child_header
        payload_end = offset + box_size if box_size is not None else len(moov_bytes)
        if payload_end > len(moov_bytes) or payload_start + 20 > payload_end:
            return None
        version = moov_bytes[payload_start]
        if version == 0:
            timescale, duration = struct.unpack_from(">II", moov_bytes, payload_start + 12)
            if duration == 0xFFFFFFFF:
                return None
        elif version == 1:
            if payload_start + 32 > payload_end:
                return None
            timescale, duration = struct.unpack_from(">IQ", moov_bytes, payload_start + 20)
            if duration == 0xFFFFFFFFFFFFFFFF:
                return None
        else:
            return None
        if timescale <= 0 or duration <= 0:
            return None
        ms = round(duration * 1000 / timescale)
        return ms if 0 < ms <= _MAX_MS_DURATION else None
    return None


def _probe_bytes_with_ffprobe(data: bytes) -> int | None:
    with tempfile.TemporaryDirectory(prefix="viral-range-probe-") as directory:
        path = Path(directory) / "source.mp4"
        path.write_bytes(data)
        return _probe_video_duration_ms(path)


def probe_remote_video_duration_ms(
    url: str,
    *,
    extra_headers: Mapping[str, str] | None = None,
    timeout_seconds: float = _RANGE_TIMEOUT_SECONDS,
    initial_bytes: int = _RANGE_INITIAL_BYTES,
    max_bytes: int = _RANGE_MAX_BYTES,
    connection_factory: Callable[[str, str, int, str, float], http.client.HTTPConnection]
    | None = None,
) -> int | None:
    """通过受控 HTTP Range 拉取 MP4 ``moov`` 头部探测时长（毫秒）.

    仅用于预检弹窗提前展示真实时长：复用 ``_resolve_public_http_url`` 与
    ``_pinned_connection`` 保持 SSRF/TLS 钉住防护，单次有界且失败静默返回 None，
    绝不阻塞预检主流程；最终入库仍以转存落盘后的 ``ffprobe`` 实测为准。
    """
    factory = connection_factory or _pinned_connection
    try:
        first = _fetch_byte_range(
            url,
            start=0,
            end=max(1, min(initial_bytes, max_bytes)) - 1,
            extra_headers=extra_headers,
            timeout_seconds=timeout_seconds,
            max_bytes=max_bytes,
            connection_factory=factory,
        )
        if first is None:
            return None
        head, total_size, resolved_url = first
        if len(head) < 12 or head[4:8] != b"ftyp":
            return None
        remaining_budget = max_bytes - len(head)
        for offset, box_size, _hdr, box_type in _iter_mp4_boxes(head):
            if box_type == b"moov":
                if box_size is None:
                    return None
                moov_end = offset + box_size
                if moov_end <= len(head):
                    duration = _parse_mvhd_duration_ms(head[offset:moov_end])
                    return duration if duration is not None else _probe_bytes_with_ffprobe(head)
                needed = moov_end - len(head)
                if needed > remaining_budget:
                    return None
                more = _fetch_byte_range(
                    resolved_url,
                    start=len(head),
                    end=moov_end - 1,
                    extra_headers=extra_headers,
                    timeout_seconds=timeout_seconds,
                    max_bytes=remaining_budget,
                    connection_factory=factory,
                )
                if more is None:
                    return None
                full = head + more[0]
                if len(full) < moov_end:
                    return None
                duration = _parse_mvhd_duration_ms(full[offset:moov_end])
                return duration if duration is not None else _probe_bytes_with_ffprobe(full)
            if box_type == b"mdat" and box_size is not None:
                # 常见非 faststart MP4：moov 紧跟 mdat 在文件尾部。
                tail_start = offset + box_size
                if total_size is not None and 0 < tail_start < total_size:
                    tail_len = total_size - tail_start
                    if tail_len <= remaining_budget:
                        tail = _fetch_byte_range(
                            resolved_url,
                            start=tail_start,
                            end=total_size - 1,
                            extra_headers=extra_headers,
                            timeout_seconds=timeout_seconds,
                            max_bytes=remaining_budget,
                            connection_factory=factory,
                        )
                        if tail is not None:
                            for t_off, t_size, _t_hdr, t_type in _iter_mp4_boxes(tail[0]):
                                if t_type == b"moov" and t_size is not None:
                                    t_end = t_off + t_size
                                    if t_end <= len(tail[0]):
                                        return _parse_mvhd_duration_ms(tail[0][t_off:t_end])
                return None
        return _probe_bytes_with_ffprobe(head)
    except Exception as exc:  # noqa: BLE001 - 远端 CDN/网络异常不影响预检主流程
        # 不记录 URL，避免签名参数进日志。
        logger.warning("Remote video duration probe failed: %s", type(exc).__name__)
        return None


class ViralMediaPipeline:
    """按平台把爆款视频媒体取回主存储并返回可播放/下载的签名地址."""

    def __init__(
        self,
        *,
        client: ViralSourceClient | None,
        storage: ViralStorage,
        fetcher: UrlFetcher | None = None,
        validator: Callable[[Path, str, str | None], None] | None = None,
        shared: bool = False,
        cached_only: bool = False,
        refresh_video: Callable[[ViralVideo], ViralVideo] | None = None,
        recover_video: Callable[[ViralVideo], ViralVideo | None] | None = None,
        failed_wait_seconds: float = 0,
        cancellation_check: Callable[[], None] | None = None,
        wechat_link_client: WechatLinkClient | None = None,
        probe_duration: bool = False,
    ) -> None:
        self._client = client
        self._storage = storage
        self._fetcher = fetcher or UrlFetcher()
        self._validator = validator
        self._shared = shared
        self._cached_only = cached_only
        self._refresh_video = refresh_video
        self._recover_video = recover_video
        self._failed_wait_seconds = failed_wait_seconds
        self._cancellation_check = cancellation_check or (lambda: None)
        self._wechat_link_client = wechat_link_client
        self._probe_duration = probe_duration
        self.detail: WechatVideoDetail | None = None
        self.duration_ms: int | None = None

    def fetch(self, video: ViralVideo, *, prefer: str | None = None) -> ViralMediaResult:
        kind, content_type = self._resolve_kind(video, prefer)
        key = viral_media_key(video.platform, video.video_id, kind)
        self.detail = None
        self.duration_ms = None

        def prepare(destination: str, check: Callable[[], None]) -> StoredObject:
            measurement = ResourceMeasurement(
                enabled=self._shared,
                platform=video.platform,
                video_id=video.video_id,
                kind="preparation",
            )
            started = time.monotonic()

            def combined_check() -> None:
                check()
                self._cancellation_check()

            try:
                combined_check()
                current = self._refresh_video(video) if self._refresh_video is not None else video
                combined_check()
                try:
                    result = self._download_to_storage(
                        current, kind, destination, content_type, combined_check
                    )
                except ViralMediaDNSUnavailable:
                    raise
                except ViralMediaError:
                    if kind != "video" or self._recover_video is None:
                        raise
                    combined_check()
                    recovered = self._recover_video(current)
                    combined_check()
                    if recovered is None:
                        raise
                    # 在同一媒体租约内重试，避免失败冷却与并发准备重复解析。
                    result = self._download_to_storage(
                        recovered, kind, destination, content_type, combined_check
                    )
            except BaseException:
                measurement.quantity = max(0, round((time.monotonic() - started) * 1000))
                measurement.finish("FAILED")
                raise
            measurement.quantity = max(0, round((time.monotonic() - started) * 1000))
            measurement.finish("SUCCEEDED")
            return result

        if self._shared:
            coordinator = ViralMediaPreparation(storage=cast(StorageAdapter, self._storage))
            if self._cached_only:
                stored = coordinator.cached(
                    platform=video.platform, video_id=video.video_id, kind=kind
                )
                if stored is None and kind == "audio" and prefer == "audio" and not video.audio_url:
                    # 共享行没有音频地址时，保留旧媒体接口可读视频缓存的回落行为。
                    return self.fetch(video, prefer="video")
                if stored is None:
                    from app.viral_media_preparation import ViralMediaBusy

                    raise ViralMediaBusy("该视频的云端素材尚未准备完成，请稍后重试。")
                cache_hit = True
            else:
                stored, cache_hit = coordinator.fetch(
                    platform=video.platform,
                    video_id=video.video_id,
                    kind=kind,
                    prepare=prepare,
                    failed_wait_seconds=self._failed_wait_seconds,
                    cancellation_check=self._cancellation_check,
                )
            if cache_hit:
                self._validate_cached(stored.key, kind, stored.content_type)
                if self._probe_duration and kind == "video" and video.duration_ms <= 0:
                    self.duration_ms = self._probe_cached_duration(stored.key)
            return self._result(stored.key, stored, kind, stored.content_type, cache_hit=cache_hit)
        # Isolated pipeline callers retain bounded local locking; every customer
        # entry point explicitly uses shared PostgreSQL preparation above.
        with _MEDIA_LOCKS[hash(key) % len(_MEDIA_LOCKS)]:
            existing = self._storage.head_object(key)
            if existing is not None:
                self._validate_cached(key, kind, existing.content_type)
                if self._probe_duration and kind == "video" and video.duration_ms <= 0:
                    self.duration_ms = self._probe_cached_duration(key)
                return self._result(key, existing, kind, content_type, cache_hit=True)
            stored = prepare(key, lambda: None)
            return self._result(key, stored, kind, content_type, cache_hit=False)

    def _validate_cached(self, key: str, kind: str, content_type: str) -> None:
        if self._validator is None:
            return
        with tempfile.TemporaryDirectory(prefix="viral-media-") as directory:
            path = Path(directory) / "source"
            with (
                _closing_chunks(self._storage.iter_object(key)) as chunks,
                path.open("wb") as output,
            ):
                for chunk in chunks:
                    output.write(chunk)
            self._validator(path, kind, content_type)

    def _probe_cached_duration(self, key: str) -> int | None:
        with tempfile.TemporaryDirectory(prefix="viral-media-probe-") as directory:
            path = Path(directory) / "source.mp4"
            with (
                _closing_chunks(self._storage.iter_object(key)) as chunks,
                path.open("wb") as output,
            ):
                for chunk in chunks:
                    output.write(chunk)
            return _probe_video_duration_ms(path)

    def _download_to_storage(
        self, video: ViralVideo, kind: str, key: str, content_type: str, check: Callable[[], None]
    ) -> StoredObject:
        decode_key: str | None = None
        extra_headers = self._download_headers(video)
        if video.platform == PLATFORM_WECHAT:
            if video.native.get("share_url"):
                # 链接导入条目：解析通道给的直链是明文 MP4，不经加密详情。
                url = self._wechat_link_source_url(video)
                if not url:
                    raise ViralMediaError("该视频素材暂时无法获取，请稍后重试")
            else:
                detail = self._wechat_detail(video)
                self.detail = detail
                url, decode_key = detail.full_url, detail.decode_key
                if not url or not decode_key:
                    raise ViralMediaError("该视频素材暂时无法获取，请稍后重试")
        else:
            url = video.audio_url if kind == "audio" else video.play_url
        if not url:
            raise ViralMediaError("该视频暂无可用的媒体地址")
        with tempfile.TemporaryDirectory(prefix="viral-media-") as directory:
            path = Path(directory) / "source"
            head = bytearray()
            download = ResourceMeasurement(
                enabled=self._shared,
                platform=video.platform,
                video_id=video.video_id,
                kind="download",
            )
            try:
                with (
                    _closing_chunks(
                        measured_chunks(
                            self._fetcher.iter_fetch(url, extra_headers=extra_headers), download
                        )
                    ) as source,
                    path.open("wb") as output,
                ):
                    chunks = decrypt_chunks(source, decode_key) if decode_key else source
                    for chunk in chunks:
                        check()
                        if len(head) < 12:
                            head.extend(chunk[: 12 - len(head)])
                        output.write(chunk)
            except ViralSourceError:
                raise
            except Exception as exc:
                logger.warning("Viral media download failed: %s", type(exc).__name__)
                raise ViralMediaError("该视频素材暂时无法获取，请稍后重试") from exc
            if not head or (kind == "video" and is_encrypted_mp4(bytes(head))):
                raise ViralMediaError("该视频素材暂时无法获取，请稍后重试")
            if kind == "audio" and head[4:8] == b"ftyp":
                content_type = "audio/mp4"
            if self._validator is not None:
                self._validator(path, kind, self._fetcher.last_content_type)
            if self._probe_duration and kind == "video" and video.duration_ms <= 0:
                self.duration_ms = _probe_video_duration_ms(path)
            check()
            upload = ResourceMeasurement(
                enabled=self._shared,
                platform=video.platform,
                video_id=video.video_id,
                kind="upload",
            )
            try:
                stored = self._storage.put_file(key, path, content_type=content_type)
                upload.quantity = path.stat().st_size
            except BaseException:
                upload.finish("FAILED")
                raise
            upload.finish("SUCCEEDED")
            stored_resource(
                enabled=self._shared,
                platform=video.platform,
                video_id=video.video_id,
                namespace=str(getattr(self._storage, "cache_namespace", "unknown")),
                key=stored.key,
                size=stored.size,
            )
            return stored

    # -- 内部 -----------------------------------------------------------------

    def _resolve_kind(self, video: ViralVideo, prefer: str | None = None) -> tuple[str, str]:
        if video.platform in (PLATFORM_DOUYIN, PLATFORM_XIAOHONGSHU):
            # 私有解析可能只更新个人回执和音频缓存，共享运营行无需拥有 audio_url。
            if self._cached_only and prefer == "audio":
                return "audio", "audio/mpeg"
            if prefer == "video":
                if video.play_url or self._cached_only or self._recover_video is not None:
                    return "video", "video/mp4"
                raise ViralMediaError("该视频暂无可用的媒体地址")
            if video.audio_url:
                return "audio", "audio/mpeg"
            if video.play_url or self._cached_only:
                return "video", "video/mp4"
            raise ViralMediaError("该视频暂无可用的媒体地址")
        if video.platform == PLATFORM_WECHAT:
            return "video", "video/mp4"
        raise ViralMediaError("暂不支持的视频平台")

    def _wechat_detail(self, video: ViralVideo) -> WechatVideoDetail:
        export_id = str(video.native.get("export_id") or "")
        if not export_id or self._client is None:
            raise ViralMediaError("该视频素材暂时无法获取，请稍后重试")
        nonce = video.native.get("object_nonce_id") or None
        try:
            return self._client.wechat_video_detail(export_id=export_id, object_nonce_id=nonce)
        except ViralSourceError as exc:
            raise ViralMediaError("该视频素材暂时无法获取，请稍后重试") from exc

    def _wechat_link_source_url(self, video: ViralVideo) -> str | None:
        """链接导入条目的明文直链.

        优先用解析时落库的 play_url（解析后紧接着下载，直链仍新鲜，不再消耗
        解析通道调用）；直链缺失（如缓存回收后重下）且注入了解析通道时重取
        一条新直链。都不可得返回 None，由调用方按素材暂不可用降级。
        """
        if video.play_url:
            return video.play_url
        client = self._wechat_link_client
        share_url = str((video.native or {}).get("share_url") or "")
        if client is None or not share_url:
            return None
        try:
            return client.fetch_snapshot(share_url).video_url
        except ViralLinkError as exc:
            logger.warning(
                "Wechat link media refresh failed for %s: %s", video.video_id, type(exc).__name__
            )
            return None

    @staticmethod
    def _download_headers(video: ViralVideo) -> dict[str, str] | None:
        # 视频号预览直链的 CDN 校验站点来源：缺 Referer 常返回 403。
        if video.platform == PLATFORM_WECHAT:
            return {"Referer": "https://channels.weixin.qq.com/"}
        return None

    def _result(
        self,
        key: str,
        stored: StoredObject,
        kind: str,
        content_type: str,
        *,
        cache_hit: bool,
    ) -> ViralMediaResult:
        intent = self._storage.create_download_intent(
            key, expires_in=VIRAL_MEDIA_URL_TTL, can_read=True
        )
        return ViralMediaResult(
            kind=kind,
            storage_uri=stored.uri,
            url=intent.url,
            size=stored.size,
            content_type=stored.content_type,
            cache_hit=cache_hit,
            sha256=str(getattr(stored, "sha256", "")),
        )
