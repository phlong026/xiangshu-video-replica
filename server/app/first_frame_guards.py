"""同项目内，首帧出图与改变输入的操作不能交叉受理。"""

from fastapi import HTTPException

from app.db_portable import BusinessConnection


def _lock_project(conn: BusinessConnection, project_id: str) -> None:
    # 不同入口写不同任务表。先串行化同项目的短事务，再读对方已提交的任务，
    # 避免两个窗口同时检查通过。外部调用不持有此锁。
    conn.execute("SELECT id FROM projects WHERE id = %s FOR NO KEY UPDATE", (project_id,))


def require_stable_first_frame_inputs(conn: BusinessConnection, project_id: str) -> None:
    _lock_project(conn, project_id)
    updating = conn.execute(
        """
        SELECT 1 FROM analysis_tasks
        WHERE project_id = %s AND status IN ('PENDING', 'RUNNING')
        UNION ALL
        SELECT 1 FROM source_frame_tasks
        WHERE project_id = %s AND status IN ('PENDING', 'RUNNING')
        LIMIT 1
        """,
        (project_id, project_id),
    ).fetchone()
    if updating is not None:
        raise HTTPException(
            409,
            detail={
                "code": "FIRST_FRAME_INPUTS_UPDATING",
                "message": "分镜或源画面正在更新，请完成后确认源画面，再生成首帧。",
            },
        )


def require_first_frame_idle(conn: BusinessConnection, project_id: str) -> None:
    _lock_project(conn, project_id)
    active = conn.execute(
        """SELECT 1 FROM first_frame_tasks
           WHERE project_id = %s
             AND status IN ('PENDING', 'RUNNING', 'SUBMISSION_UNCERTAIN') LIMIT 1""",
        (project_id,),
    ).fetchone()
    if active is not None:
        raise HTTPException(
            409,
            detail={
                "code": "FIRST_FRAME_IN_PROGRESS",
                "message": "首帧正在生成或等待结果核对，请完成后再重新拆解、取帧或更换源画面。",
            },
        )
