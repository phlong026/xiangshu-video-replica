"""已合 M2 的 R10 部分交付适配，复用任务检查点及报告事务。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Self

from fastapi import HTTPException
from pydantic import TypeAdapter, ValidationError, model_validator

from app.account_diagnosis_contract import (
    DiagnosisEvidence,
    DiagnosisId,
    DiagnosisModel,
    DiagnosisReportPublication,
    validate_report_document,
)
from app.account_diagnosis_job import (
    PHASES,
    DiagnosisLease,
    DiagnosisTask,
    checkpoint_for,
    finish_task,
    get_task_report,
    record_phase,
)
from app.account_diagnosis_media_analysis import EvidenceScope
from app.account_diagnosis_r10 import R10ActionPlan, R10ReportVersion
from app.account_diagnosis_r10_publication import (
    R10Delivery,
    R10ReferenceReader,
    capture_r10_source,
    prepare_r10,
    read_r10,
)
from app.account_diagnosis_r10_source import R10SnapshotSource
from app.account_diagnosis_scoring import DiagnosisSnapshot
from app.db_portable import BusinessConnection

_SNAPSHOT = TypeAdapter(DiagnosisSnapshot)
_PARTIAL = "ACCOUNT_DIAGNOSIS_PARTIAL"


class _R10Checkpoint(DiagnosisModel):
    version: Literal[1] = 1
    taskId: DiagnosisId
    actorId: DiagnosisId
    walletOwnerId: DiagnosisId
    canonicalAccountId: DiagnosisId
    plan: R10ActionPlan
    ownSource: R10SnapshotSource | None

    @model_validator(mode="after")
    def _validate_scope(self) -> Self:
        source = self.ownSource
        if source is not None and (
            source.taskId,
            source.actorId,
            source.walletOwnerId,
            source.canonicalAccountId,
            source.reportId,
            source.snapshotVersion,
        ) != (
            self.taskId,
            self.actorId,
            self.walletOwnerId,
            self.canonicalAccountId,
            self.plan.reportId,
            self.plan.snapshotVersion,
        ):
            raise ValueError("行动原值与行动计划不属于同一份报告快照")
        return self


@dataclass(frozen=True)
class R10WorkerCapture:
    version: R10ReportVersion
    scope: EvidenceScope
    snapshot: DiagnosisSnapshot | None
    own_source: R10SnapshotSource | None


def load_r10_capture(
    conn: BusinessConnection,
    *,
    lease: DiagnosisLease,
    publication: DiagnosisReportPublication,
) -> R10WorkerCapture:
    """在短租约事务内从已提交采集检查点取原值。"""
    phase, checkpoint = checkpoint_for(conn, lease=lease, phase="snapshot")
    basic = get_task_report(conn, actor_id=lease.actor_id, report_id=lease.report_id)
    report = publication.report
    baseline = validate_report_document(basic.report)
    if (
        phase.status != "succeeded"
        or basic.kind != "basic"
        or basic.source_task_id != lease.task_id
        or basic.config_version != report.configVersion
        or baseline.account != report.account
        or baseline.legacyScore != report.legacyScore
    ):
        raise ValueError("行动阶段的基础报告或任务状态不一致")
    version = R10ReportVersion(reportId=lease.report_id, snapshotVersion=basic.version + 1)
    scope = EvidenceScope(
        lease.report_id, lease.task_id, lease.wallet_owner_id, report.account.canonicalAccountId
    )
    snapshot = None
    if checkpoint is not None and checkpoint.get("canonicalAccountId") == scope.target_account_id:
        try:
            snapshot = _SNAPSHOT.validate_python(checkpoint.get("snapshot"))
        except ValidationError:
            pass
    own_source = (
        capture_r10_source(
            publication, snapshot, version=version, scope=scope, actor_id=lease.actor_id
        )
        if snapshot is not None
        else None
    )
    return R10WorkerCapture(version, scope, snapshot, own_source)


def finish_r10_partial(
    conn: BusinessConnection,
    *,
    lease: DiagnosisLease,
    publication: DiagnosisReportPublication,
    error_code: str = _PARTIAL,
    retryable: bool = False,
) -> DiagnosisTask:
    """在 M2 正常综合或已核恢复报告的终态处调用，保留原部分交付的结算规则。"""
    if publication.report.completeness == "complete":
        raise ValueError("完整报告须使用共享终态发布")
    with conn.raw.transaction():
        capture = load_r10_capture(conn, lease=lease, publication=publication)
        delivery = prepare_r10(
            publication,
            capture.snapshot,
            version=capture.version,
            scope=capture.scope,
            actor_id=lease.actor_id,
            own_source=capture.own_source,
        )
        # 行动写入前须收口上游，沿用部分终态对已开始和未开始阶段的区分。
        for name in ("benchmark", "reference_analysis", "synthesis"):
            upstream, _ = checkpoint_for(conn, lease=lease, phase=name)
            if upstream.status in ("pending", "running"):
                record_phase(
                    conn,
                    lease=lease,
                    phase=name,
                    status="failed" if upstream.status == "running" else "skipped",
                    processed=upstream.processed,
                    error_code=error_code,
                    retryable=retryable,
                )
        record_r10_delivery(
            conn,
            lease=lease,
            delivery=delivery,
            own_source=capture.own_source,
            error_code=error_code,
            retryable=retryable,
        )
        return finish_task(
            conn,
            lease=lease,
            status="PARTIAL",
            report=delivery.publication,
            error_code=error_code,
            retryable=retryable,
        )


def finish_r10_peer_delivery(
    conn: BusinessConnection,
    *,
    lease: DiagnosisLease,
    publication: DiagnosisReportPublication,
    own_authority_verified: bool,
    error_code: str = _PARTIAL,
) -> DiagnosisTask:
    """在同一租约事务中核对同行来源、生成行动并发布。"""
    import json

    from app.account_diagnosis_peer_evidence import DiagnosisPeerEvidenceCheckpoint
    from app.account_diagnosis_r07 import (
        PrivatePeerEvidence,
        SourceViewChanged,
        read_peer_image,
        reconcile_versioned_sources,
        verify_peer_delivery,
        verify_source_identity,
        verify_source_queries,
        without_source_claims,
    )
    from app.account_diagnosis_r07_authority import fixed_reference_authority
    from app.account_diagnosis_r10_publication import R10PeerInputs
    from app.media_routes import storage_for_asset

    with conn.raw.transaction():
        capture = load_r10_capture(conn, lease=lease, publication=publication)
        phase, checkpoint = checkpoint_for(conn, lease=lease, phase="reference_analysis")
        if phase.status != "succeeded" or not isinstance(checkpoint, dict):
            raise ValueError("同行阶段尚未固定")
        stage = DiagnosisPeerEvidenceCheckpoint.model_validate(checkpoint.get("peerEvidence"))
        private = PrivatePeerEvidence.model_validate(checkpoint.get("peerPrivate"))
        private = private.retained_source_queries()
        if (
            stage.taskId,
            stage.reportId,
            stage.actorId,
            stage.walletOwnerId,
            stage.canonicalAccountId,
        ) != (
            lease.task_id,
            lease.report_id,
            lease.actor_id,
            lease.wallet_owner_id,
            capture.scope.target_account_id,
        ):
            raise ValueError("同行证据不属于当前任务")
        # 身份或报告范围异常时不能向外部权威查询。
        verify_source_identity(private, scope=capture.scope, actor_id=lease.actor_id)
        authority = fixed_reference_authority(versioned=private.versioned)
        if authority is None or not authority.grants:
            raise ValueError("同行权威不可用")
        if private.versioned:
            private, invalid = reconcile_versioned_sources(
                private, authority, actor_id=lease.actor_id
            )
            if invalid:
                publication = without_source_claims(publication, invalid)
        try:
            verify_peer_delivery(
                stage,
                private,
                publication.report,
                scope=capture.scope,
                actor_id=lease.actor_id,
                authority=authority,
                resolve_storage=lambda uri: storage_for_asset(conn, uri),
            )
        except SourceViewChanged:
            if private.versioned:
                raise
            publication = without_source_claims(publication, set(private.sources))
            private = private.model_copy(update={"sources": {}, "queries": []})
            verify_peer_delivery(
                stage,
                private,
                publication.report,
                scope=capture.scope,
                actor_id=lease.actor_id,
                authority=authority,
                resolve_storage=lambda uri: storage_for_asset(conn, uri),
            )

        def verify_frame(frame: DiagnosisEvidence, raw: DiagnosisEvidence) -> bool:
            binding = stage.frameBindings.get(frame.evidenceId)
            image = private.images.get(frame.evidenceId)
            if (
                binding is None
                or image is None
                or binding.purpose != "frame"
                or binding.sourceObservationRef != raw.evidenceId
            ):
                return False
            verify_source_queries(
                private, scope=capture.scope, actor_id=lease.actor_id, authority=authority
            )
            return bool(
                read_peer_image(
                    binding,
                    image,
                    scope=capture.scope,
                    actor_id=lease.actor_id,
                    authority=authority,
                    resolve_storage=lambda uri: storage_for_asset(conn, uri),
                )
            )

        peers = R10PeerInputs(
            scope=capture.scope,
            actor_id=lease.actor_id,
            version=capture.version,
            frame_sources={
                ref: row.sourceObservationRef
                for ref, row in stage.frameBindings.items()
                if row.purpose == "frame"
            },
            verify_frame=verify_frame,
        )
        delivery = prepare_r10(
            publication,
            capture.snapshot,
            version=capture.version,
            scope=capture.scope,
            actor_id=lease.actor_id,
            own_source=capture.own_source,
            peers=peers,
            allow_complete=own_authority_verified,
        )
        # 行动帧授权清单与同版投影及最终快照一起提交。
        checkpoint["peerEvidence"]["actionReferenceRefs"] = list(delivery.action_reference_refs)
        checkpoint["peerPrivate"] = private.model_dump(mode="json")
        conn.execute(
            "UPDATE account_diagnosis_job_phases SET checkpoint=%s::jsonb "
            "WHERE task_id=%s AND position=%s",
            (
                json.dumps(checkpoint, ensure_ascii=False),
                lease.task_id,
                PHASES.index("reference_analysis"),
            ),
        )
        synthesis, _ = checkpoint_for(conn, lease=lease, phase="synthesis")
        if synthesis.status == "pending":
            record_phase(conn, lease=lease, phase="synthesis", status="running", processed=0)
            record_phase(
                conn,
                lease=lease,
                phase="synthesis",
                status="succeeded",
                processed=1,
                target=synthesis.target if synthesis.target is not None else 1,
            )
        record_r10_delivery(
            conn,
            lease=lease,
            delivery=delivery,
            own_source=capture.own_source,
            error_code=error_code,
        )
        published = delivery.publication
        if published.report.completeness == "complete":
            # 完整样本、阶段和外呼收口仍由支付发布边界在同一租约事务严格校验。
            return finish_task(conn, lease=lease, status="SUCCEEDED", report=published)
        return finish_task(
            conn, lease=lease, status="PARTIAL", report=published, error_code=error_code
        )


def record_r10_delivery(
    conn: BusinessConnection,
    *,
    lease: DiagnosisLease,
    delivery: R10Delivery,
    own_source: R10SnapshotSource | None,
    error_code: str = _PARTIAL,
    retryable: bool = False,
) -> None:
    """在终态的同一事务登记已准备的行动。同行交付复核归共享写入边界。"""
    plan = delivery.plan
    if (plan.reportId, plan.snapshotVersion) != (lease.report_id, 2):
        raise ValueError("行动计划与待写入的终态快照不一致")
    record = _R10Checkpoint(
        taskId=lease.task_id,
        actorId=lease.actor_id,
        walletOwnerId=lease.wallet_owner_id,
        canonicalAccountId=delivery.publication.report.account.canonicalAccountId,
        plan=plan,
        ownSource=own_source,
    )
    count = len(plan.actionCards)
    if count:
        record_phase(conn, lease=lease, phase="action_plan", status="running", processed=0)
    record_phase(
        conn,
        lease=lease,
        phase="action_plan",
        status="succeeded" if count else "skipped",
        processed=count,
        target=count,
        checkpoint={"r10": record.model_dump(mode="json")},
        error_code=None if count else error_code,
        retryable=retryable if not count else False,
    )


def read_published_r10(
    conn: BusinessConnection,
    *,
    actor_id: str,
    requested: R10ReportVersion,
    read_reference: R10ReferenceReader | None = None,
) -> R10ActionPlan | None:
    """从当前授权快照恢复行动增量。原始标题及存储检查点保留在私域。"""
    try:
        current = get_task_report(conn, actor_id=actor_id, report_id=requested.reportId)
        if current.kind != "final" or current.version != requested.snapshotVersion:
            return None
        row = conn.execute(
            """
            SELECT p.checkpoint->'r10', j.wallet_owner_id, j.canonical_account_id
            FROM account_diagnosis_job_phases p
            JOIN account_diagnosis_jobs j ON j.id = p.task_id
            WHERE j.id = %s AND j.report_id = %s AND j.actor_id = %s
              AND j.report_snapshot_id = %s AND p.position = %s
              AND p.status IN ('succeeded', 'skipped')
            """,
            (
                current.source_task_id,
                requested.reportId,
                actor_id,
                current.snapshot_id,
                PHASES.index("action_plan"),
            ),
        ).fetchone()
        if row is None or row[0] is None:
            return None
        saved = _R10Checkpoint.model_validate(row[0])
        if (saved.taskId, saved.actorId, saved.walletOwnerId, saved.canonicalAccountId) != (
            current.source_task_id,
            actor_id,
            row[1],
            row[2],
        ):
            return None
    except (HTTPException, ValueError):
        return None
    return read_r10(
        conn,
        actor_id=actor_id,
        requested=requested,
        saved=saved.plan,
        read_reference=read_reference,
        snapshot_id=current.snapshot_id,
    )
