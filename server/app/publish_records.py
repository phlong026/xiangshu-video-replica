"""Publish records (phase 2): queue a stored video to one platform account.

A record is created ``queued`` with an optional ``scheduled_at``; the publish
worker claims it once ``COALESCE(scheduled_at, created_at)`` has passed, moves
it to ``publishing`` under a fenced lease, delivers through the platform
adapters and finalizes it ``published`` / ``failed`` (or re-queues a transient
failure). Only ``queued`` rows can be cancelled; ``failed`` rows can be
retried. Result-collection columns (``stats`` …) are written by the follow-up
sync task and only exposed read-only here.

Accounts are the encrypted browser-login rows (``publish_browser_accounts``);
the legacy cookie-paste ``publish_accounts`` table is not a delivery source.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.auth import CurrentUser
from app.db_portable import BusinessConnection
from app.materials import require_material
from app.permissions import require_asset_access, require_not_auditor, write_audit
from app.publish import PublishLeaseLostError
from app.publishers.base import PublishResult
from app.tenant_guard import require_company_access

PLATFORMS: tuple[str, ...] = ("douyin", "wechat_channels", "xiaohongshu", "kuaishou")
# 小红书没有协议发布器，本期只能扫码登录；记录表预留 platform 值。
DELIVERABLE_PLATFORMS: frozenset[str] = frozenset({"douyin", "wechat_channels", "kuaishou"})

RecordStatus = Literal[
    "queued", "publishing", "submission_unknown", "published", "failed", "cancelled"
]
STATUSES: tuple[str, ...] = (
    "queued",
    "publishing",
    "submission_unknown",
    "published",
    "failed",
    "cancelled",
)

MAX_TITLE_LENGTH = 300
MAX_DESCRIPTION_LENGTH = 5000
MAX_TAGS = 20
MAX_KUAISHOU_TAGS = 3
MAX_TAG_LENGTH = 40
MAX_LIST_LIMIT = 100
SCHEDULE_MIN_LEAD = timedelta(minutes=2)
SCHEDULE_MAX_LEAD = timedelta(days=30)

PUBLISH_LEASE_SECONDS = 900
MAX_ATTEMPTS = 3
RETRY_DELAY = timedelta(minutes=5)

# T27：客户统计同步的自动消费。租约字段复用为「同步在途 + 失败退避」闸门：
# published 行不会再被发布领取复用，租约在此域内语义独立。
STATS_SYNC_LEASE_SECONDS = 300
STATS_SYNC_MAX_ATTEMPTS = 3
STATS_SYNC_RETRY_DELAY = timedelta(minutes=5)
SUPPORTED_STATS_PLATFORMS: frozenset[str] = frozenset({"douyin"})

# T23：worker 死在平台 I/O 之前（没打提交标记），请求确定没发出去，安全重排。
QUARANTINE_MESSAGE = "发布中断，已重新排队"
# T23：提交已发出（打过标记）但结果未知——平台可能已接收，重投会重复发表。
SUBMISSION_UNKNOWN_MESSAGE = (
    "发布提交已发出但结果未知，为避免重复发表已暂停自动重试，请等待人工核对结果"
)
ACCOUNT_GONE_MESSAGE = "发布账号已解绑或登录态失效，请重新连接后重试"


# ---------------------------------------------------------------------------
# API models
# ---------------------------------------------------------------------------


class PublishRecordCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: str = Field(min_length=1, max_length=64)
    video_material_id: str = Field(min_length=1, max_length=128)
    cover_material_id: str | None = Field(default=None, max_length=128)
    title: str = Field(default="", max_length=MAX_TITLE_LENGTH)
    description: str = Field(default="", max_length=MAX_DESCRIPTION_LENGTH)
    tags: list[str] = Field(default_factory=list, max_length=MAX_TAGS)
    scheduled_at: datetime | None = None
    options: dict[str, Any] = Field(default_factory=dict)
    # 快手为单次即时发布，必须由用户确认该账号与成片。
    publish_confirmed: bool = Field(default=False, strict=True)


class PublishRecordResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    platform: str
    account_id: str | None
    account_username: str | None
    video_asset_id: str
    cover_asset_id: str | None
    title: str
    description: str
    tags: list[str]
    scheduled_at: str | None
    status: str
    delivery_mode: str | None
    platform_item_id: str | None
    platform_short_url: str | None
    platform_status: str | None
    stats: dict[str, Any] | None
    stats_synced_at: str | None
    sync_requested: bool
    error_message: str | None
    published_at: str | None
    attempt_count: int
    # T23：本次外部提交的稳定请求标识；结果未知时用户/运营凭它与平台核对。
    submission_key: str | None
    created_at: str
    updated_at: str


class PublishRecordListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    records: list[PublishRecordResponse]


class PublishSummaryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    published_total: int
    queued_total: int
    failed_total: int
    unknown_total: int
    play_total: int
    like_total: int


class PublishRecordActionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record: PublishRecordResponse


class PublishRecordDeleteResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deleted: bool


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment: datetime = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        text: str = moment.astimezone(UTC).isoformat()
        return text
    return str(value)


def _json_list(value: Any) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return [str(item) for item in value] if isinstance(value, list) else []


def _json_dict(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return dict(value) if isinstance(value, dict) else None


_RECORD_SELECT = """
    SELECT r.*, a.username AS account_username
    FROM publish_records r
    LEFT JOIN publish_browser_accounts a ON a.id = r.account_id
"""


def record_response(row: Any) -> PublishRecordResponse:
    data = dict(row)
    return PublishRecordResponse(
        id=str(data["id"]),
        platform=str(data["platform"]),
        account_id=None if data["account_id"] is None else str(data["account_id"]),
        account_username=(
            None if data.get("account_username") is None else str(data["account_username"])
        ),
        video_asset_id=str(data["video_asset_id"]),
        cover_asset_id=None if data["cover_asset_id"] is None else str(data["cover_asset_id"]),
        title=str(data["title"]),
        description=str(data["description"]),
        tags=_json_list(data["tags"]),
        scheduled_at=_iso(data["scheduled_at"]),
        status=str(data["status"]),
        delivery_mode=None if data["delivery_mode"] is None else str(data["delivery_mode"]),
        platform_item_id=(
            None if data["platform_item_id"] is None else str(data["platform_item_id"])
        ),
        platform_short_url=(
            None if data["platform_short_url"] is None else str(data["platform_short_url"])
        ),
        platform_status=None if data["platform_status"] is None else str(data["platform_status"]),
        stats=_json_dict(data["stats"]),
        stats_synced_at=_iso(data["stats_synced_at"]),
        sync_requested=bool(data["sync_requested"]),
        error_message=None if data["error_message"] is None else str(data["error_message"]),
        published_at=_iso(data["published_at"]),
        attempt_count=int(data["attempt_count"]),
        submission_key=(
            None if data.get("submission_key") is None else str(data["submission_key"])
        ),
        created_at=_iso(data["created_at"]) or "",
        updated_at=_iso(data["updated_at"]) or "",
    )


def _require_owned_record(conn: BusinessConnection, *, actor_id: str, record_id: str) -> Any:
    row = conn.execute(
        _RECORD_SELECT + " WHERE r.id = %s AND r.user_id = %s",
        (record_id, actor_id),
    ).fetchone()
    if row is None:
        raise _error(404, "PUBLISH_RECORD_NOT_FOUND", "发布记录不存在或无权访问。")
    return row


def _normalize_tags(tags: list[str]) -> list[str]:
    cleaned: list[str] = []
    for tag in tags:
        text = tag.strip().lstrip("#").strip()
        if not text:
            continue
        if len(text) > MAX_TAG_LENGTH:
            raise _error(422, "PUBLISH_TAG_TOO_LONG", f"单个标签不能超过 {MAX_TAG_LENGTH} 字。")
        if text not in cleaned:
            cleaned.append(text)
    return cleaned


def _normalize_schedule(scheduled_at: datetime | None, *, now: datetime) -> datetime | None:
    if scheduled_at is None:
        return None
    if scheduled_at.tzinfo is None:
        raise _error(422, "PUBLISH_SCHEDULE_TIMEZONE_REQUIRED", "定时时间必须携带时区。")
    moment = scheduled_at.astimezone(UTC)
    if moment < now + SCHEDULE_MIN_LEAD:
        raise _error(422, "PUBLISH_SCHEDULE_TOO_SOON", "定时发布至少需要提前 2 分钟。")
    if moment > now + SCHEDULE_MAX_LEAD:
        raise _error(422, "PUBLISH_SCHEDULE_TOO_FAR", "定时发布最多只能提前 30 天。")
    return moment


def _resolve_stored_asset(
    conn: BusinessConnection,
    *,
    actor: CurrentUser,
    material_id: str,
    expected_media: Literal["video", "image"],
) -> str:
    item = require_material(conn, actor=actor, material_id=material_id)
    if item.media_type != expected_media:
        label = "视频" if expected_media == "video" else "封面图片"
        raise _error(422, "PUBLISH_MATERIAL_TYPE_MISMATCH", f"所选素材不是{label}。")
    if item.asset_id is None or item.delivery != "stored":
        raise _error(
            422,
            "PUBLISH_MATERIAL_NOT_STORED",
            "该成片尚未保存到素材库，请先保存后再发布。",
        )
    asset = require_asset_access(
        conn, actor=actor, asset_id=item.asset_id, action="publish.record.create"
    )
    if int(asset["size_bytes"] or 0) <= 0 or not str(asset["sha256"] or ""):
        raise _error(409, "ASSET_UPLOAD_NOT_COMPLETE", "素材尚未上传完成。")
    return str(asset["id"])


# ---------------------------------------------------------------------------
# API domain
# ---------------------------------------------------------------------------


def create_record(
    conn: BusinessConnection,
    *,
    actor: CurrentUser,
    request: PublishRecordCreateRequest,
    now: datetime | None = None,
) -> PublishRecordResponse:
    require_not_auditor(
        conn,
        actor=actor,
        action="publish.record.create",
        entity_type="publish_record",
        entity_id="new",
    )
    require_company_access(conn, actor.id, publish=True)
    moment = now or _now()
    account = conn.execute(
        "SELECT id, platform, status, source FROM publish_browser_accounts "
        "WHERE id = %s AND user_id = %s FOR UPDATE",
        (request.account_id, actor.id),
    ).fetchone()
    if account is None:
        raise _error(404, "PUBLISH_ACCOUNT_NOT_FOUND", "发布账号不存在或无权访问。")
    platform = str(account["platform"])
    if platform not in DELIVERABLE_PLATFORMS:
        raise _error(
            422,
            "PUBLISH_PLATFORM_NOT_READY",
            "该平台的自动发布正在开发中，请先前往官方页面发布。",
        )
    if str(account["status"]) != "connected":
        raise _error(409, "PUBLISH_ACCOUNT_INVALID", "发布账号登录态已失效，请重新扫码。")
    title = request.title.strip()
    if platform == "kuaishou":
        if account["source"] != "cloud":
            raise _error(422, "PUBLISH_CLOUD_LOGIN_REQUIRED", "请先在工作台扫码连接快手账号。")
        if not request.publish_confirmed:
            raise _error(422, "PUBLISH_CONFIRMATION_REQUIRED", "请先确认本次快手发布。")
        if request.scheduled_at is not None or request.options:
            raise _error(422, "PUBLISH_IMMEDIATE_ONLY", "快手目前仅支持立即发布。")
        if not title:
            raise _error(422, "PUBLISH_TITLE_REQUIRED", "请填写快手发布标题。")

    video_asset_id = _resolve_stored_asset(
        conn, actor=actor, material_id=request.video_material_id, expected_media="video"
    )
    cover_asset_id = (
        _resolve_stored_asset(
            conn, actor=actor, material_id=request.cover_material_id, expected_media="image"
        )
        if request.cover_material_id
        else None
    )
    scheduled_at = _normalize_schedule(request.scheduled_at, now=moment)
    tags = _normalize_tags(request.tags)
    # 开源快手发布器只使用前三个标签，入口拒绝超限以免静默丢弃客户选择。
    if platform == "kuaishou" and len(tags) > MAX_KUAISHOU_TAGS:
        raise _error(422, "PUBLISH_TAGS_TOO_MANY", f"快手发布最多支持 {MAX_KUAISHOU_TAGS} 个标签。")

    # 解绑会将记录的 account_id 置空。快手先核对这些在途或未知结果，再允许重发同一视频。
    duplicate = conn.execute(
        """
        SELECT status FROM publish_records
        WHERE user_id = %s AND video_asset_id = %s AND (
          (account_id = %s AND status IN ('queued', 'publishing'))
          OR (%s = 'kuaishou' AND platform = 'kuaishou' AND (
            (account_id = %s AND status = 'submission_unknown')
            OR (account_id IS NULL AND status IN ('publishing', 'submission_unknown'))
          ))
        )
        ORDER BY (status = 'submission_unknown') DESC LIMIT 1
        """,
        (actor.id, video_asset_id, request.account_id, platform, request.account_id),
    ).fetchone()
    if duplicate is not None:
        if duplicate["status"] == "submission_unknown":
            raise _error(409, "PUBLISH_SUBMISSION_UNKNOWN", "上次快手发布结果未知，请先核对。")
        raise _error(409, "PUBLISH_RECORD_DUPLICATE", "该视频已在此账号的发布队列中。")

    record_id = str(uuid4())
    conn.execute(
        """
        INSERT INTO publish_records (
            id, user_id, account_id, platform, video_asset_id, cover_asset_id,
            title, description, tags, options, scheduled_at
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s)
        """,
        (
            record_id,
            actor.id,
            request.account_id,
            platform,
            video_asset_id,
            cover_asset_id,
            title,
            request.description.strip(),
            json.dumps(tags, ensure_ascii=False),
            json.dumps(request.options, ensure_ascii=False),
            scheduled_at,
        ),
    )
    row = _require_owned_record(conn, actor_id=actor.id, record_id=record_id)
    conn.commit()
    return record_response(row)


def list_records(
    conn: BusinessConnection,
    *,
    actor_id: str,
    status: str | None = None,
    platform: str | None = None,
    limit: int = 50,
) -> PublishRecordListResponse:
    if status is not None and status not in STATUSES:
        raise _error(422, "PUBLISH_STATUS_UNSUPPORTED", "不支持的发布状态筛选。")
    if platform is not None and platform not in PLATFORMS:
        raise _error(422, "PUBLISH_PLATFORM_UNSUPPORTED", "不支持的发布平台。")
    bounded = max(1, min(int(limit), MAX_LIST_LIMIT))
    clauses = ["r.user_id = %s"]
    params: list[object] = [actor_id]
    if status is not None:
        clauses.append("r.status = %s")
        params.append(status)
    if platform is not None:
        clauses.append("r.platform = %s")
        params.append(platform)
    params.append(bounded)
    rows = conn.execute(
        _RECORD_SELECT
        + " WHERE "
        + " AND ".join(clauses)
        + " ORDER BY r.created_at DESC, r.id LIMIT %s",
        tuple(params),
    ).fetchall()
    return PublishRecordListResponse(records=[record_response(row) for row in rows])


def get_record(conn: BusinessConnection, *, actor_id: str, record_id: str) -> PublishRecordResponse:
    return record_response(_require_owned_record(conn, actor_id=actor_id, record_id=record_id))


def _transition(
    conn: BusinessConnection,
    *,
    actor: CurrentUser,
    record_id: str,
    action: str,
    from_statuses: tuple[str, ...],
    assignments: str,
    params: tuple[object, ...],
    conflict_message: str,
) -> PublishRecordResponse:
    require_not_auditor(
        conn,
        actor=actor,
        action=action,
        entity_type="publish_record",
        entity_id=record_id,
    )
    _require_owned_record(conn, actor_id=actor.id, record_id=record_id)
    placeholders = ", ".join("%s" for _ in from_statuses)
    cursor = conn.execute(
        f"""
        UPDATE publish_records
        SET {assignments}, updated_at = clock_timestamp()
        WHERE id = %s AND user_id = %s AND status IN ({placeholders})
        """,  # noqa: S608 - assignments are fixed internal literals
        (*params, record_id, actor.id, *from_statuses),
    )
    if cursor.rowcount != 1:
        raise _error(409, "PUBLISH_RECORD_STATE_CONFLICT", conflict_message)
    row = _require_owned_record(conn, actor_id=actor.id, record_id=record_id)
    conn.commit()
    return record_response(row)


def cancel_record(
    conn: BusinessConnection, *, actor: CurrentUser, record_id: str
) -> PublishRecordResponse:
    return _transition(
        conn,
        actor=actor,
        record_id=record_id,
        action="publish.record.cancel",
        from_statuses=("queued",),
        assignments="status = 'cancelled', lease_owner = NULL, lease_expires_at = NULL",
        params=(),
        conflict_message="只有排队中的发布可以取消。",
    )


def retry_record(
    conn: BusinessConnection, *, actor: CurrentUser, record_id: str
) -> PublishRecordResponse:
    require_company_access(conn, actor.id, publish=True)
    record = _require_owned_record(conn, actor_id=actor.id, record_id=record_id)
    if record["platform"] == "kuaishou" and record["status"] == "failed":
        require_not_auditor(
            conn,
            actor=actor,
            action="publish.record.retry",
            entity_type="publish_record",
            entity_id=record_id,
        )
        raise _error(409, "PUBLISH_CONFIRMATION_REQUIRED", "请重新确认并新建快手发布。")
    if str(record["status"]) == "failed" and record["account_id"] is not None:
        # 账号登录态失效导致的失败，重新入队只会立刻再失败一次：先让用户重新扫码。
        account = conn.execute(
            "SELECT status FROM publish_browser_accounts WHERE id = %s AND user_id = %s",
            (record["account_id"], actor.id),
        ).fetchone()
        if account is None or str(account["status"]) != "connected":
            raise _error(
                409, "PUBLISH_ACCOUNT_INVALID", "发布账号登录态已失效，请重新扫码后再重试。"
            )
    return _transition(
        conn,
        actor=actor,
        record_id=record_id,
        action="publish.record.retry",
        from_statuses=("failed",),
        # 原定时间还没到的定时发布，重试后仍按原时间发；已过时的才改为立即发布。
        assignments=(
            "status = 'queued', attempt_count = 0, error_message = NULL, "
            "scheduled_at = CASE WHEN scheduled_at > clock_timestamp() "
            "THEN scheduled_at ELSE NULL END, "
            "lease_owner = NULL, lease_expires_at = NULL"
        ),
        params=(),
        conflict_message="只有失败的发布可以重试。",
    )


def request_sync(
    conn: BusinessConnection, *, actor: CurrentUser, record_id: str
) -> PublishRecordResponse:
    # T27：未实现同步的平台明确不可用，而不是置旗后永远无人消费。
    owned = _require_owned_record(conn, actor_id=actor.id, record_id=record_id)
    if str(owned["platform"]) not in SUPPORTED_STATS_PLATFORMS:
        raise _error(
            422,
            "PUBLISH_STATS_PLATFORM_UNSUPPORTED",
            "该平台暂不支持数据同步。",
        )
    return _transition(
        conn,
        actor=actor,
        record_id=record_id,
        action="publish.record.sync",
        from_statuses=("published",),
        assignments=(
            "sync_requested = 1, sync_attempts = 0, lease_owner = NULL, lease_expires_at = NULL"
        ),
        params=(),
        conflict_message="只有已发布的作品可以同步数据。",
    )


def delete_record(conn: BusinessConnection, *, actor: CurrentUser, record_id: str) -> None:
    require_not_auditor(
        conn,
        actor=actor,
        action="publish.record.delete",
        entity_type="publish_record",
        entity_id=record_id,
    )
    _require_owned_record(conn, actor_id=actor.id, record_id=record_id)
    cursor = conn.execute(
        """
        DELETE FROM publish_records
        WHERE id = %s AND user_id = %s AND status IN ('published', 'failed', 'cancelled')
        """,
        (record_id, actor.id),
    )
    if cursor.rowcount != 1:
        raise _error(409, "PUBLISH_RECORD_STATE_CONFLICT", "排队或发布中的记录不能删除，请先取消。")
    conn.commit()


def summary(conn: BusinessConnection, *, actor_id: str) -> PublishSummaryResponse:
    row = conn.execute(
        """
        SELECT
            count(*) FILTER (WHERE status = 'published') AS published_total,
            count(*) FILTER (WHERE status IN ('queued', 'publishing')) AS queued_total,
            count(*) FILTER (WHERE status = 'failed') AS failed_total,
            count(*) FILTER (WHERE status = 'submission_unknown') AS unknown_total,
            COALESCE(sum((stats ->> 'play_count')::bigint)
                     FILTER (WHERE status = 'published'
                             AND jsonb_typeof(stats -> 'play_count') = 'number'), 0)
                AS play_total,
            -- T26：新旧统计键混存一致——like_count 缺失或非数值时回退旧键
            -- likes（第一版同步写入的别名），两类行相加才是真实总数。
            COALESCE(sum((stats ->> 'like_count')::bigint)
                     FILTER (WHERE status = 'published'
                             AND jsonb_typeof(stats -> 'like_count') = 'number'), 0)
                + COALESCE(sum((stats ->> 'likes')::bigint)
                     FILTER (WHERE status = 'published'
                             AND jsonb_typeof(stats -> 'like_count')
                                 IS DISTINCT FROM 'number'
                             AND jsonb_typeof(stats -> 'likes') = 'number'), 0)
                AS like_total
        FROM publish_records WHERE user_id = %s
        """,
        (actor_id,),
    ).fetchone()
    return PublishSummaryResponse(
        published_total=int(row["published_total"]),
        queued_total=int(row["queued_total"]),
        failed_total=int(row["failed_total"]),
        unknown_total=int(row["unknown_total"]),
        play_total=int(row["play_total"]),
        like_total=int(row["like_total"]),
    )


# ---------------------------------------------------------------------------
# Worker claims / finalizers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PublishWork:
    record_id: str
    worker_id: str
    lease_token: str
    attempt_count: int
    row: dict[str, Any]


def _quarantine_expired_publishes(conn: BusinessConnection) -> None:
    """超租约的 publishing 按提交标记分流（T23）。

    打过 submitted_at 标记：平台 I/O 已经发出，结果未知——转 submission_unknown
    终态，只允许人工核对收敛，绝不自动重投（重复发表不可逆）。没打标记时，
    快手以 failed 收口并等待用户重新确认，旧平台保留有预算的安全重排。
    两条 UPDATE 先后执行，由 status 条件避免同一行被处理两次。
    """
    conn.execute(
        """
        UPDATE publish_records
        SET status = 'submission_unknown', lease_owner = NULL, lease_expires_at = NULL,
            error_message = %s || COALESCE('（请求标识 ' || submission_key || '）', ''),
            updated_at = clock_timestamp()
        WHERE status = 'publishing' AND lease_expires_at IS NOT NULL
          AND lease_expires_at <= clock_timestamp()
          AND submitted_at IS NOT NULL
        """,
        (SUBMISSION_UNKNOWN_MESSAGE,),
    )
    conn.execute(
        """
        UPDATE publish_records
        SET status = CASE WHEN platform = 'kuaishou' THEN 'failed' ELSE 'queued' END,
            lease_owner = NULL, lease_expires_at = NULL,
            submitted_at = NULL, submission_key = NULL,
            error_message = CASE WHEN platform = 'kuaishou' THEN %s ELSE %s END,
            updated_at = clock_timestamp()
        WHERE status = 'publishing' AND lease_expires_at IS NOT NULL
          AND lease_expires_at <= clock_timestamp()
          AND submitted_at IS NULL
        """,
        ("快手发布在提交前中断，请重新确认并新建发布。", QUARANTINE_MESSAGE),
    )


def _fail_orphaned_queued(conn: BusinessConnection) -> None:
    """Queued rows whose account vanished or went invalid can never deliver."""
    conn.execute(
        """
        UPDATE publish_records r
        SET status = 'failed', error_message = %s, lease_owner = NULL,
            lease_expires_at = NULL, updated_at = clock_timestamp()
        WHERE r.status = 'queued'
          AND (r.lease_expires_at IS NULL OR r.lease_expires_at <= clock_timestamp())
          AND (
            r.account_id IS NULL
            OR NOT EXISTS (
                SELECT 1 FROM publish_browser_accounts a
                WHERE a.id = r.account_id AND a.user_id = r.user_id AND a.status = 'connected'
            )
          )
        """,
        (ACCOUNT_GONE_MESSAGE,),
    )


_PUBLISH_CANDIDATE_SQL = """
    SELECT r.*, a.storage_state_enc, a.platform_user_id, a.source AS account_source,
           a.username AS account_username, v.storage_uri AS video_uri,
           v.content_type AS video_content_type,
           c.storage_uri AS cover_uri, c.content_type AS cover_content_type
    FROM publish_records r
    JOIN publish_browser_accounts a
      ON a.id = r.account_id AND a.user_id = r.user_id AND a.status = 'connected'
    JOIN assets v ON v.id = r.video_asset_id
    LEFT JOIN assets c ON c.id = r.cover_asset_id
    WHERE r.status = 'queued'
      AND COALESCE(r.scheduled_at, r.created_at) <= clock_timestamp()
      AND (r.lease_expires_at IS NULL OR r.lease_expires_at <= clock_timestamp())
      AND r.attempt_count < %s
      AND NOT EXISTS (
        SELECT 1 FROM publish_records p
        WHERE p.account_id = r.account_id AND p.status = 'publishing'
          AND p.lease_expires_at > clock_timestamp()
      )
    ORDER BY COALESCE(r.scheduled_at, r.created_at), r.id
    LIMIT 1
    FOR UPDATE OF r, a SKIP LOCKED
"""


def _pause_unauthorized(conn: BusinessConnection, record_id: str) -> bool:
    # 领取和实际外发之间可能已到期或撤权，不能只在创建排期时检查。
    invalid = conn.execute(
        """
        UPDATE publish_records r SET status='failed', lease_owner=NULL, lease_expires_at=NULL,
            error_message='授权已变更，请重新确认发布',updated_at=clock_timestamp()
        FROM users u JOIN tenants t ON t.id=coalesce(u.parent_user_id,u.id)
        LEFT JOIN tenant_memberships m ON m.user_id=u.id AND m.tenant_id=t.id
        LEFT JOIN sub_account_permissions p ON p.user_id=u.id
        WHERE r.id=%s AND r.user_id=u.id AND r.status IN ('queued','publishing')
            AND r.submitted_at IS NULL AND
            (u.is_active<>1 OR t.status<>'ACTIVE' OR t.valid_until<=clock_timestamp()
                OR m.user_id IS NULL OR m.revoked_at IS NOT NULL
                OR NOT coalesce(p.allow_publish_accounts,false))
        RETURNING r.id""",
        (record_id,),
    ).fetchone()
    return invalid is not None


def claim_publish_work(
    conn: BusinessConnection,
    *,
    worker_id: str,
    lease_seconds: int = PUBLISH_LEASE_SECONDS,
) -> PublishWork | None:
    with conn:
        _quarantine_expired_publishes(conn)
        _fail_orphaned_queued(conn)
        # 预算耗尽的排队行永远不会再被领取：给运营一个明确的终态而不是静默滞留。
        conn.execute(
            """
            UPDATE publish_records
            SET status = 'failed', lease_owner = NULL, lease_expires_at = NULL,
                error_message = %s, updated_at = clock_timestamp()
            WHERE status = 'queued' AND attempt_count >= %s
              AND (lease_expires_at IS NULL OR lease_expires_at <= clock_timestamp())
            """,
            ("自动重试预算已用完，请人工核对后重试", MAX_ATTEMPTS),
        )
    with conn:
        row = conn.execute(_PUBLISH_CANDIDATE_SQL, (MAX_ATTEMPTS,)).fetchone()
        if row is None:
            return None
        record = dict(row)
        if _pause_unauthorized(conn, str(record["id"])):
            return None
        lease_token = uuid4().hex
        submission_key = uuid4().hex
        claimed = conn.execute(
            """
            UPDATE publish_records
            SET status = 'publishing', lease_owner = %s,
                lease_expires_at = clock_timestamp() + make_interval(secs => %s),
                attempt_count = attempt_count + 1, error_message = NULL,
                submitted_at = NULL, submission_key = %s,
                updated_at = clock_timestamp()
            WHERE id = %s AND status = 'queued'
              AND (lease_expires_at IS NULL OR lease_expires_at <= clock_timestamp())
            RETURNING attempt_count
            """,
            (lease_token, int(lease_seconds), submission_key, str(record["id"])),
        ).fetchone()
        if claimed is None:
            return None
        record["status"] = "publishing"
        record["lease_owner"] = lease_token
        record["attempt_count"] = int(claimed["attempt_count"])
        # 工作行携带本次的稳定请求标识：finalize 的未知文案与对账日志都取自这里。
        record["submission_key"] = submission_key
        return PublishWork(
            record_id=str(record["id"]),
            worker_id=worker_id,
            lease_token=lease_token,
            attempt_count=int(claimed["attempt_count"]),
            row=record,
        )


def mark_record_submitted(conn: BusinessConnection, *, record_id: str, lease_token: str) -> bool:
    """平台 I/O 起跳前打提交标记（T23 的「提交前/提交后」分界）。

    必须在调用任何 adapter 之前、独立短事务内提交：worker 在标记后崩溃时，
    超租约隔离才知道结果未知（转人工核对）而不是安全重排。围栏与 finalize
    同构，租约丢失返回 False，由调用方记日志放弃。
    """
    if _pause_unauthorized(conn, record_id):
        return False
    cursor = conn.execute(
        """
        UPDATE publish_records
        SET submitted_at = clock_timestamp(), updated_at = clock_timestamp()
        WHERE id = %s AND status = 'publishing' AND lease_owner = %s
        """,
        (record_id, lease_token),
    )
    return getattr(cursor, "rowcount", 0) == 1


def mark_kuaishou_record_submitted(conn: BusinessConnection, *, work: PublishWork) -> bool:
    """在实际点击前确认租约和扫码账号仍有效，独立事务提交后才允许点击。"""
    if _pause_unauthorized(conn, work.record_id):
        return False
    cursor = conn.execute(
        """
        UPDATE publish_records r
        SET submitted_at = clock_timestamp(), updated_at = clock_timestamp(),
            lease_expires_at = clock_timestamp() + make_interval(secs => %s)
        WHERE r.id = %s AND r.lease_owner = %s AND r.attempt_count = %s
          AND r.platform = 'kuaishou' AND r.status = 'publishing' AND r.submitted_at IS NULL
          AND r.lease_expires_at > clock_timestamp()
          AND EXISTS (
            SELECT 1 FROM publish_browser_accounts a
            WHERE a.id = r.account_id AND a.user_id = r.user_id AND a.platform = r.platform
              AND a.status = 'connected' AND a.source = 'cloud' AND a.storage_state_enc = %s
          )
        """,
        (
            PUBLISH_LEASE_SECONDS,
            work.record_id,
            work.lease_token,
            work.attempt_count,
            work.row.get("storage_state_enc"),
        ),
    )
    return cursor.rowcount == 1


def renew_publish_lease(
    conn: BusinessConnection,
    *,
    record_id: str,
    lease_token: str,
    lease_seconds: int = PUBLISH_LEASE_SECONDS,
) -> bool:
    """长操作续租（T23）：大文件上传/慢平台响应可能超过首段租约。

    worker 在发起平台 I/O 前把租约拉满一次，避免「还在正常投递却被判超租约」
    误转人工核对。围栏保证只有持租者能续。
    """
    cursor = conn.execute(
        """
        UPDATE publish_records
        SET lease_expires_at = clock_timestamp() + make_interval(secs => %s),
            updated_at = clock_timestamp()
        WHERE id = %s AND status = 'publishing' AND lease_owner = %s
        """,
        (int(lease_seconds), record_id, lease_token),
    )
    return getattr(cursor, "rowcount", 0) == 1


def finalize_publish_work(
    conn: BusinessConnection,
    *,
    work: PublishWork,
    result: PublishResult,
    delivery_mode: Literal["api", "browser"] | None = None,
) -> str:
    """Fenced write-back; returns the resulting record status."""
    fence = "WHERE id = %s AND status = 'publishing' AND lease_owner = %s AND attempt_count = %s"
    fence_params: tuple[object, ...] = (work.record_id, work.lease_token, work.attempt_count)
    with conn:
        if result.status == "published":
            outcome = "published"
            cursor = conn.execute(
                f"""
                UPDATE publish_records
                SET status = 'published', delivery_mode = %s, platform_item_id = %s,
                    platform_short_url = %s, error_message = %s,
                    published_at = clock_timestamp(), lease_owner = NULL,
                    lease_expires_at = NULL, updated_at = clock_timestamp()
                {fence}
                """,  # noqa: S608 - fence is a fixed literal
                (
                    delivery_mode,
                    result.item_id,
                    result.short_url,
                    result.message,
                    *fence_params,
                ),
            )
        elif result.status == "unknown":
            # T23：提交已发出但结果未知——终态，不自动重投、不自动失败；
            # 人工核对（管理端 reconcile）是唯一出口。submitted_at 保留作证据。
            outcome = "submission_unknown"
            guidance = SUBMISSION_UNKNOWN_MESSAGE
            if work.row.get("submission_key"):
                guidance = f"{guidance}（请求标识 {work.row['submission_key']}）"
            cursor = conn.execute(
                f"""
                UPDATE publish_records
                SET status = 'submission_unknown', error_message = %s,
                    lease_owner = NULL, lease_expires_at = NULL,
                    updated_at = clock_timestamp()
                {fence}
                """,  # noqa: S608
                (result.message or guidance, *fence_params),
            )
        elif result.account_invalid:
            outcome = "failed"
            cursor = conn.execute(
                f"""
                UPDATE publish_records
                SET status = 'failed', error_message = %s, lease_owner = NULL,
                    lease_expires_at = NULL, updated_at = clock_timestamp()
                {fence}
                """,  # noqa: S608
                (result.message or "平台拒绝了当前登录态", *fence_params),
            )
            if cursor.rowcount == 1 and work.row.get("account_id"):
                conn.execute(
                    """
                    UPDATE publish_browser_accounts
                    SET status = 'invalid', error_message = %s
                    WHERE id = %s AND user_id = %s
                      AND (platform <> 'kuaishou' OR storage_state_enc = %s)
                    """,
                    (
                        result.message or "平台拒绝了当前登录态，请重新扫码",
                        str(work.row["account_id"]),
                        str(work.row["user_id"]),
                        work.row.get("storage_state_enc"),
                    ),
                )
        elif (
            work.row["platform"] != "kuaishou"
            and work.attempt_count < MAX_ATTEMPTS
            # 在途回执可能跨越停复用或撤权。企业排期发出后只允许人工再次确认。
            and not conn.execute(
                "SELECT 1 FROM tenant_memberships WHERE user_id=%s", (work.row["user_id"],)
            ).fetchone()
        ):
            outcome = "queued"
            cursor = conn.execute(
                f"""
                UPDATE publish_records
                SET status = 'queued', error_message = %s,
                    scheduled_at = clock_timestamp() + make_interval(secs => %s),
                    lease_owner = NULL, lease_expires_at = NULL,
                    updated_at = clock_timestamp()
                {fence}
                """,  # noqa: S608
                (
                    f"{result.message or '发布失败'}（将自动重试）",
                    int(RETRY_DELAY.total_seconds()),
                    *fence_params,
                ),
            )
        else:
            outcome = "failed"
            cursor = conn.execute(
                f"""
                UPDATE publish_records
                SET status = 'failed', error_message = %s, lease_owner = NULL,
                    lease_expires_at = NULL, updated_at = clock_timestamp()
                {fence}
                """,  # noqa: S608
                (result.message or "发布失败", *fence_params),
            )
        if cursor.rowcount != 1:
            raise PublishLeaseLostError("publish lease was lost")
    return outcome


# ---------------------------------------------------------------------------
# T23 submission reconciliation（结果未知的人工核对收敛）
# ---------------------------------------------------------------------------


def claim_stats_sync_work(
    conn: BusinessConnection, *, worker_id: str, lease_seconds: int = STATS_SYNC_LEASE_SECONDS
) -> PublishWork | None:
    """领取一条待同步的已发布记录（T27 自动消费者）。

    只认客户/运营置过 sync_requested 的 douyin 已发布行；租约字段在此域内
    作「在途 + 失败退避」闸门，成功或放弃时清旗。attempt 上限内失败按退避
    重试，超限落明确失败状态并保留错误信息可见。
    """
    with conn:
        row = conn.execute(
            """
            SELECT * FROM publish_records r
            WHERE r.status = 'published' AND r.sync_requested = 1
              AND r.platform = 'douyin'
              AND COALESCE(r.platform_item_id, '') <> ''
              AND (r.lease_expires_at IS NULL OR r.lease_expires_at <= clock_timestamp())
              AND r.sync_attempts < %s
            ORDER BY r.updated_at, r.id
            LIMIT 1
            FOR UPDATE SKIP LOCKED
            """,
            (STATS_SYNC_MAX_ATTEMPTS,),
        ).fetchone()
        if row is None:
            return None
        lease_token = uuid4().hex
        claimed = conn.execute(
            """
            UPDATE publish_records
            SET lease_owner = %s,
                lease_expires_at = clock_timestamp() + make_interval(secs => %s),
                sync_attempts = sync_attempts + 1,
                updated_at = clock_timestamp()
            WHERE id = %s AND status = 'published' AND sync_requested = 1
              AND (lease_expires_at IS NULL OR lease_expires_at <= clock_timestamp())
            RETURNING id
            """,
            (lease_token, int(lease_seconds), str(row["id"])),
        ).fetchone()
        if claimed is None:
            return None
        record = dict(row)
        record["lease_owner"] = lease_token
        return PublishWork(
            record_id=str(record["id"]),
            worker_id=worker_id,
            lease_token=lease_token,
            attempt_count=int(record["attempt_count"]),
            row=record,
        )


def finalize_stats_sync(
    conn: BusinessConnection,
    *,
    record_id: str,
    lease_token: str,
    stats: dict[str, Any] | None,
    error: str | None = None,
) -> str:
    """围栏收口一次统计同步（T27）：成功落统计清旗，失败退避或放弃。

    失败时租约改为近未来的退避闸门（claim 只领过期租约），同一轮 worker 不
    会立刻重打上游；同步尝试次数用计费轮次推断（每次刷新冻结一轮），超过
    上限自动放弃并保留最近一次错误，状态对客户可见。
    """
    fence = "WHERE id = %s AND status = 'published' AND sync_requested = 1 AND lease_owner = %s"
    with conn:
        if stats is not None:
            cursor = conn.execute(
                f"""
                UPDATE publish_records
                SET stats = %s::jsonb, stats_synced_at = clock_timestamp(),
                    sync_requested = 0, lease_owner = NULL, lease_expires_at = NULL,
                    updated_at = clock_timestamp()
                {fence}
                """,  # noqa: S608
                (json.dumps(stats, ensure_ascii=False), record_id, lease_token),
            )
            if cursor.rowcount != 1:
                raise PublishLeaseLostError("stats sync lease was lost")
            return "synced"
        attempts = conn.execute(
            "SELECT sync_attempts FROM publish_records WHERE id = %s", (record_id,)
        ).fetchone()[0]
        message = error or "数据同步失败"
        if int(attempts) >= STATS_SYNC_MAX_ATTEMPTS:
            cursor = conn.execute(
                f"""
                UPDATE publish_records
                SET sync_requested = 0,
                    error_message = %s || '（自动同步已停止，可稍后重试）',
                    lease_owner = NULL, lease_expires_at = NULL,
                    updated_at = clock_timestamp()
                {fence}
                """,  # noqa: S608
                (message, record_id, lease_token),
            )
            outcome = "abandoned"
        else:
            cursor = conn.execute(
                f"""
                UPDATE publish_records
                SET error_message = %s, lease_owner = NULL,
                    lease_expires_at = clock_timestamp()
                      + make_interval(secs => %s),
                    updated_at = clock_timestamp()
                {fence}
                """,  # noqa: S608
                (
                    message,
                    int(STATS_SYNC_RETRY_DELAY.total_seconds()),
                    record_id,
                    lease_token,
                ),
            )
            outcome = "retry_scheduled"
        if cursor.rowcount != 1:
            raise PublishLeaseLostError("stats sync lease was lost")
    return outcome


def list_submission_unknown_records(
    conn: BusinessConnection, *, limit: int = 50, offset: int = 0
) -> list[Any]:
    """运营核对队列：结果未知的发布记录，卡得最久的在前。"""
    return conn.execute(
        """
        SELECT r.*, a.username AS account_username
        FROM publish_records r
        LEFT JOIN publish_browser_accounts a ON a.id = r.account_id
        WHERE r.status = 'submission_unknown'
        ORDER BY r.updated_at DESC, r.id
        LIMIT %s OFFSET %s
        """,
        (max(1, min(limit, 200)), max(0, offset)),
    ).fetchall()


def reconcile_submission_unknown(
    conn: BusinessConnection,
    *,
    record_id: str,
    actor: CurrentUser,
    outcome: Literal["published", "failed"],
    platform_item_id: str | None = None,
    note: str | None = None,
) -> PublishRecordResponse:
    """人工核对结果未知的发布记录，收敛到终态；围栏限 submission_unknown。

    「已发表」必须给平台作品 ID 作为证据（对账凭据）；「未发表」把记录放回
    失败态，用户可按既有 failed→retry 路径重新发布（这构成一次全新的外部
    提交意图）。核对只写状态与证据，绝不直接替用户重投。
    """
    require_not_auditor(
        conn,
        actor=actor,
        action="publish.record.reconcile",
        entity_type="publish_record",
        entity_id=record_id,
    )
    clean_item_id = platform_item_id.strip() if platform_item_id else ""
    if outcome == "published" and not clean_item_id:
        raise _error(
            422, "PUBLISH_RECONCILE_ITEM_ID_REQUIRED", "标记为已发表时必须提供平台作品 ID。"
        )
    if outcome == "published":
        assignments = (
            "status = 'published', platform_item_id = %s, published_at = clock_timestamp(), "
            "error_message = %s, lease_owner = NULL, lease_expires_at = NULL, "
            "updated_at = clock_timestamp()"
        )
        params: tuple[object, ...] = (
            clean_item_id,
            note or "人工核对确认已发表",
        )
    else:
        assignments = (
            "status = 'failed', error_message = %s, lease_owner = NULL, "
            "lease_expires_at = NULL, updated_at = clock_timestamp()"
        )
        params = (note or "人工核对确认未发表",)
    cursor = conn.execute(
        f"""
        UPDATE publish_records
        SET {assignments}
        WHERE id = %s AND status = 'submission_unknown'
        RETURNING *
        """,  # noqa: S608 - assignments is a fixed literal per outcome
        (*params, record_id),
    )
    row = cursor.fetchone()
    if row is None:
        current = conn.execute(
            "SELECT status FROM publish_records WHERE id = %s", (record_id,)
        ).fetchone()
        if current is None:
            raise _error(404, "PUBLISH_RECORD_NOT_FOUND", "发布记录不存在。")
        raise _error(
            409,
            "PUBLISH_RECORD_NOT_UNCERTAIN",
            "只有结果未知的发布记录可以人工核对。",
        )
    write_audit(
        conn,
        actor=actor,
        action="publish.record.reconcile",
        entity_type="publish_record",
        entity_id=record_id,
        metadata={
            "outcome": outcome,
            "platform_item_id": platform_item_id,
            "submission_key": (
                None if row["submission_key"] is None else str(row["submission_key"])
            ),
        },
        commit=False,
    )
    return record_response(row)
