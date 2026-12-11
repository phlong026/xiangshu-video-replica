from __future__ import annotations

from typing import cast

from fastapi import HTTPException

from app.db_portable import BusinessConnection, BusinessRow
from app.source_frames import latest_version


def continuation_analysis(
    conn: BusinessConnection, project_id: str, analysis_id: str
) -> BusinessRow:
    row = conn.execute(
        """
        SELECT v.* FROM versions v JOIN analysis_tasks t
          ON t.result_version_id = v.id AND t.project_id = v.project_id AND t.asset_id = v.asset_id
        WHERE v.id = %s AND v.project_id = %s AND v.kind = 'analysis' AND t.status = 'SUCCEEDED'
        LIMIT 1
        """,
        (analysis_id, project_id),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail={"code": "ANALYSIS_NOT_FOUND"})
    return cast(BusinessRow, row)


def continuation_shot_card(
    conn: BusinessConnection, project_id: str, analysis_id: str, shot_card_id: str
) -> BusinessRow:
    analysis = continuation_analysis(conn, project_id, analysis_id)
    shots = latest_version(
        conn,
        project_id,
        "shot_card",
        match={"source_analysis_version_id": analysis_id},
        asset_id=str(analysis["asset_id"]),
    )
    if shots is None or shots["id"] != shot_card_id:
        raise HTTPException(
            status_code=409,
            detail={"code": "SHOT_CARD_STALE", "message": "请先保存已确认拆解版本的分镜。"},
        )
    return shots
