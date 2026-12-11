"""在现有 PG Worker 中采集基础快照，外呼前提交可恢复收据。"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from pydantic import TypeAdapter

from app.account_diagnosis import (
    POSTS_MAX_PAGES,
    POSTS_PAGE_SIZE,
    SERVICE,
    _load_profile,
    _merge_xingtu_metrics,
    _snapshot,
)
from app.account_diagnosis_contract import (
    DiagnosisEvidence,
    DiagnosisEvidenceGrant,
    DiagnosisReportPublication,
    build_basic_report,
    prepare_report_snapshot,
)
from app.account_diagnosis_job import (
    DiagnosisLease,
    LeaseLost,
    ReferenceResumeMode,
    acquire_task,
    begin_external_operation,
    bind_canonical_account,
    checkpoint_for,
    complete_external_operation,
    finish_task,
    heartbeat_task,
    lock_lease,
    publish_basic_report,
    record_phase,
)
from app.account_diagnosis_profile_publication import prepare_profile_publication
from app.account_diagnosis_profile_store import collect_task_profile_corrections
from app.account_diagnosis_scoring import DiagnosisSnapshot
from app.billing_meter import DiagnosisRequestBudgetExhausted, diagnosis_billing_context
from app.db_portable import BusinessConnection
from app.external_calls import external_call_context
from app.sub_account_permissions import enforce_sub_account_feature
from app.usage_billing import resolve_wallet_owner
from app.viral_tikhub import (
    DouyinUserPost,
    DouyinUserProfile,
    DouyinXingtuVideoMetrics,
    ViralSourceClient,
    ViralSourceError,
    ViralSourceHttpStatusError,
    ViralSourcePayloadError,
    ViralSourceUnavailable,
    account_diagnosis_client_from_settings,
)

logger = logging.getLogger(__name__)
Connection = Callable[[], AbstractContextManager[BusinessConnection]]
type PairedAnalysis = Callable[
    [Connection, DiagnosisLease, DiagnosisReportPublication, DiagnosisSnapshot], None
]


@dataclass(frozen=True)
class ReferenceResume:
    mode: ReferenceResumeMode


type DiagnosisWork = PairedAnalysis | ReferenceResume
_SNAPSHOT = TypeAdapter(DiagnosisSnapshot)
_SOURCE_FAILED = "ACCOUNT_DIAGNOSIS_SOURCE_FAILED"
_UNCERTAIN = "ACCOUNT_DIAGNOSIS_EXTERNAL_UNCERTAIN"
_DEEP_PENDING = "ACCOUNT_DIAGNOSIS_DEEP_ANALYSIS_UNAVAILABLE"
_BUDGET = "ACCOUNT_DIAGNOSIS_BUDGET_EXHAUSTED"


def _observed_follower_count(checkpoint: dict[str, Any], canonical_account_id: str) -> int | None:
    # 旧检查点只保存数字，无法确认来源账号。新任务和换租均使用带归属的观测。
    observation = checkpoint.get("observedFollowerCount")
    if (
        not isinstance(observation, dict)
        or observation.get("canonicalAccountId") != canonical_account_id
    ):
        return None
    count = observation.get("count")
    return count if type(count) is int and count >= 0 else None


class _SnapshotFailed(RuntimeError):
    def __init__(self, code: str, *, retryable: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


def _request_slots(
    connection: Connection, lease: DiagnosisLease, phase: str, operation_key: str
) -> Callable[[], AbstractContextManager[None]]:
    ordinal = 0

    @contextmanager
    def reserve() -> Iterator[None]:
        nonlocal ordinal
        ordinal += 1
        if ordinal == 1:
            # 逻辑收据已为第一个请求留额，出网前再确认租约。
            with connection() as conn:
                lock_lease(conn, lease)
            yield
            return
        try:
            with connection() as conn:
                slot = begin_external_operation(
                    conn, lease=lease, phase=phase, sample_key=f"wire:{operation_key}:{ordinal}"
                )
                if slot.status != "new":
                    raise _SnapshotFailed(_UNCERTAIN)
                conn.execute(
                    "UPDATE account_diagnosis_job_calls SET audit_ref=%s WHERE operation_key=%s",
                    (operation_key, slot.key),
                )
        except HTTPException as exc:
            if isinstance(exc.detail, dict) and exc.detail.get("code") == _BUDGET:
                raise DiagnosisRequestBudgetExhausted from exc
            raise
        try:
            yield
        except (ViralSourceHttpStatusError, ViralSourcePayloadError):
            with connection() as conn:
                complete_external_operation(
                    conn, lease=lease, key=slot.key, status="failed", audit_ref=operation_key
                )
            raise
        except Exception:
            # 未知异常也可能发生在出网后，保留不确定收据避免重复调用。
            with connection() as conn:
                complete_external_operation(
                    conn, lease=lease, key=slot.key, status="uncertain", audit_ref=operation_key
                )
            raise
        else:
            # 成功内容由原逻辑收据保存，附属收据只记物理请求和对账关系。
            with connection() as conn:
                complete_external_operation(
                    conn,
                    lease=lease,
                    key=slot.key,
                    status="succeeded",
                    result={},
                    audit_ref=operation_key,
                )

    return reserve


def _external_snapshot_call(
    connection: Connection,
    lease: DiagnosisLease,
    sample_key: str,
    fetch: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    with connection() as conn:
        heartbeat_task(conn, lease=lease)
        try:
            call = begin_external_operation(
                conn, lease=lease, phase="snapshot", sample_key=sample_key
            )
        except HTTPException as exc:
            if isinstance(exc.detail, dict) and exc.detail.get("code") == _BUDGET:
                raise _SnapshotFailed(_BUDGET) from exc
            raise
    if call.status == "succeeded" and call.result is not None:
        return call.result
    if call.status != "new":
        raise _SnapshotFailed(_SOURCE_FAILED if call.status == "failed" else _UNCERTAIN)
    try:
        with external_call_context("account_diagnosis_v2", lease.task_id):
            with diagnosis_billing_context(
                call.key, request=_request_slots(connection, lease, "snapshot", call.key)
            ):
                result = fetch()
    except DiagnosisRequestBudgetExhausted as exc:
        with connection() as conn:
            complete_external_operation(
                conn, lease=lease, key=call.key, status="failed", audit_ref=call.key
            )
        raise _SnapshotFailed(_BUDGET) from exc
    except HTTPException as exc:
        with connection() as conn:
            complete_external_operation(
                conn, lease=lease, key=call.key, status="failed", audit_ref=call.key
            )
        raise _SnapshotFailed("ACCOUNT_DIAGNOSIS_ACCOUNT_NOT_FOUND") from exc
    except ViralSourceError as exc:
        # 接口失败可能没有收到响应，供应商账务未确认前不再次发同一请求。
        with connection() as conn:
            complete_external_operation(
                conn, lease=lease, key=call.key, status="uncertain", audit_ref=call.key
            )
        raise _SnapshotFailed(_UNCERTAIN) from exc
    with connection() as conn:
        if sample_key == "profile":
            # 兼容回退应用直接解包旧形状资料收据，精确观测与收据同事务保存。
            count = result.pop("observed_follower_count", None)
            if count is not None:
                phase, checkpoint = checkpoint_for(conn, lease=lease, phase="snapshot")
                record_phase(
                    conn,
                    lease=lease,
                    phase="snapshot",
                    status="running",
                    processed=phase.processed,
                    checkpoint={
                        **(checkpoint or {}),
                        "observedFollowerCount": {
                            "canonicalAccountId": result["sec_user_id"],
                            "count": count,
                        },
                    },
                )
        complete_external_operation(
            conn, lease=lease, key=call.key, status="succeeded", result=result, audit_ref=call.key
        )
    return result


def _fetch_page(client: ViralSourceClient, canonical: str, cursor: int) -> dict[str, Any]:
    page = client.douyin_user_posts(
        sec_user_id=canonical, max_cursor=cursor, count=POSTS_PAGE_SIZE, sort_type=0
    )
    result = asdict(page)
    if not result.get("own_interactions"):
        result.pop("own_interactions", None)
    return result


def _collect_basic_snapshot(
    connection: Connection,
    lease: DiagnosisLease,
    client: ViralSourceClient,
    profile: DouyinUserProfile,
    collected_at: datetime,
) -> DiagnosisSnapshot:
    unique_posts: dict[str, DouyinUserPost] = {}
    cursor = 0
    for index in range(POSTS_MAX_PAGES):
        page = _external_snapshot_call(
            connection,
            lease,
            f"posts:{index}",
            lambda: _fetch_page(client, profile.sec_user_id, cursor),
        )
        for data in page["posts"][:POSTS_PAGE_SIZE]:
            post = DouyinUserPost(**data)
            unique_posts.setdefault(post.aweme_id, post)
        with connection() as conn:
            phase, _ = checkpoint_for(conn, lease=lease, phase="snapshot")
            if len(unique_posts) > phase.processed:
                record_phase(
                    conn,
                    lease=lease,
                    phase="snapshot",
                    status="running",
                    processed=len(unique_posts),
                )
        if not page["has_more"] or page["max_cursor"] is None or page["max_cursor"] == cursor:
            break
        cursor = page["max_cursor"]
    metrics: dict[str, DouyinXingtuVideoMetrics] = {}
    lookup = getattr(client, "douyin_xingtu_kol_id", None)
    videos = getattr(client, "douyin_xingtu_author_videos", None)
    if lookup is not None and videos is not None:
        try:
            author = _external_snapshot_call(
                connection,
                lease,
                "enhancement-author",
                lambda: {"id": lookup(sec_user_id=profile.sec_user_id)},
            )
            if author["id"]:
                metrics_document = _external_snapshot_call(
                    connection,
                    lease,
                    "enhancement-works",
                    lambda: {
                        item.item_id: asdict(item)
                        for item in videos(o_author_id=str(author["id"]), page=1)
                    },
                )
                metrics = {
                    key: DouyinXingtuVideoMetrics(**value)
                    for key, value in metrics_document.items()
                }
        except _SnapshotFailed:
            # 可选的增强调用保留收据，缺少增强时仍交付基础评分。
            pass
    posts = _merge_xingtu_metrics(list(unique_posts.values()), metrics)
    return _snapshot(profile, posts, collected_at=collected_at)


def _snapshot_grants(
    lease: DiagnosisLease,
    canonical_account_id: str,
    collected_at: datetime,
    video_ids: Iterable[str],
) -> list[DiagnosisEvidenceGrant]:
    evidence = [
        DiagnosisEvidence(
            evidenceId="snapshot-profile",
            platform="douyin",
            canonicalAccountId=canonical_account_id,
            source="public",
            capturedAt=collected_at,
            coveredFields=("profileSnapshot",),
        )
    ]
    evidence.extend(
        DiagnosisEvidence(
            evidenceId=f"snapshot-work-{index}",
            platform="douyin",
            canonicalAccountId=canonical_account_id,
            canonicalVideoId=video_id,
            source="public",
            capturedAt=collected_at,
            coveredFields=("workSnapshot",),
        )
        for index, video_id in enumerate(video_ids, start=1)
    )
    return [
        DiagnosisEvidenceGrant(
            report_id=lease.report_id,
            task_id=lease.task_id,
            owner_id=lease.wallet_owner_id,
            target_account_id=canonical_account_id,
            evidence=entry,
        )
        for entry in evidence
    ]


def prepare_basic_payload(
    snapshot: DiagnosisSnapshot, *, lease: DiagnosisLease, canonical_account_id: str
) -> DiagnosisReportPublication:
    """使用真实采集结果准备报告。证据适配应以此快照而非报告 JSON 为来源。"""
    grants = _snapshot_grants(
        lease,
        canonical_account_id,
        snapshot.collected_at,
        (video.aweme_id for video in snapshot.videos),
    )
    report = build_basic_report(
        snapshot,
        canonical_account_id=canonical_account_id,
        config_version=lease.config_version,
        evidence=[grant.evidence for grant in grants],
    )
    return prepare_report_snapshot(report, grants)


def _check_task_scope(conn: BusinessConnection, lease: DiagnosisLease) -> None:
    try:
        enforce_sub_account_feature(conn, actor_id=lease.actor_id, service=SERVICE)
    except HTTPException as exc:
        raise _SnapshotFailed("SUB_ACCOUNT_FEATURE_DISABLED") from exc
    if resolve_wallet_owner(conn, lease.actor_id) != lease.wallet_owner_id:
        raise _SnapshotFailed("ACCOUNT_DIAGNOSIS_SCOPE_CHANGED")


def _run_basic(
    connection: Connection, lease: DiagnosisLease, paired_analysis: PairedAnalysis | None
) -> None:
    with connection() as conn:
        _check_task_scope(conn, lease)
        phase, checkpoint = checkpoint_for(conn, lease=lease, phase="snapshot")
        if phase.status == "succeeded":
            if checkpoint is None:
                raise RuntimeError("已采集阶段缺少基础快照检查点")
        else:
            if checkpoint is None:
                checkpoint = {"collectedAt": datetime.now(UTC).isoformat()}
            record_phase(
                conn,
                lease=lease,
                phase="snapshot",
                status="running",
                processed=phase.processed,
                checkpoint=checkpoint,
            )

    payload = None
    snapshot = None
    if phase.status != "succeeded":
        with connection() as conn:
            client = account_diagnosis_client_from_settings(conn)
        profile = DouyinUserProfile(
            **_external_snapshot_call(
                connection, lease, "profile", lambda: asdict(_load_profile(client, lease.target))
            )
        )
        with connection() as conn:
            task = bind_canonical_account(
                conn,
                lease=lease,
                canonical_account_id=profile.sec_user_id,
                account_handle=profile.unique_id,
            )
            if task.status != "RUNNING":
                return
            _, checkpoint = checkpoint_for(conn, lease=lease, phase="snapshot")
        assert checkpoint is not None
        snapshot = _collect_basic_snapshot(
            connection, lease, client, profile, datetime.fromisoformat(checkpoint["collectedAt"])
        )
        snapshot = replace(
            snapshot,
            observed_follower_count=_observed_follower_count(checkpoint, profile.sec_user_id),
        )
        payload = prepare_basic_payload(
            snapshot, lease=lease, canonical_account_id=profile.sec_user_id
        )
        if paired_analysis is not None:
            checkpoint = {
                **checkpoint,
                "canonicalAccountId": profile.sec_user_id,
                "snapshot": _SNAPSHOT.dump_python(snapshot, mode="json"),
            }
        # 报告与完成检查点一起提交。刷新页面时不需要等待任务终态。
        with connection() as conn:
            phase, _ = checkpoint_for(conn, lease=lease, phase="snapshot")
            record_phase(
                conn,
                lease=lease,
                phase="snapshot",
                status="succeeded",
                processed=phase.processed,
                target=phase.processed,
                checkpoint=checkpoint,
            )
            profile_publication = prepare_profile_publication(
                payload,
                lease=lease,
                snapshot=snapshot,
                corrections=collect_task_profile_corrections(conn, lease=lease),
            )
            publish_basic_report(conn, lease=lease, report=profile_publication.publication)

    if paired_analysis is not None:
        if payload is None and checkpoint is not None and "snapshot" in checkpoint:
            snapshot = _SNAPSHOT.validate_python(checkpoint["snapshot"])
            canonical_account_id = checkpoint["canonicalAccountId"]
            snapshot = replace(
                snapshot,
                observed_follower_count=_observed_follower_count(checkpoint, canonical_account_id),
            )
            payload = prepare_basic_payload(
                snapshot, lease=lease, canonical_account_id=canonical_account_id
            )
        if payload is not None and snapshot is not None:
            paired_analysis(connection, lease, payload, snapshot)
            return

    # 缺少可用的深度采集执行器或旧检查点时，交付已经采集的基础报告。
    with connection() as conn:
        finish_task(conn, lease=lease, status="PARTIAL", error_code=_DEEP_PENDING)


def _end_failed(connection: Connection, lease: DiagnosisLease, error: _SnapshotFailed) -> None:
    with connection() as conn:
        phase, _ = checkpoint_for(conn, lease=lease, phase="snapshot")
        finish_task(
            conn,
            lease=lease,
            status="PARTIAL" if phase.status == "succeeded" else "FAILED",
            error_code=error.code,
            retryable=error.retryable,
        )


def run_diagnosis_job_once(
    connection: Connection, *, worker_id: str, paired_analysis: DiagnosisWork | None = None
) -> bool:
    """开关仅限制受理，已排队任务由常驻 Worker 继续执行。"""
    reference_only = isinstance(paired_analysis, ReferenceResume)
    mode = None
    if isinstance(paired_analysis, ReferenceResume):
        mode = paired_analysis.mode
    elif paired_analysis is not None:
        from app.account_diagnosis_paired_worker import PairedDiagnosis

        if isinstance(paired_analysis, PairedDiagnosis):
            mode = paired_analysis.reference_resume_mode
    if mode is not None:
        from app.account_diagnosis_r07_authority import reference_resume_available

        if not reference_resume_available(mode):
            mode = None
    if reference_only and mode is None:
        return False
    with connection() as conn:
        lease = acquire_task(
            conn, worker_id=worker_id, reference_mode=mode, reference_only=reference_only
        )
    if lease is None:
        return False
    try:
        try:
            if lease.reference_resume_mode is not None:
                from app.account_diagnosis_paired_worker import resume_reference_delivery

                with connection() as conn:
                    _check_task_scope(conn, lease)
                from app.account_diagnosis_paired_worker import PairedDiagnosis

                authorize = (
                    paired_analysis.authorize_own
                    if isinstance(paired_analysis, PairedDiagnosis)
                    else None
                )
                resume_reference_delivery(connection, lease, authorize)
            else:
                assert not isinstance(paired_analysis, ReferenceResume)
                _run_basic(connection, lease, paired_analysis)
        except ViralSourceUnavailable:
            _end_failed(
                connection, lease, _SnapshotFailed("ACCOUNT_DIAGNOSIS_UNAVAILABLE", retryable=True)
            )
        except _SnapshotFailed as exc:
            _end_failed(connection, lease, exc)
    except LeaseLost:
        pass
    except Exception as exc:  # noqa: BLE001 - 过期恢复会处理未提交检查点与未知外呼
        logger.warning("账号诊断任务执行中断 %s (%s)", lease.task_id, type(exc).__name__)
    return True
