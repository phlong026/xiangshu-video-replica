"""平台培训素材库（IA 改版第 5 项）：后台统一上传，客户只读。

素材库页面从「用户自传素材」整体替换为本模块的数据源（产品已拍板彻底
替换，2026-11-01）。用户自传链路（参考视频 / 人物图 / 发布封面）不走
本表，仍由 ``materials``/``media`` 域承载。

2026-12-03 存储改造：培训素材以平台现有 COS 为唯一车道。新上传保存完整
``cos://bucket/key``，客户与管理端按已持久化 URI 签发 2 小时预览链接。
没有 COS URI 的旧行不会进入列表、取链或管理写操作。

两组端点、同一张表（与公告同构的「admin 管理 + 客户只读」范式）：

- **管理端** ``/api/control/training-materials``：multipart 上传（四组白名单）、
  改标题/说明/排序/标签/上下架、软删；另有 ``GET /{id}/direct-link`` 取复制
  用直链（不递增下载计数）。写走四段契约（真实管理员会话、Idempotency-Key、
  confirm、reason），审计 ``training_material.*``。
- **客户侧** ``/api/training-materials``：上架素材分页列表（kind/tag 筛选，
  响应带分页前聚合的标签面与 ``has_cover`` 封面标记）；``POST /{id}/download-url``
  只保留 ``purpose=preview``（下载功能已对客户下线，2026-12-11 拍板：
  素材仅在线预览，卡片底部预览/下载按钮行与预览弹窗「下载文件」入口一并移除，
  预览统一通过点击封面打开）；``POST /cover-urls`` 为带封面的素材批量签发
  短时效封面直链，供列表页直接渲染封面图。

视频上传时由服务端 ffmpeg 抽帧生成封面（``training-materials/{id}/cover.jpg``），
图片素材复用原文件做封面；生成失败降级为无封面（``has_cover=false``），前端
回退占位图标，不阻塞上传。存量视频由 ``scripts/backfill_training_material_covers``
回填。

上传先写 COS、后写业务行。业务提交前重读 COS 配置指纹，配置已变化时拒绝
入库并留下孤儿对象日志。幂等重放在上传前读取已完成快照，避免重复 COS PUT；
并发的同请求使用稳定对象键，即使同时到达也只覆盖同一个原子对象。

``kind`` 由上传白名单从文件类型推导，不接受手填，避免「视频栏目里出现
PDF」这类栏目错位。标签服务端规范化（1-5 个、单个 ≤20 字、保序去重），
规范化结果进入写契约 → 经幂等指纹参与重放判定。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Coroutine
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any

import psycopg
from fastapi import (
    APIRouter,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.routing import APIRoute
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.admin_auth_routes import (
    AdminReader,
    ContentWriter,
    get_admin_actor,
    get_admin_writer,
    get_content_writer,
)
from app.admin_customer_routes import _write_with_idempotency
from app.admin_write_contract import (
    REPLAY_HEADER,
    REQUEST_ID_HEADER,
    canonical_route,
    load_idempotent_snapshot,
    request_hash,
    require_write_contract,
)
from app.admin_write_contract import (
    AdminWriteContract as AdminWriteRequest,
)
from app.admin_write_contract import (
    http_error as _http,
)
from app.auth import AuthenticatedUser, Database, ReadDatabase, ShortAuthUser
from app.db_pg import MissingDatabaseConfigError, pg_transaction
from app.db_portable import BusinessConnection
from app.settings import SettingsRepository
from app.sql_pagination import page_bounds
from app.storage import (
    StorageAdapter,
    cloud_storage_config_from_settings,
    create_storage_adapter,
    require_storage_match,
    storage_object_ref_from_uri,
)


def _authorize_training_upload(request: Request) -> None:
    """在 multipart 解析前走与端点依赖相同的写权限链。"""
    actor = get_admin_actor(request)
    actor = get_admin_writer(actor)
    get_content_writer(actor)


class _TrainingUploadRoute(APIRoute):
    """仅培训上传使用的正文解析前鉴权边界。"""

    def get_route_handler(
        self,
    ) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        route_handler = super().get_route_handler()

        async def preauthorized_route_handler(request: Request) -> Response:
            await run_in_threadpool(_authorize_training_upload, request)
            return await route_handler(request)

        return preauthorized_route_handler


router = APIRouter(prefix="/api", tags=["training-materials"])
_upload_router = APIRouter(route_class=_TrainingUploadRoute)
logger = logging.getLogger(__name__)

KINDS = ("video", "audio", "image", "doc")
_KIND_LABELS = {"video": "视频", "audio": "音频", "image": "图片", "doc": "文档"}
MAX_TITLE_CHARS = 120
MAX_DESCRIPTION_CHARS = 1000
MAX_TAGS = 5
MAX_TAG_CHARS = 20

# 「后缀 + content-type 成对登记」防混搭（与 materials.ALLOWED_UPLOADS 同一纪律）。
# kind 由文件类型推导四组，不接受管理员手填；白名单只收录浏览器可直接消费的
# 格式——上传后在软件内尽力预览，失败可下载（方案 §4）。
TRAINING_UPLOADS: dict[tuple[str, str], tuple[str, str]] = {
    (".mp4", "video/mp4"): ("video", ".mp4"),
    (".mov", "video/quicktime"): ("video", ".mov"),
    (".webm", "video/webm"): ("video", ".webm"),
    (".mp3", "audio/mpeg"): ("audio", ".mp3"),
    (".m4a", "audio/mp4"): ("audio", ".m4a"),
    (".wav", "audio/wav"): ("audio", ".wav"),
    (".jpg", "image/jpeg"): ("image", ".jpg"),
    (".jpeg", "image/jpeg"): ("image", ".jpeg"),
    (".png", "image/png"): ("image", ".png"),
    (".gif", "image/gif"): ("image", ".gif"),
    (".webp", "image/webp"): ("image", ".webp"),
    (".pdf", "application/pdf"): ("doc", ".pdf"),
    (
        ".docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ): ("doc", ".docx"),
    (".doc", "application/msword"): ("doc", ".doc"),
    (
        ".xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ): ("doc", ".xlsx"),
    (".xls", "application/vnd.ms-excel"): ("doc", ".xls"),
    (
        ".pptx",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ): ("doc", ".pptx"),
    (".ppt", "application/vnd.ms-powerpoint"): ("doc", ".ppt"),
}
TRAINING_MATERIAL_MAX_BYTES = 2 * 1024 * 1024 * 1024
# 预览直链有效期须覆盖最长一节课（现库最长 89 分钟）并留余量，否则长课看到一半
# 直链过期、播放中断。直链「持有即访问」，有效期越长被转发的窗口越大，所以不取
# 更长。
DOWNLOAD_URL_TTL_SECONDS = 2 * 60 * 60
_UPLOAD_CHUNK_BYTES = 1024 * 1024
COS_PROVIDER_NAME = "cos"

# 自动封面：视频上传后 ffmpeg 抽帧（先取 1 秒处帧避开黑场，短于 1 秒退回首帧），
# 图片直接复用原文件。抽帧失败不阻塞上传，行保持无封面由前端降级占位图标。
COVER_SUFFIX = ".jpg"
COVER_CONTENT_TYPE = "image/jpeg"
_COVER_MAX_DIMENSION = 1280
_COVER_FFMPEG_TIMEOUT_SECONDS = 120
_COVER_BATCH_LIMIT = 100

_UNAVAILABLE_CODE = "TRAINING_MATERIAL_SERVICE_UNAVAILABLE"
_UNAVAILABLE_MESSAGE = "培训素材库需要 PostgreSQL 运行时。"
_STORAGE_UNAVAILABLE_CODE = "TRAINING_MATERIAL_STORAGE_UNAVAILABLE"
_STORAGE_UNAVAILABLE_MESSAGE = "培训素材存储通道未配置，请联系管理员。"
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


async def _stage_training_upload(file: UploadFile, suffix: str) -> tuple[Path, str, int]:
    """流式暂存并计算指纹；任何退出路径都在关闭句柄后清理未交付文件。"""
    tmp_path: Path | None = None
    digest = hashlib.sha256()
    total = 0
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp_path = Path(tmp.name)
            while True:
                chunk = await file.read(_UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > TRAINING_MATERIAL_MAX_BYTES:
                    raise _http(413, "TRAINING_MATERIAL_TOO_LARGE", "文件超过 2 GiB 上限。")
                digest.update(chunk)
                tmp.write(chunk)
            if total == 0:
                raise _http(422, "TRAINING_MATERIAL_EMPTY", "文件不能为空。")
        return tmp_path, digest.hexdigest(), total
    except BaseException:  # 取消同样必须在文件句柄关闭后清理，避免 Windows 锁文件。
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def extract_video_cover(source: Path, target: Path) -> bool:
    """ffmpeg 从视频抽一帧写入 ``target``（JPEG）；成功返回 True。

    「尽力而为」语义：ffmpeg 不存在、抽帧超时、输出为空一律返回 False，
    调用方保持无封面降级，上传主流程不受影响。抽帧在线程池中执行，
    不阻塞事件循环。
    """
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        return False
    # scale 只在超宽高清时降采样，短边自动按比例；-q:v 3 视觉无损级 JPEG。
    scale_filter = f"scale='min({_COVER_MAX_DIMENSION},iw)':-2"
    attempts: list[list[str]] = [
        # 先取 1 秒处帧（常见片头黑场/标题卡之后），视频过短时退回首帧。
        [
            ffmpeg,
            "-y",
            "-loglevel",
            "error",
            "-ss",
            "1",
            "-i",
            str(source),
            "-frames:v",
            "1",
            "-vf",
            scale_filter,
            "-q:v",
            "3",
            str(target),
        ],
        [
            ffmpeg,
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(source),
            "-frames:v",
            "1",
            "-vf",
            scale_filter,
            "-q:v",
            "3",
            str(target),
        ],
    ]
    for command in attempts:
        try:
            completed = subprocess.run(  # noqa: S603 - 固定参数白名单，无用户可控 shell
                command,
                capture_output=True,
                timeout=_COVER_FFMPEG_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        if completed.returncode == 0 and target.exists() and target.stat().st_size > 0:
            return True
    return False


def get_training_material_cos_storage(storage_uri: str | None = None) -> tuple[StorageAdapter, str]:
    """从共享设置创建培训素材 COS 适配器，并校验已持久化 URI 的桶归属。"""
    try:
        with pg_transaction() as pg:
            locked = pg.execute(
                "SELECT COALESCE(updated_at, '') FROM provider_settings "
                "WHERE provider = %s FOR SHARE",
                (COS_PROVIDER_NAME,),
            ).fetchone()
            repo = SettingsRepository(BusinessConnection.postgres(pg))
            config = repo.load_provider_config(COS_PROVIDER_NAME)
            version = str(locked[0]) if locked else ""
    except (RuntimeError, MissingDatabaseConfigError) as exc:
        raise _http(503, _STORAGE_UNAVAILABLE_CODE, _STORAGE_UNAVAILABLE_MESSAGE) from exc
    if not config:
        raise _http(503, _STORAGE_UNAVAILABLE_CODE, _STORAGE_UNAVAILABLE_MESSAGE)
    try:
        storage = create_storage_adapter(
            cloud_storage_config_from_settings(COS_PROVIDER_NAME, config)
        )
        if storage_uri is not None:
            reference = storage_object_ref_from_uri(storage_uri)
            require_storage_match(storage, reference)
    except (RuntimeError, ValueError) as exc:
        raise _http(503, _STORAGE_UNAVAILABLE_CODE, _STORAGE_UNAVAILABLE_MESSAGE) from exc
    return storage, version


def _completed_create_replay(
    request: Request,
    response: Response,
    actor: ContentWriter,
    idempotency_key: str,
    contract: AdminWriteRequest,
) -> dict[str, object] | None:
    """在外部上传前复用已完成快照；首次请求仍由统一写契约落占位与结果。"""
    route = canonical_route(request)
    fingerprint = request_hash(route, dict(request.path_params), contract)
    try:
        with pg_transaction() as conn:
            snapshot = load_idempotent_snapshot(
                conn,
                actor_user_id=actor.user_id,
                route=route,
                idempotency_key=idempotency_key,
            )
    except (RuntimeError, MissingDatabaseConfigError) as exc:
        raise _http(503, _UNAVAILABLE_CODE, _UNAVAILABLE_MESSAGE) from exc
    if snapshot is None:
        return None
    if (
        snapshot.request_hash != fingerprint
        or snapshot.response_status is None
        or snapshot.response_body is None
    ):
        raise _http(409, "IDEMPOTENCY_CONFLICT", "该幂等键已用于其他请求。")
    try:
        replayed = json.loads(snapshot.response_body)
    except ValueError as exc:
        raise _http(409, "IDEMPOTENCY_CONFLICT", "该幂等键的历史结果无效。") from exc
    if not isinstance(replayed, dict):
        raise _http(409, "IDEMPOTENCY_CONFLICT", "该幂等键的历史结果无效。")
    response.status_code = snapshot.response_status
    response.headers[REPLAY_HEADER] = "true"
    replay_request_id = replayed.get("request_id")
    if isinstance(replay_request_id, str):
        response.headers[REQUEST_ID_HEADER] = replay_request_id
    return replayed


def _cos_download_link(storage_uri: str) -> tuple[str, int]:
    try:
        reference = storage_object_ref_from_uri(storage_uri)
        if reference.provider != COS_PROVIDER_NAME:
            raise ValueError("training material is outside COS")
        storage, _version = get_training_material_cos_storage(storage_uri)
        if storage.head_object(reference.key) is None:
            raise _http(404, "TRAINING_MATERIAL_REMOTE_MISSING", "素材文件已不存在。")
        intent = storage.create_download_intent(
            reference.key,
            expires_in=timedelta(seconds=DOWNLOAD_URL_TTL_SECONDS),
            can_read=True,
        )
    except ValueError as exc:
        raise _http(404, "TRAINING_MATERIAL_NOT_FOUND", "素材不存在或已下架。") from exc
    except RuntimeError as exc:
        raise _http(
            503, "TRAINING_MATERIAL_STORAGE_FAILED", "素材存储通道暂不可用，请稍后重试。"
        ) from exc
    return intent.url, int(intent.expires_at.timestamp())


def _ts(value: object) -> str:
    if value is None:
        return ""
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _material_row(row: Any) -> dict[str, object]:
    raw_tags = row["tags"]
    tags = [str(tag) for tag in raw_tags] if isinstance(raw_tags, list) else []
    return {
        "id": str(row["id"]),
        "title": str(row["title"]),
        "description": str(row["description"] or ""),
        "kind": str(row["kind"]),
        "kind_label": _KIND_LABELS.get(str(row["kind"]), str(row["kind"])),
        "content_type": str(row["content_type"]),
        "file_suffix": str(row["file_suffix"]),
        "size_bytes": int(row["size_bytes"]),
        "tags": tags,
        "sort_order": int(row["sort_order"]),
        "visible": bool(row["visible"]),
        "download_count": int(row["download_count"]),
        # _NamedRow 无 .get()；客户列表 SELECT * 不带创建者列，缺列回退空串。
        "created_by": str(row["created_by"] or "") if "created_by" in row.keys() else "",
        "created_at": _ts(row["created_at"]),
        "updated_at": _ts(row["updated_at"]),
        # 迁移前的旧库没有 cover_uri 列（滚动更新窗口），缺列按无封面降级。
        "has_cover": (bool(row["cover_uri"]) if "cover_uri" in row.keys() else False),
    }


def _visible_filters(kind: str, tag: str) -> tuple[str, tuple[object, ...]]:
    clauses = ["deleted_at IS NULL", "visible = 1", "storage_uri IS NOT NULL"]
    params: list[object] = []
    if kind:
        clauses.append("kind = %s")
        params.append(kind)
    # tag 支持逗号分隔多值：jsonb 包含数组即「同时含全部标签」的 AND 语义；
    # 单值时与旧行为完全一致。
    tag_values = [t.strip() for t in tag.split(",") if t.strip()]
    if tag_values:
        clauses.append("tags @> %s::jsonb")
        params.append(json.dumps(tag_values, ensure_ascii=False))
    return " AND ".join(clauses), tuple(params)


# --- 客户侧 -------------------------------------------------------------------


@router.get("/training-materials")
def list_training_materials(
    conn: ReadDatabase,
    actor: ShortAuthUser,
    kind: str = "",
    tag: str = "",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 24,
) -> dict[str, object]:
    """上架素材（置顶序优先，新→旧次之）。只读，客户无任何写入口。

    标签面（tag_facet）按**分页前的全量可见集合**聚合（评审 r1-P1-5）：
    翻页之外的标签同样可选，筛选 chips 不随分页缩水。
    """
    del conn, actor  # 鉴权由依赖完成；列表查询只依赖数据库时钟
    if kind and kind not in KINDS:
        raise _http(422, "TRAINING_MATERIAL_INVALID_KIND", "素材类型无效。")
    where, params = _visible_filters(kind, tag)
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
                params + (page_size, offset),
            ).fetchall()
            total_row = business.execute(
                f"SELECT count(*) FROM training_materials WHERE {where}", params
            ).fetchone()
            facet_rows = business.execute(
                "SELECT DISTINCT jsonb_array_elements_text(tags) AS tag "
                "FROM training_materials WHERE deleted_at IS NULL AND visible = 1 "
                "AND storage_uri IS NOT NULL "
                "ORDER BY tag",
                (),
            ).fetchall()
    except (RuntimeError, MissingDatabaseConfigError) as exc:
        raise _http(503, _UNAVAILABLE_CODE, _UNAVAILABLE_MESSAGE) from exc
    return {
        "items": [_material_row(row) for row in rows],
        "tag_facet": [str(row["tag"]) for row in facet_rows],
        "page": page,
        "page_size": page_size,
        "total": int(total_row[0]) if total_row else 0,
    }


@router.post("/training-materials/{material_id}/download-url")
def create_training_material_download_url(
    material_id: str,
    conn: Database,
    actor: AuthenticatedUser,
    purpose: str = "preview",
) -> dict[str, object]:
    """签发 2 小时防盗链直链；仅保留预览用途。

    下载功能已对客户下线（2026-12-11 拍板）：``purpose=download`` 显式拒绝，
    旧版桌面端点「下载」会得到明确的业务错误而非静默失败；``download_count``
    停止递增，字段保留仅供管理端查看历史。直链为「持有即访问」的公开 URL——
    过期自动失效；界面在媒体 error 时重签并从断点续播。签发需登录会话。
    """
    del conn, actor  # 鉴权由依赖完成
    if purpose != "preview":
        raise _http(
            422,
            "TRAINING_MATERIAL_PURPOSE_UNSUPPORTED",
            "下载功能已下线，素材仅支持在线预览。",
        )
    try:
        with pg_transaction() as pg:
            business = BusinessConnection.postgres(pg)
            row = business.execute(
                "SELECT storage_uri FROM training_materials "
                "WHERE id = %s AND deleted_at IS NULL AND visible = 1 "
                "AND storage_uri IS NOT NULL",
                (material_id,),
            ).fetchone()
            if row is None:
                raise _http(404, "TRAINING_MATERIAL_NOT_FOUND", "素材不存在或已下架。")
    except (RuntimeError, MissingDatabaseConfigError) as exc:
        raise _http(503, _UNAVAILABLE_CODE, _UNAVAILABLE_MESSAGE) from exc
    url, expire = _cos_download_link(str(row["storage_uri"]))
    return {"url": url, "expires_at": str(expire)}


class TrainingMaterialCoverUrlsRequest(BaseModel):
    """批量封面签发的请求体；只读签发，不走管理写契约。"""

    ids: list[str] = []


def _cover_url_rows(material_ids: list[str], visible_only: bool) -> dict[str, str]:
    """对带封面的素材批量签发短时效直链（有效期同预览直链）；缺失/无封面的 id 静默跳过。

    客户列表按本页 has_cover 项整页请求，一次签名往返即可渲染整页封面；
    单条封面对象缺失只跳过该条，存储通道不可用仍整批失败。
    """
    if not material_ids:
        return {}
    clauses = ["deleted_at IS NULL", "cover_uri IS NOT NULL"]
    if visible_only:
        clauses.append("visible = 1")
    placeholders = ", ".join(["%s"] * len(material_ids))
    try:
        with pg_transaction() as pg:
            business = BusinessConnection.postgres(pg)
            rows = business.execute(
                f"SELECT id, cover_uri FROM training_materials "  # noqa: S608
                f"WHERE {' AND '.join(clauses)} AND id IN ({placeholders})",
                tuple(material_ids),
            ).fetchall()
    except (RuntimeError, MissingDatabaseConfigError) as exc:
        raise _http(503, _UNAVAILABLE_CODE, _UNAVAILABLE_MESSAGE) from exc
    urls: dict[str, str] = {}
    for row in rows:
        try:
            url, _expire = _cos_download_link(str(row["cover_uri"]))
        except HTTPException as exc:
            detail: dict[str, object] = exc.detail if isinstance(exc.detail, dict) else {}
            if detail.get("code") == "TRAINING_MATERIAL_REMOTE_MISSING":
                # 封面对象已不存在：跳过该条，其余照常签发。
                logger.warning(
                    "training material cover object missing; skipped material_id=%s",
                    row["id"],
                )
                continue
            raise
        urls[str(row["id"])] = url
    return urls


@router.post("/training-materials/cover-urls")
def create_training_material_cover_urls(
    body: TrainingMaterialCoverUrlsRequest,
    conn: Database,
    actor: AuthenticatedUser,
) -> dict[str, object]:
    """客户侧批量封面直链：仅上架素材；需登录会话。"""
    del conn, actor  # 鉴权由依赖完成
    ids = list(dict.fromkeys(body.ids))[:_COVER_BATCH_LIMIT]
    return {"urls": _cover_url_rows(ids, visible_only=True)}


@router.get("/control/training-materials/cover-urls")
def list_training_material_cover_urls_admin(
    actor: AdminReader,
    ids: str = "",
) -> dict[str, object]:
    """管理端批量封面直链：不限上下架状态，供运营核对封面生成结果。

    只读签发走 GET（逗号分隔 ids），与 CW-027 权限矩阵的读路由语义一致。
    """
    del actor
    material_ids = [part.strip() for part in ids.split(",") if part.strip()]
    deduped = list(dict.fromkeys(material_ids))[:_COVER_BATCH_LIMIT]
    return {"urls": _cover_url_rows(deduped, visible_only=False)}


# --- 管理端 -------------------------------------------------------------------


@router.get("/control/training-materials")
def list_training_materials_admin(
    actor: AdminReader,
    include_hidden: bool = True,
    kind: str = "",
    tag: str = "",
    search: str = "",
    limit: int = 20,
    offset: int = 0,
) -> dict[str, object]:
    del actor
    if kind and kind not in KINDS:
        raise _http(422, "TRAINING_MATERIAL_INVALID_KIND", "素材类型无效。")
    bounded_limit, bounded_offset = page_bounds(limit, offset, max_limit=100)
    clauses = ["m.deleted_at IS NULL", "m.storage_uri IS NOT NULL"]
    params: list[object] = []
    if not include_hidden:
        clauses.append("m.visible = 1")
    if kind:
        clauses.append("m.kind = %s")
        params.append(kind)
    if tag:
        clauses.append("m.tags @> %s::jsonb")
        params.append(json.dumps([tag], ensure_ascii=False))
    # 标题/说明模糊搜索（与客户端素材库同款口径）。创建者账号可能已被删除，
    # 这里必须 LEFT JOIN 而非 INNER JOIN：管理端要看到全部素材才能管理，
    # INNER JOIN 会把孤儿创建者的行静默吞掉，而 count 不 JOIN——这正是
    # 「还没有培训素材 + 共 4 条」生产矛盾的根源（2026-11-15 实锤）。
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
                "FROM training_materials WHERE deleted_at IS NULL "
                "AND storage_uri IS NOT NULL ORDER BY tag",
                (),
            ).fetchall()
    except (RuntimeError, MissingDatabaseConfigError) as exc:
        raise _http(503, _UNAVAILABLE_CODE, _UNAVAILABLE_MESSAGE) from exc
    return {
        "items": [_material_row(row) for row in rows],
        "tag_facet": [str(row["tag"]) for row in facet_rows],
        "total": int(total_row[0]) if total_row else 0,
        "limit": bounded_limit,
        "offset": bounded_offset,
    }


@router.get("/control/training-materials/{material_id}/direct-link")
def get_training_material_direct_link(
    material_id: str, conn: Database, actor: AdminReader
) -> dict[str, object]:
    """管理端复制用直链：不递增下载计数；软删拒绝签发（下架仍可签，便于预演）。"""
    del conn, actor
    try:
        with pg_transaction() as pg:
            business = BusinessConnection.postgres(pg)
            row = business.execute(
                "SELECT storage_uri, title, file_suffix FROM training_materials "
                "WHERE id = %s AND deleted_at IS NULL AND storage_uri IS NOT NULL",
                (material_id,),
            ).fetchone()
            if row is None:
                raise _http(404, "TRAINING_MATERIAL_NOT_FOUND", "素材不存在或已删除。")
    except (RuntimeError, MissingDatabaseConfigError) as exc:
        raise _http(503, _UNAVAILABLE_CODE, _UNAVAILABLE_MESSAGE) from exc
    url, expire = _cos_download_link(str(row["storage_uri"]))
    return {
        "url": url,
        "expires_at": str(expire),
        "title": str(row["title"]),
        "file_suffix": str(row["file_suffix"]),
    }


class TrainingMaterialCreateContract(AdminWriteRequest):
    """multipart 上传的契约体由服务端在读文件后组装（含内容指纹与规范化
    标签），使同键不同文件/不同标签的重放撞 IDEMPOTENCY_CONFLICT，而不是
    静默覆盖或重复上传。契约只含请求意图；COS URI 与配置版本属于执行产物。"""

    title: str = ""
    description: str = ""
    tags: list[str] = []
    sort_order: int = 0
    visible: bool = True
    sha256: str = ""
    size_bytes: int = 0
    file_suffix: str = ""
    content_type: str = ""


class TrainingMaterialUpdateRequest(AdminWriteRequest):
    title: str = ""
    description: str = ""
    tags: list[str] | None = None
    sort_order: int | None = None
    visible: bool | None = None


@_upload_router.post("/control/training-materials")
async def create_training_material(
    request: Request,
    response: Response,
    actor: ContentWriter,
    file: Annotated[UploadFile, File()],
    title: Annotated[str, Form()] = "",
    description: Annotated[str, Form()] = "",
    tags: Annotated[str, Form()] = "",
    sort_order: Annotated[int, Form()] = 0,
    visible: Annotated[bool, Form()] = True,
    confirm: Annotated[bool, Form()] = False,
    reason: Annotated[str, Form()] = "",
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, object]:
    """上传：标签必填（JSON 数组）；文件流式处理，最大 2 GiB。"""
    del idempotency_key  # write 契约从请求头读取；参数只用于 OpenAPI 文档
    # 确认与原因缺失时必须在上传副作用前拒绝，不能传完文件才校验。
    request_idempotency_key, _reason = require_write_contract(
        request, AdminWriteRequest(confirm=confirm, reason=reason)
    )
    clean_title = title.strip()
    if not (1 <= len(clean_title) <= MAX_TITLE_CHARS):
        raise _http(422, "TRAINING_MATERIAL_VALIDATION_FAILED", "标题必填且不超过 120 字。")
    if len(description.strip()) > MAX_DESCRIPTION_CHARS:
        raise _http(422, "TRAINING_MATERIAL_VALIDATION_FAILED", "说明不超过 1000 字。")
    try:
        raw_tags = json.loads(tags) if tags.strip() else []
        if not isinstance(raw_tags, list):
            raise ValueError
    except ValueError as exc:
        raise _http(
            422, "TRAINING_MATERIAL_VALIDATION_FAILED", "标签格式无效，请按要求填写。"
        ) from exc
    normalized_tags = _normalize_tags([str(item) for item in raw_tags])

    suffix = Path(file.filename or "").suffix.lower()
    content_type = (file.content_type or "").lower()
    entry = TRAINING_UPLOADS.get((suffix, content_type))
    if entry is None:
        raise _http(
            415,
            "TRAINING_MATERIAL_TYPE_UNSUPPORTED",
            "仅支持视频（mp4/mov/webm）、音频（mp3/m4a/wav）、图片"
            "（jpg/png/gif/webp）与文档（pdf/docx/doc/xlsx/xls/pptx/ppt）。",
        )
    kind, normalized_suffix = entry

    # 临时文件是 StorageAdapter.put_file 的跨平台 Path 契约；复制过程保持内存有界。
    tmp_path, sha256, total = await _stage_training_upload(file, normalized_suffix)
    try:
        contract = TrainingMaterialCreateContract(
            title=clean_title,
            description=description.strip(),
            tags=normalized_tags,
            sort_order=sort_order,
            visible=visible,
            sha256=sha256,
            size_bytes=total,
            file_suffix=normalized_suffix,
            content_type=content_type,
            confirm=confirm,
            reason=reason,
        )
        replayed = _completed_create_replay(
            request, response, actor, request_idempotency_key, contract
        )
        if replayed is not None:
            return replayed

        fingerprint = request_hash(canonical_route(request), dict(request.path_params), contract)
        material_id = str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"training-material:{actor.user_id}:{request_idempotency_key}:{fingerprint}",
            )
        )
        # 文件名不属于请求契约。同一内容被客户端重命名后重试时，仍必须落到
        # 同一原子对象；固定尾名也避免 Windows 反斜杠在 POSIX 上变成普通字符。
        object_key = f"training-materials/{material_id}/file{normalized_suffix}"

        storage, config_version = get_training_material_cos_storage()
        try:
            uploaded = await run_in_threadpool(
                storage.put_file, object_key, tmp_path, content_type=content_type
            )
        except RuntimeError as exc:
            raise _http(
                503, "TRAINING_MATERIAL_STORAGE_FAILED", "素材上传通道暂不可用，请稍后重试。"
            ) from exc

        # 自动封面（2026-12-11）：视频抽帧、图片复用原对象；失败保持无封面降级，
        # 上传不因此失败。封面键与主文件同样稳定，幂等重放/并发重试覆盖同一对象。
        cover_uri: str | None = None
        if kind == "image":
            cover_uri = uploaded.uri
        elif kind == "video":
            cover_object_key = f"training-materials/{material_id}/cover{COVER_SUFFIX}"
            with tempfile.TemporaryDirectory(prefix="training-cover-") as cover_dir:
                cover_tmp = Path(cover_dir) / f"cover{COVER_SUFFIX}"
                if await run_in_threadpool(extract_video_cover, tmp_path, cover_tmp):
                    try:
                        cover_upload = await run_in_threadpool(
                            storage.put_file,
                            cover_object_key,
                            cover_tmp,
                            content_type=COVER_CONTENT_TYPE,
                        )
                        cover_uri = cover_upload.uri
                    except RuntimeError as exc:
                        logger.warning(
                            "training material cover upload failed; "
                            "kept without cover bucket=%s key=%s error=%s",
                            uploaded.bucket,
                            cover_object_key,
                            exc,
                        )
                else:
                    logger.warning(
                        "training material cover extraction failed; "
                        "kept without cover material_id=%s",
                        material_id,
                    )

        def business(conn: psycopg.Connection, request_id: str) -> dict[str, object]:
            # FOR SHARE 与设置保存的 UPDATE 行锁互斥，版本复核和素材入库处于
            # 同一短事务，配置不会在复核通过后、提交前切换桶或密钥。
            locked = conn.execute(
                "SELECT COALESCE(updated_at, '') FROM provider_settings "
                "WHERE provider = %s FOR SHARE",
                (COS_PROVIDER_NAME,),
            ).fetchone()
            current_version = str(locked[0]) if locked else ""
            if current_version != config_version:
                raise _http(
                    503,
                    "TRAINING_MATERIAL_CONFIG_CHANGED",
                    "存储配置在本次上传期间发生变化，素材未入库；请重新上传。",
                )
            conn.execute(
                "INSERT INTO training_materials (id, title, description, kind, object_key, "
                "storage_uri, cover_uri, remote_file_id, content_type, file_suffix, size_bytes, "
                "sha256, tags, sort_order, visible, created_by_user_id) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,NULL,%s,%s,%s,%s,%s::jsonb,%s,%s,%s)",
                (
                    material_id,
                    clean_title,
                    description.strip(),
                    kind,
                    object_key,
                    uploaded.uri,
                    cover_uri,
                    content_type,
                    normalized_suffix,
                    total,
                    sha256,
                    json.dumps(normalized_tags, ensure_ascii=False),
                    sort_order,
                    1 if visible else 0,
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
                            "title": clean_title,
                            "kind": kind,
                            "tags": normalized_tags,
                            "size_bytes": total,
                            "sha256": sha256,
                            "object_bucket": uploaded.bucket,
                            "object_key": uploaded.key,
                            "cover_generated": cover_uri is not None,
                            "reason": reason.strip(),
                            "request_id": request_id,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                ),
            )
            return {"id": material_id, "request_id": request_id}

        persisted = False
        try:
            result = _write_with_idempotency(
                request,
                response,
                actor,
                contract,
                business,
                success_status=201,
                unavailable_code=_UNAVAILABLE_CODE,
                unavailable_message=_UNAVAILABLE_MESSAGE,
            )
            persisted = result.get("id") == material_id
            return result
        finally:
            if not persisted:
                logger.warning(
                    "training material upload not persisted; "
                    "orphan object bucket=%s key=%s material_id=%s",
                    uploaded.bucket,
                    uploaded.key,
                    material_id,
                )
    finally:
        tmp_path.unlink(missing_ok=True)


@router.patch("/control/training-materials/{material_id}")
def update_training_material(
    material_id: str,
    body: TrainingMaterialUpdateRequest,
    request: Request,
    response: Response,
    actor: ContentWriter,
) -> dict[str, object]:
    """部分更新：非空字段覆盖；tags/sort_order/visible 用 None 表示不修改。"""

    def business(conn: psycopg.Connection, request_id: str) -> dict[str, object]:
        row = conn.execute(
            "SELECT id FROM training_materials "
            "WHERE id=%s AND deleted_at IS NULL AND storage_uri IS NOT NULL",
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
        if body.sort_order is not None:
            sets.append("sort_order=%s")
            params.append(body.sort_order)
        if body.visible is not None:
            sets.append("visible=%s")
            params.append(1 if body.visible else 0)
        if not sets:
            raise _http(422, "TRAINING_MATERIAL_VALIDATION_FAILED", "没有可更新的字段。")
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
                    {"fields": sets, "reason": body.reason.strip(), "request_id": request_id},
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
    """软删：客户立即不可见且无法重签直链；存储对象保留以便误删恢复。"""

    def business(conn: psycopg.Connection, request_id: str) -> dict[str, object]:
        result = conn.execute(
            "UPDATE training_materials SET deleted_at=now(), updated_at=now() "
            "WHERE id=%s AND deleted_at IS NULL AND storage_uri IS NOT NULL RETURNING id",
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


router.include_router(_upload_router)
