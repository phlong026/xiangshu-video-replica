"""One operation per delivered feature; shared wallet, frozen rates and funding."""

from __future__ import annotations

import json
import logging
from decimal import Decimal
from typing import Any
from uuid import uuid4

from fastapi import HTTPException

from app.billing_catalog import (
    SERVICES,
    VIDEO_SERVICES,
    amount,
    credits_from_snapshot,
    read_tariff,
    retail_snapshot,
    snapshot_discount_rate,
)
from app.db_portable import BusinessConnection, BusinessRow
from app.sub_account_permissions import enforce_sub_account_feature
from app.sub_account_quota import enforce_sub_account_quota
from app.tenant_guard import require_company_access

_WALLET_OWNER = "COALESCE((SELECT parent_user_id FROM users WHERE id=%s), %s)"
_logger = logging.getLogger(__name__)


def resolve_wallet_owner(conn: BusinessConnection, user_id: str) -> str:
    """The wallet that pays for this operator's work (T2.10).

    A sub-account owns no wallet: its consumption settles on the master
    account's wallet while ``billing_operations.user_id`` keeps naming the
    *actor* that submitted the work. Masters, and rows with no parent —
    including a vanished row — resolve to themselves.
    """
    row = conn.execute(f"SELECT {_WALLET_OWNER}", (user_id, user_id)).fetchone()
    return str(row[0])


def accept_operation(
    conn: BusinessConnection,
    *,
    user_id: str,
    service: str,
    source_id: str,
    units: Decimal | str | int | float,
    source_kind: str | None = None,
    billing_round: int = 1,
    submission_id: str | None = None,
    request_fingerprint: str = "",
    pricing_snapshot: dict[str, Any] | None = None,
    collection_batch_id: str | None = None,
) -> str:
    """Called in the task-creation transaction, before any paid upstream submission.

    ``user_id`` is the *actor* (the account that submitted the work). The
    wallet, its lots and the ledger's wallet side belong to the master when
    the actor is a sub-account (T2.10); the operation row keeps the actor.
    """
    # A user-scoped lock also serializes free requests without a wallet row.
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("billing:user:" + user_id,))
    old = conn.execute(
        "SELECT id, budget_units, request_fingerprint, source_kind FROM billing_operations WHERE "
        "user_id=%s AND service=%s "
        "AND source_id=%s AND billing_round=%s",
        (user_id, service, source_id, billing_round),
    ).fetchone()
    if old:
        kind = old["source_kind"]
        if source_kind is not None and kind is None:
            # 只为尚未标注来源的历史重放查证任务，正常受理直接使用不可变字段。
            kind = conn.execute(
                "SELECT task_kind FROM billing_task_facts WHERE id=%s", (old["id"],)
            ).fetchone()[0]
        if (
            Decimal(str(old["budget_units"])) != amount(units)
            or old["request_fingerprint"] != request_fingerprint
            or (source_kind is not None and kind != source_kind)
        ):
            raise HTTPException(
                409,
                detail={"code": "BILLING_REQUEST_CONFLICT", "message": "计费用量与原请求不一致。"},
            )
        return str(old["id"])
    # The wallet owner is resolved before pricing so the customer's package
    # discount is read from the wallet owner (a sub-account spends the
    # master's wallet and rides the master's discounts, T2.10).
    require_company_access(conn, user_id, service=service if service.startswith("viral_") else None)
    wallet_owner_id = resolve_wallet_owner(conn, user_id)
    # Feature admission (Phase 3b): restricted sub-accounts cannot use the
    # features their master disabled. Enforced before pricing and
    # independently of `credits`, so free operations are covered too.
    enforce_sub_account_feature(conn, actor_id=user_id, service=service)
    snapshot = (
        dict(pricing_snapshot)
        if pricing_snapshot is not None
        else retail_snapshot(conn, service, units, user_id=wallet_owner_id)
    )
    if snapshot["service"] != service or snapshot["unit"] != SERVICES[service].unit:
        raise ValueError("计价快照科目不匹配")
    if "replica_pipeline_id" in snapshot:
        from app.replica_pipeline_authorization import authorized_operation_credits

        credits = authorized_operation_credits(
            conn, actor_id=user_id, snapshot=snapshot, units=amount(units)
        )
        submission_id = f"replica:{snapshot['replica_pipeline_id']}"
    else:
        credits = credits_from_snapshot(snapshot, units)
    snapshot.update(units=str(amount(units)), credits=credits)
    if SERVICES[service].unit == "second" and amount(units) == 0 and snapshot["enabled"]:
        raise HTTPException(
            422,
            detail={
                "code": "BILLABLE_DURATION_REQUIRED",
                "message": "缺少有效媒体时长，请重新上传后再提交。",
            },
        )
    if "quote_max_credits" in snapshot:
        if (
            snapshot.get("quote_wallet_owner_id") != wallet_owner_id
            or snapshot.get("quote_actor_user_id") != user_id
            or credits * int(str(snapshot["quote_quantity"]))
            > int(str(snapshot["quote_max_credits"]))
        ):
            raise HTTPException(
                409,
                detail={
                    "code": "QUOTE_LIMIT_EXCEEDED",
                    "message": "账号或积分上限已改变，请重新确认报价。",
                },
            )
    funding: list[dict[str, Any]] = []
    if credits:
        if wallet_owner_id != user_id:
            # Sub-account monthly cap (Phase 3a): enforced under the actor's
            # advisory lock, before the shared wallet is touched.
            enforce_sub_account_quota(conn, actor_id=user_id, additional_credits=credits)
        wallet = conn.execute(
            "SELECT available_credits FROM wallets WHERE user_id=%s FOR UPDATE",
            (wallet_owner_id,),
        ).fetchone()
        updated = conn.execute(
            "UPDATE wallets SET available_credits=available_credits-%s, "
            "reserved_credits=reserved_credits+%s, "
            "updated_at=now() WHERE user_id=%s AND available_credits >= %s",
            (credits, credits, wallet_owner_id, credits),
        )
        if updated.rowcount != 1:
            raise HTTPException(
                402,
                detail={
                    "code": "INSUFFICIENT_CREDITS",
                    "message": f"积分不足，本次需要 {credits} 积分。",
                    **({"requiredCredits": credits} if "replica_pipeline_id" in snapshot else {}),
                },
            )
        remaining = credits
        lots = conn.execute(
            "SELECT id,credits,remaining_credits,amount_fen FROM billing_credit_lots "
            "WHERE user_id=%s AND remaining_credits>0 ORDER BY created_at,id FOR UPDATE",
            (wallet_owner_id,),
        ).fetchall()
        untracked = (
            max(0, int(wallet[0]) - sum(int(lot["remaining_credits"]) for lot in lots))
            if wallet
            else 0
        )
        unknown_used = min(remaining, untracked)
        if unknown_used:
            funding.append(
                {
                    "lot_id": None,
                    "credits": unknown_used,
                    "lot_credits": unknown_used,
                    "amount_fen": None,
                }
            )
            remaining -= unknown_used
        for lot in lots:
            if not remaining:
                break
            used = min(remaining, int(lot["remaining_credits"]))
            funding.append(
                {
                    "lot_id": str(lot["id"]),
                    "credits": used,
                    "lot_credits": int(lot["credits"]),
                    "amount_fen": str(lot["amount_fen"]) if lot["amount_fen"] is not None else None,
                }
            )
            conn.execute(
                "UPDATE billing_credit_lots SET remaining_credits=remaining_credits-%s WHERE id=%s",
                (used, lot["id"]),
            )
            remaining -= used
            if not remaining:
                break
        if remaining:
            # Existing balances without source evidence remain unknown; no historical backfill.
            funding.append(
                {"lot_id": None, "credits": remaining, "lot_credits": remaining, "amount_fen": None}
            )
    operation_id = str(uuid4())
    conn.execute(
        "INSERT INTO billing_operations(id,user_id,service,module,source_id,billing_round,"
        "submission_id,api_key_id,"
        "auth_source,pricing_snapshot_json,unit,budget_units,reserved_credits,funding_json,"
        "request_fingerprint,collection_batch_id,source_kind,payer_user_id) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            operation_id,
            user_id,
            service,
            SERVICES[service].module,
            source_id,
            billing_round,
            submission_id,
            conn.api_key_id,
            conn.auth_source,
            json.dumps(snapshot),
            SERVICES[service].unit,
            amount(units),
            credits,
            json.dumps(funding),
            request_fingerprint,
            collection_batch_id,
            source_kind,
            wallet_owner_id,
        ),
    )
    if credits:
        conn.execute(
            "WITH posted AS (SELECT b.*, %s::text AS payer FROM billing_operations b WHERE id=%s)"
            + _POST_LEDGER
            + " CROSS JOIN LATERAL (VALUES ('RESERVE',-b.reserved_credits,b.reserved_credits))"
            " AS d(kind,available,reserved)",
            (wallet_owner_id, operation_id, snapshot_discount_rate(snapshot)),
        )
    return operation_id


def accept_platform_operation(
    conn: BusinessConnection,
    *,
    service: str,
    source_id: str,
    collection_batch_id: str | None = None,
    api_metadata: dict[str, str] | None = None,
    billing_round: int = 1,
) -> str:
    """Capture shared background expenditure without assigning it to a customer.

    ``billing_round``（T25）：同一 source_id 的每次「有意」重复操作必须递增轮次，
    否则会撞平台操作的部分唯一索引（service, source_id, billing_round）——
    那正是「同一作品第二次刷新统计报唯一约束」的根因。同一次网络重试不落这
    里（幂等层直接重放），不产生第二轮。
    """
    snapshot = retail_snapshot(conn, service, 1)
    snapshot.update(enabled=False, credits=0, free_reason="platform_service")
    operation_id = str(uuid4())
    conn.execute(
        "INSERT INTO billing_operations(id,service,module,source_id,billing_round,unit,"
        "budget_units,pricing_snapshot_json,collection_batch_id,api_metadata) "
        "VALUES (%s,%s,%s,%s,%s,%s,1,%s,%s,%s)",
        (
            operation_id,
            service,
            "viral" if collection_batch_id else "platform",
            source_id,
            max(1, int(billing_round)),
            SERVICES[service].unit,
            json.dumps(snapshot),
            collection_batch_id,
            json.dumps(api_metadata) if api_metadata else None,
        ),
    )
    return operation_id


def next_platform_billing_round(conn: BusinessConnection, *, service: str, source_id: str) -> int:
    """该平台操作的下一个轮次号（T25）：有意刷新各自冻结独立轮次。"""
    row = conn.execute(
        "SELECT COALESCE(MAX(billing_round), 0) + 1 FROM billing_operations "
        "WHERE service = %s AND source_id = %s AND user_id IS NULL",
        (service, source_id),
    ).fetchone()
    return int(row[0])


# 余额和批次归主钱包，带 Key 的流水必须归 Key 持有人（复合外键）。
# 预留与结算都从本次计费记录取归属、轮次和冻结价格。
_POST_LEDGER = """
    INSERT INTO wallet_transactions(id,user_id,type,available_delta,reserved_delta,
        billing_operation_id,billing_round,idempotency_key,pricing_snapshot_json,
        api_key_id,auth_source,task_id,oral_task_id,actor_user_id,discount_rate)
    SELECT gen_random_uuid()::text,
        COALESCE((SELECT k.user_id FROM customer_api_keys k WHERE k.id=b.api_key_id),b.payer),
        d.kind,d.available,d.reserved,b.id,b.billing_round,'usage:'||d.kind||':'||b.id,
        b.pricing_snapshot_json,b.api_key_id,b.auth_source,
        CASE WHEN b.service IN ('video_768p','video_2k') THEN b.source_id END,
        CASE WHEN b.service='oral' THEN b.source_id END,b.user_id,%s
    FROM posted b
"""
_FINISH = """
    UPDATE billing_operations b SET state=%s,actual_units=%s,charged_credits=%s,revenue_fen=%s,
        nominal_revenue_fen=%s,completed_at=now()
"""


def latest_operation(
    conn: BusinessConnection,
    source_id: str,
    *,
    services: tuple[str, ...],
    user_id: str | None,
    source_kind: str | None = None,
) -> BusinessRow | None:
    # 轮次仅在同一操作人和业务范围内可比较，子账号使用自己的身份而非付款账号。
    allowed = list(services) or None
    # 视频、人物、首帧等已明确服务的查询无需关联改写任务和历轮账单。
    evidence = "FALSE AS orphan_rewrite, TRUE AS matched"
    join = order = ""
    if not services or "rewrite" in services:
        evidence = f"""(o.service='rewrite' AND t.id IS NULL) AS orphan_rewrite,
                       (t.id IS NULL OR (t.billing_operation_id IS NULL AND o.state<>'PENDING')
                        OR {REWRITE_BILLING_MATCH}) AS matched"""
        join = "LEFT JOIN script_rewrite_tasks t ON o.service='rewrite' AND t.id=o.source_id"
        order = "(o.id=t.billing_operation_id) DESC NULLS LAST,"
    rows = conn.execute(
        f"""SELECT DISTINCT ON (o.user_id, scope) o.id, o.state, o.billing_round,
                  o.reserved_credits, o.user_id,
                  CASE WHEN %s THEN 'video' ELSE COALESCE(o.task_kind, o.service) END AS scope,
                  {evidence}
           FROM billing_task_facts o {join}
           WHERE o.source_id=%s AND (%s::text IS NULL OR o.user_id=%s)
             AND (%s::text[] IS NULL OR o.service=ANY(%s::text[]))
             AND (%s::text IS NULL OR o.task_kind=%s)
           ORDER BY o.user_id, scope, {order} o.billing_round DESC LIMIT 2""",  # noqa: S608
        (
            services == VIDEO_SERVICES,
            source_id,
            user_id,
            user_id,
            allowed,
            allowed,
            source_kind,
            source_kind,
        ),
    ).fetchall()
    return rows[0] if len(rows) == 1 and rows[0]["matched"] else None


def find_operation(
    conn: BusinessConnection,
    source_id: str,
    *,
    service: str | None = None,
    user_id: str | None = None,
    source_kind: str | None = None,
) -> str | None:
    row = latest_operation(
        conn,
        source_id,
        services=(service,) if service is not None else (),
        user_id=user_id,
        source_kind=source_kind,
    )
    return str(row["id"]) if row else None


def finish_operation(
    conn: BusinessConnection,
    *,
    operation_id: str,
    units: Decimal | str | int | float,
    succeeded: bool,
    cancelled: bool = False,
) -> int:
    operation = conn.execute(
        "SELECT * FROM billing_operations WHERE id=%s FOR UPDATE", (operation_id,)
    ).fetchone()
    if operation is None:
        raise RuntimeError("计费请求不存在")
    state = "SUCCEEDED" if succeeded else "CANCELLED" if cancelled else "FAILED"
    usage = amount(units) if succeeded else Decimal(0)
    snapshot = json.loads(str(operation["pricing_snapshot_json"]))
    # Actual usage above the accepted budget is borne by the platform, never a hidden rebill.
    if operation["service"] == "first_frame" and "replica_pipeline_id" in snapshot:
        # 单张的累计取整差额在受理时已冻结，向下取整时可能比单独计价多一分。
        charged = int(operation["reserved_credits"]) if usage >= 1 else 0
    else:
        charged = min(int(operation["reserved_credits"]), credits_from_snapshot(snapshot, usage))
    if operation["state"] != "PENDING":
        if operation["state"] != state or Decimal(str(operation["actual_units"])) != usage:
            raise RuntimeError("计费请求已按不同结果结算")
        return int(operation["charged_credits"])
    reserved = int(operation["reserved_credits"])
    refund = reserved - charged
    returns: list[tuple[int, str]] = []
    revenue: Decimal | None = Decimal(0)
    remaining = charged
    for part in json.loads(str(operation["funding_json"])):
        consumed = min(remaining, part["credits"])
        returned = part["credits"] - consumed
        if returned and part["lot_id"]:
            returns.append((returned, part["lot_id"]))
        if consumed:
            if part["amount_fen"] is None:
                revenue = None
            elif revenue is not None:
                revenue += Decimal(part["amount_fen"]) * consumed / part["lot_credits"]
        remaining -= consumed
    nominal = (
        Decimal(charged) * 100 / Decimal(str(snapshot["points_per_yuan"]))
        if snapshot["points_per_yuan"]
        else (Decimal(0) if not charged else None)
    )
    result = (state, usage, charged, revenue, nominal, operation_id)
    if not reserved:
        conn.execute(_FINISH + " WHERE b.id=%s", result)
        return charged

    # 保持先锁主钱包再写批次和流水的顺序。预留不足时下游无行可写。
    payer = operation["payer_user_id"]
    if not payer:
        raise RuntimeError("原付款钱包无法确认，请先核对预占和资金批次")
    wallet_sql = (
        "UPDATE wallets SET available_credits=available_credits+%s,"
        "reserved_credits=reserved_credits-%s,updated_at=now() "
        "WHERE user_id=%s "
        "AND reserved_credits>=%s RETURNING user_id"
    )
    wallet_params: tuple[object, ...] = (refund, reserved, payer, reserved)
    if returns:
        wallet = conn.execute(wallet_sql, wallet_params).fetchone()
        if wallet is None:
            raise RuntimeError("钱包预留积分不一致")
        restored = conn.executemany(
            "UPDATE billing_credit_lots SET remaining_credits=remaining_credits+%s "
            "WHERE id=%s AND user_id=%s",
            [(value, lot_id, payer) for value, lot_id in returns],
        )
        if restored.rowcount != len(returns):
            raise RuntimeError("退款资金批次与付款钱包不一致")
        wallet_sql, wallet_params = "SELECT %s::text AS user_id", (wallet[0],)
    posted = conn.execute(
        f"WITH wallet AS ({wallet_sql}), posted AS ({_FINISH} FROM wallet "
        "WHERE b.id=%s RETURNING b.*,wallet.user_id AS payer)"
        + _POST_LEDGER
        + """
        CROSS JOIN LATERAL (VALUES
            (1,'SETTLE',0,-b.charged_credits),
            (2,'RELEASE',b.reserved_credits-b.charged_credits,b.charged_credits-b.reserved_credits)
        ) AS d(seq,kind,available,reserved)
        WHERE d.reserved<>0 ORDER BY d.seq
        """,
        (*wallet_params, *result, snapshot_discount_rate(snapshot)),
    )
    if not posted.rowcount:
        raise RuntimeError("钱包预留积分不一致")
    return charged


def finish_source(
    conn: BusinessConnection,
    source_id: str,
    *,
    units: Decimal | str | int | float,
    succeeded: bool,
    cancelled: bool = False,
    service: str | None = None,
    user_id: str | None = None,
    source_kind: str | None = None,
) -> int | None:
    operation = latest_operation(
        conn,
        source_id,
        services=(service,) if service is not None else (),
        user_id=user_id,
        source_kind=source_kind,
    )
    # 孤儿账单仍可按用户查阅，但缺少任务证据时不能按来源结算。
    if operation is None or operation["orphan_rewrite"]:
        return None
    return finish_operation(
        conn,
        operation_id=str(operation["id"]),
        units=units,
        succeeded=succeeded,
        cancelled=cancelled,
    )


def begin_attempt(
    conn: BusinessConnection, *, operation_id: str, attempt_key: str, service: str | None = None
) -> str:
    operation = conn.execute(
        "SELECT service,user_id FROM billing_operations WHERE id=%s", (operation_id,)
    ).fetchone()
    if operation is None:
        raise RuntimeError("成本对应的计费请求不存在")
    if operation["user_id"]:
        require_company_access(conn, str(operation["user_id"]), service=str(operation["service"]))
    subject = service or str(operation["service"])
    tariff = read_tariff(conn, subject)
    price = Decimal(0) if subject in {"cos", "zpay"} else tariff.unit_cost_fen if tariff else None
    row = conn.execute(
        "INSERT INTO billing_attempts(id,operation_id,attempt_key,service,provider,unit,"
        "unit_cost_fen) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(operation_id,service,attempt_key) "
        "DO UPDATE SET attempt_key=excluded.attempt_key RETURNING id",
        (
            str(uuid4()),
            operation_id,
            attempt_key,
            subject,
            SERVICES[subject].provider,
            SERVICES[subject].unit,
            price,
        ),
    ).fetchone()
    return str(row["id"])


def complete_attempt(
    conn: BusinessConnection, *, attempt_id: str, usage: Decimal | str | int | float | None
) -> None:
    value = amount(usage) if usage is not None else None
    row = conn.execute(
        "SELECT * FROM billing_attempts WHERE id=%s FOR UPDATE", (attempt_id,)
    ).fetchone()
    if row is None:
        raise RuntimeError("供应商调用记录不存在")
    if row["state"] != "PENDING":
        if row["usage"] != value:
            raise RuntimeError("供应商用量与已记录结果不一致")
        return
    cost = (
        value * Decimal(str(row["unit_cost_fen"]))
        if value is not None and row["unit_cost_fen"] is not None
        else None
    )
    if value == 0:
        cost = Decimal(0)
    conn.execute(
        "UPDATE billing_attempts SET usage=%s,cost_fen=%s,state=%s,completed_at=now() WHERE id=%s",
        (value, cost, "ACTUAL" if cost is not None else "UNKNOWN", attempt_id),
    )


# record_attempt（begin+complete 一步到位的旧变体）已删：真实链路是
# billing_meter/generation_worker 分别调 begin_attempt/complete_attempt，
# 该函数仅测试引用（2026-10-31 计费域审计确认 billing_attempts 的活跃
# 写入方为 billing_meter、generation_worker、operation_costs 三处）。


def begin_source_attempt(
    conn: BusinessConnection,
    source_id: str,
    *,
    service: str | None = None,
    api_metadata: dict[str, str] | None = None,
    user_id: str | None = None,
    source_kind: str | None = None,
    operation_id: str | None = None,
) -> str | None:
    if operation_id is not None:
        # 外呼可在调用方超时、开启下一轮后才返回，不能再取最新轮次。
        match = conn.execute(
            "SELECT id FROM billing_task_facts WHERE id=%s AND user_id=%s "
            "AND source_id=%s AND task_kind=%s",
            (operation_id, user_id, source_id, source_kind),
        ).fetchone()
        if not match:
            raise RuntimeError("计费来源与已受理请求不一致")
        operation: str | None = operation_id
    elif source_kind == "video":
        row = latest_operation(conn, source_id, services=VIDEO_SERVICES, user_id=user_id)
        operation = str(row["id"]) if row else None
    else:
        operation = find_operation(conn, source_id, user_id=user_id, source_kind=source_kind)
    if operation is None:
        return None
    if api_metadata:
        # viral_data 的 API 类型挂在所属 operation 上，供管理端按类型拆解成本。
        conn.execute(
            "UPDATE billing_operations SET api_metadata=%s WHERE id=%s",
            (json.dumps(api_metadata), operation),
        )
    return begin_attempt(conn, operation_id=operation, attempt_key=str(uuid4()), service=service)


def complete_source_attempt(
    conn: BusinessConnection,
    source_id: str,
    *,
    usage: float | int | None,
    service: str | None = None,
    user_id: str | None = None,
) -> None:
    operation = find_operation(conn, source_id, service=service, user_id=user_id)
    if operation:
        complete_operation_attempt(conn, operation, usage=usage)


def complete_operation_attempt(
    conn: BusinessConnection, operation: str, *, usage: float | int | None
) -> None:
    row = conn.execute(
        "SELECT id FROM billing_attempts WHERE operation_id=%s AND state='PENDING' "
        "ORDER BY created_at DESC,id DESC LIMIT 1",
        (operation,),
    ).fetchone()
    if row:
        complete_attempt(conn, attempt_id=str(row[0]), usage=usage)


def _reconcile_review_costs(conn: BusinessConnection, *, limit: int) -> None:
    """收口进程中断遗留的首帧与源片复核成本，不猜用量、不改变客户结算。"""
    remaining = max(0, limit)
    # 保留首帧单独限额，两类源片共用另一份限额。
    for kind in ("first_frame", "analysis_task", "replica_prompt_task"):
        table = _RECONCILE_SOURCES[kind][0]
        if remaining == 0:
            break
        closed = conn.execute(
            f"""WITH stale AS (
                SELECT a.id FROM {table} t
                JOIN billing_task_facts o ON o.source_id=t.id AND o.user_id=t.created_by_user_id
                  AND o.task_kind=%s
                JOIN billing_attempts a ON a.operation_id=o.id
                WHERE o.state IN ('SUCCEEDED','FAILED','CANCELLED')
                  AND o.completed_at < now()-interval '30 minutes'
                  AND t.status IN ('SUCCEEDED','FAILED')
                  AND t.locked_by IS NULL AND t.locked_until IS NULL
                  AND t.completed_at::timestamptz < now()-interval '30 minutes'
                  AND t.updated_at::timestamptz < now()-interval '30 minutes'
                  AND a.service='quality_inspection' AND a.state='PENDING'
                  AND a.usage IS NULL AND a.cost_fen IS NULL
                  AND a.created_at < now()-interval '30 minutes'
                ORDER BY a.created_at,a.id LIMIT %s
                FOR UPDATE OF t,a SKIP LOCKED
            ) UPDATE billing_attempts a SET state='UNKNOWN',completed_at=now()
              FROM stale WHERE a.id=stale.id AND a.state='PENDING'
              RETURNING a.id""",  # noqa: S608 - 固定任务表白名单
            (
                kind,
                remaining,
            ),
        ).fetchall()
        if kind != "first_frame":
            remaining -= len(closed)


# 扫描和锁内复核共用一份来源、操作人和终态条件。仅允许下列固定 SQL。
_COMPLETE = "t.status IN ('SUCCEEDED','FAILED','CANCELLED')"
_UNCERTAIN = "t.status IN ('SUCCEEDED','FAILED','CANCELLED','SUBMISSION_UNCERTAIN')"
_CLONE = "t.status IN ('READY','FAILED') OR t.submission_state='SUBMISSION_UNKNOWN'"
# 首轮只认创建人的唯一账单。旧版重试须有完整、唯一且全部失败的历史轮次。
REWRITE_BILLING_MATCH = """
(
    o.id=t.billing_operation_id OR (
        t.billing_operation_id IS NULL AND o.service='rewrite' AND o.state='PENDING'
        AND (
            (o.billing_round=1 AND o.user_id=t.created_by_user_id AND NOT EXISTS (
                SELECT FROM billing_operations prev
                WHERE prev.service='rewrite' AND prev.source_id=t.id AND prev.id<>o.id
                  AND (prev.user_id=o.user_id OR prev.billing_round>1 OR prev.state='SUCCEEDED')
            )) OR (
                o.billing_round>1 AND t.attempt>=o.billing_round-1
                AND (o.user_id=t.created_by_user_id OR
                     EXISTS (SELECT FROM users u WHERE u.id=o.user_id AND u.role='admin'))
                AND EXISTS (
                    SELECT FROM billing_operations prev
                    LEFT JOIN users actor ON actor.id=prev.user_id
                    WHERE prev.service='rewrite' AND prev.source_id=t.id
                      AND prev.id<>o.id
                    HAVING count(*)=o.billing_round-1
                       AND count(DISTINCT prev.billing_round) FILTER (
                           WHERE prev.billing_round BETWEEN 1 AND o.billing_round-1
                             AND prev.state='FAILED'
                             AND (prev.user_id=t.created_by_user_id
                                  OR (prev.billing_round>1 AND actor.role='admin'))
                       )=o.billing_round-1
                )
            )
        )
    )
)
"""
_RECONCILE_SOURCES = {
    "analysis_task": ("analysis_tasks", "t.created_by_user_id=o.user_id", _COMPLETE),
    "replica_prompt_task": (
        "replica_prompt_tasks",
        "t.created_by_user_id=o.user_id",
        "t.status IN ('SUCCEEDED','FAILED')",
    ),
    "rewrite": ("script_rewrite_tasks", REWRITE_BILLING_MATCH, _UNCERTAIN),
    "asr": (
        "script_from_audio_tasks",
        "t.created_by_user_id=o.user_id",
        "t.status IN ('FAILED','CANCELLED','SUBMISSION_UNCERTAIN') OR "
        "(t.status='SUCCEEDED' AND t.result_json::jsonb->>'duration_sec' IS NOT NULL)",
    ),
    "character_sheet_task": ("character_sheet_tasks", "t.created_by_user_id=o.user_id", _UNCERTAIN),
    "character_generation_task": (
        "character_generation_tasks",
        "t.created_by=o.user_id",
        _COMPLETE,
    ),
    "first_frame": (
        "first_frame_tasks",
        "t.created_by_user_id=o.user_id",
        "t.status IN ('FAILED','CANCELLED') OR (t.status='SUBMISSION_UNCERTAIN' AND "
        "NOT EXISTS (SELECT FROM replica_pipeline_tasks p WHERE p.first_frame_task_id=t.id "
        "AND p.stage_detail ? 'totalAuthorization'))",
    ),
    "avatar_clone": ("oral_avatars", "t.owner_user_id=o.user_id", _CLONE),
    "voice_clone": ("oral_voices", "t.owner_user_id=o.user_id", _CLONE),
    "link_resolution": (
        "viral_link_resolution_receipts",
        "t.owner_user_id=o.user_id",
        "t.status IN ('SUCCEEDED','FAILED_SAFE','UNCERTAIN')",
    ),
    "prompt_optimize": (
        "prompt_optimization_receipts",
        "t.owner_user_id=o.user_id",
        "t.status IN ('SUCCEEDED','FAILED','NEEDS_INPUT','SUBMISSION_UNCERTAIN')",
    ),
    "quality_inspection": (
        "source_frame_tasks",
        "t.created_by_user_id=o.user_id",
        "t.status IN ('SUCCEEDED','FAILED')",
    ),
}
_SOURCE_CASES = " ".join(
    f"WHEN '{kind}' THEN EXISTS (SELECT FROM {table} t WHERE t.id=o.source_id "
    f"AND {owner} AND ({eligible}))"
    for kind, (table, owner, eligible) in _RECONCILE_SOURCES.items()
)


def finalize_pending_operation(
    conn: BusinessConnection,
    *,
    operation_id: str,
    service: str,
    source_id: str,
) -> bool:
    """按任务现状把一条 PENDING 计费推进到终态，返回本轮是否落了终态。

    reconcile 主扫描与卡单核对队列（T40）共用这一段：视频/口播走 internal_billing
    的交付证据门禁（成功缺时长、缺归档证据时保持 PENDING），其余服务按任务状态
    直接结算或释放；first_frame 的交付数只在发布事务内定，这里永不代答。单条
    操作包在独立 SAVEPOINT 里，一条异常不拖垮整批扫描。
    """
    conn.execute("SAVEPOINT billing_reconcile_item")
    try:
        fact = conn.execute(
            "SELECT task_kind,user_id FROM billing_task_facts WHERE id=%s AND service=%s "
            "AND source_id=%s AND state='PENDING' FOR UPDATE",
            (operation_id, service, source_id),
        ).fetchone()
        if not fact or not fact["task_kind"] or not fact["user_id"]:
            return False
        if service in VIDEO_SERVICES or service == "oral":
            from app.internal_billing import finalize_internal_billing, finalize_oral_billing

            oral = service == "oral"
            task = conn.execute(
                "SELECT status FROM oral_tasks WHERE id=%s AND owner_user_id=%s FOR UPDATE"
                if oral
                else "SELECT t.status FROM generation_tasks t "
                "JOIN generation_batches b ON b.id=t.batch_id "
                "WHERE t.id=%s AND b.created_by_user_id=%s FOR UPDATE OF t",
                (source_id, fact["user_id"]),
            ).fetchone()
            if not task or task["status"] not in {"SUCCEEDED", "FAILED", "CANCELLED"}:
                return False
            latest = latest_operation(
                conn,
                source_id,
                services=("oral",) if oral else VIDEO_SERVICES,
                user_id=fact["user_id"],
            )
            if not latest or latest["id"] != operation_id:
                return False
            if oral:
                result = finalize_oral_billing(conn, oral_task_id=source_id)
            else:
                result = finalize_internal_billing(
                    conn,
                    task_id=source_id,
                    outcome="success"
                    if task["status"] == "SUCCEEDED"
                    else "cancelled"
                    if task["status"] == "CANCELLED"
                    else "failed",
                )
            return result.transaction_type is not None
        source = _RECONCILE_SOURCES.get(fact["task_kind"])
        if not source:
            return False
        table, owner, eligible = source
        task = conn.execute(
            f"SELECT t.* FROM {table} t JOIN billing_operations o ON t.id=o.source_id "  # noqa: S608
            f"AND {owner} WHERE o.id=%s AND ({eligible}) FOR UPDATE OF t",
            (operation_id,),
        ).fetchone()
        if task is None:
            return False
        status = str(task["status"])
        if (
            service in {"avatar_clone", "voice_clone"}
            and task["submission_state"] == "SUBMISSION_UNKNOWN"
        ):
            conn.execute(
                f"UPDATE {table} SET status='FAILED',lease_owner=NULL,lease_expires_at=NULL, "
                "next_attempt_at=NULL WHERE id=%s",
                (source_id,),
            )  # noqa: S608 - fixed clone table map
            status = "FAILED"
        if status in {
            "FAILED",
            "CANCELLED",
            "SUBMISSION_UNCERTAIN",
            "FAILED_SAFE",
            "UNCERTAIN",
            "NEEDS_INPUT",
        }:
            finish_operation(
                conn,
                operation_id=operation_id,
                units=0,
                succeeded=False,
                cancelled=status == "CANCELLED",
            )
            return True
        if status in {"SUCCEEDED", "READY"}:
            units: float | int = 1
            if service == "asr":
                payload = json.loads(str(task["result_json"] or "{}"))
                if payload.get("duration_sec") is None:
                    return False
                units = float(payload["duration_sec"])
            elif service == "first_frame":
                # Delivery count is finalized in the same publication transaction.
                return False
            finish_operation(conn, operation_id=operation_id, units=units, succeeded=True)
            return True
        return False
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT billing_reconcile_item")
        _logger.exception("计费对账失败 operation_id=%s service=%s", operation_id, service)
        return False
    finally:
        conn.execute("RELEASE SAVEPOINT billing_reconcile_item")


def finalize_interrupted_media_refresh_operation(
    conn: BusinessConnection, *, operation_id: str
) -> bool:
    """中断的后台解析只结束平台请求，供应商费用保留未知以便补证。"""
    operation = conn.execute(
        "SELECT state FROM billing_operations WHERE id=%s AND user_id IS NULL "
        "AND service='link_resolution' AND api_metadata->>'api_type'='viral_media_refresh' "
        "FOR UPDATE",
        (operation_id,),
    ).fetchone()
    if operation is None or operation["state"] != "PENDING":
        return False
    attempts = conn.execute(
        "SELECT id FROM billing_attempts WHERE operation_id=%s AND state='PENDING' FOR UPDATE",
        (operation_id,),
    ).fetchall()
    for attempt in attempts:
        complete_attempt(conn, attempt_id=str(attempt["id"]), usage=None)
    finish_operation(conn, operation_id=operation_id, units=0, succeeded=False)
    return True


def reconcile_operations(conn: BusinessConnection, *, limit: int = 100) -> int:
    """Recover finalization after terminal task writes, including worker crashes.

    Stopped, undelivered operations release credits independently of supplier costs.
    Recoverable in-flight requests stay pending. No HTTP polling is billed.
    """
    _reconcile_review_costs(conn, limit=limit)
    # 人工重新入队可能清掉任务检查点，仍需按成本元数据收尾中断的后台解析。
    media_refreshes = conn.execute(
        "SELECT o.id FROM billing_operations o WHERE o.state='PENDING' "
        "AND o.user_id IS NULL AND o.service='link_resolution' "
        "AND o.api_metadata->>'api_type'='viral_media_refresh' "
        "AND o.created_at<now()-interval '30 minutes' AND NOT EXISTS ("
        "SELECT 1 FROM viral_refresh_tasks t WHERE t.id=o.api_metadata->>'refresh_task_id' "
        "AND t.attempt::text=o.api_metadata->>'refresh_task_attempt' "
        "AND t.status='RUNNING' AND t.locked_until IS NOT NULL "
        "AND t.locked_until::timestamptz>now()) "
        "ORDER BY o.created_at,o.id LIMIT %s FOR UPDATE OF o SKIP LOCKED",
        (limit,),
    ).fetchall()
    media_settled = sum(
        finalize_interrupted_media_refresh_operation(conn, operation_id=str(row["id"]))
        for row in media_refreshes
    )
    # A bounded synchronous refresh cannot still be running after thirty minutes.
    # Preserve each delivered cache update and release any unperformed remainder.
    stale = conn.execute(
        "SELECT id,COALESCE(actual_units,0) FROM billing_operations WHERE state='PENDING' "
        "AND (reserved_credits=0 OR payer_user_id IS NOT NULL) "
        "AND service='viral_data' AND user_id IS NOT NULL AND created_at<now()-interval '30 "
        "minutes' "
        "ORDER BY created_at LIMIT %s",
        (limit,),
    ).fetchall()
    for row in stale:
        finish_operation(conn, operation_id=str(row[0]), units=row[1], succeeded=True)
    # A search page and a single-video refresh are both atomic deliveries: the
    # reservation settles in the same transaction that persists the result, so
    # a PENDING row past the window means nothing was delivered. Release it; a
    # retry opens a new billing round through reserve_search_operation.
    # ``viral_search_refresh`` and the statistics refresh share this window so a
    # crash between their reservation and delivery cannot freeze the reserved
    # credits forever (launch review H-3).
    searches = conn.execute(
        "SELECT id FROM billing_operations WHERE state='PENDING' "
        "AND (reserved_credits=0 OR payer_user_id IS NOT NULL) "
        "AND service IN ('viral_search', 'viral_search_refresh', 'viral_statistics') "
        "AND user_id IS NOT NULL "
        "AND created_at<now()-interval '30 "
        "minutes' "
        "ORDER BY created_at LIMIT %s",
        (limit,),
    ).fetchall()
    for row in searches:
        finish_operation(conn, operation_id=str(row[0]), units=0, succeeded=False)
    # Expired link calls cannot safely be repeated. End the receipt without resubmitting;
    # a late response cannot publish after this status CAS, so refund its user budget.
    conn.execute(
        "UPDATE viral_link_resolution_receipts SET status='UNCERTAIN', "
        "completed_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP "
        "WHERE status='REQUEST_SENT' AND lease_expires_at::timestamptz<now()"
    )
    conn.execute(
        "UPDATE viral_link_resolution_receipts t SET status='FAILED_SAFE', "
        "completed_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP "
        "WHERE status='PREPARED' AND lease_expires_at::timestamptz<now() "
        "AND EXISTS(SELECT 1 FROM billing_operations o WHERE o.source_id=t.id "
        "AND o.service='link_resolution' AND o.user_id=t.owner_user_id AND o.state='PENDING')"
    )
    # Expired paid requests are never requeued. Pending work has not been sent.
    conn.execute(
        "UPDATE prompt_optimization_receipts SET status=CASE WHEN provider_started_at IS NULL "
        "THEN 'FAILED' ELSE 'SUBMISSION_UNCERTAIN' END, completed_at=CURRENT_TIMESTAMP, "
        "updated_at=CURRENT_TIMESTAMP, error_code='PROMPT_WORKER_INTERRUPTED', "
        "error_message_redacted='优化任务中断，原文已保留。' "
        "WHERE status='RUNNING' AND lease_expires_at::timestamptz<now()"
    )
    operations = conn.execute(
        f"""SELECT o.id,o.service,o.source_id FROM billing_task_facts o
        WHERE o.state='PENDING' AND NOT EXISTS (
          SELECT FROM billing_operations pending WHERE pending.id=o.id
          AND pending.reserved_credits>0 AND pending.payer_user_id IS NULL
        ) AND CASE
          WHEN o.service=ANY(%s) THEN EXISTS (
            SELECT FROM generation_tasks t JOIN generation_batches b ON b.id=t.batch_id
            WHERE t.id=o.source_id AND b.created_by_user_id=o.user_id AND (t.status IN
            ('FAILED','CANCELLED') OR (t.status='SUCCEEDED' AND
            t.actual_output_seconds IS NOT NULL)))
          WHEN o.service='oral' THEN EXISTS (
            SELECT FROM oral_tasks t WHERE t.id=o.source_id AND t.owner_user_id=o.user_id AND
            (t.status IN ('FAILED','CANCELLED') OR (t.status='SUCCEEDED' AND t.duration_sec
             IS NOT NULL AND (t.result_asset_id IS NOT NULL OR (t.provider_result_url IS NOT NULL
             AND t.billing_round=o.billing_round AND t.duration_sec > 0)))))
          ELSE CASE o.task_kind {_SOURCE_CASES} ELSE FALSE END
        END ORDER BY o.created_at,o.id LIMIT %s
        FOR UPDATE OF o SKIP LOCKED""",  # noqa: S608 - fixed source map
        (list(VIDEO_SERVICES), limit),
    ).fetchall()
    settled = media_settled + len(stale) + len(searches)
    for operation in operations:
        if finalize_pending_operation(
            conn,
            operation_id=str(operation["id"]),
            service=str(operation["service"]),
            source_id=str(operation["source_id"]),
        ):
            settled += 1
    return settled
