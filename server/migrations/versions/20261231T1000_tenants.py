"""白标公司任期、期限凭据和不可变付款主体。"""

from alembic import op

revision = "20261231T1000_tenants"
down_revision = "20261227T1300_merge_admin_billing"
branch_labels = None
depends_on = None


def _video_settlement(owner: str) -> None:
    # 兼容旧版本回退，函数体与原修订保持一致。持钥人和实际出资人可能不同。
    op.execute(f"""
        CREATE OR REPLACE FUNCTION insert_admin_video_settlements()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            -- 新流水已经给出非空钱包主体，无需再回查流水与当前父账户。
            INSERT INTO admin_video_settlements
            SELECT w.id,o.id,{owner},k.platform,k.video_id
            FROM incoming w JOIN billing_operations o ON o.id=w.billing_operation_id
            CROSS JOIN LATERAL admin_video_key_parts(o.service,o.source_id,{owner}) k
            WHERE w.type='SETTLE' AND w.billing_operation_id IS NOT NULL
              AND o.user_id IS NOT NULL AND o.service IN ('viral_detail','viral_copy');
            RETURN NULL;
        END $$;
    """)


def upgrade() -> None:
    op.execute("""
CREATE TABLE tenants (
    id text PRIMARY KEY REFERENCES users(id),
    slug text NOT NULL UNIQUE CHECK (slug ~ '^[a-z0-9][a-z0-9-]{1,39}$'),
    name text NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 48),
    status text NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE','SUSPENDED')),
    valid_until timestamptz NOT NULL,
    renewal_requested_at timestamptz,
    logo_png bytea CHECK (octet_length(logo_png) BETWEEN 1 AND 524288),
    primary_color text CHECK (primary_color ~ '^#[0-9a-fA-F]{6}$'),
    login_title text CHECK (length(login_title) <= 64),
    login_description text CHECK (length(login_description) <= 140),
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ix_tenants_expiry ON tenants(valid_until) WHERE status='ACTIVE';
CREATE TABLE tenant_memberships (
    user_id text PRIMARY KEY REFERENCES users(id),
    tenant_id text NOT NULL REFERENCES tenants(id),
    member_type text NOT NULL CHECK (member_type IN ('ADMIN','EMPLOYEE')),
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz
);
CREATE UNIQUE INDEX uq_tenant_admin ON tenant_memberships(tenant_id)
    WHERE member_type='ADMIN' AND revoked_at IS NULL;
CREATE INDEX ix_tenant_memberships ON tenant_memberships(tenant_id,user_id);
CREATE TABLE tenant_renewals (
    reference text PRIMARY KEY CHECK (length(btrim(reference)) BETWEEN 1 AND 80),
    tenant_id text NOT NULL REFERENCES tenants(id),
    actor_user_id text NOT NULL REFERENCES users(id),
    previous_until timestamptz,
    valid_until timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (valid_until > created_at AND (previous_until IS NULL OR valid_until > previous_until))
);
CREATE INDEX ix_tenant_renewals ON tenant_renewals(tenant_id,created_at DESC);
CREATE TABLE tenant_admin_sessions (
    user_id text PRIMARY KEY REFERENCES tenant_memberships(user_id),
    session_digest text NOT NULL UNIQUE,
    password_digest text NOT NULL,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (expires_at > created_at)
);

-- 续期单先做行隔离。运行角色不得为超级用户或 BYPASSRLS。
ALTER TABLE tenant_renewals ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenant_renewals FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_renewal_scope ON tenant_renewals
    USING (tenant_id = nullif(current_setting('app.company_id', true), ''))
    WITH CHECK (tenant_id = nullif(current_setting('app.company_id', true), ''));

-- 同一事务先建主体，再开管理员。换管时允许暂时没有管理员，提交时必须恰有一位。
CREATE FUNCTION tenant_require_admin() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE org text;
BEGIN
    IF TG_TABLE_NAME = 'tenants' THEN
        org := NEW.id;
    ELSE
        org := NEW.tenant_id;
    END IF;
    IF NOT EXISTS (
        SELECT FROM tenant_memberships m JOIN users u ON u.id=m.user_id
        WHERE m.tenant_id=org AND m.revoked_at IS NULL AND m.member_type='ADMIN'
          AND u.is_active=1
    ) OR NOT EXISTS (
        SELECT FROM users u JOIN wallets w ON w.user_id=u.id
        WHERE u.id=org AND u.role='customer' AND u.account_type='MASTER'
          AND u.password_hash IS NULL
    ) THEN
        RAISE EXCEPTION '公司缺少独立钱包或有效管理员' USING ERRCODE='23514';
    END IF;
    RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER tenant_open_guard AFTER INSERT ON tenants
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION tenant_require_admin();
CREATE CONSTRAINT TRIGGER tenant_handover_guard AFTER INSERT OR UPDATE ON tenant_memberships
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION tenant_require_admin();

CREATE FUNCTION tenant_guard_member() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='DELETE' OR (TG_OP='UPDATE' AND (
        (NEW.tenant_id, NEW.user_id, NEW.member_type, NEW.created_at)
        IS DISTINCT FROM (OLD.tenant_id, OLD.user_id, OLD.member_type, OLD.created_at)
        OR OLD.revoked_at IS NOT NULL)) THEN
        RAISE EXCEPTION '不得重写成员归属或恢复已结束的任期' USING ERRCODE='23514';
    END IF;
    PERFORM FROM users WHERE id=NEW.user_id AND parent_user_id=NEW.tenant_id
        AND account_type='SUB' AND role='customer' FOR SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION '成员和付款账号不匹配' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER tenant_member_guard BEFORE INSERT OR UPDATE OR DELETE ON tenant_memberships
    FOR EACH ROW EXECUTE FUNCTION tenant_guard_member();

CREATE FUNCTION tenant_guard_user() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (EXISTS (SELECT FROM tenants WHERE id=OLD.id) AND (
            NEW.password_hash IS NOT NULL OR NEW.role <> 'customer'
            OR NEW.account_type <> 'MASTER'))
        OR (EXISTS (SELECT FROM tenant_memberships WHERE user_id=OLD.id) AND (
            NEW.parent_user_id IS DISTINCT FROM OLD.parent_user_id
            OR NEW.role <> 'customer' OR NEW.account_type <> 'SUB')) THEN
        RAISE EXCEPTION '不得将公司付款账号改为登录账号或更改任期归属' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER tenant_user_guard BEFORE UPDATE OF password_hash,role,account_type,parent_user_id
    ON users FOR EACH ROW EXECUTE FUNCTION tenant_guard_user();

ALTER TABLE billing_operations ADD COLUMN payer_user_id text REFERENCES users(id);
CREATE INDEX ix_billing_payer_created ON billing_operations(payer_user_id,created_at DESC)
    WHERE payer_user_id IS NOT NULL;
-- 非持钥的预占行直接记录钱包。持钥流水属于持钥人，只认资金批次或受理时的报价。
-- ADD COLUMN 已在同一事务获得排他锁。回填期间由更窄的守卫禁止改写任何旧列。
CREATE FUNCTION tenant_payer_backfill_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP<>'UPDATE' OR OLD.payer_user_id IS NOT NULL OR NEW.payer_user_id IS NULL
       OR (to_jsonb(OLD)-'payer_user_id') IS DISTINCT FROM (to_jsonb(NEW)-'payer_user_id') THEN
        RAISE EXCEPTION '只允许补记已核对的原付款钱包';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER tenant_backfill_guard BEFORE UPDATE OR DELETE ON billing_operations
    FOR EACH ROW EXECUTE FUNCTION tenant_payer_backfill_only();
ALTER TABLE billing_operations DISABLE TRIGGER trg_billing_operations_immutable;
WITH historical AS (
    SELECT id,api_key_id,
      CASE WHEN pg_input_is_valid(funding_json,'jsonb') THEN funding_json::jsonb END AS funding,
      CASE WHEN pg_input_is_valid(pricing_snapshot_json,'jsonb')
           THEN pricing_snapshot_json::jsonb END AS snapshot
    FROM billing_operations WHERE user_id IS NOT NULL
), evidence AS (
    SELECT b.id, w.user_id AS payer FROM billing_operations b
      JOIN wallet_transactions w ON w.billing_operation_id=b.id
      WHERE w.type='RESERVE' AND b.api_key_id IS NULL AND w.api_key_id IS NULL
    UNION ALL
    SELECT b.id, l.user_id FROM historical b
      CROSS JOIN LATERAL jsonb_array_elements(
          CASE WHEN jsonb_typeof(b.funding)='array' THEN b.funding END
      ) f
      JOIN billing_credit_lots l ON l.id=f->>'lot_id'
    UNION ALL
    SELECT b.id, u.id FROM historical b
      JOIN users u ON u.id=b.snapshot->>'quote_wallet_owner_id'
), verified AS (
    SELECT id,min(payer) AS payer FROM evidence GROUP BY id HAVING count(DISTINCT payer)=1
)
UPDATE billing_operations b SET payer_user_id=v.payer FROM verified v
WHERE b.id=v.id AND b.user_id IS NOT NULL AND (b.state<>'PENDING' OR EXISTS (
    SELECT FROM historical h WHERE h.id=b.id AND jsonb_typeof(h.funding)='array'
        AND jsonb_typeof(h.snapshot)='object'
));
ALTER TABLE billing_operations ENABLE TRIGGER trg_billing_operations_immutable;
DROP TRIGGER tenant_backfill_guard ON billing_operations;
DROP FUNCTION tenant_payer_backfill_only();

CREATE FUNCTION tenant_guard_payer() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='UPDATE' AND OLD.payer_user_id IS NOT NULL
        AND (OLD.payer_user_id,OLD.user_id) IS DISTINCT FROM (NEW.payer_user_id,NEW.user_id) THEN
        RAISE EXCEPTION '不得更改原账单归属' USING ERRCODE='23514';
    END IF;
    IF TG_OP='INSERT' AND NEW.user_id IS NOT NULL THEN
        SELECT coalesce(parent_user_id,id) INTO NEW.payer_user_id FROM users
            WHERE id=NEW.user_id AND (NEW.payer_user_id IS NULL OR
                NEW.payer_user_id=coalesce(parent_user_id,id)) FOR SHARE;
        IF NOT FOUND THEN
            RAISE EXCEPTION '受理与付款主体不匹配' USING ERRCODE='23514';
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER tenant_payer_guard BEFORE INSERT OR UPDATE OF payer_user_id,user_id
    ON billing_operations FOR EACH ROW EXECUTE FUNCTION tenant_guard_payer();
""")

    _video_settlement("o.payer_user_id")


def downgrade() -> None:
    _video_settlement("w.user_id")
    op.execute("""
DO $$ BEGIN
    IF EXISTS (SELECT FROM tenants) OR EXISTS (
        SELECT FROM billing_operations b JOIN users u ON u.id=b.user_id
        WHERE b.state='PENDING' AND b.reserved_credits>0
          AND b.payer_user_id IS DISTINCT FROM coalesce(u.parent_user_id,u.id)
    ) THEN
        RAISE EXCEPTION '存在公司数据或不可回退的在途费用，请恢复经核对的备份';
    END IF;
END $$;
DROP TRIGGER tenant_payer_guard ON billing_operations;
DROP FUNCTION tenant_guard_payer();
ALTER TABLE billing_operations DROP COLUMN payer_user_id;
DROP TRIGGER tenant_user_guard ON users;
DROP FUNCTION tenant_guard_user();
DROP TABLE tenant_admin_sessions, tenant_renewals, tenant_memberships, tenants;
DROP FUNCTION tenant_guard_member(), tenant_require_admin();
""")
