"""账号诊断 V2 的 PostgreSQL 受理、授权、快照与财务终态。"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, Protocol, cast
from uuid import uuid4

from fastapi import HTTPException

from app.account_diagnosis import DAILY_TARGET_LIMIT, SERVICE
from app.account_diagnosis_contract import DiagnosisEvidenceGrant, DiagnosisReportDocumentV2
from app.account_diagnosis_entitlement import (
    claim_free_quota,
    current_device_id,
    has_paid_package,
    member_required_error,
    release_free_quota,
    wallet_owner,
)
from app.account_diagnosis_schema import diagnosis_schema, require_diagnosis_schema
from app.account_link import AccountLinkError, AccountTarget, parse_account_target
from app.billing_catalog import credits_from_snapshot, read_tariff, retail_snapshot
from app.db_portable import BusinessConnection, BusinessRow
from app.sub_account_permissions import enforce_sub_account_feature
from app.usage_billing import accept_operation, finish_operation

V2_ENABLED_ENV = "VIDEO_REPLICA_ACCOUNT_DIAGNOSIS_V2_ENABLED"
DEFAULT_CONFIG_VERSION = "v2-m1"
SCHEMA_VERSION = 2
PHASES = ("snapshot", "own_analysis", "benchmark", "reference_analysis", "synthesis", "action_plan")
TaskStatus = Literal["QUEUED", "RUNNING", "SUCCEEDED", "PARTIAL", "FAILED", "CANCELED"]
TerminalStatus = Literal["SUCCEEDED", "PARTIAL", "FAILED", "CANCELED"]
PhaseStatus = Literal["pending", "running", "succeeded", "skipped", "failed"]
Disposition = Literal["created", "in_flight", "idempotent", "cached"]
ReferenceResumeMode = Literal["fixed", "versioned"]
ACTIVE = ("QUEUED", "RUNNING")
_CACHE_HOURS = 24
_DEADLINE_MINUTES = 20


@dataclass(frozen=True)
class DiagnosisQuote:
    enabled: bool
    free_quota: bool
    member: bool
    price_credits: int | None


@dataclass(frozen=True)
class DiagnosisPhase:
    name: str
    status: PhaseStatus
    processed: int
    target: int | None
    started_at: datetime | None
    completed_at: datetime | None
    error_code: str | None
    retryable: bool


@dataclass(frozen=True)
class DiagnosisTask:
    id: str
    status: TaskStatus
    phases: tuple[DiagnosisPhase, ...]
    report_id: str
    report_available: bool
    error_code: str | None
    retryable: bool
    missing_reasons: tuple[str, ...]
    quoted_credits: int
    billed_credits: int
    is_free: bool
    config_version: str
    created_at: datetime
    completed_at: datetime | None


@dataclass(frozen=True)
class TaskSubmission:
    task: DiagnosisTask
    disposition: Disposition


@dataclass(frozen=True)
class DiagnosisReportSnapshot:
    task_id: str
    report_id: str
    snapshot_id: str
    source_task_id: str
    version: int
    kind: Literal["basic", "final"]
    report: dict[str, Any]
    config_version: str
    created_at: datetime


@dataclass(frozen=True)
class DiagnosisLease:
    task_id: str
    report_id: str
    token: str
    worker_id: str
    target: AccountTarget
    actor_id: str
    wallet_owner_id: str
    config_version: str
    request_options: dict[str, Any]
    reference_resume_mode: ReferenceResumeMode | None = None


class ReportPayload(Protocol):
    @property
    def report(self) -> DiagnosisReportDocumentV2: ...

    @property
    def grants(self) -> Sequence[DiagnosisEvidenceGrant]: ...


class LeaseLost(RuntimeError):
    """过期或被替换的执行者没有任何写权限。"""


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, detail={"code": code, "message": message})


def _task_not_found() -> HTTPException:
    return _error(404, "ACCOUNT_DIAGNOSIS_TASK_NOT_FOUND", "任务不存在。")


def _report_not_found() -> HTTPException:
    return _error(404, "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND", "报告不存在或尚未就绪。")


def _daily_limit() -> HTTPException:
    return _error(
        429, "ACCOUNT_DIAGNOSIS_DAILY_LIMIT", f"同一账号每天最多诊断 {DAILY_TARGET_LIMIT} 次。"
    )


def _in_progress() -> HTTPException:
    return _error(409, "ACCOUNT_DIAGNOSIS_IN_PROGRESS", "已有一个诊断正在处理，请稍后再试。")


def _price_changed() -> HTTPException:
    return _error(409, "ACCOUNT_DIAGNOSIS_QUOTE_CHANGED", "积分报价已改变，请重新确认。")


def v2_enabled() -> bool:
    return os.environ.get(V2_ENABLED_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def require_v2_enabled() -> None:
    if not v2_enabled():
        raise _error(503, "ACCOUNT_DIAGNOSIS_V2_DISABLED", "新版账号诊断暂未开放。")


def _json(value: object) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")
    )


def _fingerprint(value: object) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _pricing(conn: BusinessConnection, owner: str) -> dict[str, object] | None:
    tariff = read_tariff(conn, SERVICE)
    if tariff is None or not tariff.enabled or not tariff.unit_credits:
        return None
    snapshot = retail_snapshot(conn, SERVICE, 1, user_id=owner)
    if not snapshot["enabled"] or Decimal(str(snapshot["unit_credits"])) <= 0:
        return None
    return snapshot


def quote_task(conn: BusinessConnection, *, actor_id: str) -> DiagnosisQuote:
    enforce_sub_account_feature(conn, actor_id=actor_id, service=SERVICE)
    schema = require_diagnosis_schema(conn)
    owner = wallet_owner(conn, actor_id)
    device = current_device_id(conn, actor_id)
    held = conn.execute(
        "SELECT 1 FROM account_diagnosis_free_grants WHERE user_id=%s OR device_id=%s LIMIT 1",
        (owner, device),
    ).fetchone()
    snapshot = _pricing(conn, owner)
    return DiagnosisQuote(
        enabled=schema == "m2" and v2_enabled() and snapshot is not None,
        free_quota=held is None,
        member=has_paid_package(conn, owner),
        price_credits=credits_from_snapshot(snapshot, 1) if snapshot is not None else None,
    )


def _read_task(conn: BusinessConnection, task_id: str) -> DiagnosisTask:
    row = conn.execute(
        """
        SELECT j.*, (SELECT jsonb_agg(to_jsonb(p) - 'checkpoint' ORDER BY p.position)
            FROM account_diagnosis_job_phases p WHERE p.task_id=j.id) AS phases
        FROM account_diagnosis_jobs j WHERE id=%s
        """,
        (task_id,),
    ).fetchone()
    if row is None:
        raise _task_not_found()
    phase_rows = cast(list[dict[str, Any]], row["phases"])
    phases = tuple(
        DiagnosisPhase(
            PHASES[phase["position"]],
            phase["status"],
            phase["processed"],
            phase["target"],
            datetime.fromisoformat(phase["started_at"]) if phase["started_at"] else None,
            datetime.fromisoformat(phase["completed_at"]) if phase["completed_at"] else None,
            phase["error_code"],
            phase["retryable"],
        )
        for phase in phase_rows
    )
    missing = tuple(
        dict.fromkeys(
            code
            for code in (row["error_code"], *(phase.error_code for phase in phases))
            if code and code != "ACCOUNT_DIAGNOSIS_CACHE_REUSED"
        )
    )
    return DiagnosisTask(
        row["id"],
        row["status"],
        phases,
        row["report_id"],
        row["report_snapshot_id"] is not None,
        row["error_code"],
        row["retryable"],
        missing,
        row["quoted_credits"],
        row["billed_credits"],
        row["is_free"],
        row["config_version"],
        row["created_at"],
        row["completed_at"],
    )


def _scoped_task(
    conn: BusinessConnection, *, actor_id: str, task_id: str, lock: bool = False
) -> BusinessRow:
    enforce_sub_account_feature(conn, actor_id=actor_id, service=SERVICE)
    params = (task_id, actor_id, wallet_owner(conn, actor_id))
    sql = "SELECT * FROM account_diagnosis_jobs WHERE id=%s AND actor_id=%s AND wallet_owner_id=%s"
    row = conn.execute(sql + " FOR UPDATE" if lock else sql, params).fetchone()
    if row is None:
        raise _task_not_found()
    require_diagnosis_schema(conn)
    return cast(BusinessRow, row)


def get_task(conn: BusinessConnection, *, actor_id: str, task_id: str) -> DiagnosisTask:
    _scoped_task(conn, actor_id=actor_id, task_id=task_id)
    return _read_task(conn, task_id)


def get_task_report(
    conn: BusinessConnection, *, actor_id: str, report_id: str
) -> DiagnosisReportSnapshot:
    enforce_sub_account_feature(conn, actor_id=actor_id, service=SERVICE)
    row = conn.execute(
        """
        SELECT j.id AS task_id, r.id, r.source_task_id, r.version, r.kind, r.report_json,
               r.created_at, source.config_version
        FROM account_diagnosis_jobs j
        JOIN account_diagnosis_job_reports r ON r.id=j.report_snapshot_id
        JOIN account_diagnosis_jobs source ON source.id=r.source_task_id
            AND source.actor_id=j.actor_id AND source.wallet_owner_id=j.wallet_owner_id
            AND source.platform=j.platform AND source.schema_version=j.schema_version
            AND source.config_version=j.config_version AND source.options_hash=j.options_hash
        WHERE j.report_id=%s AND j.actor_id=%s AND j.wallet_owner_id=%s
          AND (j.id=source.id OR (j.canonical_account_id=source.canonical_account_id
              AND source.status='SUCCEEDED' AND r.kind='final'))
        """,
        (report_id, actor_id, wallet_owner(conn, actor_id)),
    ).fetchone()
    if row is None:
        raise _report_not_found()
    require_diagnosis_schema(conn)
    return DiagnosisReportSnapshot(
        row["task_id"],
        report_id,
        row["id"],
        row["source_task_id"],
        row["version"],
        row["kind"],
        row["report_json"],
        row["config_version"],
        row["created_at"],
    )


def prepare_authorized_peer_png(
    conn: BusinessConnection, *, actor_id: str, snapshot: DiagnosisReportSnapshot, evidence_id: str
) -> Callable[[], bytes | None] | None:
    """解析已授权的快照和存储，提交事务后再执行返回的读图操作。"""
    from app.account_diagnosis_media_analysis import EvidenceScope
    from app.account_diagnosis_peer_evidence import DiagnosisPeerEvidenceCheckpoint
    from app.account_diagnosis_r07 import (
        PrivatePeerEvidence,
        read_peer_image,
        verify_source_queries,
    )
    from app.account_diagnosis_r07_authority import fixed_reference_authority
    from app.media_routes import storage_for_asset
    from app.media_tools import MediaToolFailed, MediaToolUnavailable, MediaValidationFailed
    from app.storage import StorageBackendUnavailable

    unreadable = (
        OSError,
        ValueError,
        StorageBackendUnavailable,
        HTTPException,
        MediaToolFailed,
        MediaToolUnavailable,
        MediaValidationFailed,
    )
    try:
        authorized = get_task_report(conn, actor_id=actor_id, report_id=snapshot.report_id)
        if (authorized.snapshot_id, authorized.version) != (snapshot.snapshot_id, snapshot.version):
            return None
        row = conn.execute(
            "SELECT r.peer_bindings, j.report_id, j.wallet_owner_id, j.canonical_account_id "
            "FROM account_diagnosis_job_reports r "
            "JOIN account_diagnosis_jobs j ON j.id=r.source_task_id "
            "WHERE r.id=%s AND r.source_task_id=%s AND r.version=%s AND j.actor_id=%s",
            (authorized.snapshot_id, authorized.source_task_id, authorized.version, actor_id),
        ).fetchone()
        if row is None or not isinstance(row[0], dict):
            return None
        stage = DiagnosisPeerEvidenceCheckpoint.model_validate(row[0].get("peerEvidence"))
        private = PrivatePeerEvidence.model_validate(row[0].get("peerPrivate"))
        if (
            stage.actorId,
            stage.taskId,
            stage.reportId,
            stage.walletOwnerId,
            stage.canonicalAccountId,
        ) != (
            actor_id,
            authorized.source_task_id,
            row[1],
            row[2],
            row[3],
        ):
            return None
        binding = stage.frameBindings.get(evidence_id)
        proof = private.images.get(evidence_id)
        if binding is None or proof is None or proof.evidence.evidence_id != evidence_id:
            return None
        scope = EvidenceScope(row[1], authorized.source_task_id, row[2], row[3])
        relevant = private.model_copy(
            update={
                "sources": {
                    ref: source
                    for ref, source in private.sources.items()
                    if source.query.original == proof.original
                },
                "queries": [
                    entry for entry in private.queries if entry.query.original == proof.original
                ],
            }
        )
        storage = storage_for_asset(conn, proof.original.storage_uri)
    except unreadable:
        return None

    def read_png() -> bytes | None:
        try:
            authority = fixed_reference_authority(versioned=private.versioned)
            if authority is None:
                return None
            verify_source_queries(relevant, scope=scope, actor_id=actor_id, authority=authority)
            return read_peer_image(
                binding,
                proof,
                scope=scope,
                actor_id=actor_id,
                authority=authority,
                resolve_storage=lambda _: storage,
            )
        except unreadable:
            return None

    return read_png


def active_job(conn: BusinessConnection, owner: str) -> BusinessRow | None:
    row = conn.execute(
        "SELECT * FROM account_diagnosis_jobs WHERE wallet_owner_id=%s "
        "AND status IN ('QUEUED','RUNNING')",
        (owner,),
    ).fetchone()
    return cast(BusinessRow | None, row)


def _known_canonical(
    conn: BusinessConnection, *, actor_id: str, owner: str, target: AccountTarget
) -> str | None:
    if target.sec_uid:
        return target.sec_uid
    row = conn.execute(
        """
        SELECT canonical_account_id FROM account_diagnosis_jobs
        WHERE actor_id=%s AND wallet_owner_id=%s AND platform=%s AND account_handle=%s
          AND canonical_account_id IS NOT NULL
          AND created_at > clock_timestamp() - (%s * interval '1 hour')
        ORDER BY created_at DESC, id DESC LIMIT 1
        """,
        (actor_id, owner, target.platform, target.unique_id, _CACHE_HOURS),
    ).fetchone()
    return str(row[0]) if row else None


def _cached_task(
    conn: BusinessConnection,
    *,
    actor_id: str,
    owner: str,
    platform: str,
    canonical: str | None,
    config_version: str,
    options_hash: str,
) -> BusinessRow | None:
    if canonical is None:
        return None
    row = conn.execute(
        """
        SELECT j.id, j.report_snapshot_id
        FROM account_diagnosis_jobs j
        JOIN account_diagnosis_job_reports r ON r.id=j.report_snapshot_id
          AND r.source_task_id=j.id AND r.kind='final'
        WHERE j.actor_id=%s AND j.wallet_owner_id=%s AND j.platform=%s
          AND j.canonical_account_id=%s AND j.schema_version=%s AND j.config_version=%s
          AND j.options_hash=%s AND j.status='SUCCEEDED' AND j.cached_from_task_id IS NULL
          AND j.completed_at > clock_timestamp() - (%s * interval '1 hour')
        ORDER BY j.completed_at DESC, j.id DESC LIMIT 1
        """,
        (
            actor_id,
            owner,
            platform,
            canonical,
            SCHEMA_VERSION,
            config_version,
            options_hash,
            _CACHE_HOURS,
        ),
    ).fetchone()
    return cast(BusinessRow | None, row)


def _target_count(
    conn: BusinessConnection,
    *,
    owner: str,
    platform: str,
    target_key: str,
    canonical: str | None,
    handle: str | None,
    exclude: str | None = None,
) -> int:
    row = conn.execute(
        """
        SELECT (
            SELECT count(*) FROM account_diagnosis_jobs
            WHERE wallet_owner_id=%s AND platform=%s
              AND created_at >= date_trunc('day', clock_timestamp())
              AND id IS DISTINCT FROM %s AND cached_from_task_id IS NULL
              AND (target_key=%s OR canonical_account_id=%s OR account_handle=%s)
        ) + (
            SELECT count(*) FROM account_diagnosis_reports
            WHERE wallet_owner_id=%s AND platform=%s AND status='SUCCEEDED'
              AND created_at >= date_trunc('day', clock_timestamp())
              AND (sec_user_id=%s OR unique_id=%s)
        )
        """,
        (
            owner,
            platform,
            exclude,
            target_key,
            canonical,
            handle,
            owner,
            platform,
            canonical,
            handle,
        ),
    ).fetchone()
    assert row is not None
    return int(row[0])


def _remember_request(
    conn: BusinessConnection, actor_id: str, owner: str, key: str, fingerprint: str, task_id: str
) -> None:
    conn.execute(
        "INSERT INTO account_diagnosis_job_requests "
        "(actor_id,wallet_owner_id,request_key,fingerprint,task_id) VALUES (%s,%s,%s,%s,%s)",
        (actor_id, owner, key, fingerprint, task_id),
    )


def submit_task(
    conn: BusinessConnection,
    *,
    actor_id: str,
    input_text: str,
    platform: str,
    idempotency_key: str,
    config_version: str,
    max_credits: int,
    request_options: dict[str, Any] | None = None,
    legacy_request_options: dict[str, Any] | None = None,
) -> TaskSubmission:
    """受理、钱包和任务都在 API 的同一个短事务，解析不产生外呼。"""
    if platform != "douyin":
        raise _error(422, "ACCOUNT_DIAGNOSIS_UNSUPPORTED_PLATFORM", "目前仅支持抖音账号诊断。")
    if len(input_text) > 2000:
        raise _error(422, "ACCOUNT_DIAGNOSIS_INVALID_INPUT", "账号输入过长。")
    try:
        target = parse_account_target(input_text)
    except AccountLinkError as exc:
        raise _error(exc.status_code, exc.code, exc.message) from exc
    except ValueError as exc:
        raise _error(422, "ACCOUNT_DIAGNOSIS_INVALID_INPUT", "账号链接格式不有效。") from exc
    key = idempotency_key.strip()
    if not key or len(key) > 128:
        raise _error(422, "ACCOUNT_DIAGNOSIS_INVALID_IDEMPOTENCY_KEY", "请求标识不有效。")
    if (
        not config_version
        or len(config_version) > 128
        or type(max_credits) is not int
        or max_credits < 0
    ):
        raise _error(422, "ACCOUNT_DIAGNOSIS_INVALID_QUOTE", "诊断版本或确认积分不有效。")
    options_json = _json(request_options or {})
    if len(options_json.encode()) > 16_384:
        raise _error(422, "ACCOUNT_DIAGNOSIS_INVALID_OPTIONS", "诊断选项过长。")
    options_hash = _fingerprint(json.loads(options_json))
    fingerprint = _fingerprint(
        (platform, target.identity, SCHEMA_VERSION, config_version, options_hash)
    )
    enforce_sub_account_feature(conn, actor_id=actor_id, service=SERVICE)
    # 禁用或转挂账户时，已预留的款仍应由原付款账户收尾。
    conn.execute("SELECT id FROM users WHERE id=%s FOR SHARE", (actor_id,)).fetchone()
    owner = wallet_owner(conn, actor_id)
    schema = require_diagnosis_schema(conn)
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"account_diagnosis:v2:owner:{owner}",)
    )
    previous = conn.execute(
        "SELECT actor_id, fingerprint, task_id FROM account_diagnosis_job_requests "
        "WHERE wallet_owner_id=%s AND request_key=%s",
        (owner, key),
    ).fetchone()
    if previous is not None:
        if previous["actor_id"] != actor_id:
            raise _task_not_found()
        saved_fingerprint = previous["fingerprint"]
        if saved_fingerprint.startswith("m1:") and legacy_request_options is not None:
            # 仅对迁移确认的 M1 请求沿用旧规范，保留 M2 的显式未知。
            legacy_hash = _fingerprint(legacy_request_options)
            expected = _fingerprint(
                (platform, target.identity, SCHEMA_VERSION, config_version, legacy_hash)
            )
            matches = saved_fingerprint == f"m1:{expected}"
        else:
            matches = saved_fingerprint in (f"m1:{fingerprint}", f"m2:{fingerprint}")
        if not matches:
            raise _error(409, "ACCOUNT_DIAGNOSIS_IDEMPOTENCY_CONFLICT", "请求标识已用于其他诊断。")
        return TaskSubmission(_read_task(conn, previous["task_id"]), "idempotent")
    require_v2_enabled()
    if schema != "m2":
        raise _error(503, "ACCOUNT_DIAGNOSIS_SCHEMA_UNAVAILABLE", "诊断库暂不可用。")
    versioned_fingerprint = f"m2:{fingerprint}"
    pricing = _pricing(conn, owner)
    if pricing is None:
        raise _error(503, "ACCOUNT_DIAGNOSIS_NOT_CONFIGURED", "账号诊断暂未开放，请联系管理员。")
    from app.account_diagnosis_profile_store import stamp_profile_options

    # 原请求指纹固定重试身份，服务端修订只影响新任务的采集与缓存。
    effective_options = stamp_profile_options(
        conn,
        actor_id=actor_id,
        wallet_owner_id=owner,
        platform=platform,
        request_options=request_options or {},
    )
    options_json = _json(effective_options)
    options_hash = _fingerprint(effective_options)
    canonical = _known_canonical(conn, actor_id=actor_id, owner=owner, target=target)
    cached = _cached_task(
        conn,
        actor_id=actor_id,
        owner=owner,
        platform=platform,
        canonical=canonical,
        config_version=config_version,
        options_hash=options_hash,
    )
    if cached is not None:
        _remember_request(conn, actor_id, owner, key, versioned_fingerprint, cached["id"])
        return TaskSubmission(_read_task(conn, cached["id"]), "cached")
    # V1 持同一把锁跨同步外呼；不能让 V2 的受理等这个长事务。
    legacy_lock = conn.execute(
        "SELECT pg_try_advisory_xact_lock(hashtext(%s))", (f"account_diagnosis:owner:{owner}",)
    ).fetchone()
    if legacy_lock is None or not legacy_lock[0]:
        raise _in_progress()
    existing = active_job(conn, owner)
    if existing is not None:
        same_target = existing["target_key"] == target.identity or (
            canonical is not None and existing["canonical_account_id"] == canonical
        )
        if (
            existing["actor_id"] != actor_id
            or not same_target
            or existing["config_version"] != config_version
            or existing["options_hash"] != options_hash
        ):
            raise _in_progress()
        if existing["quoted_credits"] > max_credits:
            raise _price_changed()
        _remember_request(conn, actor_id, owner, key, versioned_fingerprint, existing["id"])
        return TaskSubmission(_read_task(conn, existing["id"]), "in_flight")
    if (
        _target_count(
            conn,
            owner=owner,
            platform=platform,
            target_key=target.identity,
            canonical=canonical,
            handle=target.unique_id,
        )
        >= DAILY_TARGET_LIMIT
    ):
        raise _daily_limit()

    task_id, report_id = str(uuid4()), str(uuid4())
    is_free = claim_free_quota(
        conn, owner_id=owner, device_id=current_device_id(conn, actor_id), report_id=report_id
    )
    operation_id = None
    quoted = 0
    if not is_free:
        if not has_paid_package(conn, owner):
            raise member_required_error()
        quoted = credits_from_snapshot(pricing, 1)
        if quoted > max_credits:
            raise _price_changed()
        operation_id = accept_operation(
            conn,
            user_id=actor_id,
            service=SERVICE,
            source_id=task_id,
            units=1,
            request_fingerprint=fingerprint,
            pricing_snapshot=pricing,
            pin_wallet_owner=True,
        )
    conn.execute(
        """
        INSERT INTO account_diagnosis_jobs (
            id,report_id,actor_id,wallet_owner_id,platform,schema_version,config_version,
            options_hash,request_options,target_key,canonical_account_id,account_handle,
            status,deadline,is_free,billing_operation_id,quoted_credits
        ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,
                  'QUEUED',clock_timestamp()+(%s*interval '1 minute'),%s,%s,%s)
        """,
        (
            task_id,
            report_id,
            actor_id,
            owner,
            platform,
            SCHEMA_VERSION,
            config_version,
            options_hash,
            options_json,
            target.identity,
            canonical,
            target.unique_id,
            _DEADLINE_MINUTES,
            is_free,
            operation_id,
            quoted,
        ),
    )
    conn.execute(
        "INSERT INTO account_diagnosis_job_phases (task_id,position) "
        "SELECT %s,generate_series(0,%s)",
        (task_id, len(PHASES) - 1),
    )
    _remember_request(conn, actor_id, owner, key, versioned_fingerprint, task_id)
    return TaskSubmission(_read_task(conn, task_id), "created")


def _load_job(conn: BusinessConnection, task_id: str) -> BusinessRow:
    row = conn.execute(
        "SELECT * FROM account_diagnosis_jobs WHERE id=%s FOR UPDATE", (task_id,)
    ).fetchone()
    if row is None:
        raise LeaseLost(task_id)
    return cast(BusinessRow, row)


def lock_lease(conn: BusinessConnection, lease: DiagnosisLease) -> BusinessRow:
    job = _load_job(conn, lease.task_id)
    time_row = conn.execute("SELECT clock_timestamp()").fetchone()
    assert time_row is not None
    now = time_row[0]
    if (
        job["status"] != "RUNNING"
        or job["lease_token"] != lease.token
        or job["lease_until"] <= now
        or job["deadline"] <= now
    ):
        raise LeaseLost(lease.task_id)
    return job


def _set_snapshot(
    conn: BusinessConnection,
    *,
    job: BusinessRow,
    report: dict[str, Any],
    kind: Literal["basic", "final"],
    peer_bindings: dict[str, Any] | None = None,
) -> None:
    snapshot_id = str(uuid4())
    version = 1 if kind == "basic" else 2
    conn.execute(
        """
        INSERT INTO account_diagnosis_job_reports
            (id,source_task_id,version,kind,report_json,peer_bindings)
        VALUES (%s,%s,%s,%s,%s::jsonb,%s::jsonb)
        """,
        (
            snapshot_id,
            job["id"],
            version,
            kind,
            _json(report),
            _json(peer_bindings) if peer_bindings is not None else None,
        ),
    )
    conn.execute(
        "UPDATE account_diagnosis_jobs SET report_snapshot_id=%s WHERE id=%s",
        (snapshot_id, job["id"]),
    )


def _own_media_from_phase(status: PhaseStatus, processed: int, checkpoint: object) -> object | None:
    if not isinstance(checkpoint, dict):
        return None
    media = checkpoint.get("ownMediaEvidence")
    if status == "succeeded":
        return media
    if status != "failed" or processed != 0 or not isinstance(media, dict):
        return None
    speech = media.get("pendingSpeech")
    # 没有完成作品的阶段只可提交顶层待核原话，后续仍由报告契约验证整份证明。
    if (
        media.get("frameText") == []
        and isinstance(speech, list)
        and speech
        and all(isinstance(entry, dict) and entry.get("placement") == "top" for entry in speech)
    ):
        return media
    return None


def _render_report(
    conn: BusinessConnection, payload: ReportPayload, job: BusinessRow, allowed: tuple[str, ...]
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    from app.account_diagnosis_contract import (
        DiagnosisReportPublication,
        serialize_report_snapshot,
        validate_report_delivery,
        validate_report_document,
    )

    canonical = job["canonical_account_id"]
    if not canonical:
        raise ValueError("规范账号尚未确认")
    if (
        type(payload) is not DiagnosisReportPublication
        or type(payload.report) is not DiagnosisReportDocumentV2
        or type(payload.grants) is not tuple
        or any(type(grant) is not DiagnosisEvidenceGrant for grant in payload.grants)
    ):
        raise ValueError("缺少可信的报告及证据发布材料")
    own_position = PHASES.index("own_analysis")
    reference_position = PHASES.index("reference_analysis")
    phase_rows = conn.execute(
        "SELECT position,status,processed,target,completed_at,"
        "CASE WHEN position=ANY(%s) THEN checkpoint END AS stage_checkpoint "
        "FROM account_diagnosis_job_phases WHERE task_id=%s",
        ([own_position, reference_position], job["id"]),
    ).fetchall()
    own_phase = next((row for row in phase_rows if row["position"] == own_position), None)
    metric_checkpoint = None
    media_checkpoint = None
    if own_phase is not None:
        own_checkpoint = own_phase["stage_checkpoint"]
        if own_phase["status"] == "succeeded" and isinstance(own_checkpoint, dict):
            metric_checkpoint = own_checkpoint.get("ownMetricEvidence")
        if own_phase["completed_at"] is not None:
            media_checkpoint = _own_media_from_phase(
                own_phase["status"], own_phase["processed"], own_checkpoint
            )
    reference = next(
        (
            row["stage_checkpoint"]
            for row in phase_rows
            if row["position"] == reference_position
            and row["status"] == "succeeded"
            and row["completed_at"] is not None
        ),
        None,
    )
    peer_checkpoint = reference.get("peerEvidence") if isinstance(reference, dict) else None
    if peer_checkpoint is None and any(
        row.canonicalAccountId != canonical
        and ("rawObservation" in row.coveredFields or "mediaProvenance" in row.coveredFields)
        for row in payload.report.evidence
    ):
        raise ValueError("同行报告缺少本任务已提交的可信阶段")
    peer_bindings = None
    if peer_checkpoint is not None:
        from app.account_diagnosis_media_analysis import EvidenceScope
        from app.account_diagnosis_peer_evidence import DiagnosisPeerEvidenceCheckpoint
        from app.account_diagnosis_r07 import (
            PrivatePeerEvidence,
            SourceViewChanged,
            reconcile_versioned_sources,
            verify_peer_delivery,
            verify_source_identity,
            without_source_claims,
        )
        from app.account_diagnosis_r07_authority import (
            ReferenceAuthorityUnavailable,
            fixed_reference_authority,
        )
        from app.media_routes import storage_for_asset
        from app.media_tools import MediaToolFailed, MediaToolUnavailable, MediaValidationFailed
        from app.storage import StorageBackendUnavailable

        assert isinstance(reference, dict)
        stage = DiagnosisPeerEvidenceCheckpoint.model_validate(peer_checkpoint)
        private = PrivatePeerEvidence.model_validate(
            reference.get("peerPrivate")
        ).retained_source_queries()
        peer_scope = EvidenceScope(job["report_id"], job["id"], job["wallet_owner_id"], canonical)
        verify_source_identity(private, scope=peer_scope, actor_id=job["actor_id"])
        authority = fixed_reference_authority(versioned=private.versioned)
        if authority is None or not authority.grants:
            raise ReferenceAuthorityUnavailable("同行报告缺少可用的受控权威来源")

        def verify(current: ReportPayload, current_private: PrivatePeerEvidence) -> None:
            verify_peer_delivery(
                stage,
                current_private,
                current.report,
                scope=peer_scope,
                actor_id=job["actor_id"],
                authority=authority,
                resolve_storage=lambda uri: storage_for_asset(conn, uri),
            )

        # R10 参考已依据当前来源挑选；最终校验再换版时不可沿用旧行动。
        action_row = conn.execute(
            "SELECT checkpoint->'r10' FROM account_diagnosis_job_phases "
            "WHERE task_id=%s AND position=%s",
            (job["id"], PHASES.index("action_plan")),
        ).fetchone()
        r10_references = bool(action_row and action_row[0] and stage.actionReferenceRefs)
        try:
            if private.versioned:
                private, invalid = reconcile_versioned_sources(
                    private, authority, actor_id=job["actor_id"]
                )
                if invalid:
                    if r10_references:
                        raise ValueError("行动参考的同行来源已经变化")
                    if payload.report.completeness != "partial":
                        raise ValueError("同行来源换版尚未通过整组复核")
                    payload = without_source_claims(payload, invalid)
            try:
                verify(payload, private)
            except SourceViewChanged:
                if r10_references:
                    raise ValueError("行动参考的同行来源已经变化") from None
                if private.versioned or payload.report.completeness != "partial":
                    raise
                payload = without_source_claims(payload, set(private.sources))
                private = private.model_copy(update={"sources": {}, "queries": []})
                verify(payload, private)
        except (
            OSError,
            StorageBackendUnavailable,
            HTTPException,
            MediaToolFailed,
            MediaToolUnavailable,
            MediaValidationFailed,
        ) as exc:
            raise ValueError("同行报告的权威来源或私有证据已经失效") from exc
        peer_bindings = {
            "peerEvidence": peer_checkpoint,
            "peerPrivate": private.model_dump(mode="json"),
        }
    action_row = conn.execute(
        "SELECT checkpoint->'r10' FROM account_diagnosis_job_phases "
        "WHERE task_id=%s AND position=%s",
        (job["id"], PHASES.index("action_plan")),
    ).fetchone()
    if action_row and action_row[0] is not None:
        from app.account_diagnosis_r10_publication import _module
        from app.account_diagnosis_r10_worker import _R10Checkpoint

        saved = _R10Checkpoint.model_validate(action_row[0])
        if (
            saved.taskId,
            saved.actorId,
            saved.walletOwnerId,
            saved.canonicalAccountId,
            saved.plan.reportId,
            saved.plan.snapshotVersion,
        ) != (
            job["id"],
            job["actor_id"],
            job["wallet_owner_id"],
            canonical,
            job["report_id"],
            2,
        ) or payload.report.modules.actionCards != _module(saved.plan):
            raise ValueError("行动检查点与当前报告不一致")
    serialized = serialize_report_snapshot(
        payload.report,
        report_id=job["report_id"],
        task_id=job["id"],
        owner_id=job["wallet_owner_id"],
        canonical_account_id=canonical,
        config_version=job["config_version"],
        grants=payload.grants,
        own_metric_checkpoint=metric_checkpoint,
        actor_id=job["actor_id"],
        own_media_checkpoint=media_checkpoint,
        peer_evidence_checkpoint=peer_checkpoint,
    )
    report = validate_report_document(serialized)
    if (
        report.schemaVersion != job["schema_version"]
        or report.account.platform != job["platform"]
        or report.completeness not in allowed
    ):
        raise ValueError("报告版本、平台或完整度与任务不一致")
    phases = {
        PHASES[row["position"]]: (row["status"], row["processed"], row["target"])
        for row in phase_rows
    }
    validate_report_delivery(report, phases=phases)
    if report.completeness == "complete":
        _validate_paid_delivery(conn, job, phases)
    return report.model_dump(mode="json"), peer_bindings


def publish_basic_report(
    conn: BusinessConnection, *, lease: DiagnosisLease, report: ReportPayload
) -> DiagnosisTask:
    job = lock_lease(conn, lease)
    document, bindings = _render_report(conn, report, job, ("basic_only", "partial"))
    existing = conn.execute(
        "SELECT report_json FROM account_diagnosis_job_reports "
        "WHERE source_task_id=%s AND version=1",
        (lease.task_id,),
    ).fetchone()
    if existing is not None:
        from app.account_diagnosis_contract import validate_report_document

        if validate_report_document(existing[0]).model_dump(mode="json") != document:
            raise ValueError("基础报告已固定")
        return _read_task(conn, lease.task_id)
    _set_snapshot(conn, job=job, report=document, kind="basic", peer_bindings=bindings)
    return _read_task(conn, lease.task_id)


def _validate_paid_delivery(
    conn: BusinessConnection, job: BusinessRow, phases: dict[str, tuple[str, int, int | None]]
) -> None:
    if len(phases) != len(PHASES) or any(
        status != "succeeded" or processed < 1 or target is None or processed != target
        for status, processed, target in phases.values()
    ):
        raise ValueError("仅完整的核心阶段可以完成计费交付")
    if (
        conn.execute(
            "SELECT 1 FROM account_diagnosis_job_calls "
            "WHERE task_id=%s AND status IN ('started','uncertain') LIMIT 1",
            (job["id"],),
        ).fetchone()
        is not None
    ):
        raise ValueError("外呼尚未收敛，不能完成计费交付")


def _close_job(
    conn: BusinessConnection,
    *,
    job: BusinessRow,
    status: TerminalStatus,
    error_code: str | None,
    retryable: bool,
    cached: BusinessRow | None = None,
) -> DiagnosisTask:
    task_id = job["id"]
    if cached is not None:
        conn.execute(
            "UPDATE account_diagnosis_jobs SET report_snapshot_id=%s,cached_from_task_id=%s "
            "WHERE id=%s",
            (cached["report_snapshot_id"], cached["id"], task_id),
        )
    if status != "SUCCEEDED" or cached is not None:
        code = error_code if cached is None else "ACCOUNT_DIAGNOSIS_CACHE_REUSED"
        conn.execute(
            """
            UPDATE account_diagnosis_job_phases
            SET status=CASE WHEN status='running' AND %s THEN 'failed' ELSE 'skipped' END,
                error_code=%s, retryable=%s, completed_at=clock_timestamp()
            WHERE task_id=%s AND status IN ('pending','running')
            """,
            (status != "CANCELED" and cached is None, code, retryable, task_id),
        )
        conn.execute(
            "UPDATE account_diagnosis_job_calls SET status='uncertain', "
            "audit_ref=COALESCE(audit_ref,operation_key), completed_at=clock_timestamp() "
            "WHERE task_id=%s AND status='started'",
            (task_id,),
        )
    charged = 0
    delivered = status == "SUCCEEDED" and cached is None
    if job["is_free"] and delivered:
        grant = conn.execute(
            "SELECT 1 FROM account_diagnosis_free_grants "
            "WHERE user_id=%s AND report_id=%s FOR UPDATE",
            (job["wallet_owner_id"], job["report_id"]),
        ).fetchone()
        if grant is None:
            raise RuntimeError("账号诊断的免费预约丢失")
    elif job["is_free"]:
        release_free_quota(conn, owner_id=job["wallet_owner_id"], report_id=job["report_id"])
    else:
        charged = finish_operation(
            conn,
            operation_id=job["billing_operation_id"],
            units=1 if delivered else 0,
            succeeded=delivered,
            cancelled=status == "CANCELED",
            require_pinned_wallet_owner=True,
        )
    conn.execute(
        """
        UPDATE account_diagnosis_jobs SET status=%s, error_code=%s, retryable=%s,
            billed_credits=%s, lease_token=NULL, lease_until=NULL, completed_at=clock_timestamp()
        WHERE id=%s
        """,
        (status, error_code, retryable, charged, task_id),
    )
    return _read_task(conn, task_id)


def _validate_error(error_code: str | None) -> None:
    if error_code is not None and not re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", error_code):
        raise ValueError("任务失败必须使用机器错误码")


def finish_task(
    conn: BusinessConnection,
    *,
    lease: DiagnosisLease,
    status: TerminalStatus,
    report: ReportPayload | None = None,
    error_code: str | None = None,
    retryable: bool = False,
) -> DiagnosisTask:
    """在同一短事务内保存快照、收口预留和任务终态。"""
    job = _load_job(conn, lease.task_id)
    if job["status"] not in ACTIVE:
        if job["status"] != status:
            raise LeaseLost(lease.task_id)
        return _read_task(conn, lease.task_id)
    job = lock_lease(conn, lease)
    _validate_error(error_code)
    if status == "SUCCEEDED":
        if report is None or error_code is not None or retryable:
            raise ValueError("完成任务需要完整报告")
    elif status == "PARTIAL":
        if not error_code or (report is None and job["report_snapshot_id"] is None):
            raise ValueError("部分报告需要可读快照与缺项原因")
    elif status not in ("FAILED", "CANCELED") or report is not None or not error_code:
        raise ValueError("未交付终态需要失败或取消原因")
    if report is not None:
        allowed = ("complete",) if status == "SUCCEEDED" else ("partial", "basic_only")
        document, bindings = _render_report(conn, report, job, allowed)
        _set_snapshot(conn, job=job, report=document, kind="final", peer_bindings=bindings)
    return _close_job(conn, job=job, status=status, error_code=error_code, retryable=retryable)


def cancel_task(conn: BusinessConnection, *, actor_id: str, task_id: str) -> DiagnosisTask:
    job = _scoped_task(conn, actor_id=actor_id, task_id=task_id, lock=True)
    if job["status"] not in ACTIVE:
        return _read_task(conn, task_id)
    return _close_job(
        conn, job=job, status="CANCELED", error_code="ACCOUNT_DIAGNOSIS_CANCELED", retryable=False
    )


def bind_canonical_account(
    conn: BusinessConnection,
    *,
    lease: DiagnosisLease,
    canonical_account_id: str,
    account_handle: str | None = None,
) -> DiagnosisTask:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", canonical_account_id):
        raise ValueError("规范账号标识不有效")
    job = _load_job(conn, lease.task_id)
    if job["status"] not in ACTIVE:
        return _read_task(conn, lease.task_id)
    job = lock_lease(conn, lease)
    # URL 中的 sec_uid 是既定身份；之前用于缓存的 handle 提示允许被新数据纠正。
    if not job["target_key"].startswith("unique:") and job["target_key"] != canonical_account_id:
        raise ValueError("采集账号与任务目标不一致")
    old_handle = job["account_handle"]
    if job["target_key"].startswith("unique:") and old_handle is not None:
        if old_handle != account_handle:
            return _close_job(
                conn,
                job=job,
                status="FAILED",
                error_code="ACCOUNT_DIAGNOSIS_ACCOUNT_MISMATCH",
                retryable=False,
            )
    if (
        job["report_snapshot_id"] is not None
        and job["canonical_account_id"] != canonical_account_id
    ):
        raise ValueError("报告已绑定规范账号")
    conn.execute(
        "UPDATE account_diagnosis_jobs SET canonical_account_id=%s,account_handle=%s WHERE id=%s",
        (canonical_account_id, account_handle, lease.task_id),
    )
    if job["report_snapshot_id"] is None:
        cached = _cached_task(
            conn,
            actor_id=job["actor_id"],
            owner=job["wallet_owner_id"],
            platform=job["platform"],
            canonical=canonical_account_id,
            config_version=job["config_version"],
            options_hash=job["options_hash"],
        )
        if cached is not None:
            return _close_job(
                conn, job=job, status="SUCCEEDED", error_code=None, retryable=False, cached=cached
            )
    if (
        _target_count(
            conn,
            owner=job["wallet_owner_id"],
            platform=job["platform"],
            target_key=job["target_key"],
            canonical=canonical_account_id,
            handle=account_handle,
            exclude=lease.task_id,
        )
        >= DAILY_TARGET_LIMIT
    ):
        return _close_job(
            conn,
            job=job,
            status="PARTIAL" if job["report_snapshot_id"] else "FAILED",
            error_code="ACCOUNT_DIAGNOSIS_DAILY_LIMIT",
            retryable=False,
        )
    return _read_task(conn, lease.task_id)


_MAX_CLAIMS = 3
_MAX_EXTERNAL_OPERATIONS = 64

# 旧受控检查点已有交付数据和权威模式，无需修改任务或迁移历史阶段。
_REFERENCE_OWNER = """
    CASE WHEN p.status='succeeded' AND p.completed_at IS NOT NULL
        AND p.checkpoint ? 'referenceDelivery' THEN
        CASE WHEN p.checkpoint #> '{peerPrivate,versioned}' = 'true'::jsonb
            THEN 'versioned' ELSE 'fixed' END
    ELSE '' END
"""
_REFERENCE_PHASE = PHASES.index("reference_analysis")


def _reference_resume_owner(conn: BusinessConnection, task_id: str) -> str:
    row = conn.execute(
        f"SELECT {_REFERENCE_OWNER} FROM account_diagnosis_job_phases p "
        "WHERE p.task_id=%s AND p.position=%s",
        (task_id, _REFERENCE_PHASE),
    ).fetchone()
    return str(row[0]) if row is not None else ""


def _resume_owners(mode: ReferenceResumeMode | None, *, only: bool) -> list[str]:
    return ([] if only else [""]) + ([mode] if mode is not None else [])


def _checked_lease_seconds(seconds: int) -> int:
    if not 1 <= seconds <= 180:
        raise ValueError("诊断任务租约超出范围")
    return seconds


def acquire_task(
    conn: BusinessConnection,
    *,
    worker_id: str,
    lease_seconds: int = 90,
    reference_mode: ReferenceResumeMode | None = None,
    reference_only: bool = False,
) -> DiagnosisLease | None:
    """领取排队或确认可恢复的到期任务，复用既有 PG worker 的短事务模式。"""
    if diagnosis_schema(conn) != "m2":
        return None
    token = str(uuid4())
    valid_seconds = _checked_lease_seconds(lease_seconds)
    owners = _resume_owners(reference_mode, only=reference_only)
    candidate = conn.execute(
        f"""
        SELECT j.id FROM account_diagnosis_jobs j
        LEFT JOIN account_diagnosis_job_phases p ON p.task_id=j.id AND p.position=%s
        WHERE (j.status='QUEUED' OR (j.status='RUNNING' AND j.lease_until<=clock_timestamp()))
          AND j.attempts<%s AND j.deadline>clock_timestamp()
          AND ({_REFERENCE_OWNER})=ANY(%s)
          AND NOT EXISTS (SELECT 1 FROM account_diagnosis_job_calls c
              WHERE c.task_id=j.id AND c.status IN ('started','uncertain'))
        ORDER BY j.created_at,j.id LIMIT 1 FOR UPDATE OF j SKIP LOCKED
        """,
        (_REFERENCE_PHASE, _MAX_CLAIMS, owners),
    ).fetchone()
    if candidate is None:
        return None
    # 领取快照可能早于上一任提交阶段；持有任务行锁后再按当前阶段确认归属。
    owner = _reference_resume_owner(conn, candidate["id"])
    if owner not in owners:
        return None
    row = conn.execute(
        """
        UPDATE account_diagnosis_jobs j SET status='RUNNING',lease_token=%s,
            lease_until=LEAST(j.deadline,clock_timestamp()+(%s*interval '1 second')),
            attempts=j.attempts+1
        WHERE j.id=%s AND j.deadline>clock_timestamp()
          AND NOT EXISTS (SELECT 1 FROM account_diagnosis_job_calls c
              WHERE c.task_id=j.id AND c.status IN ('started','uncertain'))
        RETURNING j.*
        """,
        (token, valid_seconds, candidate["id"]),
    ).fetchone()
    if row is None:
        return None
    identity = str(row["target_key"])
    target = AccountTarget(
        platform=row["platform"],
        sec_uid=None if identity.startswith("unique:") else identity,
        unique_id=identity.removeprefix("unique:") if identity.startswith("unique:") else None,
    )
    return DiagnosisLease(
        row["id"],
        row["report_id"],
        token,
        worker_id,
        target,
        row["actor_id"],
        row["wallet_owner_id"],
        row["config_version"],
        row["request_options"],
        reference_mode if owner else None,
    )


def heartbeat_task(
    conn: BusinessConnection, *, lease: DiagnosisLease, lease_seconds: int = 90
) -> None:
    lock_lease(conn, lease)
    conn.execute(
        "UPDATE account_diagnosis_jobs "
        "SET lease_until=LEAST(deadline,clock_timestamp()+(%s*interval '1 second')) WHERE id=%s",
        (_checked_lease_seconds(lease_seconds), lease.task_id),
    )


def checkpoint_for(
    conn: BusinessConnection, *, lease: DiagnosisLease, phase: str
) -> tuple[DiagnosisPhase, dict[str, Any] | None]:
    lock_lease(conn, lease)
    index = PHASES.index(phase)
    view = _read_task(conn, lease.task_id).phases[index]
    row = conn.execute(
        "SELECT checkpoint FROM account_diagnosis_job_phases WHERE task_id=%s AND position=%s",
        (lease.task_id, index),
    ).fetchone()
    assert row is not None
    return view, row[0]


def record_phase(
    conn: BusinessConnection,
    *,
    lease: DiagnosisLease,
    phase: str,
    status: PhaseStatus,
    processed: int,
    target: int | None = None,
    checkpoint: dict[str, Any] | None = None,
    error_code: str | None = None,
    retryable: bool = False,
) -> DiagnosisTask:
    """阶段进度来自执行器实际样本计数，检查点与进度同时提交。"""
    old, _ = checkpoint_for(conn, lease=lease, phase=phase)
    index = PHASES.index(phase)
    target = old.target if target is None else target
    _validate_error(error_code)
    if processed < old.processed or (target is not None and processed > target):
        raise ValueError("阶段计数无效")
    if old.target is not None and target != old.target:
        raise ValueError("阶段目标已固定")
    if old.status not in ("pending", "running"):
        if (old.status, old.processed, old.target, old.error_code, old.retryable) != (
            status,
            processed,
            target,
            error_code,
            retryable,
        ):
            raise ValueError("已经完成的阶段不能再次推进")
        return _read_task(conn, lease.task_id)
    if status not in ("running", "succeeded", "skipped", "failed") or (
        (status in ("skipped", "failed")) != (error_code is not None)
    ):
        raise ValueError("阶段状态与错误码不一致")
    if old.status == "pending" and status in ("succeeded", "failed"):
        raise ValueError("阶段须开始后才能完成")
    if (
        checkpoint is not None
        and "ownMediaEvidence" in checkpoint
        and (
            phase != "own_analysis" or _own_media_from_phase(status, processed, checkpoint) is None
        )
    ):
        raise ValueError("该阶段不能提交自身媒体证明")
    if (
        conn.execute(
            "SELECT 1 FROM account_diagnosis_job_phases WHERE task_id=%s "
            "AND position<%s AND status IN ('pending','running') LIMIT 1",
            (lease.task_id, index),
        ).fetchone()
        is not None
    ):
        raise ValueError("上游阶段尚未结束")
    conn.execute(
        """
        UPDATE account_diagnosis_job_phases SET status=%s,processed=%s,target=%s,error_code=%s,
          retryable=%s,checkpoint=COALESCE(%s::jsonb,checkpoint),
          started_at=CASE WHEN %s='skipped' THEN started_at ELSE
              COALESCE(started_at,clock_timestamp()) END,
          completed_at=CASE WHEN %s='running' THEN NULL ELSE clock_timestamp() END
        WHERE task_id=%s AND position=%s
        """,
        (
            status,
            processed,
            target,
            error_code,
            retryable,
            _json(checkpoint) if checkpoint is not None else None,
            status,
            status,
            lease.task_id,
            index,
        ),
    )
    return _read_task(conn, lease.task_id)


@dataclass(frozen=True)
class ExternalOperation:
    key: str
    status: Literal["new", "started", "succeeded", "failed", "uncertain"]
    result: dict[str, Any] | None


def begin_external_operation(
    conn: BusinessConnection, *, lease: DiagnosisLease, phase: str, sample_key: str
) -> ExternalOperation:
    """先提交外呼收据，只有首次得到 new 的执行者可以请求上游。"""
    job = lock_lease(conn, lease)
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", sample_key):
        raise ValueError("诊断样本标识不有效")
    index = PHASES.index(phase)
    existing = conn.execute(
        "SELECT operation_key,status,result_json FROM account_diagnosis_job_calls "
        "WHERE task_id=%s AND phase_position=%s AND sample_key=%s",
        (lease.task_id, index, sample_key),
    ).fetchone()
    if existing is not None:
        return ExternalOperation(existing[0], existing[1], existing[2])
    current = conn.execute(
        "SELECT status FROM account_diagnosis_job_phases WHERE task_id=%s AND position=%s",
        (lease.task_id, index),
    ).fetchone()
    if current is None or current[0] != "running":
        raise ValueError("阶段未运行，不能启动外呼")
    receipt_count = conn.execute(
        "SELECT count(*) FROM account_diagnosis_job_calls WHERE task_id=%s", (lease.task_id,)
    ).fetchone()
    assert receipt_count is not None
    if receipt_count[0] >= _MAX_EXTERNAL_OPERATIONS:
        raise _error(429, "ACCOUNT_DIAGNOSIS_BUDGET_EXHAUSTED", "本次诊断已达到调用上限。")
    key = _fingerprint((lease.task_id, phase, sample_key, job["config_version"], SCHEMA_VERSION))
    conn.execute(
        "INSERT INTO account_diagnosis_job_calls "
        "(task_id,phase_position,sample_key,operation_key,status) VALUES (%s,%s,%s,%s,'started')",
        (lease.task_id, index, sample_key, key),
    )
    return ExternalOperation(key, "new", None)


def complete_external_operation(
    conn: BusinessConnection,
    *,
    lease: DiagnosisLease,
    key: str,
    status: Literal["succeeded", "failed", "uncertain"],
    result: dict[str, Any] | None = None,
    audit_ref: str | None = None,
) -> ExternalOperation:
    """保存脱敏结果/对账关联标识。结果不确定时停止重放。"""
    lock_lease(conn, lease)
    if status not in ("succeeded", "failed", "uncertain"):
        raise ValueError("外呼结果状态不有效")
    if audit_ref is not None and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", audit_ref):
        raise ValueError("外呼对账标识不有效")
    if (status == "succeeded") != (result is not None):
        raise ValueError("外呼结果与收据状态不匹配")
    changed = conn.execute(
        """
        UPDATE account_diagnosis_job_calls SET status=%s,result_json=%s::jsonb,
            audit_ref=%s,completed_at=clock_timestamp()
        WHERE task_id=%s AND operation_key=%s AND status='started'
        """,
        (status, _json(result) if result is not None else None, audit_ref, lease.task_id, key),
    ).rowcount
    if changed == 0:
        saved = conn.execute(
            "SELECT status,result_json,audit_ref FROM account_diagnosis_job_calls "
            "WHERE task_id=%s AND operation_key=%s",
            (lease.task_id, key),
        ).fetchone()
        if saved is None or tuple(saved) != (status, result, audit_ref):
            raise ValueError("外呼收据不存在或已经按其他结果收尾")
    return ExternalOperation(key, status, result)


def recover_tasks(
    conn: BusinessConnection,
    *,
    limit: int = 100,
    reference_mode: ReferenceResumeMode | None = None,
    include_local_reference: bool = False,
) -> int:
    """扫描期限耗尽或待对账的到期任务，默认关闭新受理时也收口。"""
    if diagnosis_schema(conn) != "m2":
        return 0
    owners = [reference_mode] if reference_mode else [""]
    if include_local_reference:
        owners.extend(("fixed", "versioned"))
    eligible = f"""
        SELECT j.*, calls.has_uncertain_call,
            CASE WHEN ({_REFERENCE_OWNER})='' THEN j.report_snapshot_id IS NOT NULL
                ELSE basic.id IS NOT NULL END AS has_delivered_report
        FROM account_diagnosis_jobs j
        LEFT JOIN account_diagnosis_job_phases p ON p.task_id=j.id AND p.position=%s
        LEFT JOIN account_diagnosis_job_reports basic ON basic.id=j.report_snapshot_id
            AND basic.source_task_id=j.id AND basic.version=1 AND basic.kind='basic'
        CROSS JOIN LATERAL (SELECT EXISTS (
            SELECT 1 FROM account_diagnosis_job_calls c
            WHERE c.task_id=j.id AND c.status IN ('started','uncertain')
        ) AS has_uncertain_call) calls
        WHERE j.status IN ('QUEUED','RUNNING') AND ({_REFERENCE_OWNER})=ANY(%s)
          AND CASE WHEN ({_REFERENCE_OWNER})='' THEN
              j.deadline<=clock_timestamp() OR (j.lease_until<=clock_timestamp()
                  AND (j.attempts >= %s OR calls.has_uncertain_call))
          ELSE
              (j.lease_until IS NULL OR j.lease_until<=clock_timestamp())
              AND (j.deadline<=clock_timestamp() OR j.attempts >= %s)
              AND (calls.has_uncertain_call OR basic.id IS NOT NULL)
          END
    """
    params = (_REFERENCE_PHASE, owners, _MAX_CLAIMS, _MAX_CLAIMS)
    locked = conn.execute(
        f"{eligible} ORDER BY j.created_at,j.id LIMIT %s FOR UPDATE OF j SKIP LOCKED",
        (*params, limit),
    ).fetchall()
    if not locked:
        return 0
    # 拿到任务锁后按当前阶段、租约、在途收据及基础指针复核，避免用旧扫描视图收口。

    rows = conn.execute(
        f"{eligible} AND j.id=ANY(%s) ORDER BY j.created_at,j.id",
        (*params, [row["id"] for row in locked]),
    ).fetchall()
    for job in rows:
        uncertain = bool(job["has_uncertain_call"])
        # 私有同行检查点只供恢复和对账，客户继续读取已发布的基础快照。
        _close_job(
            conn,
            job=job,
            status="PARTIAL" if job["has_delivered_report"] else "FAILED",
            error_code=(
                "ACCOUNT_DIAGNOSIS_EXTERNAL_UNCERTAIN"
                if uncertain
                else "ACCOUNT_DIAGNOSIS_TASK_EXPIRED"
            ),
            retryable=not uncertain,
        )
    return len(rows)
