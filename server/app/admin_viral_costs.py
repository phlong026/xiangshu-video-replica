"""管理端操作前的只读估算；与实际数据请求共用成本科目。"""

import hashlib
import json
from typing import Literal

import psycopg
from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.admin_auth_routes import AdminReader
from app.admin_write_contract import http_error
from app.billing_catalog import read_tariffs
from app.db_pg import pg_transaction
from app.db_portable import BusinessConnection

router = APIRouter(prefix="/viral", tags=["admin-runtime"])


class CostTarget(BaseModel):
    platform: Literal["douyin", "wechat_channels"]
    video_id: str = Field(min_length=1, max_length=2048)


class OperationEstimateRequest(BaseModel):
    # push（人工「推送到前端」）与 prepare 同一套成本画像：未就绪条目按
    # 「媒体下载 + 视频号详情」计，已就绪条目只走存储 HEAD 复用。
    action: Literal["search", "prepare", "statistics", "feature", "archive", "push"]
    platform: Literal["douyin", "wechat_channels"] = "douyin"
    items: list[CostTarget] = Field(default_factory=list, max_length=50)


def _prices(conn: BusinessConnection) -> tuple[str, float | None, float | None]:
    tariffs = read_tariffs(conn, ["viral_data", "link_resolution"])
    tariff = tariffs.get("viral_data")
    price = tariff.unit_cost_fen if tariff else None
    link_tariff = tariffs.get("link_resolution")
    link_price = link_tariff.unit_cost_fen if link_tariff else None
    state = {
        "service": "viral_data",
        "price": str(price) if price is not None else None,
        "version": tariff.version if tariff else None,
        "link_resolution": {
            "price": str(link_price) if link_price is not None else None,
            "version": link_tariff.version if link_tariff else None,
        },
    }
    return (
        hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest(),
        float(price) if price is not None else None,
        float(link_price) if link_price is not None else None,
    )


def cost_snapshot(conn: BusinessConnection) -> tuple[str, float | None]:
    snapshot, price, _ = _prices(conn)
    return snapshot, price


def require_cost_snapshot(raw: psycopg.Connection, expected: str | None) -> None:
    if expected is not None and cost_snapshot(BusinessConnection.postgres(raw))[0] != expected:
        raise http_error(409, "VIRAL_COST_CHANGED", "接口成本单价已改变，请重新预估后确认。")


def operation_estimate(
    conn: BusinessConnection, payload: OperationEstimateRequest
) -> dict[str, object]:
    from app.viral_statistics import _needs_refresh
    from app.viral_store import viral_video_from_row

    snapshot, price, link_price = _prices(conn)
    calls = 1 if payload.action == "search" else 0
    link_calls = 0
    reused = 0
    media = 0
    targets = {(t.platform, t.video_id) for t in payload.items}
    rows = []
    if targets:
        # 两列成对展开，避免不同平台的同名视频互相匹配。
        platforms, ids = zip(*targets, strict=True)
        projection = """v.platform,v.video_id, EXISTS (
            SELECT 1 FROM viral_media_preparations m
            WHERE m.platform=v.platform AND m.video_id=v.video_id AND m.media_kind='video'
              AND m.status='SUCCEEDED' AND m.storage_uri IS NOT NULL
        ) AS ready"""
        if payload.action == "statistics":
            projection = "v.*"
        rows = conn.execute(
            f"""
            SELECT {projection}
            FROM unnest(%s::text[],%s::text[]) AS t(platform,video_id)
            JOIN viral_videos v USING (platform,video_id) WHERE v.deleted_at IS NULL
            """,
            (list(platforms), list(ids)),
        ).fetchall()
        if len(rows) != len(targets):
            raise http_error(404, "VIRAL_VIDEO_NOT_FOUND", "预估的视频不存在，请刷新列表。")
    for row in rows:
        if payload.action == "statistics":
            video = viral_video_from_row(row)
            if (
                video.platform == "wechat_channels"
                and _needs_refresh(video)
                and (video.native.get("export_id") or video.native.get("_statistics_object_id"))
            ):
                calls += 1
            else:
                reused += 1
        elif row["ready"]:
            reused += 1
        else:
            media += 1
            calls += int(row["platform"] == "wechat_channels")
            vid = row["video_id"]
            if (
                row["platform"] == "douyin"
                and vid.isascii()
                and vid.isdecimal()
                and 15 <= len(vid) <= 22
            ):
                link_calls += 1
    # 单条详情进程缓存可能减少请求；后台续跑与断机结果未知，不能给最终费用上限。
    normal_max = calls * 3
    link_max = link_calls * 3
    known_data_max = (
        price * normal_max + (link_price or 0) * link_max
        if price is not None and (not link_max or link_price is not None)
        else None
    )
    return {
        "action": payload.action,
        "service": "viral_data",
        "snapshot": snapshot,
        "unitCostFen": price,
        "logicalCallsMax": calls,
        "normalRetryCallsMax": normal_max,
        "dataCostMaxFen": known_data_max,
        "linkResolutionCallsMax": link_max,
        "linkResolutionUnitCostFen": link_price,
        "reusedVideos": reused,
        "mediaDownloadsMax": media,
        "storageCostFen": None,
        "transferCostFen": None,
        "totalCostFen": None,
        "customerCredits": 0,
        "note": (
            "按当前数据接口与地址解析单价估算，包含抖音直链失效时可能发生的重新解析；"
            "缓存、过滤和复用会降低请求次数。"
            "常规最多3次物理尝试；后台续跑、断机及重定向次数不在此范围内，最终上限未知。"
            "下载、存储和流量未计量，总费用未知。管理端本操作不扣客户积分。"
        ),
    }


@router.post("/operations/estimate")
def estimate_operation(payload: OperationEstimateRequest, _actor: AdminReader) -> dict[str, object]:
    with pg_transaction() as raw:
        return operation_estimate(BusinessConnection.postgres(raw), payload)
