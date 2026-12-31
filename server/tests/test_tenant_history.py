"""隔离重放旧单。既往有效证据优先，不得按今天的父账号补造出资事实。"""

import secrets

import psycopg
import pytest
from pg_test_kit import create_test_database, drop_test_database, require_pg_or_explicit_skip
from sqlalchemy.exc import DBAPIError
from test_cw056_supported_head_matrix import _downgrade, _upgrade

from app.api_key_service import API_KEY_HMAC_KEY_ENV, create_api_key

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
        VALUES ('old',70,0),('new',80,0);
        INSERT INTO recharge_orders (id,user_id,provider,amount_fen,credits,status,
            merchant_order_no,payment_method,base_unit_price_fen_snapshot,
            charged_unit_price_fen_snapshot,min_recharge_fen_snapshot,
            recharge_step_fen_snapshot,paid_at)
        VALUES ('order','old','admin_adjustment',10000,10,'PAID',
                'HISTORY-1','offline',1000,1000,10000,1000,now());
        INSERT INTO wallet_transactions (id,user_id,type,available_delta,reserved_delta,
            recharge_order_id,idempotency_key)
        VALUES ('lot','old','CHARGE',10,0,'order','history-order')
    """)
    _, key = create_api_key(conn, user_id="actor")
    for oid, actor, quote, key_id in (
        ("own-lot", "old", "{}", None),
        ("foreign-lot", "new", "{}", None),
        ("key-lot", "actor", "{}", key.id),
        ("key-quote", "actor", '{"quote_wallet_owner_id":"old"}', key.id),
        ("key-conflict", "actor", '{"quote_wallet_owner_id":"new"}', key.id),
    ):
        conn.execute(
            """INSERT INTO billing_operations
               (id,user_id,service,module,source_id,pricing_snapshot_json,unit,budget_units,
                actual_units,reserved_credits,charged_credits,state,completed_at,funding_json,
                api_key_id)
               VALUES (%s,%s,'analysis','analysis',%s,%s,'call',1,1,2,2,'SUCCEEDED',now(),
                       '[{"lot_id":"lot","credits":2,"lot_credits":10,"amount_fen":null}]',%s)""",
            (oid, actor, oid, quote, key_id),
        )
    conn.execute(
        """INSERT INTO wallet_transactions
           (id,user_id,type,available_delta,reserved_delta,billing_operation_id,billing_round,
            idempotency_key,auth_source,api_key_id)
           SELECT 'hold-'||id,user_id,'RESERVE',-2,2,id,1,'hold-'||id,'api_key',api_key_id
           FROM billing_operations WHERE api_key_id IS NOT NULL"""
    )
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


def test_company_upgrade_preserves_customer_history_and_blocks_unsafe_rollback(monkeypatch) -> None:
    require_pg_or_explicit_skip()
    monkeypatch.setenv(API_KEY_HMAC_KEY_ENV, secrets.token_urlsafe(48))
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
                    "own-lot": "old",
                    "foreign-lot": None,
                    "key-lot": None,
                    "key-quote": "old",
                    "key-conflict": None,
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
                # 同一历史终态在迁移完成后补录，也不能按当前父账号擅自补出资人。
                with conn.transaction(force_rollback=True):
                    imported = conn.execute("""
                        INSERT INTO billing_operations
                            (id,user_id,service,module,source_id,pricing_snapshot_json,
                             unit,budget_units,state,completed_at)
                        VALUES ('import','actor','analysis','analysis','import','{}',
                                'call',1,'SUCCEEDED',now()) RETURNING payer_user_id
                    """).fetchone()
                    assert imported == (None,)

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


def test_historical_keyed_video_settlements_restore_only_verified_grants(monkeypatch) -> None:
    require_pg_or_explicit_skip()
    monkeypatch.setenv(API_KEY_HMAC_KEY_ENV, secrets.token_urlsafe(48))
    dsn = create_test_database(DATABASE)
    try:
        _upgrade(dsn, BEFORE)
        with psycopg.connect(dsn) as conn:
            _seed(conn)
            _, other_key = create_api_key(conn, user_id="actor")
            conn.execute("""
                INSERT INTO billing_operations
                    (id,user_id,service,module,source_id,pricing_snapshot_json,unit,
                     budget_units,actual_units,reserved_credits,charged_credits,
                     state,completed_at,api_key_id,auth_source)
                SELECT v.oid,'actor',v.service,'viral',
                       replace(v.service,'_','-')||':'||v.prefix||':douyin:clip:'||v.oid,
                       CASE WHEN v.oid='unknown' THEN '{}' ELSE b.pricing_snapshot_json END,
                       'call',1,1,2,2,'SUCCEEDED',now(),
                       CASE WHEN v.oid<>'ordinary' THEN b.api_key_id END,
                       CASE WHEN v.oid='ordinary' THEN 'internal' ELSE 'api_key' END
                FROM billing_operations b CROSS JOIN (VALUES
                    ('detail','viral_detail','old'),('copy','viral_copy','old'),
                    ('unknown','viral_detail','old'),('other-key','viral_detail','old'),
                    ('other-round','viral_detail','old'),('bad-prefix','viral_detail','old-x'),
                    ('existing','viral_detail','actor'),('ordinary','viral_detail','old')
                ) v(oid,service,prefix) WHERE b.id='key-quote'
            """)
            conn.execute(
                """INSERT INTO wallet_transactions
                   (id,user_id,type,available_delta,reserved_delta,billing_operation_id,
                    billing_round,idempotency_key,auth_source,api_key_id)
                   SELECT 'tx-'||id,CASE WHEN id='ordinary' THEN 'old' ELSE user_id END,
                          'SETTLE',0,-2,id,CASE WHEN id='other-round' THEN 2 ELSE 1 END,
                          'tx-'||id,auth_source,CASE WHEN id='other-key' THEN %s ELSE api_key_id END
                   FROM billing_operations WHERE module='viral'""",
                (other_key.id,),
            )
            original = _facts(conn)
            grants = """SELECT operation_id,wallet_owner_id,actor_user_id,platform,video_id
                        FROM admin_video_authorizations ORDER BY 1"""
            keys = "SELECT * FROM admin_video_settlements ORDER BY settlement_id"
            original_keys = conn.execute(keys).fetchall()
            legacy = [
                ("existing", "actor", "actor", "douyin", "clip:existing"),
                ("ordinary", "old", "actor", "douyin", "clip:ordinary"),
            ]
            assert conn.execute(grants).fetchall() == legacy

        for _ in range(2):
            _upgrade(dsn, REVISION)
            with psycopg.connect(dsn) as conn:
                assert _facts(conn) == original
                assert conn.execute(grants).fetchall() == [
                    ("copy", "old", "actor", "douyin", "clip:copy"),
                    ("detail", "old", "actor", "douyin", "clip:detail"),
                    *legacy,
                ]
                assert len(conn.execute(keys).fetchall()) == len(original_keys) + 2
            _downgrade(dsn, BEFORE)
            with psycopg.connect(dsn) as conn:
                assert _facts(conn) == original
                assert conn.execute(keys).fetchall() == original_keys
                assert conn.execute(grants).fetchall() == legacy
    finally:
        drop_test_database(DATABASE)
