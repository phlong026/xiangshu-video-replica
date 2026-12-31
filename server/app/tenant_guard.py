"""公司付款人只持有钱包，管理任期和客户登录均属于成员。"""

from __future__ import annotations

import psycopg
from fastapi import HTTPException

from app.db_portable import BusinessConnection
from app.sub_account_permissions import enforce_sub_account_feature
from app.sub_account_quota import read_quota_used


def company_scope(conn: psycopg.Connection, tenant_id: str) -> None:
    """只能使用已认证成员或平台核单得到的公司。连接归池前随事务清除。"""
    conn.execute("SELECT set_config('app.company_id',%s,true)", (tenant_id,))


def freeze_schedules(conn: psycopg.Connection, user_ids: list[str]) -> None:
    # 已提交的请求必须保留原结果或进入未决核对，不能当作可安全重试。
    conn.execute(
        """UPDATE publish_records SET status='failed', lease_owner=NULL, lease_expires_at=NULL,
                  updated_at=clock_timestamp(), error_message='授权已变更，发布前请重新确认'
           WHERE user_id=ANY(%s) AND (status='queued'
                OR (status='publishing' AND submitted_at IS NULL))""",
        (user_ids,),
    )


def require_company_access(
    conn: BusinessConnection, actor_id: str, *, publish: bool = False, service: str | None = None
) -> None:
    # 新阶段即使来自后台任务、费用为零，也需重新检查。终态结算不经过这里。
    row = conn.execute(
        """SELECT t.status='ACTIVE' AND t.valid_until>clock_timestamp()
                AND u.is_active=1 AND m.user_id IS NOT NULL AND m.revoked_at IS NULL,
                coalesce(p.allow_publish_accounts,false)
           FROM users u JOIN tenants t ON t.id=coalesce(u.parent_user_id,u.id)
           LEFT JOIN tenant_memberships m ON m.tenant_id=t.id AND m.user_id=u.id
           LEFT JOIN sub_account_permissions p ON p.user_id=u.id
           WHERE u.id=%s FOR SHARE OF t,u""",
        (actor_id,),
    ).fetchone()
    if row is not None and (not row[0] or (publish and not row[1])):
        raise HTTPException(
            403,
            detail={
                "code": "COMPANY_ACCESS_DENIED",
                "message": "公司授权不可用，请联系公司管理员。",
            },
        )

    if row is not None and service:
        enforce_sub_account_feature(
            conn,
            actor_id=actor_id,
            service="viral_data" if service.startswith("viral_") else service,
        )


def revoke_managed_credentials(conn: psycopg.Connection, user_id: str) -> None:
    if conn.execute("SELECT 1 FROM tenant_memberships WHERE user_id=%s", (user_id,)).fetchone():
        from app.api_key_service import revoke_all_api_keys

        revoke_all_api_keys(conn, user_id=user_id)
        conn.execute("DELETE FROM tenant_admin_sessions WHERE user_id=%s", (user_id,))


def ledger_actor(
    conn: psycopg.Connection, owner: str, user_id: str, requested: str | None
) -> str | None:
    """公司管理必须走独立会话，即使主管理员在创作端也仅能看本人。"""
    if not conn.execute("SELECT 1 FROM tenants WHERE id=%s", (owner,)).fetchone():
        return requested
    if requested is not None and requested != user_id:
        raise HTTPException(
            403, detail={"code": "PERSONAL_LEDGER_ONLY", "message": "只能查看自己的流水。"}
        )
    return user_id


def spendable(
    conn: psycopg.Connection, owner: str, user_id: str, available: int, reserved: int
) -> tuple[int, int]:
    # 公司、额度与个人预占共用一个快照。传统钱包没有公司行，不执行预占汇总。
    row = conn.execute(
        """SELECT q.monthly_credits,
                  (SELECT coalesce(sum(o.reserved_credits),0) FROM billing_operations o
                   WHERE o.payer_user_id=t.id AND o.user_id=%s AND o.state='PENDING')
           FROM tenants t LEFT JOIN sub_account_quotas q ON q.user_id=%s
           WHERE t.id=%s""",
        (user_id, user_id, owner),
    ).fetchone()
    if row is None:
        return available, reserved
    quota = row[0]
    if quota is not None:
        available = min(available, max(0, quota - read_quota_used(conn, user_id)))
    return available, int(row[1])
