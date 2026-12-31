"""短事务认领。抽帧和提示词中断后由用户重试，改写和转写按服务商回执恢复。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, cast

from app.db_portable import BusinessConnection, BusinessRow


@dataclass(frozen=True)
class TaskLease:
    """一次成功认领的租约凭据（与各域历史 Lease 类字段完全一致）。"""

    id: str
    created_by_user_id: str
    worker_id: str
    attempt: int


def _time_text(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


# SQL 标识符只从这张内部常量表取，调用方与业务数据不进入 SQL 文本。
_Kind = Literal["frame", "prompt", "rewrite", "audio"]
_TABLES = {
    "frame": "source_frame_tasks",
    "prompt": "replica_prompt_tasks",
    "rewrite": "script_rewrite_tasks",
    "audio": "script_from_audio_tasks",
}


def _claim(
    conn: BusinessConnection, kind: _Kind, worker_id: str, lease_minutes: int
) -> BusinessRow | None:
    table = _TABLES[kind]
    now = _time_text(datetime.now(UTC))
    locked_until = _time_text(datetime.now(UTC) + timedelta(minutes=lease_minutes))
    expired = "status = 'RUNNING' AND locked_until IS NOT NULL AND locked_until <= %s"
    if kind in ("audio", "rewrite"):
        # 有转写任务号就可继续查询。送达未明的付费请求不得自动重发。
        safe = "provider_started_at IS NULL"
        if kind == "audio":
            safe += " OR provider_task_id IS NOT NULL"
            code = "SCRIPT_FROM_AUDIO_SUBMISSION_UNCERTAIN"
            message = "语音转写请求可能已经送达服务商，请人工确认后再决定是否重试。"
        else:
            code = "SCRIPT_REWRITE_SUBMISSION_UNCERTAIN"
            message = "AI 改写请求可能已经送达服务商，请人工确认后再决定是否重试。"
        conn.execute(
            f"""UPDATE {table}
                SET status = 'PENDING', locked_by = NULL, locked_until = NULL,
                    error_code = NULL, error_message_redacted = NULL, retryable = 0,
                    updated_at = %s
                WHERE {expired} AND ({safe})""",
            (now, now),
        )
        conn.execute(
            f"""UPDATE {table}
                SET status = 'SUBMISSION_UNCERTAIN', locked_by = NULL, locked_until = NULL,
                    error_code = %s, error_message_redacted = %s, retryable = 0,
                    completed_at = %s, updated_at = %s
                WHERE {expired} AND NOT ({safe})""",
            (code, message, now, now, now),
        )
    else:
        if kind == "frame":
            code = "SOURCE_FRAME_TASK_RECOVERY_REQUIRED"
            message = "取帧任务执行中断，请重新开始。"
        else:
            code = "REPLICA_PROMPT_WORKER_INTERRUPTED"
            message = "长视频拆解任务执行中断，请重新开始。"
        conn.execute(
            f"""UPDATE {table}
                SET status = 'FAILED', locked_by = NULL, locked_until = NULL,
                    error_code = %s, error_message_redacted = %s, retryable = 1,
                    completed_at = %s, updated_at = %s
                WHERE {expired}""",
            (code, message, now, now, now),
        )

    clear_phase = ""
    if kind == "prompt":
        conn.execute(
            """
            UPDATE replica_prompt_tasks
            SET error_code = NULL, error_message_redacted = NULL,
                failure_phase = NULL, retryable = 0
            WHERE status = 'PENDING' AND (error_code IS NOT NULL OR failure_phase IS NOT NULL)
            """
        )
        clear_phase = ", failure_phase = NULL"
    due = ""
    args = [worker_id, locked_until, now, now]
    if kind == "audio":
        due = " AND (next_attempt_at IS NULL OR next_attempt_at <= %s)"
        args.append(now)
    row = conn.execute(
        f"""UPDATE {table}
            SET status = 'RUNNING', attempt = attempt + 1,
                locked_by = %s, locked_until = %s,
                started_at = COALESCE(started_at, %s), updated_at = %s,
                error_code = NULL, error_message_redacted = NULL, retryable = 0{clear_phase}
            WHERE id = (
                SELECT id FROM {table} WHERE status = 'PENDING'{due}
                ORDER BY created_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
            ) AND status = 'PENDING'
            RETURNING *""",
        args,
    ).fetchone()
    return cast(BusinessRow | None, row)


def _lease(row: BusinessRow | None, worker_id: str) -> TaskLease | None:
    if row is None:
        return None
    return TaskLease(str(row["id"]), str(row["created_by_user_id"]), worker_id, int(row["attempt"]))


def claim_source_frame_task(
    conn: BusinessConnection, *, worker_id: str, lease_minutes: int
) -> TaskLease | None:
    return _lease(_claim(conn, "frame", worker_id, lease_minutes), worker_id)


def claim_script_rewrite_task(
    conn: BusinessConnection, *, worker_id: str, lease_minutes: int
) -> TaskLease | None:
    return _lease(_claim(conn, "rewrite", worker_id, lease_minutes), worker_id)


def claim_script_from_audio_task(
    conn: BusinessConnection, *, worker_id: str, lease_minutes: int
) -> BusinessRow | None:
    return _claim(conn, "audio", worker_id, lease_minutes)


def claim_replica_prompt_task(
    conn: BusinessConnection, *, worker_id: str, lease_minutes: int
) -> BusinessRow | None:
    return _claim(conn, "prompt", worker_id, lease_minutes)


# ===========================================================================
# 拆解（analysis）：仅过期回收段移入（RETURNING 供域内 attempt 历史留痕）；
# 认领因与预取 FOR UPDATE/attempt 簿记耦合保留在 analysis_routes 本域。
# ===========================================================================


def recover_analysis_interrupted(conn: BusinessConnection) -> list[BusinessRow]:
    """回收过期 RUNNING 的拆解任务并返回 (id, attempt, request_id) 行。"""
    now = _time_text(datetime.now(UTC))
    return list(
        conn.execute(
            """
            UPDATE analysis_tasks
            SET status = 'FAILED',
                error_code = 'ANALYSIS_WORKER_INTERRUPTED',
                error_message_redacted = '拆解任务执行中断，请重新拆解。',
                retryable = 1,
                locked_by = NULL,
                locked_until = NULL,
                completed_at = %s,
                updated_at = %s
            WHERE status = 'RUNNING' AND locked_until IS NOT NULL AND locked_until <= %s
            RETURNING id, attempt, request_id
            """,
            (now, now, now),
        ).fetchall()
    )
