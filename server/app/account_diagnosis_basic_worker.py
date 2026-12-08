"""在现有 PG Worker 中采集基础快照，外呼前提交可恢复收据。"""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException

from app.account_diagnosis import (
    POSTS_MAX_PAGES,
    POSTS_PAGE_SIZE,
    SERVICE,
    _load_profile,
    _merge_xingtu_metrics,
    _snapshot,
)
from app.account_diagnosis_job import (
    DiagnosisLease,
    LeaseLost,
    ReportPayload,
    acquire_task,
    begin_external_operation,
    bind_canonical_account,
    checkpoint_for,
    complete_external_operation,
    finish_task,
    heartbeat_task,
    publish_basic_report,
    record_phase,
)
from app.account_diagnosis_scoring import DiagnosisSnapshot, diagnose, report_to_dict
from app.billing_meter import diagnosis_billing_context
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
    ViralSourceUnavailable,
    account_diagnosis_client_from_settings,
)

logger = logging.getLogger(__name__)
Connection = Callable[[], AbstractContextManager[BusinessConnection]]
_SOURCE_FAILED = "ACCOUNT_DIAGNOSIS_SOURCE_FAILED"
_UNCERTAIN = "ACCOUNT_DIAGNOSIS_EXTERNAL_UNCERTAIN"
_DEEP_PENDING = "ACCOUNT_DIAGNOSIS_DEEP_ANALYSIS_UNAVAILABLE"


class _SnapshotFailed(RuntimeError):
    def __init__(self, code: str, *, retryable: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


def _external_snapshot_call(
    connection: Connection,
    lease: DiagnosisLease,
    sample_key: str,
    fetch: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    with connection() as conn:
        heartbeat_task(conn, lease=lease)
        call = begin_external_operation(conn, lease=lease, phase="snapshot", sample_key=sample_key)
    if call.status == "succeeded" and call.result is not None:
        return call.result
    if call.status != "new":
        raise _SnapshotFailed(_SOURCE_FAILED if call.status == "failed" else _UNCERTAIN)
    try:
        with external_call_context("account_diagnosis_v2", lease.task_id):
            with diagnosis_billing_context(call.key):
                result = fetch()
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
        complete_external_operation(
            conn, lease=lease, key=call.key, status="succeeded", result=result, audit_ref=call.key
        )
    return result


def _fetch_page(client: ViralSourceClient, canonical: str, cursor: int) -> dict[str, Any]:
    page = client.douyin_user_posts(
        sec_user_id=canonical, max_cursor=cursor, count=POSTS_PAGE_SIZE, sort_type=0
    )
    return asdict(page)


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


def prepare_basic_payload(
    snapshot: DiagnosisSnapshot, *, lease: DiagnosisLease, canonical_account_id: str
) -> ReportPayload:
    """使用真实采集结果准备报告。证据适配应以此快照而非报告 JSON 为来源。"""
    score = diagnose(snapshot)
    document = {
        "schemaVersion": 2,
        "configVersion": lease.config_version,
        "dataLevel": score.data_level,
        "completeness": "basic_only",
        "missingReasons": [_DEEP_PENDING],
        "account": {
            "platform": "douyin",
            "canonicalAccountId": canonical_account_id,
            "collectedAt": snapshot.collected_at.isoformat(),
        },
        "legacyScore": {**report_to_dict(score), "rubricVersion": "v1"},
        "findings": [],
        "evidence": [],
    }
    return _BasicReportPayload(document)


@dataclass(frozen=True)
class _BasicReportPayload:
    document: dict[str, Any]

    def __call__(
        self,
        *,
        report_id: str,
        task_id: str,
        owner_id: str,
        canonical_account_id: str,
        config_version: str,
    ) -> dict[str, Any]:
        # 基础采集没有证据资产。可读分数来自受保护的采集，不接收自报引用。
        if self.document["evidence"] or self.document["findings"]:
            raise ValueError("基础采集不能附加未经验证的证据")
        if (
            self.document["account"]["canonicalAccountId"] != canonical_account_id
            or self.document["configVersion"] != config_version
        ):
            raise ValueError("基础采集与当前任务不一致")
        return {**self.document, "reportId": report_id}


def _run_basic(connection: Connection, lease: DiagnosisLease) -> None:
    with connection() as conn:
        try:
            enforce_sub_account_feature(conn, actor_id=lease.actor_id, service=SERVICE)
        except HTTPException as exc:
            raise _SnapshotFailed("SUB_ACCOUNT_FEATURE_DISABLED") from exc
        if resolve_wallet_owner(conn, lease.actor_id) != lease.wallet_owner_id:
            raise _SnapshotFailed("ACCOUNT_DIAGNOSIS_SCOPE_CHANGED")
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
        assert checkpoint is not None
        snapshot = _collect_basic_snapshot(
            connection, lease, client, profile, datetime.fromisoformat(checkpoint["collectedAt"])
        )
        payload = prepare_basic_payload(
            snapshot, lease=lease, canonical_account_id=profile.sec_user_id
        )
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
            publish_basic_report(conn, lease=lease, report=payload)

    # M1 只有基础采集执行器，后续深度阶段接入前保留基础版并释放积分。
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


def run_diagnosis_job_once(connection: Connection, *, worker_id: str) -> bool:
    """开关仅限制受理，已排队任务由常驻 Worker 继续执行。"""
    with connection() as conn:
        lease = acquire_task(conn, worker_id=worker_id)
    if lease is None:
        return False
    try:
        try:
            _run_basic(connection, lease)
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
