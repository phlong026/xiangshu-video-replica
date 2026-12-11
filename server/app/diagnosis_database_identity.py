"""发布时从实际连接识别 PostgreSQL 主库和数据库。"""

from __future__ import annotations

import sys

# 数据库 OID 区分同集群的库，启动时间使本轮操作也能检测主库重启或切换。
# 固定 public，避免在同一库内对不同 search_path 下的业务表做判定。
IDENTITY_SQL = """
SELECT control.system_identifier || ':' || db.oid || ':' ||
       (extract(epoch FROM pg_catalog.pg_postmaster_start_time()) * 1000000)::bigint
FROM pg_catalog.pg_control_system() AS control
JOIN pg_catalog.pg_database AS db ON db.datname = pg_catalog.current_database()
WHERE NOT pg_catalog.pg_is_in_recovery()
  AND pg_catalog.current_setting('transaction_read_only') = 'off'
  AND pg_catalog.current_schemas(false) = ARRAY['public']::name[]
""".strip()

REVISIONS_SQL = """
SELECT version_num, EXISTS (
    SELECT 1 FROM pg_catalog.pg_trigger
    WHERE tgrelid=pg_catalog.to_regclass('public.account_diagnosis_job_requests')
      AND tgname='account_diagnosis_m2_request_origin' AND tgenabled='O'
) AS marked FROM public.alembic_version
""".strip()


def _probe(expected: str, schema: str | None) -> None:
    import psycopg

    from app.db_pg import resolve_database_config, validate_customer_production

    config = resolve_database_config()
    validate_customer_production(config)
    if not config.dsn:
        raise ValueError
    with psycopg.connect(config.dsn, connect_timeout=5) as conn:
        row = conn.execute(IDENTITY_SQL).fetchone()
        if row is None:
            raise ValueError
        identity = row[0]
        # 持久化的只读 migrate 命令允许同主库重启，发布过程则固定本次启动。
        actual = identity if expected.count(":") == 2 else identity.rsplit(":", 1)[0]
        if actual != expected:
            raise ValueError
        if schema is not None:
            versions = conn.execute(REVISIONS_SQL).fetchall()
            if (
                versions
                != {
                    "m1": [("20261208T1100_account_diagnosis_jobs", False)],
                    "m2": [("20261208T1200_diagnosis_profile_corrections", True)],
                }[schema]
            ):
                raise ValueError


if __name__ == "__main__":
    if sys.argv[1:] == ["sql"]:
        print(IDENTITY_SQL)
    elif sys.argv[1:] == ["state"]:
        print(
            f"SELECT ({IDENTITY_SQL}) || '|' || version_num || ':' || marked::text "
            f"FROM ({REVISIONS_SQL}) AS revisions"
        )
    else:
        try:
            _probe(sys.argv[1], sys.argv[2] if len(sys.argv) == 3 else None)
        except Exception:
            # 驱动错误可能带连接配置，发布日志只保留诊断类别。
            raise SystemExit("诊断数据库身份或版本检查失败") from None
