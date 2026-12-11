"""识别可回读的账号诊断库，避免把同 revision 的旧预览当成已验库。"""

from __future__ import annotations

import sys
from typing import Literal

from fastapi import HTTPException

from app.db_portable import BusinessConnection

M1_HEAD = "20261208T1100_account_diagnosis_jobs"
M2_HEAD = "20261208T1200_diagnosis_profile_corrections"
M2_COVER_MERGE_HEAD = "20261211T1100_m2_cover_merge"
R07_HEAD = "20261208T1300_diagnosis_peer_bindings"
R07_COVER_MERGE_HEAD = "20261211T1200_r07_cover_merge"
# 同名预览 revision 没有原子来源标记。检查实际生效的触发器，不信镜像标签或版本号本身。
M2_PROVENANCE_SQL = """
    EXISTS (
        SELECT 1 FROM pg_trigger
        WHERE tgrelid=to_regclass('account_diagnosis_job_requests')
          AND tgname='account_diagnosis_m2_request_origin' AND tgenabled='O'
    )
"""


def diagnosis_schema(conn: BusinessConnection) -> Literal["m1", "m2"] | None:
    rows = conn.execute(
        f"""SELECT version_num, {M2_PROVENANCE_SQL}, EXISTS (
            SELECT 1 FROM pg_attribute
            WHERE attrelid=to_regclass('account_diagnosis_job_reports')
              AND attname='peer_bindings' AND NOT attisdropped
              AND atttypid='jsonb'::regtype
        ) FROM alembic_version"""
    ).fetchall()
    if len(rows) == 1:
        version, marked, peer_bindings = rows[0]
        if version == M1_HEAD and not marked:
            return "m1"
        if marked and (
            version in (M2_HEAD, M2_COVER_MERGE_HEAD)
            or (version in (R07_HEAD, R07_COVER_MERGE_HEAD) and peer_bindings)
        ):
            return "m2"
    return None


def require_diagnosis_schema(conn: BusinessConnection) -> Literal["m1", "m2"]:
    schema = diagnosis_schema(conn)
    if schema is None:
        raise HTTPException(
            503,
            detail={"code": "ACCOUNT_DIAGNOSIS_SCHEMA_UNAVAILABLE", "message": "诊断库暂不可用。"},
        )
    return schema


if __name__ == "__main__":
    from app.db_pg import pg_transaction

    if len(sys.argv) != 2 or sys.argv[1] not in ("m1", "m2"):
        raise SystemExit("须指定预期的诊断库版本 m1 或 m2")
    with pg_transaction() as raw_conn:
        if diagnosis_schema(BusinessConnection.postgres(raw_conn)) != sys.argv[1]:
            raise SystemExit("诊断库版本或请求来源不匹配")
