"""内容经营读模型：按持久台账的钱包主体匹配视频，未知金额不伪装为零。"""

from __future__ import annotations

from app.db_portable import BusinessConnection
from app.sql_pagination import PAGE_CLAUSE
from app.viral_resource_metering import resource_records, resource_summary

VIDEO_USAGE_SQL = """
    SELECT platform,video_id,
           count(*) FILTER (WHERE service='viral_detail') AS details,
           count(*) FILTER (WHERE service='viral_copy') AS copies
    FROM (
        SELECT DISTINCT platform,video_id,wallet_owner_id,service FROM admin_video_authorizations
    ) grants GROUP BY platform,video_id
"""


def video_business_metrics(
    conn: BusinessConnection, *, platform: str, video_id: str, offset: int = 0, limit: int = 20
) -> dict[str, object]:
    # 仅历史回退需要解析来源。后缀只排除无关操作，含冒号的主体和视频仍按完整键核对。
    suffix = f":{platform}:{video_id}"
    rows = conn.execute(
        f"""
        WITH target AS NOT MATERIALIZED (SELECT %s::text AS platform,%s::text AS video_id),
        operations AS (
            SELECT operation_id,wallet_owner_id,o.user_id AS actor_user_id,o.service,
                   o.charged_credits,o.effective_revenue_fen AS revenue_fen,o.completed_at
            FROM admin_video_settlements s JOIN target USING (platform,video_id)
            JOIN billing_effective_operations o ON o.id=operation_id
            WHERE hashtext(s.video_id)=hashtext(target.video_id) AND o.state='SUCCEEDED'
            UNION ALL
            SELECT o.id,coalesce(u.parent_user_id,o.user_id),o.user_id,o.service,
                   o.charged_credits,o.effective_revenue_fen,o.completed_at
            FROM billing_effective_operations o LEFT JOIN users u ON u.id=o.user_id
            CROSS JOIN target CROSS JOIN LATERAL admin_video_key_parts(
                o.service,o.source_id,coalesce(u.parent_user_id,o.user_id)
            ) k
            WHERE o.state='SUCCEEDED' AND o.user_id IS NOT NULL
              AND o.service IN ('viral_detail','viral_copy')
              AND right(o.source_id,%s)=%s
              AND k.platform=target.platform AND k.video_id=target.video_id
              AND NOT EXISTS (SELECT 1 FROM wallet_transactions w
                              WHERE w.billing_operation_id=o.id AND w.type='SETTLE')
        ), facts AS (
            SELECT operations.*,
                   row_number() OVER (ORDER BY completed_at DESC,operation_id DESC) AS pos
            FROM operations
        ), owners AS (
            SELECT wallet_owner_id,min(pos) AS first_pos,max(completed_at) AS last_used,
                   bool_or(service='viral_detail') AS detail,bool_or(service='viral_copy') AS copy,
                   sum(charged_credits) AS credits,count(*)-count(revenue_fen) AS unknown
            FROM facts GROUP BY wallet_owner_id
        ), page AS (
            SELECT * FROM owners ORDER BY first_pos {PAGE_CLAUSE}
        ), page_revenue AS (
            SELECT wallet_owner_id,sum(revenue_fen::float8 ORDER BY pos) AS known
            FROM facts JOIN page USING (wallet_owner_id) GROUP BY wallet_owner_id
        ), totals AS (
            SELECT count(*) AS total,count(*) FILTER (WHERE detail) AS details,
                   count(*) FILTER (WHERE copy) AS copies,sum(credits) AS charged,
                   sum(unknown) AS unknown_total,
                   (SELECT sum(revenue_fen::float8 ORDER BY pos) FROM facts) AS known_total
            FROM owners
        ), actors AS (
            SELECT wallet_owner_id,actor_user_id,min(pos) AS first_pos
            FROM facts JOIN page USING (wallet_owner_id) GROUP BY 1,2
        ), names AS (
            SELECT a.wallet_owner_id,json_agg(json_build_object(
                'id',a.actor_user_id,'name',coalesce(u.display_name,u.username)
            ) ORDER BY a.first_pos) AS actors
            FROM actors a LEFT JOIN users u ON u.id=a.actor_user_id GROUP BY 1
        )
        SELECT totals.*,p.*,r.known,
               coalesce(u.display_name,u.username,'历史客户') AS owner_name,n.actors
        FROM totals LEFT JOIN page p ON true
        LEFT JOIN users u ON u.id=p.wallet_owner_id
        LEFT JOIN page_revenue r ON r.wallet_owner_id=p.wallet_owner_id
        LEFT JOIN names n ON n.wallet_owner_id=p.wallet_owner_id ORDER BY p.first_pos
        """,
        # 兼容原来的 Python 空切片。只限制 PostgreSQL 参数，仍回显请求的偏移量。
        (platform, video_id, len(suffix), suffix, limit, min(offset, 2**63 - 1)),
        # 热门视频的万条授权在通用计划中只估到一条，按本次视频键重新规划。
        prepare=False,
    ).fetchall()
    totals = rows[0]
    known_revenue = float(totals["known_total"] or 0)
    unknown_revenue = int(totals["unknown_total"] or 0)
    page = [
        {
            "walletOwnerId": row["wallet_owner_id"],
            "name": row["owner_name"],
            "detailAuthorized": row["detail"],
            "copyAuthorized": row["copy"],
            "chargedCredits": int(row["credits"]),
            "knownRevenueFen": float(row["known"] or 0),
            "unknownRevenueOperations": row["unknown"],
            "revenueFen": None if row["unknown"] else float(row["known"] or 0),
            "lastUsedAt": str(row["last_used"]),
            "actors": row["actors"],
        }
        for row in rows
        if row["wallet_owner_id"] is not None
    ]
    favorites = conn.execute(
        "SELECT count(*) FROM viral_video_favorites WHERE platform=%s AND video_id=%s",
        (platform, video_id),
    ).fetchone()
    costs = conn.execute(
        "SELECT count(*),COALESCE(sum(a.effective_cost_fen),0),"
        "count(*) FILTER(WHERE a.effective_cost_fen IS NULL AND a.state<>'PENDING'),"
        "count(*) FILTER(WHERE a.state='PENDING') "
        "FROM billing_operations o JOIN billing_effective_attempts a ON a.operation_id=o.id "
        "WHERE o.user_id IS NULL AND (o.service='viral_data' OR "
        "(o.service='link_resolution' AND o.api_metadata->>'api_type'='viral_media_refresh')) "
        "AND o.api_metadata::jsonb->>'video_platform'=%s "
        "AND o.api_metadata::jsonb->>'video_id'=%s",
        (platform, video_id),
    ).fetchone()
    transcription = conn.execute(
        "SELECT count(*),COALESCE(sum(a.effective_cost_fen),0),"
        "count(*) FILTER(WHERE a.effective_cost_fen IS NULL) "
        "FROM billing_operations o JOIN billing_effective_attempts a ON a.operation_id=o.id "
        "JOIN script_from_audio_tasks t ON t.id=o.source_id WHERE o.service='asr' "
        "AND t.request_json::jsonb->'viral_source'->>0=%s "
        "AND t.request_json::jsonb->'viral_source'->>1=%s",
        (platform, video_id),
    ).fetchone()
    resources = resource_summary(resource_records(conn, platform=platform, video_id=video_id))
    resources["recordTotal"] = len(resources.pop("records"))
    return {
        "window": "全部已记录历史",
        "countingRule": (
            "详情和文案按成功授权台账的钱包主体去重；子账号共享母账号授权。"
            "收藏为当前有效收藏，不是点击次数。"
        ),
        "detailAccounts": totals["details"],
        "copyAccounts": totals["copies"],
        "favoriteAccounts": int(favorites[0]),
        "chargedCredits": int(totals["charged"] or 0),
        "revenueFen": None if unknown_revenue else known_revenue,
        "knownRevenueFen": known_revenue,
        "unknownRevenueOperations": unknown_revenue,
        "collectionCostFen": None,
        "resources": resources,
        "transcriptionCalls": int(transcription[0]),
        "knownTranscriptionCostFen": float(transcription[1]),
        "unknownTranscriptionCostCalls": int(transcription[2]),
        "attributedDataCalls": int(costs[0]),
        "knownDataCostFen": float(costs[1]),
        "unknownDataCostCalls": int(costs[2]),
        "pendingDataCostCalls": int(costs[3]),
        "costNote": "仅统计上线后明确归属此视频的接口请求；共享搜索不按视频平摊。"
        "新素材准备、下载/转存、应用观察存储保留与后端读取有独立事件。"
        "历史与云端实际计价、直链流量仍缺证据，总成本未知。",
        "customers": page,
        "customerTotal": totals["total"],
        "offset": offset,
        "limit": limit,
    }
