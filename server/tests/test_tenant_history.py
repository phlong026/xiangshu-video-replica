"""隔离重放旧单。既往有效证据优先，不得按今天的父账号补造出资事实。"""

import psycopg
import pytest
from pg_test_kit import create_test_database, drop_test_database, require_pg_or_explicit_skip
from sqlalchemy.exc import DBAPIError
from test_cw056_supported_head_matrix import _downgrade, _upgrade

BEFORE = "20261227T1300_merge_admin_billing"
REVISION = "20261231T1000_tenants"
DATABASE = "tenant_history_test"


def _facts(conn: psycopg.Connection) -> tuple:
    # 只允许增加付款主体，其余旧单原值（含畸形文本）、钱包及流水整行保持一致。
    return (
        conn.execute(
            "SELECT to_jsonb(b)-'payer_user_id' FROM billing_operations b ORDER BY id"
        ).fetchall(),
        conn.execute("SELECT * FROM wallets ORDER BY user_id").fetchall(),
        conn.execute("SELECT * FROM wallet_transactions ORDER BY id").fetchall(),
        conn.execute("SELECT * FROM billing_credit_lots ORDER BY id").fetchall(),
    )


def _seed(conn: psycopg.Connection) -> None:
    conn.execute("""
        INSERT INTO users(id,username,display_name,role) VALUES
        ('old','old','原付款人','customer'),('new','new','现付款人','customer');
        INSERT INTO users(id,username,display_name,role,account_type,parent_user_id)
        VALUES ('actor','actor','原操作员','customer','SUB','new');
        INSERT INTO wallets(user_id,available_credits,reserved_credits)
        VALUES ('old',70,0),('new',80,0)
    """)
    for oid, price, funding in (
        ("missing", "{}", "[]"),
        ("bad-price", "{", "[]"),
        ("bad-funding", "{}", "["),
        ("non-array", "{}", "{}"),
        ("verified", "{}", "[]"),
        ("quote-only", '{"quote_wallet_owner_id":"old"}', "[]"),
        ("conflict", '{"quote_wallet_owner_id":"new"}', "[]"),
    ):
        conn.execute(
            """INSERT INTO billing_operations
               (id,user_id,service,module,source_id,pricing_snapshot_json,unit,budget_units,
                actual_units,reserved_credits,charged_credits,state,completed_at,funding_json)
               VALUES (%s,'actor','analysis','analysis',%s,%s,'call',1,1,10,10,
                       'SUCCEEDED',now(),%s)""",
            (oid, oid, price, funding),
        )
    conn.execute("""
        INSERT INTO wallet_transactions
            (id,user_id,actor_user_id,type,available_delta,reserved_delta,billing_operation_id,
             billing_round,idempotency_key)
        VALUES ('hold','old','actor','RESERVE',-10,10,'verified',1,'history-reserve'),
               ('pay','old','actor','SETTLE',0,-10,'verified',1,'history-settle'),
               ('held','old','actor','RESERVE',-10,10,'conflict',1,'conflict-reserve'),
               ('paid','old','actor','SETTLE',0,-10,'conflict',1,'conflict-settle')
    """)


def test_company_upgrade_preserves_customer_history_and_blocks_unsafe_rollback() -> None:
    require_pg_or_explicit_skip()
    dsn = create_test_database(DATABASE)
    try:
        _upgrade(dsn, BEFORE)
        with psycopg.connect(dsn) as conn:
            _seed(conn)
            original = _facts(conn)
        for _ in range(2):
            _upgrade(dsn, REVISION)
            with psycopg.connect(dsn) as conn:
                assert _facts(conn) == original
                assert conn.execute("SELECT count(*) FROM tenants").fetchone() == (0,)
                assert dict(conn.execute("SELECT id,payer_user_id FROM billing_operations")) == {
                    "verified": "old",
                    "quote-only": "old",
                    "conflict": None,
                    "missing": None,
                    "bad-price": None,
                    "bad-funding": None,
                    "non-array": None,
                }
                with (
                    pytest.raises(psycopg.errors.RaiseException, match="immutable"),
                    conn.transaction(),
                ):
                    conn.execute(
                        "UPDATE billing_operations SET charged_credits=0 WHERE id='verified'"
                    )

        # 先验证没有公司数据时可原路退出，再隔离出「有公司数据」这一条阻断条件。
        _downgrade(dsn, BEFORE)
        with psycopg.connect(dsn) as conn:
            assert _facts(conn) == original
        _upgrade(dsn, REVISION)
        with psycopg.connect(dsn) as conn:
            conn.execute("""
                INSERT INTO users(id,username,display_name,role)
                VALUES ('company','company','公司','customer');
                INSERT INTO wallets(user_id) VALUES ('company');
                INSERT INTO users(id,username,display_name,role,account_type,parent_user_id)
                VALUES ('manager','manager','管理员','customer','SUB','company');
                INSERT INTO tenants(id,slug,name,valid_until)
                VALUES ('company','company','公司',now()+interval '30 days');
                INSERT INTO tenant_memberships(tenant_id,user_id,member_type)
                VALUES ('company','manager','ADMIN')
            """)
            before_rollback = _facts(conn)
        with pytest.raises(DBAPIError, match="存在公司数据"):
            _downgrade(dsn, BEFORE)
        with psycopg.connect(dsn) as conn:
            assert _facts(conn) == before_rollback
            assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [
                (REVISION,)
            ]
            assert conn.execute("SELECT user_id FROM tenant_memberships").fetchall() == [
                ("manager",)
            ]
    finally:
        drop_test_database(DATABASE)
