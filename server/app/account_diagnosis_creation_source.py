"""同版报告及显式创作用途许可的服务端读取。"""

from __future__ import annotations

import hashlib

from app.account_diagnosis_contract import (
    DiagnosisEvidence,
    DiagnosisModule,
    DiagnosisReportDocumentV2,
    DiagnosisTopic,
    validate_report_document,
)
from app.account_diagnosis_creation import CreationBinding, CreationReference, CreationSelection
from app.account_diagnosis_entitlement import wallet_owner
from app.account_diagnosis_job import (
    PHASES,
    DiagnosisReportSnapshot,
    get_task_report,
    prepare_authorized_peer_png,
)
from app.account_diagnosis_profile import ProfileWork, WorkObservation, classify_work
from app.account_diagnosis_r07 import PrivatePeerEvidence
from app.account_diagnosis_r07_authority import FixedPeerGrant, fixed_reference_authority
from app.account_diagnosis_r10 import R10ActionPlan, R10ReportVersion
from app.account_diagnosis_r10_source import R10SnapshotSource
from app.account_diagnosis_r10_worker import read_published_r10
from app.account_diagnosis_topics import (
    TopicAction,
    TopicSampleCoverage,
    TopicSampleHint,
    TopicWork,
    build_topics,
)
from app.auth import CurrentUser
from app.db_portable import BusinessConnection
from app.permissions import require_asset_access


def read_reference(
    conn: BusinessConnection,
    actor_id: str,
    snapshot: DiagnosisReportSnapshot,
    evidence: DiagnosisEvidence,
) -> bool:
    read_png = prepare_authorized_peer_png(
        conn, actor_id=actor_id, snapshot=snapshot, evidence_id=evidence.evidenceId
    )
    return read_png is not None and read_png() is not None


def current_plan(
    conn: BusinessConnection, actor_id: str, snapshot: DiagnosisReportSnapshot
) -> R10ActionPlan | None:
    return read_published_r10(
        conn,
        actor_id=actor_id,
        requested=R10ReportVersion(reportId=snapshot.report_id, snapshotVersion=snapshot.version),
        read_reference=read_reference,
    )


def current_topics(
    conn: BusinessConnection,
    snapshot: DiagnosisReportSnapshot,
    report: DiagnosisReportDocumentV2,
    plan: R10ActionPlan,
) -> DiagnosisModule[list[DiagnosisTopic]]:
    row = conn.execute(
        "SELECT checkpoint->'r10'->'ownSource' FROM account_diagnosis_job_phases "
        "WHERE task_id=%s AND position=%s",
        (snapshot.source_task_id, PHASES.index("action_plan")),
    ).fetchone()
    works: list[TopicWork] = []
    if row and row[0] is not None:
        # 当前计划已通过检查点的任务、发起者、钱包与同版原值交叉核验。
        source = R10SnapshotSource.model_validate(row[0])
        for work in source.works:
            profile = ProfileWork(
                work.canonicalVideoId,
                work.publishedAt,
                (WorkObservation("caption", work.evidenceRef, caption=work.title),),
            )
            works.extend(
                TopicWork(
                    label.value,
                    source.canonicalAccountId,
                    work.canonicalVideoId,
                    (work.evidenceRef,),
                )
                for label in classify_work(profile).topics
                if label.value is not None
            )
    actions = [
        TopicAction(
            card.legacy_projection(),
            intent.topic,
            intent.templateId,
            intent.templateVersion,
            tuple(TopicSampleHint.model_validate(hint.model_dump()) for hint in intent.sampleHints),
            TopicSampleCoverage.model_validate(intent.sampleCoverage.model_dump())
            if intent.sampleCoverage
            else None,
            tuple(intent.topicEvidenceRefs),
            intent.topicMissingReason,
        )
        for card in plan.actionCards
        for intent in (card.creationIntent,)
    ]
    return build_topics(
        account_id=report.account.canonicalAccountId,
        actions=actions,
        works=works,
        evidence=report.evidence,
    )


def _grant_version(grant: FixedPeerGrant, purpose_version: str) -> str:
    parts = (
        grant.asset_id,
        grant.asset_version,
        grant.sha256,
        grant.authorization_id,
        grant.authorization_version,
        grant.revision,
        purpose_version,
    )
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def _asset_matches(conn: BusinessConnection, actor: CurrentUser, grant: FixedPeerGrant) -> bool:
    if not grant.creative_asset_id or not grant.creative_project_id:
        return False
    asset = require_asset_access(
        conn, actor=actor, asset_id=grant.creative_asset_id, action="diagnosis.creation"
    )
    return (
        str(asset["project_id"]),
        asset["storage_uri"],
        asset["sha256"],
        asset["kind"],
    ) == (grant.creative_project_id, grant.uri, grant.sha256, "reference_video")


def read_creation_binding(
    conn: BusinessConnection, actor: CurrentUser, selection: CreationSelection
) -> CreationBinding | None:
    snapshot = get_task_report(conn, actor_id=actor.id, report_id=selection.reportId)
    if (
        snapshot.version != selection.snapshotVersion
        or snapshot.kind != "final"
        or snapshot.task_id != snapshot.source_task_id
    ):
        return None
    report = validate_report_document(snapshot.report)
    plan = current_plan(conn, actor.id, snapshot)
    if plan is None:
        return None
    scope = CreationBinding(
        snapshotId=snapshot.snapshot_id,
        taskId=snapshot.task_id,
        actorId=actor.id,
        accountId=report.account.canonicalAccountId,
        walletOwnerId=wallet_owner(conn, actor.id),
        authorizationVersion=snapshot.snapshot_id,
    )
    if selection.kind == "topic":
        topics = current_topics(conn, snapshot, report, plan)
        topic = next((row for row in topics.data or [] if row.topicId == selection.itemId), None)
        if topic is None:
            return None
        return scope.model_copy(update={"topic": topic})

    if not any(
        reference.evidenceRef == selection.itemId
        for card in plan.actionCards
        for reference in card.references
    ):
        return None
    row = conn.execute(
        "SELECT peer_bindings->'peerPrivate' FROM account_diagnosis_job_reports "
        "WHERE id=%s AND source_task_id=%s AND version=%s",
        (snapshot.snapshot_id, snapshot.task_id, snapshot.version),
    ).fetchone()
    if not row or row[0] is None:
        return None
    private = PrivatePeerEvidence.model_validate(row[0])
    image = private.images.get(selection.itemId)
    authority = fixed_reference_authority(versioned=private.versioned)
    if image is None or image.frame is None or authority is None:
        return None
    grant = authority.grant(actor.id, image.original)
    if (
        grant is None
        or not grant.breakdown_version
        or not grant.creative_project_id
        or not grant.creative_asset_id
        or not _asset_matches(conn, actor, grant)
    ):
        return None
    return scope.model_copy(
        update={
            "authorizationVersion": _grant_version(grant, grant.breakdown_version),
            "reference": CreationReference(
                evidenceId=selection.itemId,
                platform="douyin",
                purpose="creative_breakdown",
                accountId=grant.account_id,
                videoId=grant.video_id,
                originalId=grant.asset_id,
                projectId=grant.creative_project_id,
                assetId=grant.creative_asset_id,
            ),
        }
    )


def read_video_use(
    conn: BusinessConnection, actor: CurrentUser, reference: CreationReference
) -> str | None:
    grants = {
        grant.model_dump_json(): grant
        for versioned in (False, True)
        if (authority := fixed_reference_authority(versioned=versioned)) is not None
        for grant in authority.grants
        if (
            grant.actor_id,
            grant.account_id,
            grant.video_id,
            grant.asset_id,
            grant.creative_project_id,
            grant.creative_asset_id,
            grant.kind,
        )
        == (
            actor.id,
            reference.accountId,
            reference.videoId,
            reference.originalId,
            reference.projectId,
            reference.assetId,
            "video",
        )
    }
    if len(grants) != 1:
        return None
    grant = next(iter(grants.values()))
    if grant.independent_video_version and _asset_matches(conn, actor, grant):
        return _grant_version(grant, grant.independent_video_version)
    return None
