"""Customer-safe short references; diagnostic payloads stay in the control plane."""

from typing import Literal

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from app.auth import CurrentUser, ReadDatabase, ShortAuthUser
from app.db_portable import BusinessConnection

router = APIRouter(prefix="/api/task-references", tags=["task-references"])
TaskType = Literal[
    "VIDEO",
    "FIRST_FRAME_IMAGE",
    "CHARACTER_SHEET_IMAGE",
    "CHARACTER_VIEW_IMAGE",
    "ANALYSIS",
    "SOURCE_FRAME",
    "ORAL_VIDEO",
    "ORAL_AVATAR",
    "ORAL_VOICE",
    "REPLICA_PIPELINE",
]

SOURCES = {
    "VIDEO": (
        "generation_tasks task JOIN generation_batches batch ON batch.id=task.batch_id",
        "batch.created_by_user_id",
    ),
    "FIRST_FRAME_IMAGE": ("first_frame_tasks task", "task.created_by_user_id"),
    "CHARACTER_SHEET_IMAGE": ("character_sheet_tasks task", "task.created_by_user_id"),
    "CHARACTER_VIEW_IMAGE": ("character_generation_tasks task", "task.created_by"),
    "ANALYSIS": ("analysis_tasks task", "task.created_by_user_id"),
    "SOURCE_FRAME": ("source_frame_tasks task", "task.created_by_user_id"),
    "ORAL_VIDEO": ("oral_tasks task", "task.owner_user_id"),
    "ORAL_AVATAR": ("oral_avatars task", "task.owner_user_id"),
    "ORAL_VOICE": ("oral_voices task", "task.owner_user_id"),
    "REPLICA_PIPELINE": ("replica_pipeline_tasks task", "task.owner_user_id"),
}


class CustomerTaskReference(BaseModel):
    short_ref: str


@router.get("/{task_type}/{task_id}", response_model=CustomerTaskReference)
def customer_task_reference(
    conn: ReadDatabase, actor: ShortAuthUser, response: Response, task_type: TaskType, task_id: str
) -> CustomerTaskReference:
    response.headers["Cache-Control"] = "no-store"
    refs = customer_task_references(conn, actor, task_type, [task_id])
    if task_id not in refs:
        raise HTTPException(404, detail={"code": "TASK_REFERENCE_NOT_FOUND"})
    return CustomerTaskReference(short_ref=refs[task_id])


def customer_task_references(
    conn: BusinessConnection, actor: CurrentUser, task_type: TaskType, task_ids: list[str]
) -> dict[str, str]:
    # 项目可读不代表能看其他创建者的错误编号，单查和批量交付共用任务归属条件。
    source, owner = SOURCES[task_type]
    rows = conn.execute(
        f"""
        SELECT task.id, ref.short_ref FROM {source}
        JOIN task_diagnostic_refs ref ON ref.task_type=%s AND ref.task_id=task.id
        WHERE task.id=ANY(%s) AND (%s OR {owner}=%s)
        """,  # noqa: S608
        (task_type, task_ids, actor.role in {"admin", "auditor"}, actor.id),
    ).fetchall()
    return {str(row[0]): str(row[1]) for row in rows}
