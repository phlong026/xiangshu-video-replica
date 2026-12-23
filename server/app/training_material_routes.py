"""平台培训素材库（IA 改版第 5 项）：后台录入外链素材与文件夹，客户只读。

2026-12-23 改版：不再上传/保存文件，素材改为「外部跳转网址」。管理端录入标题、
说明、标签（必填 1-5 个）、所属文件夹、排序权重、上下架与跳转网址；客户侧只读
展示图标文字卡片，点击后在软件端跳转到该网址。云存储上传、预览取链、自动封面
与复制直链整体下线。

多级文件夹（管理端创建，客户只读浏览）：
- 一条素材最多归属一个文件夹（``folder_id`` 可空 = 未分类），文件夹树最多 5 级。
- 删除文件夹不删除素材/子文件夹：它们上移一级（顶层文件夹的内容回到未分类）。
- 客户端列表只返回上架且已填网址的素材；存量未填网址的行对客户隐藏，运营补填
  网址并重新上架后恢复展示。

两组端点、同一批表（「admin 管理 + 客户只读」范式）：

- **管理端** ``/api/control/training-materials``：素材列表/新增/编辑/软删；
  ``/api/control/training-materials/folders`` 文件夹增改删。写操作走四段契约
  （真实管理员会话、Idempotency-Key、confirm、reason），审计 ``training_material.*``。
- **客户侧** ``/api/training-materials``：上架素材分页列表（标签 / 文件夹筛选，
  响应带分页前聚合的标签面与完整文件夹树）；只读。

``external_url`` 只接受 ``http://`` / ``https://`` 完整网址，数据库 CHECK 只做方案
与长度兜底；「上架必须有网址」在 API 与数据库约束双重保证。
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any, cast
from urllib.parse import urlsplit

import psycopg
from fastapi import APIRouter, Request, Response

from app.admin_auth_routes import AdminReader, ContentWriter
from app.admin_customer_routes import _write_with_idempotency
from app.admin_write_contract import (
    AdminWriteContract as AdminWriteRequest,
)
from app.admin_write_contract import (
    http_error as _http,
)
from app.auth import ReadDatabase, ShortAuthUser
from app.db_pg import MissingDatabaseConfigError, pg_transaction
from app.db_portable import BusinessConnection
from app.sql_pagination import page_bounds

router = APIRouter(prefix="/api", tags=["training-materials"])

MAX_TITLE_CHARS = 120
MAX_DESCRIPTION_CHARS = 1000
MAX_TAGS = 5
MAX_TAG_CHARS = 20
MAX_FOLDER_TITLE_CHARS = 60
MAX_FOLDER_DEPTH = 5
MAX_URL_CHARS = 2048
MAX_SORT_ORDER = 2_147_483_647
MIN_SORT_ORDER = -2_147_483_648
UNCATEGORIZED_FOLDER = "__none__"

_UNAVAILABLE_CODE = "TRAINING_MATERIAL_SERVICE_UNAVAILABLE"
_UNAVAILABLE_MESSAGE = "培训素材库需要 PostgreSQL 运行时。"
_TAG_CHARS = re.compile(r"^[\w\u4e00-\u9fa5 \-]+$", re.UNICODE)


def _normalize_tags(raw: list[str] | None) -> list[str]:
    """标签规范化：去除全部空白 → 去空 → 保序去重；数量与单长超限 422。

    去除所有空白（不只折叠）让「AI 即创」与「AI即创」归一为同一标签，
    避免 tag_facet 出现仅空格差异的重复标签。必填：空列表同样拒绝
    （上传必填；编辑传 tags = 修改，不传 = 不动）。
    """
    seen: list[str] = []
    for item in raw or []:
        tag = re.sub(r"\s+", "", str(item)).strip()
        if not tag or tag in seen:
            continue
        if len(tag) > MAX_TAG_CHARS:
            raise _http(
                422,
                "TRAINING_MATERIAL_VALIDATION_FAILED",
                f"单个标签不超过 {MAX_TAG_CHARS} 字。",
            )
        if not _TAG_CHARS.match(tag):
            raise _http(422, "TRAINING_MATERIAL_VALIDATION_FAILED", "标签含不支持的字符。")
        seen.append(tag)
    if not (1 <= len(seen) <= MAX_TAGS):
        raise _http(
            422,
            "TRAINING_MATERIAL_VALIDATION_FAILED",
            f"请填写 1-{MAX_TAGS} 个标签（用于分类筛选）。",
        )
    return seen


def _normalize_sort_order(value: int) -> int:
    if not (MIN_SORT_ORDER <= value <= MAX_SORT_ORDER):
        raise _http(
            422,
            "TRAINING_MATERIAL_VALIDATION_FAILED",
            "排序权重超出可保存的范围。",
        )
    return value


def _normalize_optional_id(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _normalize_external_url(raw: str) -> str:
    """跳转网址只接受 http/https 完整地址；存储原文（去掉首尾空白）。"""
    url = raw.strip()
    if not url:
        raise _http(422, "TRAINING_MATERIAL_URL_INVALID", "请填写跳转网址。")
    if len(url) > MAX_URL_CHARS:
        raise _http(422, "TRAINING_MATERIAL_URL_INVALID", "跳转网址过长。")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise _http(422, "TRAINING_MATERIAL_URL_INVALID", "跳转网址不能包含空白或控制字符。")
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        raise _http(
            422,
            "TRAINING_MATERIAL_URL_INVALID",
            "跳转网址必须是 http:// 或 https:// 开头的完整地址。",
        )
    return url


def _ts(value: object) -> str:
    if value is None:
        return ""
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


# --- 文件夹 -------------------------------------------------------------------


def _folder_lineage(conn: psycopg.Connection, folder_id: str) -> list[str]:
    """从指定文件夹到根的 id 链（含自身）；不存在抛出 404。"""
    lineage: list[str] = []
    current: str | None = folder_id
    while current is not None:
        if current in lineage or len(lineage) >= MAX_FOLDER_DEPTH + 1:
            raise _http(422, "TRAINING_MATERIAL_FOLDER_INVALID", "文件夹层级异常。")
        row = conn.execute(
            "SELECT parent_id FROM training_material_folders WHERE id = %s", (current,)
        ).fetchone()
        if row is None:
            raise _http(404, "TRAINING_MATERIAL_FOLDER_NOT_FOUND", "文件夹不存在。")
        lineage.append(current)
        current = str(row[0]) if row[0] is not None else None
    return lineage


def _folder_subtree_height(conn: psycopg.Connection, folder_id: str) -> int:
    """文件夹自身到最深后代的边数（叶子为 0），用于移动后的层级上限校验。"""
    row = conn.execute(
        "WITH RECURSIVE sub(id, depth) AS ("
        "SELECT id, 0 FROM training_material_folders WHERE id = %s "
        "UNION ALL "
        "SELECT f.id, sub.depth + 1 FROM training_material_folders f "
        "JOIN sub ON f.parent_id = sub.id"
        ") SELECT COALESCE(max(depth), 0) FROM sub",
        (folder_id,),
    ).fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def _require_folder_title(raw: str) -> str:
    title = raw.strip()
    if not (1 <= len(title) <= MAX_FOLDER_TITLE_CHARS):
        raise _http(
            422,
            "TRAINING_MATERIAL_FOLDER_VALIDATION_FAILED",
            f"文件夹名称必填且不超过 {MAX_FOLDER_TITLE_CHARS} 字。",
        )
    if any(ord(ch) < 0x20 for ch in title):
        raise _http(
            422, "TRAINING_MATERIAL_FOLDER_VALIDATION_FAILED", "文件夹名称不能包含控制字符。"
        )
    return title


def _ensure_sibling_title_free(
    conn: psycopg.Connection,
    *,
    parent_id: str | None,
    title: str,
    exclude_id: str | None = None,
) -> None:
    if exclude_id is None:
        row = conn.execute(
            "SELECT 1 FROM training_material_folders WHERE parent_id IS NOT DISTINCT FROM %s "
            "AND lower(title) = lower(%s) LIMIT 1",
            (parent_id, title),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT 1 FROM training_material_folders WHERE parent_id IS NOT DISTINCT FROM %s "
            "AND lower(title) = lower(%s) AND id <> %s LIMIT 1",
            (parent_id, title, exclude_id),
        ).fetchone()
    if row is not None:
        raise _http(
            422,
            "TRAINING_MATERIAL_FOLDER_EXISTS",
            "同一目录下已有同名文件夹。",
        )


def _folder_tree(
    conn: psycopg.Connection | BusinessConnection, *, visible_only: bool
) -> list[dict[str, object]]:
    """扁平文件夹列表（排序权重高→低、同序新→旧），material_count 为子树口径。"""
    rows = cast(
        "list[Any]",
        conn.execute(
            "SELECT id, title, parent_id, sort_order FROM training_material_folders "
            "ORDER BY sort_order DESC, created_at DESC"
        ).fetchall(),
    )
    if visible_only:
        count_rows = conn.execute(
            "SELECT folder_id, count(*) FROM training_materials "
            "WHERE deleted_at IS NULL AND visible = 1 AND external_url IS NOT NULL "
            "AND folder_id IS NOT NULL GROUP BY folder_id"
        ).fetchall()
    else:
        count_rows = conn.execute(
            "SELECT folder_id, count(*) FROM training_materials "
            "WHERE deleted_at IS NULL AND folder_id IS NOT NULL GROUP BY folder_id"
        ).fetchall()
    direct = {str(row[0]): int(row[1]) for row in count_rows}
    parent_of: dict[str, str | None] = {
        str(row["id"]): (str(row["parent_id"]) if row["parent_id"] is not None else None)
        for row in rows
    }
    totals = {folder_id: 0 for folder_id in parent_of}
    for folder_id, count in direct.items():
        current: str | None = folder_id
        seen: set[str] = set()
        while current is not None and current in totals and current not in seen:
            seen.add(current)
            totals[current] += count
            current = parent_of.get(current)
    tree: list[dict[str, object]] = []
    for row in rows:
        folder_id = str(row["id"])
        total = totals.get(folder_id, 0)
        if visible_only and total == 0:
            continue
        tree.append(
            {
                "id": folder_id,
                "title": str(row["title"]),
                "parent_id": str(row["parent_id"] or ""),
                "sort_order": int(row["sort_order"]),
                "material_count": total,
            }
        )
    return tree


# --- 素材行序列化 --------------------------------------------------------------


def _material_row(row: Any) -> dict[str, object]:
    raw_tags = row["tags"]
    tags = [str(tag) for tag in raw_tags] if isinstance(raw_tags, list) else []
    keys = row.keys()
    external_url = row["external_url"] if "external_url" in keys else None
    folder_id = row["folder_id"] if "folder_id" in keys else None
    kind = str(row["kind"] or "") if "kind" in keys else ""
    return {
        "id": str(row["id"]),
        "title": str(row["title"]),
        "description": str(row["description"] or ""),
        "tags": tags,
        "sort_order": int(row["sort_order"]),
        "visible": bool(row["visible"]),
        "external_url": str(external_url or ""),
        "folder_id": str(folder_id or ""),
        "download_count": int(row["download_count"]),
        # 旧版桌面端字段兼容：缺列/新行给安全默认值，避免旧客户端渲染崩溃。
        "kind": kind,
        "kind_label": "",
        "content_type": str(row["content_type"] or "") if "content_type" in keys else "",
        "file_suffix": str(row["file_suffix"] or "") if "file_suffix" in keys else "",
        "size_bytes": int(row["size_bytes"] or 0) if "size_bytes" in keys else 0,
        "has_cover": False,
        "created_by": str(row["created_by"] or "") if "created_by" in keys else "",
        "created_at": _ts(row["created_at"]),
        "updated_at": _ts(row["updated_at"]),
    }


def _visible_filters(tag: str, folder_id: str) -> tuple[str, list[object]]:
    clauses = ["deleted_at IS NULL", "visible = 1", "external_url IS NOT NULL"]
    params: list[object] = []
    # tag 支持逗号分隔多值：jsonb 包含数组即「同时含全部标签」的 AND 语义。
    tag_values = [t.strip() for t in tag.split(",") if t.strip()]
    if tag_values:
        clauses.append("tags @> %s::jsonb")
        params.append(json.dumps(tag_values, ensure_ascii=False))
    folder = folder_id.strip()
    if folder == UNCATEGORIZED_FOLDER:
        clauses.append("folder_id IS NULL")
    elif folder:
        clauses.append("folder_id = %s")
        params.append(folder)
    return " AND ".join(clauses), params


# --- 客户侧 -------------------------------------------------------------------


@router.get("/training-materials")
def list_training_materials(
    conn: ReadDatabase,
    actor: ShortAuthUser,
    tag: str = "",
    folder_id: str = "",
    page: int = 1,
    page_size: int = 24,
) -> dict[str, object]:
    """上架素材（置顶序优先，新→旧次之）。只读，客户无任何写入口。

    ``folder_id`` 为空 = 全部可见素材；``__none__`` = 未分类；其余为指定文件夹
    （只返回直接归属该文件夹的素材）。文件夹树与标签面按全量可见集合聚合。
    """
    del conn, actor  # 鉴权由依赖完成；列表查询只依赖数据库时钟
    if page < 1 or page_size < 1 or page_size > 100:
        raise _http(422, "TRAINING_MATERIAL_VALIDATION_FAILED", "分页参数无效。")
    where, params = _visible_filters(tag, folder_id)
    offset = (page - 1) * page_size
    try:
        with pg_transaction() as pg:
            business = BusinessConnection.postgres(pg)
            rows = business.execute(
                f"""
                SELECT * FROM training_materials
                WHERE {where}
                ORDER BY sort_order DESC, created_at DESC
                LIMIT %s OFFSET %s
                """,
                tuple(params) + (page_size, offset),
            ).fetchall()
            total_row = business.execute(
                f"SELECT count(*) FROM training_materials WHERE {where}", tuple(params)
            ).fetchone()
            facet_rows = business.execute(
                "SELECT DISTINCT jsonb_array_elements_text(tags) AS tag "
                "FROM training_materials WHERE deleted_at IS NULL AND visible = 1 "
                "AND external_url IS NOT NULL ORDER BY tag",
                (),
            ).fetchall()
            folders = _folder_tree(business, visible_only=True)
    except (RuntimeError, MissingDatabaseConfigError) as exc:
        raise _http(503, _UNAVAILABLE_CODE, _UNAVAILABLE_MESSAGE) from exc
    return {
        "items": [_material_row(row) for row in rows],
        "folders": folders,
        "tag_facet": [str(row["tag"]) for row in facet_rows],
        "page": page,
        "page_size": page_size,
        "total": int(total_row[0]) if total_row else 0,
    }


# --- 管理端：文件夹 ------------------------------------------------------------


class TrainingMaterialFolderCreateRequest(AdminWriteRequest):
    title: str = ""
    parent_id: str | None = None
    sort_order: int = 0


class TrainingMaterialFolderUpdateRequest(AdminWriteRequest):
    title: str = ""
    parent_id: str | None = None
    sort_order: int | None = None


@router.post("/control/training-materials/folders", status_code=201)
def create_training_material_folder(
    request: Request,
    response: Response,
    actor: ContentWriter,
    body: TrainingMaterialFolderCreateRequest,
) -> dict[str, object]:
    """新建文件夹；``parent_id`` 为空 = 顶层。"""

    def business(conn: psycopg.Connection, request_id: str) -> dict[str, object]:
        title = _require_folder_title(body.title)
        parent_id = _normalize_optional_id(body.parent_id)
        if parent_id is not None:
            parent_depth = len(_folder_lineage(conn, parent_id))
            if parent_depth + 1 > MAX_FOLDER_DEPTH:
                raise _http(
                    422,
                    "TRAINING_MATERIAL_FOLDER_DEPTH",
                    f"文件夹最多支持 {MAX_FOLDER_DEPTH} 级。",
                )
        _ensure_sibling_title_free(conn, parent_id=parent_id, title=title)
        folder_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO training_material_folders "
            "(id, title, parent_id, sort_order, created_by_user_id) "
            "VALUES (%s, %s, %s, %s, %s)",
            (
                folder_id,
                title,
                parent_id,
                _normalize_sort_order(body.sort_order),
                actor.user_id,
            ),
        )
        conn.execute(
            "INSERT INTO audit_logs (id, actor_user_id, action, entity_type, "
            "entity_id, metadata_json) VALUES (%s,%s,'training_material.folder.create',"
            "'training_material_folder',%s,%s)",
            (
                str(uuid.uuid4()),
                actor.user_id,
                folder_id,
                json.dumps(
                    {
                        "title": title,
                        "parent_id": parent_id or "",
                        "sort_order": body.sort_order,
                        "reason": body.reason.strip(),
                        "request_id": request_id,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            ),
        )
        return {"id": folder_id, "request_id": request_id}

    return _write_with_idempotency(
        request,
        response,
        actor,
        body,
        business,
        success_status=201,
        unavailable_code=_UNAVAILABLE_CODE,
        unavailable_message=_UNAVAILABLE_MESSAGE,
    )


@router.patch("/control/training-materials/folders/{folder_id}")
def update_training_material_folder(
    folder_id: str,
    body: TrainingMaterialFolderUpdateRequest,
    request: Request,
    response: Response,
    actor: ContentWriter,
) -> dict[str, object]:
    """改名、移动（含移到顶层）或调整排序；不能移入自身/子孙，新层级不超过上限。"""

    def business(conn: psycopg.Connection, request_id: str) -> dict[str, object]:
        row: Any = conn.execute(
            "SELECT id, title, parent_id FROM training_material_folders WHERE id = %s FOR UPDATE",
            (folder_id,),
        ).fetchone()
        if row is None:
            raise _http(404, "TRAINING_MATERIAL_FOLDER_NOT_FOUND", "文件夹不存在。")
        current_parent = str(row[2]) if row[2] is not None else None
        new_title = str(row[1])
        new_parent = current_parent
        sets: list[str] = []
        params: list[object] = []
        if body.title.strip():
            title = _require_folder_title(body.title)
            sets.append("title = %s")
            params.append(title)
            new_title = title
        if "parent_id" in body.model_fields_set:
            parent_id = _normalize_optional_id(body.parent_id)
            if parent_id is not None:
                lineage = _folder_lineage(conn, parent_id)
                if folder_id in lineage:
                    raise _http(
                        422,
                        "TRAINING_MATERIAL_FOLDER_CYCLE",
                        "不能把文件夹移动到自身或其子文件夹下。",
                    )
                parent_depth = len(lineage)
            else:
                parent_depth = 0
            if parent_depth + 1 + _folder_subtree_height(conn, folder_id) > MAX_FOLDER_DEPTH:
                raise _http(
                    422,
                    "TRAINING_MATERIAL_FOLDER_DEPTH",
                    f"文件夹最多支持 {MAX_FOLDER_DEPTH} 级。",
                )
            sets.append("parent_id = %s")
            params.append(parent_id)
            new_parent = parent_id
        if body.sort_order is not None:
            sets.append("sort_order = %s")
            params.append(_normalize_sort_order(body.sort_order))
        if not sets:
            raise _http(
                422,
                "TRAINING_MATERIAL_FOLDER_VALIDATION_FAILED",
                "没有可更新的字段。",
            )
        if new_title != str(row[1]) or new_parent != current_parent:
            _ensure_sibling_title_free(
                conn, parent_id=new_parent, title=new_title, exclude_id=folder_id
            )
        sets.append("updated_at = now()")
        params.append(folder_id)
        conn.execute(
            f"UPDATE training_material_folders SET {', '.join(sets)} WHERE id = %s",  # noqa: S608
            tuple(params),
        )
        conn.execute(
            "INSERT INTO audit_logs (id, actor_user_id, action, entity_type, "
            "entity_id, metadata_json) VALUES (%s,%s,'training_material.folder.update',"
            "'training_material_folder',%s,%s)",
            (
                str(uuid.uuid4()),
                actor.user_id,
                folder_id,
                json.dumps(
                    {
                        "fields": sets,
                        "title": new_title,
                        "parent_id": new_parent or "",
                        "reason": body.reason.strip(),
                        "request_id": request_id,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            ),
        )
        return {"id": folder_id, "request_id": request_id}

    return _write_with_idempotency(
        request,
        response,
        actor,
        body,
        business,
        success_status=200,
        unavailable_code=_UNAVAILABLE_CODE,
        unavailable_message=_UNAVAILABLE_MESSAGE,
    )


@router.delete("/control/training-materials/folders/{folder_id}")
def delete_training_material_folder(
    folder_id: str,
    request: Request,
    response: Response,
    actor: ContentWriter,
    body: AdminWriteRequest,
) -> dict[str, object]:
    """删除文件夹：子文件夹与素材上移一级（顶层文件夹的内容回到未分类）。"""

    def business(conn: psycopg.Connection, request_id: str) -> dict[str, object]:
        row: Any = conn.execute(
            "SELECT id, title, parent_id FROM training_material_folders WHERE id = %s FOR UPDATE",
            (folder_id,),
        ).fetchone()
        if row is None:
            raise _http(404, "TRAINING_MATERIAL_FOLDER_NOT_FOUND", "文件夹不存在。")
        parent_id = str(row[2]) if row[2] is not None else None
        moved_children = conn.execute(
            "UPDATE training_material_folders SET parent_id = %s, updated_at = now() "
            "WHERE parent_id = %s",
            (parent_id, folder_id),
        ).rowcount
        moved_materials = conn.execute(
            "UPDATE training_materials SET folder_id = %s, updated_at = now() WHERE folder_id = %s",
            (parent_id, folder_id),
        ).rowcount
        conn.execute("DELETE FROM training_material_folders WHERE id = %s", (folder_id,))
        conn.execute(
            "INSERT INTO audit_logs (id, actor_user_id, action, entity_type, "
            "entity_id, metadata_json) VALUES (%s,%s,'training_material.folder.delete',"
            "'training_material_folder',%s,%s)",
            (
                str(uuid.uuid4()),
                actor.user_id,
                folder_id,
                json.dumps(
                    {
                        "title": str(row[1]),
                        "parent_id": parent_id or "",
                        "moved_folders": int(moved_children),
                        "moved_materials": int(moved_materials),
                        "reason": body.reason.strip(),
                        "request_id": request_id,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            ),
        )
        return {"id": folder_id, "deleted": True, "request_id": request_id}

    return _write_with_idempotency(
        request,
        response,
        actor,
        body,
        business,
        success_status=200,
        unavailable_code=_UNAVAILABLE_CODE,
        unavailable_message=_UNAVAILABLE_MESSAGE,
    )


# --- 管理端：素材 --------------------------------------------------------------


class TrainingMaterialCreateRequest(AdminWriteRequest):
    title: str = ""
    description: str = ""
    tags: list[str] = []
    external_url: str = ""
    folder_id: str | None = None
    sort_order: int = 0
    visible: bool = True


class TrainingMaterialUpdateRequest(AdminWriteRequest):
    title: str = ""
    description: str = ""
    tags: list[str] | None = None
    external_url: str | None = None
    folder_id: str | None = None
    sort_order: int | None = None
    visible: bool | None = None


@router.get("/control/training-materials")
def list_training_materials_admin(
    actor: AdminReader,
    include_hidden: bool = True,
    folder_id: str = "",
    tag: str = "",
    search: str = "",
    limit: int = 20,
    offset: int = 0,
) -> dict[str, object]:
    del actor
    bounded_limit, bounded_offset = page_bounds(limit, offset, max_limit=100)
    clauses = ["m.deleted_at IS NULL"]
    params: list[object] = []
    if not include_hidden:
        clauses.append("m.visible = 1")
    folder = folder_id.strip()
    if folder == UNCATEGORIZED_FOLDER:
        clauses.append("m.folder_id IS NULL")
    elif folder:
        clauses.append("m.folder_id = %s")
        params.append(folder)
    if tag:
        clauses.append("m.tags @> %s::jsonb")
        params.append(json.dumps([tag], ensure_ascii=False))
    # 标题/说明模糊搜索（与客户端素材库同款口径）。创建者账号可能已被删除，
    # 这里必须 LEFT JOIN 而非 INNER JOIN：管理端要看到全部素材才能管理。
    search_text = search.strip()
    if search_text:
        clauses.append("(m.title ILIKE %s OR m.description ILIKE %s)")
        like = f"%{search_text}%"
        params.extend([like, like])
    where = " AND ".join(clauses)
    try:
        with pg_transaction() as pg:
            business = BusinessConnection.postgres(pg)
            rows = business.execute(
                f"""
                SELECT m.*, creator.username AS created_by
                FROM training_materials m
                LEFT JOIN users creator ON creator.id = m.created_by_user_id
                WHERE {where}
                ORDER BY m.sort_order DESC, m.created_at DESC
                LIMIT %s OFFSET %s
                """,
                tuple(params) + (bounded_limit, bounded_offset),
            ).fetchall()
            total_row = business.execute(
                f"SELECT count(*) FROM training_materials m WHERE {where}", tuple(params)
            ).fetchone()
            facet_rows = business.execute(
                "SELECT DISTINCT jsonb_array_elements_text(tags) AS tag "
                "FROM training_materials WHERE deleted_at IS NULL ORDER BY tag",
                (),
            ).fetchall()
            folders = _folder_tree(business, visible_only=False)
    except (RuntimeError, MissingDatabaseConfigError) as exc:
        raise _http(503, _UNAVAILABLE_CODE, _UNAVAILABLE_MESSAGE) from exc
    return {
        "items": [_material_row(row) for row in rows],
        "folders": folders,
        "tag_facet": [str(row["tag"]) for row in facet_rows],
        "total": int(total_row[0]) if total_row else 0,
        "limit": bounded_limit,
        "offset": bounded_offset,
    }


@router.post("/control/training-materials", status_code=201)
def create_training_material(
    request: Request,
    response: Response,
    actor: ContentWriter,
    body: TrainingMaterialCreateRequest,
) -> dict[str, object]:
    """新增外链素材：标题/标签/网址必填校验，不保存任何文件。"""

    def business(conn: psycopg.Connection, request_id: str) -> dict[str, object]:
        title = body.title.strip()
        if not (1 <= len(title) <= MAX_TITLE_CHARS):
            raise _http(422, "TRAINING_MATERIAL_VALIDATION_FAILED", "标题必填且不超过 120 字。")
        description = body.description.strip()
        if len(description) > MAX_DESCRIPTION_CHARS:
            raise _http(422, "TRAINING_MATERIAL_VALIDATION_FAILED", "说明不超过 1000 字。")
        tags = _normalize_tags(body.tags)
        external_url = _normalize_external_url(body.external_url)
        sort_order = _normalize_sort_order(body.sort_order)
        folder_id = _normalize_optional_id(body.folder_id)
        if folder_id is not None:
            _folder_lineage(conn, folder_id)
        material_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO training_materials "
            "(id, title, description, external_url, folder_id, tags, sort_order, visible, "
            "created_by_user_id) VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s)",
            (
                material_id,
                title,
                description,
                external_url,
                folder_id,
                json.dumps(tags, ensure_ascii=False),
                sort_order,
                1 if body.visible else 0,
                actor.user_id,
            ),
        )
        conn.execute(
            "INSERT INTO audit_logs (id, actor_user_id, action, entity_type, "
            "entity_id, metadata_json) VALUES (%s,%s,'training_material.create',"
            "'training_material',%s,%s)",
            (
                str(uuid.uuid4()),
                actor.user_id,
                material_id,
                json.dumps(
                    {
                        "title": title,
                        "tags": tags,
                        "external_url": external_url,
                        "folder_id": folder_id or "",
                        "sort_order": sort_order,
                        "visible": body.visible,
                        "reason": body.reason.strip(),
                        "request_id": request_id,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            ),
        )
        return {"id": material_id, "request_id": request_id}

    return _write_with_idempotency(
        request,
        response,
        actor,
        body,
        business,
        success_status=201,
        unavailable_code=_UNAVAILABLE_CODE,
        unavailable_message=_UNAVAILABLE_MESSAGE,
    )


@router.patch("/control/training-materials/{material_id}")
def update_training_material(
    material_id: str,
    body: TrainingMaterialUpdateRequest,
    request: Request,
    response: Response,
    actor: ContentWriter,
) -> dict[str, object]:
    """部分更新：title/description 传非空才改；tags/sort_order/visible 用 null 不改；
    external_url 与 folder_id 支持显式 null（清空网址 / 移出文件夹）。"""

    def business(conn: psycopg.Connection, request_id: str) -> dict[str, object]:
        row: Any = conn.execute(
            "SELECT id, external_url, visible FROM training_materials "
            "WHERE id=%s AND deleted_at IS NULL FOR UPDATE",
            (material_id,),
        ).fetchone()
        if row is None:
            raise _http(404, "TRAINING_MATERIAL_NOT_FOUND", "素材不存在或已删除。")
        sets: list[str] = []
        params: list[object] = []
        if body.title.strip():
            title = body.title.strip()
            if len(title) > MAX_TITLE_CHARS:
                raise _http(422, "TRAINING_MATERIAL_VALIDATION_FAILED", "标题不超过 120 字。")
            sets.append("title=%s")
            params.append(title)
        if body.description.strip():
            description = body.description.strip()
            if len(description) > MAX_DESCRIPTION_CHARS:
                raise _http(422, "TRAINING_MATERIAL_VALIDATION_FAILED", "说明不超过 1000 字。")
            sets.append("description=%s")
            params.append(description)
        if body.tags is not None:
            normalized = _normalize_tags(body.tags)
            sets.append("tags=%s::jsonb")
            params.append(json.dumps(normalized, ensure_ascii=False))
        new_external_url: str | None = str(row[1]) if row[1] is not None else None
        if "external_url" in body.model_fields_set:
            raw_url = (body.external_url or "").strip()
            new_external_url = _normalize_external_url(raw_url) if raw_url else None
            sets.append("external_url=%s")
            params.append(new_external_url)
        if "folder_id" in body.model_fields_set:
            folder_id = _normalize_optional_id(body.folder_id)
            if folder_id is not None:
                _folder_lineage(conn, folder_id)
            sets.append("folder_id=%s")
            params.append(folder_id)
        if body.sort_order is not None:
            sets.append("sort_order=%s")
            params.append(_normalize_sort_order(body.sort_order))
        if body.visible is not None:
            sets.append("visible=%s")
            params.append(1 if body.visible else 0)
        if not sets:
            raise _http(422, "TRAINING_MATERIAL_VALIDATION_FAILED", "没有可更新的字段。")
        final_visible = body.visible if body.visible is not None else bool(row[2])
        if final_visible and new_external_url is None:
            raise _http(422, "TRAINING_MATERIAL_URL_REQUIRED", "上架前请先填写跳转网址。")
        sets.append("updated_at=now()")
        params.append(material_id)
        conn.execute(
            f"UPDATE training_materials SET {', '.join(sets)} WHERE id=%s",  # noqa: S608
            tuple(params),
        )
        conn.execute(
            "INSERT INTO audit_logs (id, actor_user_id, action, entity_type, "
            "entity_id, metadata_json) VALUES (%s,%s,'training_material.update',"
            "'training_material',%s,%s)",
            (
                str(uuid.uuid4()),
                actor.user_id,
                material_id,
                json.dumps(
                    {
                        "fields": sets,
                        "external_url": new_external_url or "",
                        "reason": body.reason.strip(),
                        "request_id": request_id,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            ),
        )
        return {"id": material_id, "request_id": request_id}

    return _write_with_idempotency(
        request,
        response,
        actor,
        body,
        business,
        success_status=200,
        unavailable_code=_UNAVAILABLE_CODE,
        unavailable_message=_UNAVAILABLE_MESSAGE,
    )


@router.delete("/control/training-materials/{material_id}")
def delete_training_material(
    material_id: str,
    request: Request,
    response: Response,
    actor: ContentWriter,
    body: AdminWriteRequest,
) -> dict[str, object]:
    """软删：客户立即不可见；素材行保留（含历史存储引用），误删可恢复。"""

    def business(conn: psycopg.Connection, request_id: str) -> dict[str, object]:
        result = conn.execute(
            "UPDATE training_materials SET deleted_at=now(), updated_at=now() "
            "WHERE id=%s AND deleted_at IS NULL RETURNING id",
            (material_id,),
        ).fetchone()
        if result is None:
            raise _http(404, "TRAINING_MATERIAL_NOT_FOUND", "素材不存在或已删除。")
        conn.execute(
            "INSERT INTO audit_logs (id, actor_user_id, action, entity_type, "
            "entity_id, metadata_json) VALUES (%s,%s,'training_material.delete',"
            "'training_material',%s,%s)",
            (
                str(uuid.uuid4()),
                actor.user_id,
                material_id,
                json.dumps(
                    {"reason": body.reason.strip(), "request_id": request_id},
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            ),
        )
        return {"id": material_id, "deleted": True, "request_id": request_id}

    return _write_with_idempotency(
        request,
        response,
        actor,
        body,
        business,
        success_status=200,
        unavailable_code=_UNAVAILABLE_CODE,
        unavailable_message=_UNAVAILABLE_MESSAGE,
    )
