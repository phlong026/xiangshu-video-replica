"""Studio workspace real counters (C6/C10a: 平台侧真实统计).

The V1.4 studio shell shows metric cards (今日成片 / 队列 / 待处理) that had
no data source — they rendered fixtures in review mode and "—" in production.
This module exposes one aggregate over the caller's visible generation and oral
tasks. Employees/customers see only their own records, hidden generation batches
stay hidden, and superseded generation outputs never count. Nothing here invents numbers —
published/external platform metrics (播放/互动) remain absent until their
capability lands (C5 发布 / C6 外部数据源).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Field

from app.admin_dates import utc_timestamp_sql
from app.auth import AuthenticatedUser, CurrentUser, Database, ReadDatabase, ShortAuthUser
from app.customer_fence import BusinessDbDep
from app.db_portable import BusinessConnection
from app.permissions import require_not_auditor
from app.studio_search import SearchKind, StudioSearchResponse, search_studio

router = APIRouter(prefix="/api")


@router.get("/studio/search", response_model=StudioSearchResponse)
def read_studio_search(
    conn: ReadDatabase,
    actor: ShortAuthUser,
    q: Annotated[str, Query(min_length=1, max_length=100)],
    kind: SearchKind = "video",
    page: Annotated[int, Query(ge=1, le=1_000_000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 12,
) -> StudioSearchResponse:
    return search_studio(conn, actor=actor, query=q, kind=kind, page=page, page_size=page_size)


_BEIJING_TZ = timezone(timedelta(hours=8))

# CURRENT_TIMESTAMP writes UTC on both dialects; timestamp casts below also
# normalize ISO-8601 values written with ``T`` or an explicit offset.
_CUTOFF_FORMAT = "%Y-%m-%d %H:%M:%S"


def utc_cutoff_for_beijing_day(now: datetime | None = None) -> str:
    """UTC text cutoff for the start of the current Beijing calendar day."""
    moment = now or datetime.now(tz=UTC)
    beijing_midnight = moment.astimezone(_BEIJING_TZ).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return beijing_midnight.astimezone(UTC).strftime(_CUTOFF_FORMAT)


class StudioStatsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    today_completed: int
    running: int
    queued: int
    needs_attention: int
    total_completed: int


def _visible_tasks(actor: CurrentUser) -> tuple[str, tuple[object, ...]]:
    # 生成任务按项目属主或独立批次创建者可见，口播只认任务属主。
    generation_scope = oral_scope = ""
    params: tuple[object, ...] = (actor.id,)
    if actor.role in {"employee", "customer"}:
        generation_scope = """
            AND (project.owner_user_id = %s
                 OR (batch.project_id IS NULL AND batch.created_by_user_id = %s))
        """
        oral_scope = "WHERE task.owner_user_id = %s"
        params += (actor.id, actor.id, actor.id)
    return (
        f"""
        SELECT task.id AS task_id, 'generation' AS task_kind, task.batch_id, batch.project_id,
               COALESCE(project.name, batch.display_name, '') AS title,
               COALESCE(NULLIF(batch.creation_kind, ''), 'replica') AS creation_kind,
               task.updated_at AS completed_at, task.status,
               (task.status IN ('FAILED','SUBMISSION_UNCERTAIN')
                   OR task.archive_status = 'ARCHIVE_FAILED') AS failed
        FROM generation_tasks AS task
        JOIN generation_batches AS batch ON batch.id = task.batch_id
        LEFT JOIN projects AS project ON project.id = batch.project_id
        WHERE task.superseded_by_task_id IS NULL
          AND NOT EXISTS (SELECT 1 FROM customer_batch_visibility AS visibility
                          WHERE visibility.user_id = %s AND visibility.batch_id = task.batch_id)
          {generation_scope}
        UNION ALL
        SELECT task.id, 'oral', NULL, NULL, COALESCE(task.title, ''), 'oral',
               task.updated_at, task.status,
               task.status IN ('FAILED','SUBMISSION_UNCERTAIN','ARCHIVE_FAILED')
        FROM oral_tasks AS task
        {oral_scope}
    """,
        params,
    )


def studio_task_stats(
    conn: BusinessConnection,
    *,
    actor: CurrentUser,
    now: datetime | None = None,
) -> StudioStatsResponse:
    visible, params = _visible_tasks(actor)
    row = conn.execute(
        f"""
        WITH visible AS ({visible})
        SELECT count(*) FILTER (WHERE status = 'SUCCEEDED'
                   AND completed_at::timestamptz >= %s::timestamptz) AS today_completed,
               count(*) FILTER (WHERE status IN ('SUBMITTING','RUNNING','ARCHIVING')) AS running,
               count(*) FILTER (WHERE status = 'QUEUED'
                   OR (task_kind = 'generation' AND status = 'PENDING')) AS queued,
               count(*) FILTER (WHERE failed) AS needs_attention,
               count(*) FILTER (WHERE status = 'SUCCEEDED') AS total_completed
        FROM visible
        """,
        (*params, utc_cutoff_for_beijing_day(now)),
    ).fetchone()
    return StudioStatsResponse.model_validate(dict(row))


@router.get("/studio/stats", response_model=StudioStatsResponse)
def read_studio_stats(conn: ReadDatabase, actor: ShortAuthUser) -> StudioStatsResponse:
    return studio_task_stats(conn, actor=actor)


# ---------------------------------------------------------------------------
# C6 数据看板：窗口内成片聚合（每日桶 / 任务类型分布 / 最近成片）
# ---------------------------------------------------------------------------


class StudioAnalyticsDay(BaseModel):
    model_config = ConfigDict(extra="forbid")

    day: str
    completed: int
    failed: int


class StudioAnalyticsKindCount(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: str
    completed: int


class StudioAnalyticsWorkItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    task_kind: str
    batch_id: str | None
    project_id: str | None
    title: str
    creation_kind: str
    completed_at: str
    # 按秒计费（057+）实际消耗：最新一轮 RESERVE 扣减的秒数；无计费记录为 null。
    cost_credits: int | None


class StudioAnalyticsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    range_days: int
    generated_at: str
    today_completed: int
    range_completed: int
    total_completed: int
    today_generation_batches: int
    range_generation_batches: int
    total_generation_batches: int
    range_generation_outputs: int
    range_oral_outputs: int
    daily: list[StudioAnalyticsDay]
    kind_breakdown: list[StudioAnalyticsKindCount]
    recent_works: list[StudioAnalyticsWorkItem]


_RECENT_WORKS_CAP = 20


def studio_analytics(
    conn: BusinessConnection,
    *,
    actor: CurrentUser,
    days: int = 7,
    now: datetime | None = None,
) -> StudioAnalyticsResponse:
    """窗口内成片产出项聚合，并单列普通生成批次去重计数。

    普通生成和口播都以任务 ``updated_at`` 作为终态时刻，按北京日界分桶；
    普通生成的 ``batch_id`` 另行去重，避免把一个批次的多个成片混成批次数。
    播放/互动等外部平台数据不在其中——不伪造。
    """
    days = max(1, min(int(days), 90))
    moment = now or datetime.now(tz=UTC)
    start_day = moment.astimezone(_BEIJING_TZ).date() - timedelta(days=days - 1)
    range_start = datetime.combine(start_day, datetime.min.time(), tzinfo=_BEIJING_TZ)
    visible, params = _visible_tasks(actor)
    # 旧窗口和今日总数沿用 PG 的原始比较，分桶与排序按 UTC 解释无偏移文本。
    finished_at = utc_timestamp_sql("time_text")
    # 只对最近成片查账本。两类任务允许同号，且同一任务只认最后一轮预留。
    row = conn.execute(
        f"""
        WITH visible AS ({visible}),
        normalized AS (
            SELECT *, btrim(completed_at, E' \\t\\n\\r\\f' || chr(11)) AS time_text
            FROM visible WHERE completed_at::timestamptz >= %s::timestamptz
        ), windowed AS (
            SELECT *, {finished_at} AS finished_at,
                   ({finished_at} AT TIME ZONE INTERVAL '+08:00')::date AS day
            FROM normalized
        ), recent AS (
            SELECT task_id, task_kind, batch_id, project_id, title, creation_kind, completed_at,
                   finished_at
            FROM windowed WHERE status = 'SUCCEEDED'
            ORDER BY finished_at DESC, task_id COLLATE "C", task_kind LIMIT %s
        ), reserves AS (
            SELECT 'generation' AS task_kind, task_id, billing_round, -available_delta AS cost
            FROM wallet_transactions WHERE type = 'RESERVE' AND task_id IS NOT NULL
            UNION ALL
            SELECT 'oral', oral_task_id, billing_round, -available_delta
            FROM wallet_transactions WHERE type = 'RESERVE' AND oral_task_id IS NOT NULL
        ), works AS (
            SELECT DISTINCT ON (task_kind, task_id) recent.*, reserves.cost AS cost_credits
            FROM recent LEFT JOIN reserves USING (task_kind, task_id)
            ORDER BY task_kind, task_id, reserves.billing_round DESC
        ), daily AS (
            SELECT day, count(*) FILTER (WHERE status = 'SUCCEEDED') AS completed,
                   count(*) FILTER (WHERE failed) AS failed
            FROM windowed GROUP BY day
        ), kinds AS (
            SELECT creation_kind AS kind, count(*) AS completed
            FROM windowed WHERE status = 'SUCCEEDED' GROUP BY creation_kind
        ), totals AS (
            SELECT count(*) FILTER (WHERE status = 'SUCCEEDED'
                   AND completed_at::timestamptz >= %s::timestamptz) AS today_completed,
                   count(*) FILTER (WHERE status = 'SUCCEEDED') AS total_completed,
                   count(DISTINCT batch_id) FILTER (WHERE status = 'SUCCEEDED') AS total_batches
            FROM visible
        )
        SELECT totals.*,
               count(DISTINCT batch_id) FILTER (WHERE day = %s) AS today_batches,
               count(DISTINCT batch_id) AS range_batches,
               count(*) FILTER (WHERE task_kind = 'generation') AS generation_outputs,
               count(*) FILTER (WHERE task_kind = 'oral') AS oral_outputs,
               (SELECT jsonb_agg(daily) FROM daily) AS daily,
               (SELECT jsonb_agg(kinds ORDER BY completed DESC, kind COLLATE "C")
                   FROM kinds) AS kinds,
               (SELECT jsonb_agg(to_jsonb(works) - 'finished_at'
                       ORDER BY finished_at DESC, task_id COLLATE "C", task_kind)
                   FROM works) AS works
        FROM totals LEFT JOIN windowed ON status = 'SUCCEEDED'
        GROUP BY totals.today_completed, totals.total_completed, totals.total_batches
        """,
        (
            *params,
            range_start.astimezone(UTC).strftime(_CUTOFF_FORMAT),
            _RECENT_WORKS_CAP,
            utc_cutoff_for_beijing_day(moment),
            moment.astimezone(_BEIJING_TZ).date(),
        ),
    ).fetchone()
    daily = {item["day"]: StudioAnalyticsDay(**item) for item in row["daily"] or []}
    days_in_range = [(start_day + timedelta(days=i)).isoformat() for i in range(days)]
    return StudioAnalyticsResponse(
        range_days=days,
        generated_at=moment.isoformat(),
        today_completed=row["today_completed"],
        range_completed=row["generation_outputs"] + row["oral_outputs"],
        total_completed=row["total_completed"],
        today_generation_batches=row["today_batches"],
        range_generation_batches=row["range_batches"],
        total_generation_batches=row["total_batches"],
        range_generation_outputs=row["generation_outputs"],
        range_oral_outputs=row["oral_outputs"],
        daily=[
            daily.get(day) or StudioAnalyticsDay(day=day, completed=0, failed=0)
            for day in days_in_range
        ],
        kind_breakdown=[StudioAnalyticsKindCount(**item) for item in row["kinds"] or []],
        recent_works=[StudioAnalyticsWorkItem(**item) for item in row["works"] or []],
    )


@router.get("/studio/analytics", response_model=StudioAnalyticsResponse)
def read_studio_analytics(
    conn: ReadDatabase,
    actor: ShortAuthUser,
    days: int = 7,
) -> StudioAnalyticsResponse:
    return studio_analytics(conn, actor=actor, days=days)


# ---------------------------------------------------------------------------
# C10b 通知偏好：按用户一行 JSON 偏好（迁移 076）
#
# 最初只有 enabled；消息中心上线后扩展为「四类开关 + 扣费粒度 + 余额阈值」。
# JSON 只存显式提交的键（exclude_unset），老客户端 PUT {"enabled": false}
# 不会把用户已有的 muted / billing_style 冲回默认值。
# ---------------------------------------------------------------------------

MessageCategory = Literal["task", "billing", "announcement", "security"]
MESSAGE_CATEGORIES: tuple[str, ...] = ("task", "billing", "announcement", "security")
BillingStyle = Literal["per_item", "daily", "off"]
BILLING_STYLES: tuple[str, ...] = ("per_item", "daily", "off")


class StudioNotificationPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    muted: list[MessageCategory] = Field(default_factory=list)
    billing_style: BillingStyle = "per_item"
    balance_threshold: int = Field(default=50, ge=0, le=1_000_000)


@dataclass(frozen=True)
class NotificationPreferenceState:
    """生效偏好 + 已读水位 + 逐条已读回执。

    - ``watermarks``：分类级「全部已读」水位（read_before 兼容旧的单值形态）；
    - ``receipts``：message_key → 已读时间，与水位同存一行 JSON——消息中心
      不新增表，避免把逐条回执做成又一张需要冻结 schema 的业务表。
    """

    preferences: StudioNotificationPreferences
    watermarks: dict[str, str]
    receipts: dict[str, str]


_EPOCH_WATERMARK = "1970-01-01T00:00:00+00:00"


def load_notification_preferences(
    conn: BusinessConnection,
    user_id: str,
) -> NotificationPreferenceState:
    row = conn.execute(
        "SELECT prefs_json FROM studio_notification_preferences WHERE user_id = %s",
        (user_id,),
    ).fetchone()
    defaults = StudioNotificationPreferences()
    empty = NotificationPreferenceState(preferences=defaults, watermarks={}, receipts={})
    if row is None:
        return empty
    try:
        payload = json.loads(str(row["prefs_json"]))
    except json.JSONDecodeError:
        return empty
    if not isinstance(payload, dict):
        return empty

    muted: list[MessageCategory] = []
    raw_muted = payload.get("muted")
    if isinstance(raw_muted, list):
        for value in raw_muted:
            if isinstance(value, str) and value in MESSAGE_CATEGORIES and value not in muted:
                muted.append(cast(MessageCategory, value))
    billing_style = payload.get("billing_style")
    if billing_style not in BILLING_STYLES:
        billing_style = defaults.billing_style
    threshold = payload.get("balance_threshold")
    if not isinstance(threshold, int) or isinstance(threshold, bool):
        threshold = defaults.balance_threshold
    threshold = max(0, min(1_000_000, threshold))
    try:
        preferences = StudioNotificationPreferences(
            enabled=bool(payload.get("enabled", True)),
            muted=muted,
            billing_style=billing_style,
            balance_threshold=threshold,
        )
    except ValueError:
        preferences = defaults

    receipts: dict[str, str] = {}
    raw_receipts = payload.get("receipts")
    if isinstance(raw_receipts, dict):
        for key, value in raw_receipts.items():
            if isinstance(key, str) and key and isinstance(value, str) and value:
                receipts[key] = value

    watermarks: dict[str, str] = {}
    raw_cutoff = payload.get("read_before")
    if isinstance(raw_cutoff, str) and raw_cutoff:
        # 旧形态：一条全局水位。新形态：按分类各一条。
        watermarks["all"] = raw_cutoff
    elif isinstance(raw_cutoff, dict):
        for key in ("all", *MESSAGE_CATEGORIES):
            value = raw_cutoff.get(key)
            if isinstance(value, str) and value:
                watermarks[key] = value
    return NotificationPreferenceState(
        preferences=preferences, watermarks=watermarks, receipts=receipts
    )


@router.get(
    "/studio/notification-preferences",
    response_model=StudioNotificationPreferences,
)
def read_studio_notification_preferences(
    conn: ReadDatabase,
    actor: ShortAuthUser,
) -> StudioNotificationPreferences:
    return load_notification_preferences(conn, actor.id).preferences


@router.put(
    "/studio/notification-preferences",
    response_model=StudioNotificationPreferences,
)
def update_studio_notification_preferences(
    conn: Database,
    actor: AuthenticatedUser,
    payload: StudioNotificationPreferences,
) -> StudioNotificationPreferences:
    conn.execute(
        """
        INSERT INTO studio_notification_preferences (user_id, prefs_json)
        VALUES (%s, %s)
        ON CONFLICT (user_id) DO UPDATE
        SET prefs_json = (studio_notification_preferences.prefs_json::jsonb
            || excluded.prefs_json::jsonb)::text, updated_at = CURRENT_TIMESTAMP
        """,
        (actor.id, payload.model_dump_json(exclude_unset=True)),
    )
    conn.commit()
    return load_notification_preferences(conn, actor.id).preferences


class StudioNotificationItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    task_id: str
    task_kind: str
    title: str
    status: str
    occurred_at: str
    unread: bool


class StudioNotificationsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[StudioNotificationItem]
    unread_count: int
    enabled: bool


def studio_notifications(
    conn: BusinessConnection,
    *,
    actor: CurrentUser,
) -> StudioNotificationsResponse:
    state = load_notification_preferences(conn, actor.id)
    if not state.preferences.enabled:
        return StudioNotificationsResponse(items=[], unread_count=0, enabled=False)
    # 旧接口只有一条全局水位：新形态按分类写时取 all（没有则取最早）。
    read_before = state.watermarks.get("all", _EPOCH_WATERMARK)
    # Events derive from durable task states; no polling request writes fake events.
    # Archive changes get a new event time, while hidden/superseded results stay absent.
    rows = conn.execute(
        """
        WITH events AS (
          SELECT 'generation:' || task.id AS id, batch.id AS task_id,
            'generation_batch' AS task_kind,
            COALESCE(NULLIF(batch.display_name, ''), project.name, '视频生成') AS title,
            CASE WHEN task.archive_status = 'ARCHIVE_FAILED' THEN 'ARCHIVE_FAILED'
              ELSE task.status END AS status, task.updated_at::timestamptz AS occurred_at
          FROM generation_tasks AS task
          JOIN generation_batches AS batch ON batch.id = task.batch_id
          LEFT JOIN projects AS project ON project.id = batch.project_id
          WHERE (project.owner_user_id = %s OR
              (batch.project_id IS NULL AND batch.created_by_user_id = %s))
            AND task.superseded_by_task_id IS NULL
            AND task.status IN ('SUCCEEDED', 'FAILED', 'SUBMISSION_UNCERTAIN')
            AND NOT EXISTS (SELECT 1 FROM customer_batch_visibility AS visibility
              WHERE visibility.user_id = %s AND visibility.batch_id = batch.id)
          UNION ALL
          SELECT 'oral:' || oral.id, oral.id, 'oral_task', '数字人口播',
            oral.status, oral.updated_at::timestamptz
          FROM oral_tasks AS oral
          WHERE oral.owner_user_id = %s
            AND oral.status IN ('SUCCEEDED', 'FAILED', 'SUBMISSION_UNCERTAIN', 'ARCHIVE_FAILED')
        )
        SELECT *, occurred_at > %s::timestamptz AS unread,
          COUNT(*) FILTER (WHERE occurred_at > %s::timestamptz) OVER () AS unread_count
        FROM events ORDER BY occurred_at DESC, id DESC LIMIT 50
        """,
        (actor.id, actor.id, actor.id, actor.id, read_before, read_before),
    ).fetchall()
    return StudioNotificationsResponse(
        items=[
            StudioNotificationItem(
                id=str(row["id"]),
                task_id=str(row["task_id"]),
                task_kind=str(row["task_kind"]),
                title=str(row["title"]),
                status=str(row["status"]),
                occurred_at=row["occurred_at"].isoformat(),
                unread=bool(row["unread"]),
            )
            for row in rows
        ],
        unread_count=int(rows[0]["unread_count"]) if rows else 0,
        enabled=True,
    )


@router.get("/studio/notifications", response_model=StudioNotificationsResponse)
def read_studio_notifications(
    conn: ReadDatabase, actor: ShortAuthUser
) -> StudioNotificationsResponse:
    return studio_notifications(conn, actor=actor)


class StudioNotificationReadResponse(BaseModel):
    read_before: str


@router.post("/studio/notifications/read", response_model=StudioNotificationReadResponse)
def mark_studio_notifications_read(db: BusinessDbDep) -> StudioNotificationReadResponse:
    with db.write() as (conn, actor):
        require_not_auditor(
            conn,
            actor=actor,
            action="studio.notifications_read",
            entity_type="studio_notification_preferences",
            entity_id=actor.id,
        )
        row = conn.execute("SELECT clock_timestamp() AS cutoff").fetchone()
        cutoff = row["cutoff"].isoformat()
        conn.execute(
            """INSERT INTO studio_notification_preferences (user_id, prefs_json)
            VALUES (%s, %s) ON CONFLICT (user_id) DO UPDATE
            SET prefs_json = (studio_notification_preferences.prefs_json::jsonb
                || excluded.prefs_json::jsonb)::text, updated_at = CURRENT_TIMESTAMP""",
            (actor.id, json.dumps({"read_before": cutoff})),
        )
    return StudioNotificationReadResponse(read_before=cutoff)


# ---------------------------------------------------------------------------
# C2 独立创作：跨项目「我的提示词」只读聚合
# ---------------------------------------------------------------------------


class SavedPromptListItem(BaseModel):
    generation_context: dict[str, Any] | None = None
    model_config = ConfigDict(extra="forbid")

    id: str
    project_id: str
    name: str
    prompt_text: str
    created_at: str


class SavedPromptListPage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[SavedPromptListItem]


@router.get("/studio/saved-prompts", response_model=SavedPromptListPage)
def read_user_saved_prompts(
    conn: ReadDatabase,
    actor: ShortAuthUser,
    limit: int = 50,
) -> SavedPromptListPage:
    """跨项目聚合作者本人的已保存提示词（versions kind='saved_prompt'）。

    独立创作页的「导入提示词」数据源：只读、仅作者本人、按时间倒序。
    存储仍复用项目域的 versions 底座（迁移 061），零新表。
    """
    if limit < 1 or limit > 100:
        limit = 50
    rows = conn.execute(
        """
        SELECT id, project_id, payload_json, created_at
        FROM versions
        WHERE kind = 'saved_prompt' AND author_user_id = %s
        ORDER BY created_at DESC, version_number DESC
        LIMIT %s
        """,
        (actor.id, limit),
    ).fetchall()
    items: list[SavedPromptListItem] = []
    for row in rows:
        try:
            payload = json.loads(str(row["payload_json"]))
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        items.append(
            SavedPromptListItem(
                id=str(row["id"]),
                project_id=str(row["project_id"]),
                name=str(payload.get("name") or "未命名提示词"),
                prompt_text=str(payload.get("prompt_text") or ""),
                generation_context=payload.get("generation_context"),
                created_at=str(row["created_at"]),
            )
        )
    return SavedPromptListPage(items=items)
