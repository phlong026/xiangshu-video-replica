"""Standalone publish worker: account login-state probes and video deliveries.

Calling a platform means outbound I/O — douyin additionally needs a Node.js
signing subprocess — and delivering one video blocks for minutes (download
from storage, upload, platform transcode wait, create). That work runs in its
own process instead of the generation worker's serial loop so a slow or hung
platform call never stalls H3 polling or oral tasks.

Each round claims at most one legacy account probe (phase 1, ``app.publish``),
at most one QR-login account health probe (phase 1b, ``app.publish_browser``)
and at most one publish record (phase 2, ``app.publish_records``). Claim and
finalize each get their own short transaction; the platform I/O happens inside
the adapters with no database transaction open. The heavy vendor/adapter imports
are function-local so this module can also be imported for tests without
Node/curl_cffi present.
"""

from __future__ import annotations

import argparse
import logging
import signal
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from threading import Event
from types import FrameType
from typing import Any, Literal

from app.db_pg import (
    DatabaseMode,
    check_pg_ready,
    close_pg_pool,
    resolve_database_config,
    validate_customer_production,
)
from app.db_portable import BusinessConnection
from app.publish import (
    PublishLeaseLostError,
    claim_account_verify_work,
    finalize_account_verify,
)
from app.publish_browser import (
    PROBE_PLATFORMS,
    BrowserProbeLease,
    BrowserProbeLeaseLostError,
    claim_browser_probe_work,
    defer_browser_probe_work,
    finalize_browser_probe,
)
from app.publish_records import (
    PUBLISH_LEASE_SECONDS,
    PublishWork,
    claim_publish_work,
    finalize_publish_work,
    mark_kuaishou_record_submitted,
    mark_record_submitted,
    renew_publish_lease,
)
from app.publishers.base import PublishResult
from app.settings import fernet_from_environment
from app.worker_identity import new_worker_instance_id

logger = logging.getLogger(__name__)


def _dispatch_probe(
    platform: str, cookie: str, security_sdk: str | dict[str, Any] | None
) -> tuple[bool, str | None]:
    # security_sdk 只抖音用得上：账号巡检传入解密后的 JSON 字符串，
    # 浏览器登录态探测传入 credentials_for_platform 解出的 dict；两者
    # douyin_adapter.probe_douyin(SecuritySdk = str | dict | None) 都接受。
    if platform == "douyin":
        from app.publishers import douyin_adapter

        return douyin_adapter.probe_douyin(cookie, security_sdk)
    from app.publishers import channels_adapter

    return channels_adapter.probe_channels(cookie)


def _perform_publish(
    open_txn: Callable[[], AbstractContextManager[BusinessConnection]],
    *,
    work: PublishWork,
    key: Any,
) -> tuple[PublishResult, Literal["api", "browser"] | None]:
    """Decrypt, materialize media and deliver; never raises, never logs secrets."""
    import json

    from app import publish_delivery
    from app.media_routes import storage_for_asset

    row = work.row
    platform = str(row["platform"])
    is_kuaishou = platform == "kuaishou"
    if is_kuaishou and (
        row.get("account_source") != "cloud" or row.get("scheduled_at") is not None
    ):
        return (
            PublishResult(
                platform=platform, status="failed", message="请扫码连接快手账号并确认立即发布"
            ),
            None,
        )

    def before_submit() -> bool:
        with open_txn() as conn:
            return mark_kuaishou_record_submitted(conn, work=work)

    try:
        storage_state = json.loads(key.decrypt(str(row["storage_state_enc"]).encode("ascii")))
        if not isinstance(storage_state, dict):
            raise ValueError("storage state is not an object")
    except Exception as exc:  # noqa: BLE001 - credential boundary
        logger.warning("publish credential decode failed: %s", type(exc).__name__)
        return (
            PublishResult(
                platform=platform,
                status="failed",
                message="登录态材料无法读取，请重新扫码连接账号",
                account_invalid=True,
            ),
            None,
        )
    try:
        with open_txn() as conn:
            storage = storage_for_asset(conn, str(row["video_uri"]))
    except Exception as exc:  # noqa: BLE001 - storage configuration boundary
        logger.warning("publish storage resolution failed: %s", type(exc).__name__)
        return (
            PublishResult(
                platform=platform,
                status="failed",
                message="存储服务暂不可用" if is_kuaishou else "存储服务暂不可用，稍后自动重试",
            ),
            None,
        )
    tags_value = row.get("tags")
    tags = [str(tag) for tag in tags_value] if isinstance(tags_value, list) else []
    options_value = row.get("options")
    options = dict(options_value) if isinstance(options_value, dict) else {}
    kuaishou_args: dict[str, Any] = {}
    if is_kuaishou:
        kuaishou_args = {
            "expected_platform_user_id": row.get("platform_user_id"),
            "before_submit": before_submit,
        }
    outcome: publish_delivery.DeliveryOutcome | None = None
    try:
        with publish_delivery.materialized_media(
            storage,
            video_uri=str(row["video_uri"]),
            video_content_type=row.get("video_content_type"),
            cover_uri=row.get("cover_uri"),
            cover_content_type=row.get("cover_content_type"),
        ) as (video_path, cover_path):
            outcome = publish_delivery.deliver(
                platform,
                storage_state,
                video_path=video_path,
                cover_path=cover_path,
                title=str(row["title"] or ""),
                description=str(row["description"] or ""),
                tags=tags,
                options=options,
                submission_key=(str(row["submission_key"]) if row.get("submission_key") else None),
                **kuaishou_args,
            )
    except Exception as exc:  # noqa: BLE001 - delivery boundary
        if outcome is not None:
            # 临时素材清理失败不能推翻已取得的成功或 unknown，否则 worker 会重复发表。
            logger.warning("publish media cleanup failed: %s", type(exc).__name__)
            return outcome.result, outcome.mode
        logger.warning("publish delivery preparation failed: %s", type(exc).__name__)
        return (
            PublishResult(
                platform=platform,
                status="failed",
                message="发布准备失败" if is_kuaishou else "发布准备失败，稍后自动重试",
            ),
            None,
        )
    return outcome.result, outcome.mode


def _perform_browser_probe(lease: BrowserProbeLease, key: Any) -> tuple[bool | None, str | None]:
    """解密并探测扫码账号；None 表示尚不能确认，不能据此使账号失效。"""
    import json

    from app.publish_credentials import credentials_for_platform

    try:
        storage = json.loads(key.decrypt(lease.storage_state_enc.encode("ascii")))
        if not isinstance(storage, dict):
            raise ValueError("storage state is not an object")
    except Exception as exc:  # noqa: BLE001 - credential boundary
        logger.warning("browser probe credential decode failed: %s", type(exc).__name__)
        return False, "登录态材料无法读取，请重新扫码连接账号"
    if lease.platform not in PROBE_PLATFORMS:
        # 未接入探测适配器的平台（如仅支持扫码绑定的小红书）不是登录态失效，
        # 返回值未知让上层延后，绝不据此把账号标成 invalid。
        logger.info("browser probe skipped (platform not probeable): %s", lease.platform)
        return None, "该平台暂不支持登录态探测"
    if lease.platform == "kuaishou":
        from app.publishers import kuaishou_adapter

        return kuaishou_adapter.probe_kuaishou(
            storage, expected_platform_user_id=lease.platform_user_id
        )
    try:
        credentials = credentials_for_platform(lease.platform, storage)
    except ValueError:
        # 支持探测但登录态里没有可用 Cookie：按登录态材料不可读处理，避免
        # 把单条坏账号变成打断整个 worker 轮的未捕获异常。
        logger.info("browser probe credentials unavailable: platform=%s", lease.platform)
        return False, "登录态材料无法读取，请重新扫码连接账号"
    if not credentials.cookie:
        return False, "登录态材料无法读取，请重新扫码连接账号"
    return _dispatch_probe(lease.platform, credentials.cookie, credentials.security_sdk)


def run_publish_round(
    open_txn: Callable[[], AbstractContextManager[BusinessConnection]],
    *,
    worker_id: str,
    fernet: object = None,
) -> int:
    """Claim and process at most one account probe and one publish record.

    Claim and finalize each get their own short transaction via ``open_txn``
    (one ``pg_transaction`` block each) — outbound platform I/O must never
    run inside an open transaction, or the claimed lease would not commit and
    concurrent workers could take the same row instead of serializing on
    ``FOR UPDATE SKIP LOCKED``.
    """
    from cryptography.fernet import Fernet

    key = fernet if isinstance(fernet, Fernet) else fernet_from_environment()
    processed = 0

    with open_txn() as conn:
        lease = claim_account_verify_work(conn, worker_id=worker_id)
    if lease is not None:
        processed += 1
        row = lease.row
        try:
            cookie = key.decrypt(str(row["cookie_enc"]).encode("ascii")).decode("utf-8")
            sdk_enc = row.get("security_sdk_enc")
            security_sdk = (
                key.decrypt(str(sdk_enc).encode("ascii")).decode("utf-8") if sdk_enc else None
            )
            ok, message = _dispatch_probe(str(row["platform"]), cookie, security_sdk)
        except PublishLeaseLostError:
            return processed
        except Exception as exc:  # noqa: BLE001 - probe boundary
            logger.warning("account verify preparation failed: %s", type(exc).__name__)
            ok, message = False, "登录态材料无法读取，请重新连接账号"
        try:
            with open_txn() as conn:
                finalize_account_verify(conn, lease=lease, ok=ok, message=message)
        except PublishLeaseLostError:
            logger.warning("account verify finalize lost lease: %s", lease.record_id)

    with open_txn() as conn:
        probe_lease = claim_browser_probe_work(conn, worker_id=worker_id)
    if probe_lease is not None:
        processed += 1
        try:
            probe_ok, probe_message = _perform_browser_probe(probe_lease, key)
        except Exception as exc:  # noqa: BLE001 - 单账号探测异常不得中断整轮
            logger.warning(
                "browser probe failed: platform=%s error=%s",
                probe_lease.platform,
                type(exc).__name__,
            )
            probe_ok, probe_message = None, "登录态探测异常，稍后重试"
        # 未知结果推进到期时间后释放租约；只等旧租约过期会让慢账号反复占队首。
        if probe_ok is None:
            with open_txn() as conn:
                deferred = defer_browser_probe_work(conn, lease=probe_lease)
            if deferred:
                logger.info("browser probe deferred: %s", probe_lease.record_id)
            else:
                logger.warning("browser probe defer lost lease: %s", probe_lease.record_id)
        else:
            try:
                with open_txn() as conn:
                    finalize_browser_probe(
                        conn, lease=probe_lease, ok=probe_ok, message=probe_message
                    )
            except BrowserProbeLeaseLostError:
                logger.warning("browser probe finalize lost lease: %s", probe_lease.record_id)

    with open_txn() as conn:
        work = claim_publish_work(conn, worker_id=worker_id)
    if work is not None:
        processed += 1
        if work.row["platform"] != "kuaishou":
            # T23：平台 I/O 起跳前先打提交标记并续租（独立短事务）。标记是
            # 「提交前可安全重排 / 提交后只能人工核对」的分界；续租避免大文件
            # 慢投递被误判超租约。标记丢失（租约已被隔离）就放弃本次投递。
            try:
                with open_txn() as conn:
                    marked = mark_record_submitted(
                        conn, record_id=work.record_id, lease_token=work.lease_token
                    )
                    if marked:
                        renew_publish_lease(
                            conn,
                            record_id=work.record_id,
                            lease_token=work.lease_token,
                            lease_seconds=PUBLISH_LEASE_SECONDS,
                        )
            except Exception as exc:  # noqa: BLE001 - 标记失败按未提交处理（安全侧）
                logger.warning("publish submit marker failed: %s", type(exc).__name__)
                marked = False
            if not marked:
                logger.warning("publish lease lost before submission: %s", work.record_id)
                return processed
        result, mode = _perform_publish(open_txn, work=work, key=key)
        try:
            with open_txn() as conn:
                outcome = finalize_publish_work(conn, work=work, result=result, delivery_mode=mode)
            logger.info("publish record %s -> %s", work.record_id, outcome)
        except PublishLeaseLostError:
            logger.warning("publish finalize lost lease: %s", work.record_id)

    # T27：客户统计同步的实际消费者。置旗（request_sync）只是请求，真正拉取
    # 上游、冻结平台成本轮次并写回统计的是这里；失败按租约退避重试，超限
    # 自动放弃并保留错误可见。回流总开关关闭时整段跳过（不动队列）。
    from app.admin_publish_stats_routes import refresh_published_record_stats
    from app.publish_records import claim_stats_sync_work, finalize_stats_sync

    with open_txn() as conn:
        enabled = conn.execute(
            "SELECT COALESCE(publish_stats_sync_enabled, 0) FROM runtime_settings WHERE id = 1"
        ).fetchone()
        if enabled is None or int(enabled[0]) != 1:
            return processed
    with open_txn() as conn:
        sync_work = claim_stats_sync_work(conn, worker_id=worker_id)
    if sync_work is not None:
        processed += 1
        stats: dict[str, Any] | None = None
        failure: str | None = None
        try:
            with open_txn() as conn:
                stats, _operation = refresh_published_record_stats(
                    conn, record_id=sync_work.record_id
                )
        except PublishLeaseLostError:
            raise
        except Exception as exc:  # noqa: BLE001 - 同步失败转为可见的重试/放弃
            failure = _summarize_sync_error(exc)
            logger.warning(
                "publish stats sync failed record=%s: %s",
                sync_work.record_id,
                type(exc).__name__,
            )
        try:
            with open_txn() as conn:
                outcome = finalize_stats_sync(
                    conn,
                    record_id=sync_work.record_id,
                    lease_token=sync_work.lease_token,
                    stats=stats,
                    error=failure,
                )
            logger.info("publish stats sync %s -> %s", sync_work.record_id, outcome)
        except PublishLeaseLostError:
            logger.warning("stats sync finalize lost lease: %s", sync_work.record_id)
    return processed


def _summarize_sync_error(exc: Exception) -> str:
    """把同步异常压成一条客户可见的中文短句（detail 信封里取 message）。"""
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict) and detail.get("message"):
        return str(detail["message"])
    text = str(exc).strip()
    return text.splitlines()[0][:300] if text else type(exc).__name__


# CW-030 移除了 Worker 的 SQLite 业务入口；T3 批 C-4（2026-11-01）删除了
# app.db 与其 CW-060 冻结守卫后，本注释仅陈述事实：本模块自 CW-068 创建
# 起就只有 PG lane，不存在也不得引入 SQLite 事务入口。


def _pg_round(*, worker_id: str) -> int:  # pragma: no cover - process loop
    from app.db_pg import pg_transaction

    @contextmanager
    def open_txn() -> Iterator[BusinessConnection]:
        with pg_transaction() as raw_conn:
            yield BusinessConnection.postgres(raw_conn)

    return run_publish_round(open_txn, worker_id=worker_id)


def run_pg_forever(
    *,
    worker_id: str,
    idle_seconds: float,
    stop_event: Event | None = None,
    stop_requested: Callable[[], bool] | None = None,
) -> None:  # pragma: no cover - process loop
    stop = stop_event if stop_event is not None else Event()

    def stopping() -> bool:
        return stop.is_set() or (stop_requested is not None and stop_requested())

    if check_pg_ready() is None:
        raise RuntimeError("PostgreSQL publish worker readiness check returned no result")
    while not stopping():
        try:
            processed = _pg_round(worker_id=worker_id)
        except Exception:
            logger.exception("publish worker iteration failed")
            processed = 0
        if processed == 0:
            deadline = time.monotonic() + max(0.0, idle_seconds)
            while not stopping():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                # Signals only set a lock-free flag. Bound the wait so even a
                # long idle interval observes that flag within 200 milliseconds.
                stop.wait(min(remaining, 0.2))


@contextmanager
def _shutdown_signals() -> Iterator[Callable[[], bool]]:
    """Finish an in-flight probe, then exit without beginning another round."""
    previous = {}
    requested = False

    def request_stop(_signum: int, _frame: FrameType | None) -> None:
        # Event.set() can deadlock if a signal interrupts Event.wait() while
        # its non-reentrant condition lock is held on this same main thread.
        nonlocal requested
        requested = True

    def is_requested() -> bool:
        return requested

    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous[signum] = signal.getsignal(signum)
            signal.signal(signum, request_stop)
        yield is_requested
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def main() -> None:  # pragma: no cover - CLI entry
    parser = argparse.ArgumentParser(description="Run the platform publish worker")
    parser.add_argument("--idle-seconds", type=float, default=2.0)
    parser.add_argument(
        "--worker-id", help="logical worker label; each startup adds a unique suffix"
    )
    args = parser.parse_args()

    worker_id = new_worker_instance_id("publish-worker", args.worker_id)
    logging.basicConfig(
        level=logging.INFO,
        format=f"%(asctime)s %(levelname)s worker_id={worker_id} %(message)s",
    )
    logger.info("publish worker starting instance=%s", worker_id)

    config = resolve_database_config()
    validate_customer_production(config)
    if config.mode is DatabaseMode.POSTGRESQL:
        try:
            with _shutdown_signals() as stop_requested:
                run_pg_forever(
                    worker_id=worker_id,
                    idle_seconds=args.idle_seconds,
                    stop_requested=stop_requested,
                )
        finally:
            close_pg_pool()
            logger.info("publish worker stopped instance=%s", worker_id)
        return

    # CW-025: resolve_database_config() 全环境 fail-closed 后，SQLite 分支 unreachable。
    # 本 RuntimeError 是防御性断言：如果走到这里，说明 resolve_database_config() 有 bug。
    raise RuntimeError(
        "publish_worker: SQLite online path is unreachable after CW-025; "
        "this indicates a bug in resolve_database_config(). "
        "Worker SQLite business logic removal is tracked by CW-030."
    )


if __name__ == "__main__":  # pragma: no cover
    main()
