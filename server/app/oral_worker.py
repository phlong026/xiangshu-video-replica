"""Durable oral-media worker operations.

Claims and final database writes are short transactions. Provider and object
storage calls happen only in ``perform_oral_work`` between those transactions.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast
from uuid import uuid4

import psycopg

from app import content_store
from app.db_portable import BusinessConnection
from app.external_calls import external_call_context, parse_provider_error
from app.generation import (
    ensure_user_queue_cursor,
    lock_shared_generation_capacity,
    read_runtime_limits,
    shared_generation_capacity_available,
)
from app.hifly import (
    HiflyClient,
    HiflyError,
    HiflySubmissionUncertain,
    HiflyTimeoutError,
    HiflyUploadTarget,
    normalize_legacy_subtitle,
)
from app.internal_billing import finalize_oral_billing, release_oral_queue_slot
from app.media import storage_key_from_uri
from app.media_tools import (
    FFMPEG_TIMEOUT_SECONDS,
    MediaToolFailed,
    MediaToolUnavailable,
    MediaValidationFailed,
    inspect_media_bytes,
    normalize_audio_to_mp3,
    normalize_generated_video,
)
from app.oral import DEFAULT_VOICE_LANGUAGE, oral_vendor_title
from app.storage import StorageAdapter, StoredObject

logger = logging.getLogger(__name__)
ORAL_ARCHIVE_MAX_BYTES = 512 * 1024 * 1024
# 长成片的全解码校验会撞上短视频的 600 秒预算。租约还要覆盖下载、探测和上传，
# 否则其它 worker 会在媒体处理中途把本次归档隔离。缺时长时先按长成片留足时间。
_ORAL_LONG_ARCHIVE_AFTER_SECONDS = 120
_ORAL_LONG_ARCHIVE_NORMALIZE_SECONDS = 30 * 60
_ORAL_LONG_ARCHIVE_LEASE_SECONDS = 60 * 60

# 与 generation 侧的 GENERATION_MAX_POLL_AGE_SECONDS 同款看播：供应商任务停在
# 非终态超过该窗口即转入 SUBMISSION_UNCERTAIN 并释放队列槽。口播 RUNNING 占住
# 用户唯一公平队列槽与全平台共享生成额度，没有这个上限，供应商侧两个卡死任务
# 就能冻结整个平台；vendor_task_id 保留供人工对账，绝不触发付费重试。
ORAL_MAX_POLL_AGE_SECONDS = 2 * 60 * 60
# 供应商任务卡死超窗的对外中性文案（供应商原始状态不透传给客户）。
ORAL_POLL_TIMEOUT_MESSAGE = "数字人服务任务超过自动轮询窗口，已转入人工核对"

# 素材传输（申请上传凭证 + PUT 全量字节）的重试预算。传输是幂等的：每次重试
# 都用全新凭证，厂商侧在 create_* 之前不会产生任何任务，弃用的凭证只是孤儿。
# 上限路径是厂商直拉签名 URL（_vendor_fetchable_url），本传输仅兜底：本地/
# 内存存储回落自上传。素材上限 200MB（MAX_UPLOAD_BYTES）时一次 PUT 需出口
# ~5.3Mbps 才能在 300s（binary_timeout_seconds）内完成；两次尝试 + 凭证 +
# 退避 ≈ 725s，因此 claim 租期必须 ≥ 900s，否则传输中途就会被过期隔离判死。
ORAL_MATERIAL_TRANSFER_ATTEMPTS = 2
ORAL_MATERIAL_TRANSFER_RETRY_DELAY_SECONDS = 2

OralWorkKind = Literal[
    "avatar_submit",
    "avatar_poll",
    "voice_submit",
    "voice_poll",
    "task_submit",
    "task_poll",
    "task_archive",
]
OralOutcome = Literal["submitted", "waiting", "uncertain", "failed", "ready", "archive"]


@dataclass(frozen=True)
class OralWorkLease:
    kind: OralWorkKind
    record_id: str
    worker_id: str
    lease_token: str
    attempt_count: int
    row: dict[str, Any]

    @property
    def billing_service(self) -> str:
        if self.kind.startswith("avatar"):
            return "avatar_clone"
        if self.kind.startswith("voice"):
            return "voice_clone"
        return "oral"


@dataclass(frozen=True)
class OralWorkResult:
    outcome: OralOutcome
    provider_task_id: str | None = None
    provider_resource_id: str | None = None
    provider_result_url: str | None = None
    duration_sec: float | None = None
    stored: StoredObject | None = None
    message: str | None = None


class OralLeaseLostError(RuntimeError):
    pass


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    return value.isoformat()


def _claim_row(
    conn: BusinessConnection,
    *,
    table: str,
    record_id: str,
    lease_token: str,
    current_state_sql: str,
    current_state_params: tuple[object, ...],
    assignments: str,
    lease_expires_at: str,
) -> int | None:
    row = conn.execute(
        f"""
        UPDATE {table}
        SET {assignments}, lease_owner = %s, lease_expires_at = %s,
            attempt_count = attempt_count + 1, updated_at = CURRENT_TIMESTAMP
        WHERE id = %s AND ({current_state_sql})
          AND (lease_expires_at IS NULL OR lease_expires_at <= %s)
        RETURNING attempt_count
        """,  # noqa: S608 - table/assignments are fixed internal literals
        (
            lease_token,
            lease_expires_at,
            record_id,
            *current_state_params,
            _iso(_now()),
        ),
    ).fetchone()
    return None if row is None else int(row["attempt_count"])


def _quarantine_expired_submissions(conn: BusinessConnection, now: str) -> None:
    for table, service in (("oral_avatars", "avatar_clone"), ("oral_voices", "voice_clone")):
        stopped = conn.execute(
            f"""
            UPDATE {table}
            SET status = 'FAILED', submission_state = 'SUBMISSION_UNKNOWN', lease_owner = NULL,
                lease_expires_at = NULL, error_message = %s,
                updated_at = CURRENT_TIMESTAMP
            WHERE submission_state = 'SUBMITTING' AND lease_expires_at <= %s
            RETURNING id, owner_user_id
            """,  # noqa: S608 - fixed table names
            ("供应商提交结果未知，已停止自动重试", now),
        ).fetchall()
        from app.usage_billing import finish_source

        for clone in stopped:
            finish_source(
                conn,
                str(clone["id"]),
                units=0,
                succeeded=False,
                service=service,
                user_id=str(clone["owner_user_id"]),
            )
    uncertain_tasks = conn.execute(
        """
        UPDATE oral_tasks
        SET status = 'SUBMISSION_UNCERTAIN', submission_state = 'SUBMISSION_UNKNOWN',
            provider_charge_state = 'UNKNOWN',
            lease_owner = NULL, lease_expires_at = NULL,
            error_message = %s, updated_at = CURRENT_TIMESTAMP
        WHERE status = 'SUBMITTING' AND lease_expires_at <= %s
        RETURNING id
        """,
        ("供应商提交结果未知，已停止自动重试", now),
    ).fetchall()
    for row in uncertain_tasks:
        release_oral_queue_slot(conn, oral_task_id=str(row["id"]))
    interrupted_archives = conn.execute(
        """
        UPDATE oral_tasks
        SET status = 'ARCHIVE_FAILED', lease_owner = NULL, lease_expires_at = NULL,
            next_attempt_at = NULL, error_message = %s, updated_at = CURRENT_TIMESTAMP
        WHERE status = 'ARCHIVING' AND lease_expires_at <= %s
        RETURNING id
        """,
        ("成片归档中断，可安全重试归档", now),
    ).fetchall()
    for row in interrupted_archives:
        release_oral_queue_slot(conn, oral_task_id=str(row["id"]))


def _pg_oral_submit_candidate(
    conn: BusinessConnection,
    *,
    now_text: str,
) -> dict[str, Any] | None:
    """Pick an idle user's oral task under the shared render hard limits.

    This deliberately provides the safety gate only: it shares PostgreSQL's
    per-user cursor slot and the cross-type concurrency ceiling, but full
    round-robin ordering across generation and oral queues remains follow-up.
    """
    # No queued rows means no cursor to seed. This is only a negative
    # shortcut; every actual claim still takes the shared capacity lock.
    if conn.execute("SELECT 1 FROM oral_tasks WHERE status = 'QUEUED' LIMIT 1").fetchone() is None:
        return None
    runtime = read_runtime_limits(conn)
    if not shared_generation_capacity_available(
        conn,
        max_concurrent_tasks=runtime["max_concurrent_h3_tasks"],
    ):
        return None
    conn.execute(
        """
        INSERT INTO user_queue_cursors (user_id, last_dispatched_at, running_tasks_count)
        SELECT DISTINCT owner_user_id, now(), 0
        FROM oral_tasks
        WHERE status = 'QUEUED'
        ON CONFLICT (user_id) DO NOTHING
        """
    )
    owner = conn.execute(
        """
        SELECT cursor.user_id
        FROM user_queue_cursors AS cursor
        WHERE cursor.running_tasks_count = 0
          AND NOT EXISTS (
              SELECT 1 FROM oral_tasks AS active_oral
              WHERE active_oral.owner_user_id = cursor.user_id
                AND active_oral.status IN ('SUBMITTING', 'RUNNING', 'ARCHIVING')
          )
          AND NOT EXISTS (
              SELECT 1
              FROM generation_tasks AS generation
              JOIN generation_batches AS batch ON batch.id = generation.batch_id
              WHERE batch.created_by_user_id = cursor.user_id
                AND generation.status IN ('SUBMITTING', 'RUNNING', 'ARCHIVING')
          )
          AND EXISTS (
              SELECT 1 FROM oral_tasks AS task
              WHERE task.owner_user_id = cursor.user_id
                AND task.status = 'QUEUED'
                AND (task.next_attempt_at IS NULL OR task.next_attempt_at <= %s)
                AND (task.lease_expires_at IS NULL OR task.lease_expires_at <= %s)
          )
        ORDER BY (
            SELECT MIN(task.created_at) FROM oral_tasks AS task
            WHERE task.owner_user_id = cursor.user_id AND task.status = 'QUEUED'
        ), cursor.user_id
        LIMIT 1
        FOR UPDATE SKIP LOCKED
        """,
        (now_text, now_text),
    ).fetchone()
    if owner is None:
        return None
    task = conn.execute(
        """
        SELECT * FROM oral_tasks
        WHERE owner_user_id = %s AND status = 'QUEUED'
          AND (next_attempt_at IS NULL OR next_attempt_at <= %s)
          AND (lease_expires_at IS NULL OR lease_expires_at <= %s)
        ORDER BY created_at, id
        LIMIT 1
        FOR UPDATE SKIP LOCKED
        """,
        (str(owner["user_id"]), now_text, now_text),
    ).fetchone()
    return None if task is None else dict(task)


def _archive_normalize_timeout(duration_sec: Any) -> int:
    if duration_sec is None or float(duration_sec) > _ORAL_LONG_ARCHIVE_AFTER_SECONDS:
        return _ORAL_LONG_ARCHIVE_NORMALIZE_SECONDS
    return FFMPEG_TIMEOUT_SECONDS


def claim_oral_work(
    conn: BusinessConnection,
    *,
    worker_id: str,
    lease_seconds: int = 900,
) -> OralWorkLease | None:
    """Claim one oral operation with CAS; expired paid submissions quarantine.

    900s covers the worst-case submit I/O: two material-transfer attempts at
    the 300s binary deadline plus tickets, backoff, storage fetch and media
    inspection (see ORAL_MATERIAL_TRANSFER_ATTEMPTS). A shorter lease would
    quarantine a healthy large upload mid-flight; the cost is only that a
    worker crash keeps its SUBMITTING record quarantined-waiting longer.
    """
    now = _now()
    now_text = _iso(now)
    expires = _iso(now + timedelta(seconds=lease_seconds))
    with conn:
        lock_shared_generation_capacity(conn)
        _quarantine_expired_submissions(conn, now_text)
    # BusinessConnection 的 commit() 在 PG fenced 通道上是刻意 no-op；worker
    # 拥有裸连接时必须真正提交隔离边界，否则容量行锁会跨越 claim 临界区把
    # 并发 worker 串在后面。pooled pg_transaction() 托管块内禁止显式提交，
    # 此时边界由外层调用方持有，跳过即可（锁在块结束时释放）。
    _commit_worker_boundary(conn)

    with conn:
        task = conn.execute(
            """
            SELECT * FROM oral_tasks
            WHERE status IN ('ARCHIVING', 'RUNNING')
              AND (next_attempt_at IS NULL OR next_attempt_at <= %s)
              AND (lease_expires_at IS NULL OR lease_expires_at <= %s)
            ORDER BY CASE status WHEN 'ARCHIVING' THEN 0 ELSE 1 END, created_at, id
            LIMIT 1
            FOR UPDATE SKIP LOCKED
            """,
            (now_text, now_text),
        ).fetchone()
        if task is None:
            if conn.is_postgres:
                task = _pg_oral_submit_candidate(conn, now_text=now_text)
            else:
                task = conn.execute(
                    """
                    SELECT * FROM oral_tasks
                    WHERE status = 'QUEUED'
                      AND (next_attempt_at IS NULL OR next_attempt_at <= %s)
                      AND (lease_expires_at IS NULL OR lease_expires_at <= %s)
                    ORDER BY created_at, id
                    LIMIT 1
                    """,
                    (now_text, now_text),
                ).fetchone()
        if task is not None:
            row = dict(task)
            status = str(row["status"])
            kind = cast(
                OralWorkKind,
                {
                    "QUEUED": "task_submit",
                    "RUNNING": "task_poll",
                    "ARCHIVING": "task_archive",
                }[status],
            )
            assignments = (
                "status = 'SUBMITTING', submission_state = 'SUBMITTING', "
                f"queue_slot_acquired = {1 if conn.is_postgres else 0}"
                if status == "QUEUED"
                else "status = status"
            )
            task_expires = expires
            if (
                kind == "task_archive"
                and _archive_normalize_timeout(row.get("duration_sec")) > FFMPEG_TIMEOUT_SECONDS
            ):
                archive_lease_seconds = max(lease_seconds, _ORAL_LONG_ARCHIVE_LEASE_SECONDS)
                task_expires = _iso(now + timedelta(seconds=archive_lease_seconds))
            lease_token = uuid4().hex
            attempt_count = _claim_row(
                conn,
                table="oral_tasks",
                record_id=str(row["id"]),
                lease_token=lease_token,
                current_state_sql="status = %s",
                current_state_params=(status,),
                assignments=assignments,
                lease_expires_at=task_expires,
            )
            if attempt_count is not None:
                if status == "QUEUED" and conn.is_postgres:
                    slot = conn.execute(
                        """
                        UPDATE user_queue_cursors
                        SET running_tasks_count = running_tasks_count + 1,
                            last_dispatched_at = now()
                        WHERE user_id = %s AND running_tasks_count = 0
                        """,
                        (str(row["owner_user_id"]),),
                    )
                    if slot.rowcount != 1:
                        raise RuntimeError("oral user queue slot was lost")
                row["status"] = "SUBMITTING" if status == "QUEUED" else status
                row["attempt_count"] = attempt_count
                row["lease_owner"] = lease_token
                return OralWorkLease(
                    kind=kind,
                    record_id=str(row["id"]),
                    worker_id=worker_id,
                    lease_token=lease_token,
                    attempt_count=attempt_count,
                    row=row,
                )

        for table, prefix in (("oral_avatars", "avatar"), ("oral_voices", "voice")):
            candidate = conn.execute(
                f"""
                SELECT * FROM {table}
                WHERE (
                    submission_state = 'LOCAL_PENDING'
                    OR (submission_state = 'SUBMITTED' AND status = 'RUNNING')
                )
                  AND (next_attempt_at IS NULL OR next_attempt_at <= %s)
                  AND (lease_expires_at IS NULL OR lease_expires_at <= %s)
                ORDER BY CASE submission_state WHEN 'SUBMITTED' THEN 0 ELSE 1 END,
                         created_at, id
                LIMIT 1
                FOR UPDATE SKIP LOCKED
                """,  # noqa: S608 - fixed table names
                (now_text, now_text),
            ).fetchone()
            if candidate is None:
                continue
            row = dict(candidate)
            submitting = str(row["submission_state"]) == "LOCAL_PENDING"
            kind = cast(OralWorkKind, f"{prefix}_{'submit' if submitting else 'poll'}")
            lease_token = uuid4().hex
            attempt_count = _claim_row(
                conn,
                table=table,
                record_id=str(row["id"]),
                lease_token=lease_token,
                current_state_sql="submission_state = %s AND status = %s",
                current_state_params=(
                    str(row["submission_state"]),
                    str(row["status"]),
                ),
                assignments=(
                    "submission_state = 'SUBMITTING'"
                    if submitting
                    else "submission_state = submission_state"
                ),
                lease_expires_at=expires,
            )
            if attempt_count is not None:
                row["attempt_count"] = attempt_count
                row["lease_owner"] = lease_token
                return OralWorkLease(
                    kind=kind,
                    record_id=str(row["id"]),
                    worker_id=worker_id,
                    lease_token=lease_token,
                    attempt_count=attempt_count,
                    row=row,
                )
    return None


def _commit_worker_boundary(conn: BusinessConnection) -> None:
    """End the quarantine transaction before the claim critical section.

    - SQLite: wrapper commit() is the real boundary.
    - PostgreSQL, bare worker-owned connection (standalone runtimes/tests):
      the implicit transaction must be committed here, or the capacity row
      lock serializes every concurrent claim behind this one.
    - PostgreSQL, pooled ``pg_transaction()`` block: an explicit commit is
      forbidden; the caller owns the boundary, so skip and let the block end
      release the lock.
    """
    if not conn.is_postgres:
        conn.commit()
        return
    raw = conn.raw
    if not isinstance(raw, psycopg.Connection):
        return
    if raw.info.transaction_status.name != "INTRANS":
        return
    try:
        raw.commit()
    except psycopg.ProgrammingError:
        # Raised by psycopg when a Transaction context owns the connection.
        pass


def _object_bytes(storage: StorageAdapter, uri: str) -> bytes:
    return storage.get_object(storage_key_from_uri(uri))


# 厂商拉取素材的签名 URL 有效期。飞影拿到 create_* 受理凭证后的实际拉取时刻
# 取决于其队列，签短期 URL 可能让训练任务取不到素材；24h 是保守上限。
# 签名参数（q-signature 等）已入 external_calls 脱敏清单，落日志不含凭据。
ORAL_AVATAR_SOURCE_URL_TTL = timedelta(hours=24)


def _vendor_fetchable_url(storage: StorageAdapter, uri: str) -> str | None:
    """Sign a presigned GET URL the vendor can pull directly, or None.

    分身素材优先走「厂商自行拉取」（create_by_video 的 video_url/image_url）：
    大素材不再消耗服务器出口带宽自上传（2026-10-11：4K 38.6MB 自上传 60s 超时
    事故）。只有当存储能签出公网可达的 https URL 时才可用——本地/内存适配器
    签出的是 local://、cos:// 等非公网 scheme，厂商无法访问，返回 None 让调用
    方回落到自上传路径。
    """
    try:
        intent = storage.create_download_intent(
            storage_key_from_uri(uri),
            expires_in=ORAL_AVATAR_SOURCE_URL_TTL,
            can_read=True,
        )
    except Exception as exc:  # noqa: BLE001 - 签名失败一律回落自上传，不区分后端
        logger.warning(
            "ORAL avatar source presign failed; falling back to upload: %s", type(exc).__name__
        )
        return None
    return intent.url if intent.url.startswith("https://") else None


def _transfer_material_to_vendor(
    vendor: HiflyClient,
    *,
    content: bytes,
    extension: str,
) -> HiflyUploadTarget:
    """Request a fresh upload ticket and PUT the material, retrying timeouts.

    Only the idempotent pre-creation steps are retried: a fresh ticket is
    issued per attempt and no vendor task exists until the create_* call, so
    a retry can never duplicate vendor work. Non-timeout errors (vendor
    envelope codes, auth, malformed tickets) propagate immediately — retrying
    those cannot succeed.
    """
    last_timeout: HiflyTimeoutError | None = None
    for attempt in range(1, ORAL_MATERIAL_TRANSFER_ATTEMPTS + 1):
        try:
            target = vendor.create_upload_url(extension)
            vendor.upload_file(target, content)
            return target
        except HiflyTimeoutError as exc:
            last_timeout = exc
            logger.warning(
                "ORAL material transfer timed out (attempt %s/%s, %s bytes)",
                attempt,
                ORAL_MATERIAL_TRANSFER_ATTEMPTS,
                len(content),
            )
            if attempt < ORAL_MATERIAL_TRANSFER_ATTEMPTS:
                time.sleep(ORAL_MATERIAL_TRANSFER_RETRY_DELAY_SECONDS)
    assert last_timeout is not None
    raise last_timeout


def perform_oral_work(
    lease: OralWorkLease,
    *,
    vendor: HiflyClient,
    storage: StorageAdapter,
) -> OralWorkResult:
    """Perform provider/storage I/O with no database transaction."""
    # 口播接口调用归到对应记录：视频任务在管理端生成记录里按 ORAL_VIDEO 查询（P0-9）。
    call_type = (
        "ORAL_VIDEO"
        if lease.kind.startswith("task")
        else "ORAL_AVATAR"
        if lease.kind.startswith("avatar")
        else "ORAL_VOICE"
    )
    with external_call_context(call_type, str(lease.record_id), attempt=lease.attempt_count):
        return _perform_oral_work(lease, vendor=vendor, storage=storage)


def _perform_oral_work(
    lease: OralWorkLease,
    *,
    vendor: HiflyClient,
    storage: StorageAdapter,
) -> OralWorkResult:
    row = lease.row
    try:
        if lease.kind in {"avatar_submit", "voice_submit", "task_submit"}:
            return _perform_submission(lease, vendor=vendor, storage=storage)
        if lease.kind == "avatar_poll":
            avatar_snapshot = vendor.avatar_task(str(row["vendor_task_id"]))
            if avatar_snapshot.status == "DONE" and avatar_snapshot.avatar_id:
                return OralWorkResult("ready", provider_resource_id=avatar_snapshot.avatar_id)
            if avatar_snapshot.status == "FAILED":
                _, reason = parse_provider_error(json.dumps(avatar_snapshot.raw), provider="hifly")
                return OralWorkResult("failed", message=reason or "分身服务返回失败，未附原因")
            return OralWorkResult("waiting")
        if lease.kind == "voice_poll":
            voice_snapshot = vendor.voice_task(str(row["vendor_task_id"]))
            if voice_snapshot.status == "DONE" and voice_snapshot.voice and voice_snapshot.demo_url:
                demo = vendor.download(voice_snapshot.demo_url)
                if not demo:
                    return OralWorkResult("waiting")
                inspect_media_bytes(demo, suffix=".mp3", expected_type="audio")
                stored = storage.put_object(
                    f"materials/oral/voices/{lease.record_id}/attempt-{lease.attempt_count}-"
                    f"{lease.lease_token}/demo.mp3",
                    demo,
                    content_type="audio/mpeg",
                )
                return OralWorkResult(
                    "ready", provider_resource_id=voice_snapshot.voice, stored=stored
                )
            if voice_snapshot.status == "FAILED":
                _, reason = parse_provider_error(json.dumps(voice_snapshot.raw), provider="hifly")
                return OralWorkResult("failed", message=reason or "声音服务返回失败，未附原因")
            return OralWorkResult("waiting")
        if lease.kind == "task_poll":
            video_snapshot = vendor.video_task(str(row["vendor_task_id"]))
            if video_snapshot.status == "DONE" and video_snapshot.video_url:
                return OralWorkResult(
                    "archive",
                    provider_result_url=video_snapshot.video_url,
                    duration_sec=video_snapshot.duration,
                )
            if video_snapshot.status == "FAILED":
                _, reason = parse_provider_error(json.dumps(video_snapshot.raw), provider="hifly")
                return OralWorkResult("failed", message=reason or "生成服务返回失败，未附原因")
            return OralWorkResult("waiting")
        if lease.kind == "task_archive":
            result_url = str(row["provider_result_url"] or "")
            if not result_url:
                return OralWorkResult("failed", message="口播成片地址缺失")
            content = vendor.download(result_url)
            verified = inspect_media_bytes(content, suffix=".mp4", expected_type="video")
            if verified.width is None or verified.height is None:
                return OralWorkResult("failed", message="口播成片尺寸无效")
            normalized = normalize_generated_video(
                content,
                target_width=verified.width,
                target_height=verified.height,
                max_bytes=ORAL_ARCHIVE_MAX_BYTES,
                # Archive validation must not invent a duration limit after
                # the task has already been accepted and reserved.
                max_duration_seconds=float("inf"),
                timeout_seconds=_archive_normalize_timeout(row.get("duration_sec")),
            )
            stored = storage.put_object(
                f"generation-results/oral/{lease.record_id}/attempt-{lease.attempt_count}-"
                f"{lease.lease_token}.mp4",
                normalized.content,
                content_type="video/mp4",
            )
            return OralWorkResult("ready", stored=stored, duration_sec=normalized.duration_seconds)
    except MediaValidationFailed:
        logger.warning("oral media validation failed: kind=%s", lease.kind)
        return OralWorkResult("failed", message=_invalid_media_message(lease.kind))
    except (MediaToolFailed, MediaToolUnavailable):
        logger.warning("oral media validation unavailable: kind=%s", lease.kind)
        return OralWorkResult("failed", message="媒体校验服务暂不可用，请稍后重试")
    except HiflySubmissionUncertain as exc:
        return OralWorkResult("uncertain", message=str(exc)[:500])
    except HiflyError as exc:
        if lease.kind.endswith("submit"):
            return OralWorkResult("failed", message=str(exc)[:500])
        return OralWorkResult("waiting", message=str(exc)[:500])
    except Exception as exc:  # noqa: BLE001 - storage/provider boundary
        logger.warning(
            "oral worker operation failed: kind=%s error=%s",
            lease.kind,
            type(exc).__name__,
        )
        if lease.kind == "task_archive":
            return OralWorkResult("failed", message="口播成片归档失败")
        if lease.kind.endswith("submit"):
            return OralWorkResult("uncertain", message="口播任务提交结果未知")
        return OralWorkResult("waiting")
    raise AssertionError(f"unsupported oral work kind: {lease.kind}")


def _perform_submission(
    lease: OralWorkLease,
    *,
    vendor: HiflyClient,
    storage: StorageAdapter,
) -> OralWorkResult:
    row = lease.row
    if lease.kind == "avatar_submit":
        content = _object_bytes(storage, str(row["source_storage_uri"]))
        image_source = str(row["source_kind"]) == "IMAGE"
        extension = "png" if image_source else "mp4"
        # 本地只校验可解码，时长/编码/分辨率等约束交给厂商（错误码 2014/2015 已在
        # hifly._VENDOR_CODE_MESSAGES 中给出可操作提示）。历史经验（分身素材本地
        # 臆造时长门禁会误杀边缘素材，见 task_archive 的同类注释）表明此处不宜硬校验；
        # 前端已前置展示文档约束 5s~30min / H.264 / 360p~4K。
        inspect_media_bytes(
            content,
            suffix=f".{extension}",
            expected_type="image" if image_source else "video",
        )
        title = str(row["title"])[:20]
        # 首选厂商自行拉取：素材不经服务器出口，4K 大文件不再受自上传带宽约束。
        source_url = _vendor_fetchable_url(storage, str(row["source_storage_uri"]))
        if source_url is not None:
            task_id = (
                vendor.create_avatar_by_image(title=title, image_url=source_url, aigc_flag=True)
                if image_source
                else vendor.create_avatar_by_video(
                    title=title, video_url=source_url, aigc_flag=True
                )
            )
            return OralWorkResult("submitted", provider_task_id=task_id)
        target = _transfer_material_to_vendor(vendor, content=content, extension=extension)
        creator = (
            vendor.create_avatar_by_image
            if str(row["source_kind"]) == "IMAGE"
            else vendor.create_avatar_by_video
        )
        task_id = creator(title=title, file_id=target.file_id, aigc_flag=True)
        return OralWorkResult("submitted", provider_task_id=task_id)
    if lease.kind == "voice_submit":
        content = _object_bytes(storage, str(row["source_storage_uri"]))
        suffix = Path(str(row["source_storage_uri"])).suffix.lower() or ".bin"
        normalized = normalize_audio_to_mp3(
            content,
            suffix=suffix,
            min_duration_seconds=5,
            max_duration_seconds=180,
        )
        target = _transfer_material_to_vendor(vendor, content=normalized, extension="mp3")
        language = str(row.get("language") or DEFAULT_VOICE_LANGUAGE)
        task_id = vendor.create_voice(
            title=str(row["title"])[:20],
            file_id=target.file_id,
            languages=None if language == DEFAULT_VOICE_LANGUAGE else language,
        )
        return OralWorkResult("submitted", provider_task_id=task_id)
    if str(row["mode"]) == "TTS":
        task_id = vendor.create_video_by_tts(
            voice=str(row["vendor_voice_id"]),
            text=str(row["script_text"]),
            avatar=str(row["vendor_avatar_id"]),
            title=oral_vendor_title(str(row["title"]), row.get("vendor_short_ref")),
            aigc_flag=True,
            subtitle=normalize_legacy_subtitle(
                json.loads(str(row["subtitle_json"])) if row["subtitle_json"] else None
            ),
        )
    else:
        content = _object_bytes(storage, str(row["audio_storage_uri"]))
        inspect_media_bytes(content, suffix=".mp3", expected_type="audio")
        target = _transfer_material_to_vendor(vendor, content=content, extension="mp3")
        task_id = vendor.create_video_by_audio(
            avatar=str(row["vendor_avatar_id"]),
            title=oral_vendor_title(str(row["title"]), row.get("vendor_short_ref")),
            file_id=target.file_id,
            aigc_flag=True,
        )
    return OralWorkResult("submitted", provider_task_id=task_id)


def _invalid_media_message(kind: OralWorkKind) -> str:
    if kind == "voice_poll":
        return "声音克隆试听文件无效"
    if kind == "task_archive":
        return "口播成片文件无效"
    if kind == "avatar_submit":
        return "分身素材无法解码，请重新上传"
    if kind == "voice_submit":
        return "声音素材需为 5 至 180 秒的有效音频"
    return "口播音频无法解码，请重新上传"


def prepare_oral_work(conn: BusinessConnection, lease: OralWorkLease) -> OralWorkLease:
    """Load immutable provider/storage inputs before leaving the read transaction."""
    fetched = conn.execute(
        {
            "avatar_submit": """
                    SELECT clone.*, asset.storage_uri AS source_storage_uri
                    FROM oral_avatars AS clone
                    JOIN assets AS asset ON asset.id = clone.source_asset_id
                    WHERE clone.id = %s AND clone.lease_owner = %s
                      AND clone.attempt_count = %s
                """,
            "voice_submit": """
                    SELECT clone.*, asset.storage_uri AS source_storage_uri
                    FROM oral_voices AS clone
                    JOIN assets AS asset ON asset.id = clone.source_asset_id
                    WHERE clone.id = %s AND clone.lease_owner = %s
                      AND clone.attempt_count = %s
                """,
            "task_submit": """
                    SELECT task.*, avatar.vendor_avatar_id, voice.vendor_voice_id,
                           asset.storage_uri AS audio_storage_uri,
                           ref.short_ref AS vendor_short_ref
                    FROM oral_tasks AS task
                    JOIN oral_avatars AS avatar ON avatar.id = task.avatar_id
                    LEFT JOIN oral_voices AS voice ON voice.id = task.voice_id
                    LEFT JOIN assets AS asset ON asset.id = task.audio_asset_id
                    LEFT JOIN task_diagnostic_refs AS ref
                      ON ref.task_type = 'ORAL_VIDEO' AND ref.task_id = task.id
                    WHERE task.id = %s AND task.lease_owner = %s
                      AND task.attempt_count = %s
                      -- T24：分身/声音在任务排队期间被删除时，租约到期会查不到
                      -- 行 → 任务按租约丢失处理进隔离，绝不会拿已删克隆继续付费提交。
                      AND avatar.deleted_at IS NULL
                      AND (voice.id IS NULL OR voice.deleted_at IS NULL)
                """,
            "avatar_poll": (
                "SELECT * FROM oral_avatars WHERE id = %s AND lease_owner = %s "
                "AND attempt_count = %s"
            ),
            "voice_poll": (
                "SELECT * FROM oral_voices WHERE id = %s AND lease_owner = %s "
                "AND attempt_count = %s"
            ),
            "task_poll": (
                "SELECT * FROM oral_tasks WHERE id = %s AND lease_owner = %s AND attempt_count = %s"
            ),
            "task_archive": (
                "SELECT * FROM oral_tasks WHERE id = %s AND lease_owner = %s AND attempt_count = %s"
            ),
        }[lease.kind],
        (lease.record_id, lease.lease_token, lease.attempt_count),
    ).fetchone()
    if fetched is None:
        raise OralLeaseLostError("oral work lease was lost before preparation")
    row = dict(fetched)
    return OralWorkLease(
        kind=lease.kind,
        record_id=lease.record_id,
        worker_id=lease.worker_id,
        lease_token=lease.lease_token,
        attempt_count=lease.attempt_count,
        row=row,
    )


def finalize_oral_work(
    conn: BusinessConnection,
    *,
    lease: OralWorkLease,
    result: OralWorkResult,
) -> None:
    """CAS one worker result and finalize wallet state in the same transaction."""
    table = (
        "oral_avatars"
        if lease.kind.startswith("avatar")
        else "oral_voices"
        if lease.kind.startswith("voice")
        else "oral_tasks"
    )
    now = _now()
    retry_at = _iso(now + timedelta(seconds=15))
    with conn:
        if table == "oral_tasks":
            lock_shared_generation_capacity(conn)
        if lease.kind.endswith("submit"):
            if result.outcome == "submitted":
                if table == "oral_tasks":
                    sql = """
                        UPDATE oral_tasks SET status = 'RUNNING', submission_state = 'SUBMITTED',
                            provider_charge_state = 'CHARGED', vendor_task_id = %s,
                            submitted_at = %s,
                            lease_owner = NULL, lease_expires_at = NULL,
                            next_attempt_at = %s, error_message = NULL,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s AND status = 'SUBMITTING' AND lease_owner = %s
                          AND attempt_count = %s
                    """
                    params: tuple[object, ...] = (
                        result.provider_task_id,
                        _iso(now),
                        retry_at,
                        lease.record_id,
                        lease.lease_token,
                        lease.attempt_count,
                    )
                else:
                    sql = f"""
                        UPDATE {table} SET status = 'RUNNING', submission_state = 'SUBMITTED',
                            vendor_task_id = %s, lease_owner = NULL, lease_expires_at = NULL,
                            next_attempt_at = %s, error_message = NULL,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s AND submission_state = 'SUBMITTING' AND lease_owner = %s
                          AND attempt_count = %s
                    """  # noqa: S608 - fixed table
                    params = (
                        result.provider_task_id,
                        retry_at,
                        lease.record_id,
                        lease.lease_token,
                        lease.attempt_count,
                    )
                cursor = conn.execute(sql, params)
            else:
                uncertain = result.outcome == "uncertain"
                if table == "oral_tasks":
                    status = "SUBMISSION_UNCERTAIN" if uncertain else "FAILED"
                    submission = "SUBMISSION_UNKNOWN" if uncertain else "FAILED"
                    cursor = conn.execute(
                        """
                        UPDATE oral_tasks SET status = %s, submission_state = %s,
                            provider_charge_state = %s,
                            lease_owner = NULL, lease_expires_at = NULL,
                            next_attempt_at = NULL, error_message = %s,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s AND status = 'SUBMITTING' AND lease_owner = %s
                          AND attempt_count = %s
                        """,
                        (
                            status,
                            submission,
                            "UNKNOWN" if uncertain else "NOT_CHARGED",
                            result.message,
                            lease.record_id,
                            lease.lease_token,
                            lease.attempt_count,
                        ),
                    )
                else:
                    submission = "SUBMISSION_UNKNOWN" if uncertain else "FAILED"
                    status = "FAILED"
                    cursor = conn.execute(
                        f"""
                        UPDATE {table} SET status = %s, submission_state = %s,
                            lease_owner = NULL, lease_expires_at = NULL,
                            next_attempt_at = NULL, error_message = %s,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s AND submission_state = 'SUBMITTING' AND lease_owner = %s
                          AND attempt_count = %s
                        """,  # noqa: S608 - fixed table
                        (
                            status,
                            submission,
                            result.message,
                            lease.record_id,
                            lease.lease_token,
                            lease.attempt_count,
                        ),
                    )
                if cursor.rowcount == 1 and table == "oral_tasks":
                    if uncertain:
                        release_oral_queue_slot(conn, oral_task_id=lease.record_id)
                    else:
                        finalize_oral_billing(conn, oral_task_id=lease.record_id)
            if cursor.rowcount != 1:
                raise OralLeaseLostError("oral submission lease was lost")
            if table != "oral_tasks" and result.outcome != "submitted":
                from app.usage_billing import finish_source

                finish_source(
                    conn,
                    lease.record_id,
                    units=0,
                    succeeded=False,
                    service=lease.billing_service,
                    user_id=str(lease.row["owner_user_id"]),
                )
            return

        if lease.kind in {"avatar_poll", "voice_poll"}:
            if result.outcome == "waiting":
                cursor = conn.execute(
                    f"""
                    UPDATE {table} SET lease_owner = NULL, lease_expires_at = NULL,
                        next_attempt_at = %s, updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s AND status = 'RUNNING' AND lease_owner = %s
                      AND attempt_count = %s
                    """,  # noqa: S608
                    (retry_at, lease.record_id, lease.lease_token, lease.attempt_count),
                )
            elif result.outcome == "failed":
                cursor = conn.execute(
                    f"""
                    UPDATE {table} SET status = 'FAILED', submission_state = 'FAILED',
                        lease_owner = NULL, lease_expires_at = NULL, next_attempt_at = NULL,
                        error_message = %s, updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s AND status = 'RUNNING' AND lease_owner = %s
                      AND attempt_count = %s
                    """,  # noqa: S608
                    (
                        result.message,
                        lease.record_id,
                        lease.lease_token,
                        lease.attempt_count,
                    ),
                )
            elif lease.kind == "avatar_poll":
                cursor = conn.execute(
                    """
                    UPDATE oral_avatars SET status = 'READY', vendor_avatar_id = %s,
                        lease_owner = NULL, lease_expires_at = NULL, next_attempt_at = NULL,
                        error_message = NULL, updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s AND status = 'RUNNING' AND lease_owner = %s
                      AND attempt_count = %s
                    """,
                    (
                        result.provider_resource_id,
                        lease.record_id,
                        lease.lease_token,
                        lease.attempt_count,
                    ),
                )
            else:
                if result.stored is None:
                    raise ValueError("voice ready result requires archived demo")
                asset_id = str(uuid4())
                conn.execute(
                    """
                    INSERT INTO assets (
                        id, project_id, kind, storage_uri, sha256, size_bytes,
                        content_type, created_by_user_id
                    ) VALUES (%s, NULL, 'oral_audio', %s, %s, %s, 'audio/mpeg', %s)
                    """,
                    (
                        asset_id,
                        result.stored.uri,
                        result.stored.sha256,
                        result.stored.size,
                        lease.row["owner_user_id"],
                    ),
                )
                cursor = conn.execute(
                    """
                    UPDATE oral_voices SET status = 'READY', vendor_voice_id = %s,
                        demo_asset_id = %s, lease_owner = NULL, lease_expires_at = NULL,
                        next_attempt_at = NULL, error_message = NULL,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s AND status = 'RUNNING' AND lease_owner = %s
                      AND attempt_count = %s
                    """,
                    (
                        result.provider_resource_id,
                        asset_id,
                        lease.record_id,
                        lease.lease_token,
                        lease.attempt_count,
                    ),
                )
            if cursor.rowcount != 1:
                raise OralLeaseLostError("oral clone lease was lost")
            if result.outcome != "waiting":
                from app.usage_billing import finish_source

                finish_source(
                    conn,
                    lease.record_id,
                    units=1,
                    succeeded=result.outcome != "failed",
                    service=lease.billing_service,
                    user_id=str(lease.row["owner_user_id"]),
                )
            return

        poll_timed_out = False
        if lease.kind == "task_poll":
            if result.outcome == "archive":
                cursor = conn.execute(
                    """
                    UPDATE oral_tasks SET status = 'ARCHIVING', provider_result_url = %s,
                        duration_sec = %s, lease_owner = NULL, lease_expires_at = NULL,
                        next_attempt_at = %s, error_message = NULL,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s AND status = 'RUNNING' AND lease_owner = %s
                      AND attempt_count = %s
                    """,
                    (
                        result.provider_result_url,
                        result.duration_sec,
                        _iso(now),
                        lease.record_id,
                        lease.lease_token,
                        lease.attempt_count,
                    ),
                )
            elif result.outcome == "failed":
                cursor = conn.execute(
                    """
                    UPDATE oral_tasks SET status = 'FAILED', lease_owner = NULL,
                        lease_expires_at = NULL, next_attempt_at = NULL, error_message = %s,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s AND status = 'RUNNING' AND lease_owner = %s
                      AND attempt_count = %s
                    """,
                    (
                        result.message,
                        lease.record_id,
                        lease.lease_token,
                        lease.attempt_count,
                    ),
                )
            else:
                # 轮询年龄看播（镜像 generation 的 reschedule_generation_poll）：
                # waiting 不再无限续轮——COALESCE(submitted_at, created_at) 距
                # DB now() 超过 ORAL_MAX_POLL_AGE_SECONDS 的任务转入
                # SUBMISSION_UNCERTAIN（计费预留保持冻结，走人工对账），
                # vendor_task_id 保留，绝不触发付费重试。计龄用 DB 时钟
                # （PG 为唯一时钟，应用时钟不参与授权/资金判定）。
                if conn.is_postgres:
                    cursor = conn.execute(
                        """
                        WITH current_task AS (
                            SELECT id,
                                COALESCE(
                                    submitted_at::timestamptz, created_at::timestamptz
                                ) <= now() - (%s * interval '1 second') AS timed_out
                            FROM oral_tasks
                            WHERE id = %s AND status = 'RUNNING'
                              AND lease_owner = %s AND attempt_count = %s
                            FOR UPDATE
                        )
                        UPDATE oral_tasks AS task
                        SET status = CASE WHEN current_task.timed_out
                                          THEN 'SUBMISSION_UNCERTAIN'
                                          ELSE task.status END,
                            submission_state = CASE WHEN current_task.timed_out
                                                    THEN 'SUBMISSION_UNKNOWN'
                                                    ELSE task.submission_state END,
                            error_message = CASE WHEN current_task.timed_out
                                                 THEN %s
                                                 ELSE task.error_message END,
                            lease_owner = NULL, lease_expires_at = NULL,
                            next_attempt_at = CASE WHEN current_task.timed_out
                                                   THEN NULL
                                                   ELSE %s END,
                            updated_at = CURRENT_TIMESTAMP
                        FROM current_task
                        WHERE task.id = current_task.id
                        RETURNING task.status
                        """,
                        (
                            ORAL_MAX_POLL_AGE_SECONDS,
                            lease.record_id,
                            lease.lease_token,
                            lease.attempt_count,
                            ORAL_POLL_TIMEOUT_MESSAGE,
                            retry_at,
                        ),
                    )
                    poll_row = cursor.fetchone()
                    poll_timed_out = (
                        poll_row is not None and str(poll_row["status"]) == "SUBMISSION_UNCERTAIN"
                    )
                else:
                    cursor = conn.execute(
                        """
                        UPDATE oral_tasks SET lease_owner = NULL, lease_expires_at = NULL,
                            next_attempt_at = %s, error_message = %s,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s AND status = 'RUNNING' AND lease_owner = %s
                          AND attempt_count = %s
                        """,
                        (
                            retry_at,
                            result.message,
                            lease.record_id,
                            lease.lease_token,
                            lease.attempt_count,
                        ),
                    )
            if cursor.rowcount != 1:
                raise OralLeaseLostError("oral poll lease was lost")
            if result.outcome == "failed":
                finalize_oral_billing(conn, oral_task_id=lease.record_id)
            if poll_timed_out:
                # 与提交不确定路径同一槽位语义：释放用户公平队列槽与共享额度，
                # 计费预留保持冻结等人工对账（这里不动 finalize_oral_billing，
                # 它对非终态会直接抛 BillingInvariantError）。
                release_oral_queue_slot(conn, oral_task_id=lease.record_id)
                conn.execute(
                    """
                    INSERT INTO audit_logs (id, actor_user_id, action, entity_type,
                        entity_id, metadata_json)
                    VALUES (%s, NULL, 'oral_task.provider_poll_timeout', 'oral_task',
                        %s, %s)
                    """,
                    (
                        str(uuid4()),
                        lease.record_id,
                        json.dumps(
                            {
                                "max_poll_age_seconds": ORAL_MAX_POLL_AGE_SECONDS,
                                "provider_task_id_present": bool(lease.row.get("vendor_task_id")),
                            },
                            ensure_ascii=False,
                        ),
                    ),
                )
            return

        if result.outcome == "ready" and result.stored is not None:
            asset_id = str(uuid4())
            conn.execute(
                """
                INSERT INTO assets (
                    id, project_id, kind, storage_uri, sha256, size_bytes,
                    content_type, created_by_user_id
                ) VALUES (%s, NULL, 'oral_video', %s, %s, %s, 'video/mp4', %s)
                """,
                (
                    asset_id,
                    result.stored.uri,
                    result.stored.sha256,
                    result.stored.size,
                    lease.row["owner_user_id"],
                ),
            )
            cursor = conn.execute(
                """
                UPDATE oral_tasks SET status = 'SUCCEEDED', result_asset_id = %s, duration_sec = %s,
                    lease_owner = NULL, lease_expires_at = NULL, next_attempt_at = NULL,
                    error_message = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE id = %s AND status = 'ARCHIVING' AND lease_owner = %s
                  AND attempt_count = %s
                """,
                (
                    asset_id,
                    result.duration_sec,
                    lease.record_id,
                    lease.lease_token,
                    lease.attempt_count,
                ),
            )
            if cursor.rowcount == 1:
                from app.usage_billing import complete_source_attempt

                complete_source_attempt(
                    conn,
                    lease.record_id,
                    usage=result.duration_sec,
                    service="oral",
                    user_id=str(lease.row["owner_user_id"]),
                )
                finalize_oral_billing(conn, oral_task_id=lease.record_id)
        else:
            cursor = conn.execute(
                """
                UPDATE oral_tasks SET status = 'ARCHIVE_FAILED', lease_owner = NULL,
                    lease_expires_at = NULL, next_attempt_at = NULL, error_message = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s AND status = 'ARCHIVING' AND lease_owner = %s
                  AND attempt_count = %s
                """,
                (
                    result.message,
                    lease.record_id,
                    lease.lease_token,
                    lease.attempt_count,
                ),
            )
        if cursor.rowcount != 1:
            raise OralLeaseLostError("oral archive lease was lost")
        if result.outcome != "ready":
            release_oral_queue_slot(conn, oral_task_id=lease.record_id)


def discard_uncommitted_oral_asset(
    storage: StorageAdapter,
    *,
    result: OralWorkResult,
    actor_id: str | None,
) -> None:
    """Best-effort cleanup when a fenced finalize loses its database lease."""
    if result.stored is None:
        return
    try:
        content_store.delete_object_outside_content_namespace(
            storage, result.stored.key, actor_id=actor_id
        )
    except Exception:  # noqa: BLE001 - do not hide the original fencing failure
        logger.warning("failed to clean up uncommitted oral worker asset")


def request_oral_archive_retry(
    conn: BusinessConnection,
    *,
    task_id: str,
    owner_user_id: str,
) -> dict[str, Any]:
    with conn:
        if conn.is_postgres:
            runtime = read_runtime_limits(conn)
            if not shared_generation_capacity_available(
                conn,
                max_concurrent_tasks=runtime["max_concurrent_h3_tasks"],
            ):
                raise ValueError("shared generation capacity is full")
            ensure_user_queue_cursor(conn, user_id=owner_user_id)
            cursor_row = conn.execute(
                """
                SELECT running_tasks_count FROM user_queue_cursors
                WHERE user_id = %s
                FOR UPDATE
                """,
                (owner_user_id,),
            ).fetchone()
            active_for_owner = conn.execute(
                """
                SELECT (
                    SELECT COUNT(*) FROM oral_tasks
                    WHERE owner_user_id = %s
                      AND status IN ('SUBMITTING', 'RUNNING', 'ARCHIVING')
                ) + (
                    SELECT COUNT(*) FROM generation_tasks AS task
                    JOIN generation_batches AS batch ON batch.id = task.batch_id
                    WHERE batch.created_by_user_id = %s
                      AND task.status IN ('SUBMITTING', 'RUNNING', 'ARCHIVING')
                )
                """,
                (owner_user_id, owner_user_id),
            ).fetchone()[0]
            if cursor_row is None or int(cursor_row["running_tasks_count"]) != 0:
                raise ValueError("owner queue slot is busy")
            if int(active_for_owner) != 0:
                raise ValueError("owner already has active generation work")
        cursor = conn.execute(
            """
            UPDATE oral_tasks SET status = 'ARCHIVING', next_attempt_at = %s,
                queue_slot_acquired = %s, error_message = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = %s AND owner_user_id = %s AND status = 'ARCHIVE_FAILED'
              AND provider_result_url IS NOT NULL
            """,
            (_iso(_now()), 1 if conn.is_postgres else 0, task_id, owner_user_id),
        )
        if cursor.rowcount != 1:
            raise ValueError("only an archive-failed oral task with a result URL can retry")
        if conn.is_postgres:
            acquired = conn.execute(
                """
                UPDATE user_queue_cursors
                SET running_tasks_count = running_tasks_count + 1,
                    last_dispatched_at = now()
                WHERE user_id = %s AND running_tasks_count = 0
                """,
                (owner_user_id,),
            )
            if acquired.rowcount != 1:
                raise RuntimeError("oral archive retry queue slot was lost")
    row = conn.execute(
        "SELECT * FROM oral_tasks WHERE id = %s AND owner_user_id = %s",
        (task_id, owner_user_id),
    ).fetchone()
    return dict(row)
