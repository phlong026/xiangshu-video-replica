"""旧平台的业务明细范围。公司管理身份和支持授权不由平台角色替代。"""

from __future__ import annotations

from fastapi import HTTPException

from app.db_portable import BusinessConnection
from app.task_diagnostic_routes import SOURCES


def personal_owner(column: str) -> str:
    """只接收代码中的表别名与列名。离职不会把历史内容转为个人业务。"""
    return f"NOT EXISTS (SELECT FROM tenant_memberships tm WHERE tm.user_id={column})"


# 调用日志按类型和任务号共同归属。不能只凭编号联表，不同任务表允许同号。
_TASKS = {
    **SOURCES,
    "SCRIPT_FROM_AUDIO": ("script_from_audio_tasks task", "task.created_by_user_id"),
    "SCRIPT_REWRITE": ("script_rewrite_tasks task", "task.created_by_user_id"),
    "REPLICA_PROMPT": ("replica_prompt_tasks task", "task.created_by_user_id"),
    "CHARACTER_SHEET_QUALITY": SOURCES["CHARACTER_SHEET_IMAGE"],
}


def personal_task(kind: str, task_id_sql: str) -> str:
    source, owner = _TASKS["SOURCE_FRAME" if kind.startswith("SOURCE_FRAME_") else kind]
    return (
        f"NOT EXISTS (SELECT FROM {source} JOIN tenant_memberships tm "
        f"ON tm.user_id={owner} WHERE task.id={task_id_sql})"
    )


# 只限制客户内容。平台采集、支付核对和技术统计保留原范围。
PERSONAL_CALL = (
    "CASE external_call_logs.task_type "
    + " ".join(
        f"WHEN '{kind}' THEN {personal_task(kind, 'external_call_logs.task_id')}" for kind in _TASKS
    )
    + " ELSE TRUE END"
)


def require_personal_task(conn: BusinessConnection, kind: str, task_id: str) -> None:
    if (
        conn.is_postgres
        and not conn.execute("SELECT " + personal_task(kind, "%s"), (task_id,)).fetchone()[0]
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "GENERATION_RECORD_NOT_FOUND", "message": "没有找到这条生成记录。"},
        )
