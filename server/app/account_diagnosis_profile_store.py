"""画像纠正使用已授权报告定位账号，任务按受理版本读回不可变修订。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast

from fastapi import HTTPException
from psycopg.errors import LockNotAvailable, UndefinedTable

from app.account_diagnosis_contract import (
    DiagnosisEvidence,
    DiagnosisEvidenceGrant,
    validate_report_document,
)
from app.account_diagnosis_entitlement import wallet_owner
from app.account_diagnosis_job import (
    DiagnosisLease,
    get_task_report,
    lock_lease,
    require_v2_enabled,
)
from app.account_diagnosis_profile import (
    EvidenceUse,
    Label,
    ProfileCorrection,
    ProfileField,
    resolve_profile,
)
from app.db_portable import BusinessConnection

PROFILE_REVISION_OPTION = "profileCorrectionRevision"

PROFILE_REQUEST_FIELDS: dict[str, ProfileField] = {
    "business": "business",
    "role": "persona",
    "serviceArea": "service_area",
}
_ROLE_ALIASES = {"site_manager": "construction_lead", "official": "official_account"}


@dataclass(frozen=True)
class _ProfileScope:
    actor_id: str
    wallet_owner_id: str
    platform: Literal["douyin"]
    canonical_account_id: str


@dataclass(frozen=True)
class SavedProfileCorrection:
    field: ProfileField
    revision: int
    created_at: datetime
    label: Label[str]


@dataclass(frozen=True)
class TaskProfileCorrections:
    labels: Mapping[ProfileField, Label[str]]
    grants: tuple[DiagnosisEvidenceGrant, ...]


def _label(field: ProfileField, value: str | None, ref: str) -> Label[str]:
    if field == "persona" and value is not None:
        value = _ROLE_ALIASES.get(value, value)
    return resolve_profile((), corrections={field: ProfileCorrection(value, ref)})[field]


def _read_corrections(
    conn: BusinessConnection, scope: _ProfileScope, *, through_revision: int = (1 << 63) - 1
) -> tuple[SavedProfileCorrection, ...]:
    rows = conn.execute(
        """
        SELECT DISTINCT ON (field.key) field.key, field.value, r.revision, r.created_at
        FROM account_diagnosis_profile_corrections r
        CROSS JOIN LATERAL jsonb_each_text(r.changes) field
        WHERE r.actor_id=%s AND r.wallet_owner_id=%s AND r.platform=%s
          AND r.canonical_account_id=%s AND r.revision<=%s
        ORDER BY field.key, r.revision DESC
        """,
        (
            scope.actor_id,
            scope.wallet_owner_id,
            scope.platform,
            scope.canonical_account_id,
            through_revision,
        ),
    ).fetchall()
    correction_rows = []
    for key, value, revision, created_at in rows:
        field = cast(ProfileField, key)
        ref = f"profile-correction-{revision}-{field}"
        correction_rows.append(
            SavedProfileCorrection(field, revision, created_at, _label(field, value, ref))
        )
    return tuple(correction_rows)


def _report_scope(conn: BusinessConnection, actor_id: str, report_id: str) -> _ProfileScope:
    snapshot = get_task_report(conn, actor_id=actor_id, report_id=report_id)
    account = validate_report_document(snapshot.report).account
    return _ProfileScope(
        actor_id, wallet_owner(conn, actor_id), account.platform, account.canonicalAccountId
    )


def get_profile_corrections(
    conn: BusinessConnection, *, actor_id: str, report_id: str
) -> tuple[SavedProfileCorrection, ...]:
    scope = _report_scope(conn, actor_id, report_id)
    _lock_corrections_for_read(conn)
    return _read_corrections(conn, scope)


def _lock_corrections_for_read(conn: BusinessConnection) -> None:
    try:
        conn.execute("LOCK TABLE account_diagnosis_profile_corrections IN ACCESS SHARE MODE NOWAIT")
    except (LockNotAvailable, UndefinedTable) as exc:
        # 与实际读同一事务，避免等回退提交后再访问已删除的表。
        raise HTTPException(
            503,
            detail={"code": "ACCOUNT_DIAGNOSIS_PROFILE_UNAVAILABLE", "message": "画像暂不可读。"},
        ) from exc


def save_profile_corrections(
    conn: BusinessConnection,
    *,
    actor_id: str,
    report_id: str,
    changes: Mapping[ProfileField, str | None],
) -> tuple[SavedProfileCorrection, ...]:
    conn.execute("SELECT id FROM users WHERE id=%s FOR SHARE", (actor_id,)).fetchone()
    scope = _report_scope(conn, actor_id, report_id)
    require_v2_enabled()
    # 与任务受理共用锁，保证新任务的修订截止点有明确顺序。
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))",
        (f"account_diagnosis:v2:owner:{scope.wallet_owner_id}",),
    )
    try:
        if not changes or set(changes) - set(PROFILE_REQUEST_FIELDS.values()):
            raise ValueError("需要至少一个可纠正的画像字段")
        for field, value in changes.items():
            _label(field, value, "profile-validation")
    except ValueError as exc:
        raise HTTPException(
            422,
            detail={"code": "ACCOUNT_DIAGNOSIS_INVALID_PROFILE_CORRECTION", "message": str(exc)},
        ) from exc
    try:
        # 回退删外键还需锁住用户表。已鉴权的请求持有用户锁，不能排队等画像表。
        conn.execute(
            "LOCK TABLE account_diagnosis_profile_corrections IN ROW EXCLUSIVE MODE NOWAIT"
        )
        conn.execute(
            """
            INSERT INTO account_diagnosis_profile_corrections
                (actor_id,wallet_owner_id,platform,canonical_account_id,changes)
            VALUES (%s,%s,%s,%s,%s::jsonb)
            """,
            (
                scope.actor_id,
                scope.wallet_owner_id,
                scope.platform,
                scope.canonical_account_id,
                json.dumps(dict(changes), ensure_ascii=False),
            ),
        )
    except (LockNotAvailable, UndefinedTable) as exc:
        # 回退已持锁或已删除空表时，交由请求事务完整回滚。
        raise HTTPException(
            503,
            detail={"code": "ACCOUNT_DIAGNOSIS_PROFILE_UNAVAILABLE", "message": "画像暂不可写。"},
        ) from exc
    return _read_corrections(conn, scope)


def stamp_profile_options(
    conn: BusinessConnection,
    *,
    actor_id: str,
    wallet_owner_id: str,
    platform: str,
    request_options: Mapping[str, Any],
) -> dict[str, Any]:
    """受理锁内、原请求幂等核对之后调用，支持尚无规范账号的别名。"""
    _lock_corrections_for_read(conn)
    row = conn.execute(
        """
        SELECT max(revision) FROM account_diagnosis_profile_corrections
        WHERE actor_id=%s AND wallet_owner_id=%s AND platform=%s
        """,
        (actor_id, wallet_owner_id, platform),
    ).fetchone()
    assert row is not None
    options = dict(request_options)
    options.pop(PROFILE_REVISION_OPTION, None)
    if row[0] is not None:
        options[PROFILE_REVISION_OPTION] = int(row[0])
    return options


def collect_task_profile_corrections(
    conn: BusinessConnection, *, lease: DiagnosisLease
) -> TaskProfileCorrections:
    """通过锁定任务读本次修订，证据授权来自已保存的用户输入。"""
    job = lock_lease(conn, lease)
    canonical_id = job["canonical_account_id"]
    if not canonical_id:
        raise ValueError("须先解析诊断账号才能加载画像纠正")
    scope = _ProfileScope(job["actor_id"], job["wallet_owner_id"], job["platform"], canonical_id)
    options = job["request_options"]
    revision = options.get(PROFILE_REVISION_OPTION, 0)
    if type(revision) is not int or revision < 0:
        raise ValueError("任务画像纠正版本无效")
    inputs: dict[ProfileField, tuple[Label[str], datetime]] = (
        {
            row.field: (row.label, row.created_at)
            for row in _read_corrections(conn, scope, through_revision=revision)
        }
        if revision
        else {}
    )
    inline = options.get("profile")
    if isinstance(inline, dict):
        for key, field in PROFILE_REQUEST_FIELDS.items():
            if key not in inline:
                continue
            ref = f"profile-request-{field}"
            value = inline[key]
            try:
                if value is not None and not isinstance(value, str):
                    raise ValueError("用户提供的画像值格式无效")
                label = _label(field, value, ref)
            except ValueError:
                # 旧任务可能带自由文本主营，其证据仍应可查。
                label = Label(
                    "unknown",
                    evidence=(EvidenceUse(ref, "user"),),
                    missing_reason="unrecognized_user_label",
                )
            inputs[field] = label, job["created_at"]

    grants = tuple(
        DiagnosisEvidenceGrant(
            report_id=job["report_id"],
            task_id=lease.task_id,
            owner_id=scope.wallet_owner_id,
            target_account_id=scope.canonical_account_id,
            evidence=DiagnosisEvidence(
                evidenceId=label.evidence_refs[0],
                platform=scope.platform,
                canonicalAccountId=scope.canonical_account_id,
                source="authorized",
                capturedAt=created_at,
                coveredFields=("profileCorrection", field),
            ),
        )
        for field, (label, created_at) in inputs.items()
    )
    return TaskProfileCorrections({field: label for field, (label, _) in inputs.items()}, grants)
