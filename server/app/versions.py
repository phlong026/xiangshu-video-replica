"""项目版本读模型。权限检查仍在各业务入口执行。"""

from __future__ import annotations

import json
from typing import Any, Self, cast

from pydantic import BaseModel, ConfigDict

from app.db_portable import BusinessConnection, BusinessRow

PROMPT_SOURCES = ("analysis", "shot_card", "script")


class VersionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    project_id: str
    asset_id: str | None
    kind: str
    version_number: int
    payload: dict[str, Any]
    created_by_user_id: str | None
    created_at: str

    @classmethod
    def from_row(cls, row: BusinessRow, *, payload: dict[str, Any] | None = None) -> Self:
        return cls(
            id=str(row["id"]),
            project_id=str(row["project_id"]),
            asset_id=None if row["asset_id"] is None else str(row["asset_id"]),
            kind=str(row["kind"]),
            version_number=int(row["version_number"]),
            payload=json.loads(str(row["payload_json"])) if payload is None else payload,
            created_by_user_id=None
            if row["created_by_user_id"] is None
            else str(row["created_by_user_id"]),
            created_at=str(row["created_at"]),
        )


def version_history(
    conn: BusinessConnection, project_id: str, kind: str, *, limit: int
) -> list[BusinessRow]:
    return conn.execute(
        """
        SELECT id, project_id, asset_id, kind, version_number, payload_json, created_by_user_id,
               created_at
        FROM versions
        WHERE project_id = %s AND kind = %s
        ORDER BY version_number DESC LIMIT %s
        """,
        (project_id, kind, limit),
    ).fetchall()


def latest_version(conn: BusinessConnection, project_id: str, kind: str) -> BusinessRow | None:
    rows = version_history(conn, project_id, kind, limit=1)
    return rows[0] if rows else None


def latest_versions(
    conn: BusinessConnection, project_id: str, *kinds: str, ids_only: tuple[str, ...] = ()
) -> dict[str, BusinessRow]:
    """一个语句快照，每种取索引头一条。只比对 ID 时不传输大段分析或提示词。"""
    rows = conn.execute(
        """
        SELECT v.id, v.project_id, v.asset_id, v.kind, v.version_number,
               CASE WHEN v.kind = ANY(%s) THEN NULL ELSE v.payload_json END AS payload_json,
               v.created_by_user_id, v.created_at
        FROM unnest(%s::text[]) AS wanted(kind)
        CROSS JOIN LATERAL (
            SELECT id, project_id, asset_id, kind, version_number, payload_json, created_by_user_id,
                   created_at FROM versions
            WHERE project_id = %s AND kind = wanted.kind
            ORDER BY version_number DESC LIMIT 1
        ) v
        """,
        (list(ids_only), list(kinds), project_id),
    ).fetchall()
    return {row["kind"]: row for row in rows}


def check_sources(
    conn: BusinessConnection, project_id: str | None, sources: dict[str, str]
) -> dict[str, bool | None]:
    """按业务顺序判定显式来源。None 表示版本不存在、类型不符或不属于本项目。"""
    if not sources:
        return {}
    # PostgreSQL 文本不能包含 NUL。不可存储的 ID 视为不存在，避免后项编码失败盖过首项错误。
    ids = [value for value in sources.values() if isinstance(value, str) and "\0" not in value]
    rows = conn.execute(
        """
        SELECT v.id, v.kind, NOT EXISTS (
            SELECT 1 FROM versions newer
            WHERE newer.project_id = v.project_id AND newer.kind = v.kind
                AND newer.version_number > v.version_number
        ) AS is_current
        FROM versions v WHERE v.project_id = %s AND v.id = ANY(%s)
        """,
        (project_id, ids),
    ).fetchall()
    states = {(row["kind"], row["id"]): row["is_current"] for row in rows}
    return {
        kind: states.get((kind, version_id)) if isinstance(version_id, str) else None
        for kind, version_id in sources.items()
    }


def get_version(conn: BusinessConnection, version_id: str) -> BusinessRow:
    row = conn.execute(
        """
        SELECT id, project_id, asset_id, kind, version_number, payload_json, created_by_user_id,
               created_at
        FROM versions
        WHERE id = %s
        """,
        (version_id,),
    ).fetchone()
    if row is None:
        raise LookupError("version not found")
    return cast(BusinessRow, row)


def project_payloads(
    conn: BusinessConnection, project_id: str | None, version_ids: list[str]
) -> dict[str, str]:
    """以授权项目和显式版本号回放已冻结的输入，不替换成最新内容。"""
    if project_id is None or not version_ids:
        return {}
    rows = conn.execute(
        "SELECT id, payload_json FROM versions WHERE project_id = %s AND id = ANY(%s)",
        (project_id, version_ids),
    ).fetchall()
    return {row["id"]: row["payload_json"] for row in rows}
