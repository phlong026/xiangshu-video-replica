from __future__ import annotations

import argparse
import logging
import os
import signal
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import AbstractContextManager, closing, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from types import FrameType
from typing import Any, Literal, Protocol
from uuid import uuid4

import psycopg
from fastapi import HTTPException

from app import character_image_generation as views
from app import content_store
from app.analysis import VideoAnalysisProvider
from app.analysis_routes import (
    AnalysisTaskLease,
    AnalysisTaskWork,
    acquire_analysis_task,
    complete_analysis_task,
    fail_analysis_task,
    perform_analysis_task,
    prepare_analysis_task,
    stop_analysis_task_submission,
)
from app.billing_meter import billing_context
from app.character_image_generation import (
    CharacterImageProvider,
    acquire_character_generation_task,
)
from app.db_pg import (
    GENERATION_WORK_CHANNEL,
    DatabaseMode,
    check_pg_ready,
    close_pg_pool,
    pg_transaction,
    resolve_database_config,
    validate_customer_production,
)
from app.db_portable import BusinessConnection, BusinessRow
from app.external_calls import external_call_context
from app.first_frame_routes import (
    get_character_sheet_image_provider,
    get_first_frame_quality_inspector,
    get_image_provider,
)
from app.first_frames import (
    FirstFrameQualityInspector,
    ImageProvider,
    bounded_source_frame_quality_inspector,
    delete_created_first_frames,
)
from app.generation import (
    GenerationSubmissionWork,
    GenerationTaskSupersededError,
    H3Provider,
    H3ProviderFailed,
    H3ProviderSettingsUnavailable,
    MetasoH3Provider,
    ProviderRequestContractError,
    ReconcileOperationLease,
    SubmissionUncertain,
    acquire_generation_reconcile_operation,
    acquire_generation_work,
    cancel_generation_task_on_drain,
    complete_generation_reconcile_operation,
    fail_generation_reconcile_operation,
    finalize_generation_direct_result,
    h3_provider_for_task,
    hold_generation_task_submission,
    is_submission_rejection,
    mark_generation_task_running,
    mark_task_first_frame_url_sign_failed,
    mark_task_provider_failed,
    mark_task_provider_request_contract_failed,
    mark_task_provider_settings_unavailable,
    mark_task_submission_uncertain,
    perform_generation_reconcile_operation,
    prepare_generation_reconcile_operation,
    prepare_generation_submission,
    reschedule_generation_poll,
)
from app.hifly import HiflyClient, HiflySettingsUnavailable, hifly_client_from_settings
from app.image_tasks import (
    IMAGE_TASK_LEASE_MINUTES,
    IMAGE_TASK_QUALITY_CHECKPOINT_MAX_ATTEMPTS,
    CharacterSheetTaskPrepared,
    FirstFrameTaskPrepared,
    ImageTaskLease,
    ImageTaskTable,
    acquire_character_sheet_task,
    acquire_first_frame_task,
    cancel_first_frame_task_on_drain,
    complete_character_sheet_task,
    complete_first_frame_task,
    fail_image_task,
    hold_first_frame_task_submission,
    inspect_character_sheet_task,
    log_image_task_failure,
    perform_character_sheet_task,
    prepare_character_sheet_task,
    prepare_first_frame_task,
    quality_inspector_backoff_seconds,
    rate_limit_backoff_seconds,
    record_image_task_provider,
    renew_image_task_lease,
    run_first_frame_task_outside_transaction,
    save_first_frame_provider_submission,
    save_first_frame_task_checkpoint,
)
from app.media_routes import get_media_storage
from app.operation_costs import begin_operation_cost, complete_operation_cost
from app.oral_worker import (
    OralLeaseLostError,
    OralWorkKind,
    OralWorkLease,
    OralWorkResult,
    claim_oral_work,
    discard_uncommitted_oral_asset,
    finalize_oral_work,
    perform_oral_work,
    prepare_oral_work,
)
from app.replica_prompt import (
    ReplicaPromptTaskLease,
    ReplicaPromptTaskWork,
    acquire_replica_prompt_task,
    complete_replica_prompt_task,
    fail_replica_prompt_task,
    perform_replica_prompt_task,
    prepare_replica_prompt_task,
)
from app.script_from_audio import (
    PreparedScriptFromAudio,
    ScriptFromAudioTaskLease,
    acquire_script_from_audio_task,
    checkpoint_script_from_audio_task,
    complete_script_from_audio_task,
    fail_script_from_audio_task,
    mark_script_from_audio_submission_started,
    perform_script_from_audio_task,
    prepare_script_from_audio_task,
)
from app.script_rewrite import (
    GEMINI_REWRITE_SERVICE,
    PreparedScriptRewrite,
    ScriptRewriteTaskLease,
    acquire_script_rewrite_task,
    complete_script_rewrite_task,
    fail_script_rewrite_task,
    mark_script_rewrite_submission_started,
    perform_script_rewrite_task,
    prepare_script_rewrite_task,
    switch_script_rewrite_to_fallback,
)
from app.source_frames import (
    FFmpegSourceFrameExtractor,
    SourceFrameExtractionPlan,
    SourceFrameExtractor,
    SourceFrameQualityInspector,
    SourceFrameTaskLease,
    acquire_source_frame_task,
    complete_source_frame_task,
    delete_created_source_frames,
    fail_source_frame_task,
    perform_source_frame_extraction,
    prepare_source_frame_task,
    record_source_frame_quality_started,
)
from app.storage import (
    StorageAdapter,
    StorageBackendUnavailable,
    StoragePermissionError,
)
from app.viral_import import (
    ViralImportLease,
    acquire_viral_import_task,
    complete_viral_import_task,
    fail_viral_import_task,
    perform_viral_import_task,
    prepare_viral_import_task,
)
from app.viral_refresh import (
    ViralRefreshLease,
    acquire_viral_refresh_task,
    complete_viral_refresh_task,
    fail_viral_refresh_task,
)
from app.worker_identity import new_worker_instance_id

logger = logging.getLogger(__name__)


@contextmanager
def _worker_transaction() -> Iterator[BusinessConnection]:
    with pg_transaction() as raw_conn:
        yield BusinessConnection.postgres(raw_conn)


def _cleanup_audio_objects(
    connection: Callable[[], AbstractContextManager[BusinessConnection]],
    storage: StorageAdapter,
) -> None:
    # Leave uncertain submissions' input available until the signed URL expires.
    cutoff = (datetime.now(UTC) - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    with connection() as conn:
        rows = conn.execute(
            "SELECT id,audio_object_key FROM script_from_audio_tasks "
            "WHERE audio_object_key IS NOT NULL AND (status IN ('SUCCEEDED','FAILED') "
            "OR (status='SUBMISSION_UNCERTAIN' AND updated_at<=%s)) "
            "AND (next_attempt_at IS NULL OR next_attempt_at<=%s) "
            "ORDER BY updated_at,id LIMIT 10",
            (cutoff, now),
        ).fetchall()
    for row in rows:
        try:
            with connection() as conn:
                # The gate re-reads references at delete time. A refusal means the
                # bytes belong to a surviving reference (registry or another asset),
                # in which case only this task's now-stale column is cleared.
                content_store.delete_object_if_unreferenced(
                    conn,
                    storage,
                    str(row["audio_object_key"]),
                    actor_id="script-from-audio-cleanup",
                )
                conn.execute(
                    "UPDATE script_from_audio_tasks SET audio_object_key=NULL "
                    "WHERE id=%s AND audio_object_key=%s "
                    "AND status IN ('SUCCEEDED','FAILED','SUBMISSION_UNCERTAIN')",
                    (row["id"], row["audio_object_key"]),
                )
                conn.commit()
        except Exception as exc:
            # 权限/网络故障保持清理凭据，但不要每个空闲轮次重复访问对象存储。
            retry_at = (datetime.now(UTC) + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
            with connection() as conn:
                conn.execute(
                    "UPDATE script_from_audio_tasks SET next_attempt_at=%s "
                    "WHERE id=%s AND audio_object_key=%s "
                    "AND status IN ('SUCCEEDED','FAILED','SUBMISSION_UNCERTAIN')",
                    (retry_at, row["id"], row["audio_object_key"]),
                )
                conn.commit()
            logger.warning("ASR cleanup deferred for task %s: %s", row["id"], type(exc).__name__)


def _run_audio_lease(
    lease: ScriptFromAudioTaskLease,
    *,
    storage: StorageAdapter,
) -> None:
    submission_started = False
    work = None

    def before_provider_call() -> None:
        nonlocal submission_started
        with _worker_transaction() as conn:
            mark_script_from_audio_submission_started(conn, lease=lease)
        submission_started = True

    def checkpoint(provider_task_id: str | None = None) -> None:
        with _worker_transaction() as conn:
            checkpoint_script_from_audio_task(conn, lease=lease, provider_task_id=provider_task_id)

    def prepare(conn: BusinessConnection) -> _Perform:
        nonlocal work
        work = prepare_script_from_audio_task(conn, lease=lease, storage=storage)
        return partial(perform, work)

    def perform(prepared: PreparedScriptFromAudio) -> _Publish:
        nonlocal submission_started
        submission_started = prepared.provider_task_id is not None
        # 方案 P0-9：语音转写的第三方调用归到本条任务（含轮询恢复），失败原因可查。
        with external_call_context("SCRIPT_FROM_AUDIO", lease.id, attempt=lease.attempt):
            result = perform_script_from_audio_task(
                prepared,
                before_provider_call=before_provider_call,
                on_submitted=checkpoint,
                heartbeat=checkpoint,
            )
        return partial(
            complete_script_from_audio_task,
            lease=lease,
            result=result,
            audio_deleted=prepared.audio_deleted,
        )

    def fail(exc: Exception) -> _FailureWrite:
        return partial(
            fail_script_from_audio_task,
            lease=lease,
            cause=exc,
            submission_started=submission_started,
            audio_deleted=work.audio_deleted if work is not None else False,
        )

    _execute_media(prepare, fail, failure_policy="lease_guarded")


def source_frame_semantic_inspector(
    conn: BusinessConnection,
    *,
    override: SourceFrameQualityInspector | None,
    shared_inspector: FirstFrameQualityInspector | None,
) -> SourceFrameQualityInspector | None:
    if override is not None:
        return override
    if shared_inspector is not None:
        return bounded_source_frame_quality_inspector(shared_inspector)
    try:
        return bounded_source_frame_quality_inspector(get_first_frame_quality_inspector(conn))
    except HTTPException as exc:
        detail: dict[str, Any] = exc.detail if isinstance(exc.detail, dict) else {}
        logger.warning(
            "source-frame semantic scoring unavailable: code=%s",
            detail.get("code", "UNKNOWN"),
        )
        return None


def _record_pg_source_frame_quality_started(
    lease: SourceFrameTaskLease,
    inspector: SourceFrameQualityInspector,
) -> None:
    with _worker_transaction() as conn:
        record_source_frame_quality_started(
            conn,
            lease=lease,
            provider=getattr(inspector, "provider_name", None),
            model=getattr(inspector, "model", None),
        )


def _run_pg_source_frame_once(
    *,
    worker_id: str,
    storage: StorageAdapter,
    extractor: SourceFrameExtractor | None,
    quality_inspector: SourceFrameQualityInspector | None,
    shared_inspector: FirstFrameQualityInspector | None,
) -> bool:
    from app.usage_billing import accept_operation, finish_source

    with _worker_transaction() as conn:
        lease = acquire_source_frame_task(conn, worker_id=worker_id)
    if lease is None:
        return False
    cleanup: Callable[[], None] | None = None

    def prepare(conn: BusinessConnection) -> _Perform:
        plan = prepare_source_frame_task(conn, lease=lease)
        accept_operation(
            conn,
            user_id=lease.created_by_user_id,
            service="quality_inspection",
            source_id=lease.id,
            units=1,
        )
        inspector = source_frame_semantic_inspector(
            conn, override=quality_inspector, shared_inspector=shared_inspector
        )
        return partial(perform, plan, inspector)

    def perform(
        plan: SourceFrameExtractionPlan, inspector: SourceFrameQualityInspector | None
    ) -> _Publish:
        nonlocal cleanup
        with (
            billing_context(
                lease.id, user_id=lease.created_by_user_id, source_kind="quality_inspection"
            ),
            external_call_context("SOURCE_FRAME", lease.id, attempt=lease.attempt),
        ):
            stored = perform_source_frame_extraction(
                plan,
                storage=storage,
                extractor=extractor or FFmpegSourceFrameExtractor(),
                quality_inspector=inspector,
                before_quality_call=partial(
                    _record_pg_source_frame_quality_started, lease, inspector
                )
                if inspector is not None
                else None,
            )
        cleanup = partial(
            delete_created_source_frames, storage, stored.created_assets, actor_id=plan.actor.id
        )

        def publish(conn: BusinessConnection) -> tuple[str, str]:
            finish_source(
                conn,
                lease.id,
                service="quality_inspection",
                user_id=lease.created_by_user_id,
                units=1,
                succeeded=True,
            )
            complete_source_frame_task(conn, lease=lease, plan=plan, stored=stored)
            return plan.project_id, lease.id

        return publish

    def fail(exc: Exception) -> _FailureWrite:
        if cleanup:
            cleanup()
        return partial(fail_source_frame_task, lease=lease, cause=exc)

    _execute_media(prepare, fail)
    return True


def _is_quality_settings_failure(exc: HTTPException) -> bool:
    detail: dict[str, Any] = exc.detail if isinstance(exc.detail, dict) else {}
    return str(detail.get("code", "")).startswith("FIRST_FRAME_QUALITY_SETTINGS_")


def _sleep_rate_limit_backoff(exc: Exception, lease: Any) -> None:
    """429 错峰退避：必须在数据库事务外 sleep，避免占着连接等限流窗口。

    full jitter 退避同时形成背压，压住同 worker 后续任务的提交节奏；
    非 429 失败返回 0，不增加任何延迟。
    """
    backoff = rate_limit_backoff_seconds(exc, attempt=int(lease.attempt))
    if backoff > 0:
        time.sleep(backoff)


def _sleep_quality_inspector_backoff(exc: Exception, lease: Any) -> None:
    """首帧质检断点恢复退避：在事务外等待上游 503/超时/偶发 401 窗口恢复。"""
    if int(lease.attempt) >= IMAGE_TASK_QUALITY_CHECKPOINT_MAX_ATTEMPTS:
        return
    backoff = quality_inspector_backoff_seconds(exc, attempt=int(lease.attempt))
    if backoff > 0:
        time.sleep(backoff)


def _oral_settings_failure(kind: OralWorkKind) -> OralWorkResult:
    if kind.endswith("submit"):
        return OralWorkResult("failed", message="数字人服务未配置，任务未提交")
    if kind == "task_archive":
        return OralWorkResult("failed", message="数字人服务暂不可用，成片链接获取失败")
    return OralWorkResult("waiting", message="数字人服务暂不可用")


def _fail_viral_refresh_if_current(
    conn: BusinessConnection, *, lease: ViralRefreshLease, cause: Exception
) -> None:
    try:
        fail_viral_refresh_task(conn, lease=lease, cause=cause)
    except HTTPException as lease_error:
        detail: dict[str, object] = (
            lease_error.detail if isinstance(lease_error.detail, dict) else {}
        )
        if detail.get("code") != "VIRAL_REFRESH_LEASE_LOST":
            raise
        conn.rollback()
        logger.warning("viral refresh failure ignored after lease loss: task=%s", lease.id)


def _run_pg_viral_refresh(lease: ViralRefreshLease, storage: StorageAdapter) -> None:
    from app.viral_collection import run_viral_collection

    def perform() -> _Publish:
        # 方案 P0-9：采集过程中的数据源调用归到本条刷新任务，管理端能按任务查到。
        with external_call_context("VIRAL_REFRESH", lease.id, attempt=lease.attempt):
            run_viral_collection(lease, storage)
        return partial(complete_viral_refresh_task, lease=lease)

    def fail(exc: Exception) -> _FailureWrite:
        return partial(_fail_viral_refresh_if_current, lease=lease, cause=exc)

    _perform_media(perform, fail, lease_guarded=True)


type _Publish = Callable[[BusinessConnection], tuple[str, str] | None]
type _Perform = Callable[[], _Publish | None]
type _FailureWrite = Callable[[BusinessConnection], None]
type _Failure = Callable[[Exception], _FailureWrite | None]


def _record_failure(fail: _Failure, exc: Exception) -> None:
    # 清理和退避先在事务外完成，失租后也可能无需写库。
    write = fail(exc)
    if write is not None:
        with _worker_transaction() as conn:
            write(conn)


def _execute_media(
    prepare: Callable[[BusinessConnection], _Perform],
    fail: _Failure,
    *,
    failure_policy: Literal["prepare_only", "before_commit", "lease_guarded"] = "before_commit",
) -> None:
    """领取后只推进一步。准备和交付各自提交，耗时的调用不持有连接。"""
    try:
        with _worker_transaction() as conn:
            perform = prepare(conn)
    except Exception as exc:
        _record_failure(fail, exc)
        return
    _perform_media(
        perform,
        None if failure_policy == "prepare_only" else fail,
        lease_guarded=failure_policy == "lease_guarded",
    )


def _perform_media(
    perform: _Perform, fail: _Failure | None, *, lease_guarded: bool = False
) -> None:
    written = False
    try:
        publish = perform()
        if publish is None:  # 异步受理，回执已经持久化
            return
        with _worker_transaction() as conn:
            parent = publish(conn)
            written = True
    except Exception as exc:
        # 提交回执丢失时，只有按原租约更新 RUNNING 任务且无资产补偿的失败处理可重试。
        if fail is None or (written and not lease_guarded):
            raise
        _record_failure(fail, exc)
        return
    if parent is not None:
        _wake_replica_parent(*parent)


def _run_view(
    task: BusinessRow, storage: StorageAdapter, provider: CharacterImageProvider | None
) -> None:
    result: views.CharacterImageResult | None = None
    stored_key: str | None = None
    asset_id = str(uuid4())

    def storage_error(exc: Exception) -> views.CharacterImageProviderFailed:
        logger.warning("Character storage failed task=%s: %s", task["id"], type(exc).__name__)
        return views.CharacterImageProviderFailed(
            "CHARACTER_STORAGE_UNAVAILABLE",
            "character source or output storage is unavailable",
            retriable=True,
        )

    def prepare(conn: BusinessConnection) -> _Perform:
        uri = views.view_source_uri(conn, task)
        return partial(perform, uri, views.view_object_key(task, asset_id))

    def perform(source_uri: str, key: str) -> _Publish:
        nonlocal result, stored_key
        request = views.load_character_image_request(storage, task, source_uri)
        with _worker_transaction() as conn:
            views.require_view_access(conn, task)
            selected = views.resolve_character_image_provider(
                conn, provider=provider, provider_name=str(task["provider"])
            )
            cost_id = begin_operation_cost(
                conn,
                source_type="character_generation_task",
                source_id=f"{request.task_id}:{request.attempt}",
                subject="character_sheet_image",
                user_id=str(task["created_by"]),
                metadata={"view_type": request.view_type},
            )

        try:
            result = selected.generate_view(request)
        finally:
            # 供应商成本与客户交付分开提交，质检、失租或发布回滚都不能抹掉真实产量。
            for retry in (False, True):
                try:
                    with _worker_transaction() as conn:
                        complete_operation_cost(
                            conn, record_id=cost_id, usage_amount=1 if result else None
                        )
                    break
                except psycopg.OperationalError:
                    if retry:
                        raise
                    # 只重放同一条幂等记账，不能重调供应商。
                    logger.warning(
                        "Retrying character cost write task=%s", task["id"], exc_info=True
                    )
        image, quality = views.inspect_view(result, request)
        with _worker_transaction() as conn:
            views.require_view_access(conn, task)
        try:
            stored = storage.put_object(key, image.content, content_type=image.content_type)
        except (OSError, StorageBackendUnavailable, ValueError) as exc:
            raise storage_error(exc) from exc
        stored_key = key

        def publish(conn: BusinessConnection) -> None:
            views.publish_character_view(
                conn,
                task=task,
                result=image,
                auto_quality=quality,
                core_asset_id=asset_id,
                stored=stored,
            )

        return publish

    def fail(exc: Exception) -> _FailureWrite:
        if stored_key is not None:
            views.delete_character_object_quietly(storage, stored_key)
        if isinstance(
            exc, (views.CharacterImageProviderFailed, views.CharacterGenerationLeaseLost)
        ):
            error = exc
        elif result is None and isinstance(
            exc, (KeyError, OSError, StorageBackendUnavailable, ValueError)
        ):
            error = storage_error(exc)
        else:
            raise exc
        return partial(views.fail_character_view, task=task, error=error, result=result)

    with external_call_context(
        "CHARACTER_VIEW_IMAGE", str(task["id"]), attempt=int(task["attempt"])
    ):
        _execute_media(prepare, fail)


def _video_delivery(
    lease: dict[str, Any], result_url: str, output_seconds: float | None = None
) -> _Publish:
    def publish(conn: BusinessConnection) -> tuple[str, str]:
        finalize_generation_direct_result(
            conn,
            lease=lease,
            result_url=result_url,
            output_seconds=output_seconds
            if output_seconds is not None
            else lease.get("actual_output_seconds"),
        )
        return str(lease["project_id"]), str(lease["batch_id"])

    return publish


def _deliver_pg_generation_result(
    *, lease: dict[str, Any], result_url: str, output_seconds: float | None = None
) -> None:
    _perform_media(partial(_video_delivery, lease, result_url, output_seconds), None)


def _submit_video(lease: dict[str, Any], work: GenerationSubmissionWork) -> _Publish | None:
    try:
        if not lease.get("cost_rate_subject_snapshot") and lease.get("created_by_user_id"):
            from app.tenant_guard import require_company_access

            with _worker_transaction() as conn:
                require_company_access(conn, str(lease["created_by_user_id"]), service="video_768p")
        if subject := lease.get("cost_rate_subject_snapshot"):
            with _worker_transaction() as conn:
                begin_operation_cost(
                    conn,
                    source_type="generation_task",
                    source_id=f"{lease['id']}:{lease['attempt']}",
                    subject=str(subject),
                    user_id=str(lease["created_by_user_id"]),
                    generation_task_id=str(lease["id"]),
                )
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
        # 仅处理确认未外发的撤权，平台受理后必须继续走原回执流程。
        return partial(cancel_generation_task_on_drain, lease=lease, access_revoked=True)
    created_id: str | None = None
    provider = work.provider

    def persist(provider_task_id: str) -> None:
        nonlocal created_id
        # 落库失败时仍要带着已受理的任务号进入核对，禁止重发。
        created_id = provider_task_id
        with _worker_transaction() as conn:
            mark_generation_task_running(
                conn,
                lease=lease,
                provider_task_id=provider_task_id,
                provider_request=work.provider_request,
                release_lease=isinstance(provider, MetasoH3Provider),
            )

    def uncertain(message: str, receipt: str | None) -> _Publish:
        return partial(
            mark_task_submission_uncertain, lease=lease, message=message, provider_task_id=receipt
        )

    try:
        if isinstance(provider, MetasoH3Provider):
            provider.task_created_observer = persist
            provider.submit_image_to_video(work.provider_request)
            return None
        result = provider.create_image_to_video(work.provider_request)
        persist(result.provider_task_id)
    except SubmissionUncertain as exc:
        return uncertain(str(exc), created_id)
    except H3ProviderFailed as exc:
        if (
            isinstance(provider, MetasoH3Provider)
            and exc.provider_task_id is not None
            and not exc.terminal
        ):
            return uncertain("Provider submission needs reconciliation.", exc.provider_task_id)
        return partial(
            mark_task_provider_failed,
            lease=lease,
            provider_task_id=exc.provider_task_id,
            submission_rejected=is_submission_rejection(exc),
        )
    except Exception:
        if created_id is None:
            raise
        return uncertain("Provider task was created but persistence failed.", created_id)
    return _video_delivery(lease, result.result_url, result.output_seconds)


def _poll_video(lease: dict[str, Any], provider: H3Provider) -> _Publish:
    receipt = str(lease["provider_task_id"])
    retry = partial(reschedule_generation_poll, lease=lease, delay_seconds=15)
    failed = partial(mark_task_provider_failed, lease=lease, provider_task_id=receipt)
    try:
        query = provider.query_image_to_video(receipt)
    except H3ProviderFailed as exc:
        return (
            partial(failed, provider_reason=exc.provider_reason or str(exc))
            if exc.terminal
            else retry
        )

    if query.status == "RUNNING":
        return partial(reschedule_generation_poll, lease=lease)
    if query.status in {"FAILED", "CANCELLED"}:
        return partial(failed, provider_reason=query.failure_reason)
    if query.result_url is None:
        return retry
    return _video_delivery(lease, query.result_url, query.output_seconds)


def _submission_allowed(
    domain: str,
    task_id: str,
    attempt: int,
    *,
    on_drain: Callable[[BusinessConnection], None],
    on_hold: Callable[[BusinessConnection], None],
) -> bool:
    """先提交父行锁下的发送意图，再允许外呼。手工任务没有父编排。"""
    from app import replica_pipeline as rp

    with _worker_transaction() as conn:
        parent = rp.pipeline_id_for_sub_task(conn, domain=domain, sub_task_id=task_id)
        if parent is None or rp.issue_submit_intent(
            conn, pipeline_id=parent, sub_task_id=task_id, domain=domain, attempt=attempt
        ):
            return True
    # 拒绝后重新读取父状态。只有排空或终态可以释放预占，挂起要等待恢复。
    with _worker_transaction() as conn:
        status = rp.pipeline_status_of(conn, parent)
        if status == rp.STATUS_DRAINING or status in rp.TERMINAL_STATUSES:
            on_drain(conn)
        else:
            on_hold(conn)
    return False


def _run_pg_generation_step(
    *,
    lease: dict[str, Any],
    first_frame_storage: StorageAdapter,
    provider_override: H3Provider | None = None,
) -> None:
    from app.replica_pipeline import INTENT_DOMAIN_GENERATION

    status = str(lease["status"])
    # 历史归档和付费重试只做交付，不再依赖供应商配置。
    if status == "ARCHIVING" or (
        status == "SUBMITTING"
        and lease.get("archive_status") == "ARCHIVE_FAILED"
        and lease.get("provider_result_url")
    ):
        _deliver_pg_generation_result(lease=lease, result_url=str(lease["provider_result_url"]))
        return
    if status not in {"SUBMITTING", "RUNNING"}:
        return
    task_id = str(lease["id"])
    if status == "SUBMITTING" and not _submission_allowed(
        INTENT_DOMAIN_GENERATION,
        task_id,
        int(lease["attempt"]),
        on_drain=lambda conn: cancel_generation_task_on_drain(conn, lease=lease),
        on_hold=lambda conn: hold_generation_task_submission(conn, lease=lease),
    ):
        return

    def prepare(conn: BusinessConnection) -> _Perform:
        if status == "RUNNING":
            provider = provider_override or h3_provider_for_task(
                conn, str(lease["provider"]), task_id=task_id
            )
            return partial(_poll_video, lease, provider)
        work = prepare_generation_submission(
            conn, lease=lease, first_frame_storage=first_frame_storage, provider=provider_override
        )
        return partial(_submit_video, lease, work)

    def fail(exc: Exception) -> _FailureWrite:
        if isinstance(exc, H3ProviderSettingsUnavailable):
            return (
                partial(reschedule_generation_poll, lease=lease, delay_seconds=60)
                if status == "RUNNING"
                else partial(mark_task_provider_settings_unavailable, lease=lease)
            )
        if status != "SUBMITTING":
            raise exc
        if isinstance(exc, ProviderRequestContractError):
            return partial(mark_task_provider_request_contract_failed, lease=lease)
        if isinstance(exc, (StorageBackendUnavailable, StoragePermissionError, ValueError)):
            return partial(mark_task_first_frame_url_sign_failed, lease=lease)
        raise exc

    _execute_media(prepare, fail, failure_policy="prepare_only")


_RECONCILE_INTERVAL_ENV = "VIDEO_REPLICA_RECONCILE_INTERVAL_SECONDS"
_DEFAULT_RECONCILE_INTERVAL_SECONDS = 30.0
# 对账专用的 advisory lock 命名空间。用事务级（xact）变体，事务结束即释放，
# 不需要也不应该显式 unlock。沿用项目既有约定：hashtext('域:用途') 字符串，
# 与 payment:settings / billing:tariffs 同构。
_RECONCILE_LOCK_NAMESPACE = "billing:reconcile"

_WORKER_CONCURRENCY_ENV = "VIDEO_REPLICA_WORKER_CONCURRENCY"

_reconcile_deadline = 0.0


def _reconcile_interval_seconds() -> float:
    """对账周期秒数；0 表示每轮都尝试（等价旧行为，仅用于排障）。"""
    raw = os.environ.get(_RECONCILE_INTERVAL_ENV, "").strip()
    if not raw:
        return _DEFAULT_RECONCILE_INTERVAL_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        logger.warning(
            "invalid %s=%r, falling back to %.0fs",
            _RECONCILE_INTERVAL_ENV,
            raw,
            _DEFAULT_RECONCILE_INTERVAL_SECONDS,
        )
        return _DEFAULT_RECONCILE_INTERVAL_SECONDS


def _reconcile_due() -> bool:
    """进程内节流：到点才返回 True，并顺延下一次截止时间。"""
    global _reconcile_deadline
    now = time.monotonic()
    if now < _reconcile_deadline:
        return False
    _reconcile_deadline = now + _reconcile_interval_seconds()
    return True


# 待支付充值订单兜底 sweep（审计修复 M3）。与对账分开节流：对账是 30 秒级的
# 纯 DB 兜底，这里要外呼支付网关查单，默认 10 分钟一轮足够（回调正常到达时
# 根本轮不到 sweep 收口）。
_RECHARGE_SWEEP_INTERVAL_ENV = "VIDEO_REPLICA_RECHARGE_SWEEP_INTERVAL_SECONDS"
_DEFAULT_RECHARGE_SWEEP_INTERVAL_SECONDS = 600.0
# 会话级 advisory lock（autocommit 连接上 try/unlock）：sweep 内部外呼网关，
# 事务级锁会跨外呼持锁，绝不可用。沿用 hashtext('域:用途') 约定。
_RECHARGE_SWEEP_LOCK_NAMESPACE = "recharge:orders:sweep"

_recharge_sweep_deadline = 0.0


def _recharge_sweep_interval_seconds() -> float:
    raw = os.environ.get(_RECHARGE_SWEEP_INTERVAL_ENV, "").strip()
    if not raw:
        return _DEFAULT_RECHARGE_SWEEP_INTERVAL_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        logger.warning(
            "invalid %s=%r, falling back to %.0fs",
            _RECHARGE_SWEEP_INTERVAL_ENV,
            raw,
            _DEFAULT_RECHARGE_SWEEP_INTERVAL_SECONDS,
        )
        return _DEFAULT_RECHARGE_SWEEP_INTERVAL_SECONDS


def _recharge_sweep_due() -> bool:
    global _recharge_sweep_deadline
    now = time.monotonic()
    if now < _recharge_sweep_deadline:
        return False
    _recharge_sweep_deadline = now + _recharge_sweep_interval_seconds()
    return True


# F3 长尾段（评审 P1）的慢频节流：默认每 30 分钟随某一轮 sweep 顺带跑一次
# （长尾候选多、每轮小限额，靠持续轮转覆盖全部候选），不出高频段的节拍。
_RECHARGE_LONG_TAIL_INTERVAL_SECONDS = 30 * 60.0

_recharge_long_tail_deadline = 0.0


def _recharge_long_tail_due() -> bool:
    global _recharge_long_tail_deadline
    now = time.monotonic()
    if now < _recharge_long_tail_deadline:
        return False
    _recharge_long_tail_deadline = now + _RECHARGE_LONG_TAIL_INTERVAL_SECONDS
    return True


def _run_recharge_order_sweep_once() -> None:
    """跑一轮待支付订单兜底（查单补账 + 过期关闭），失败只记日志不打断任务。

    自管 autocommit 连接：结算/关闭各自成为短事务，网关查单期间不持任何
    事务；会话级 advisory lock 保证同一时刻全集群只有一个 worker 在跑。
    通道闭包都走 provider 抽象（query_order 在 provider 内部做专有配置的
    适配）——直接构造底层 client 会拿到通用 MerchantConfig/DeploymentConfig
    而缺 pid/key/query_url，查单必然失败（评审 P1）。provider 注册发生在
    模块导入副作用里，独立进程必须显式导入。
    """
    import psycopg

    import app.zpay_provider  # noqa: F401 - 注册 provider（独立进程无路由导入）
    from app.payment_provider import get_payment_provider
    from app.recharge_order_sweep import sweep_pending_recharge_orders
    from app.settings import SettingsRepository
    from app.wechat_native_client import (
        WeChatNativeClient,
        merchant_config_from_settings,
    )
    from app.zpay import ZPayOrderQueryResult

    try:
        config = resolve_database_config()
        if config.mode is not DatabaseMode.POSTGRESQL or not config.dsn:
            return
        with psycopg.connect(config.dsn, autocommit=True) as raw:
            lock_row = raw.execute(
                "SELECT pg_try_advisory_lock(hashtext(%s))",
                (_RECHARGE_SWEEP_LOCK_NAMESPACE,),
            ).fetchone()
            if lock_row is None or not lock_row[0]:
                return
            try:
                conn = BusinessConnection.postgres(raw)
                # 两个通道的查询闭包各自构建；配置缺失的通道传 None 整段跳过，
                # 不让一个未配置的通道拖垮另一个的正常兜底。
                wechat_query = None
                try:
                    wechat_merchant = merchant_config_from_settings(
                        SettingsRepository(conn).load_wechat_native_config()
                    )
                    wechat_client = WeChatNativeClient()
                    wechat_query = lambda order_no: wechat_client.query_order(  # noqa: E731
                        merchant=wechat_merchant, out_trade_no=order_no
                    )
                except ValueError:
                    logger.info("recharge sweep: wechat_native channel not configured")
                zpay_query = None
                zpay_allowed_channels = None
                try:
                    zpay_provider = get_payment_provider("zpay")
                    zpay_merchant = zpay_provider.load_merchant_config(conn)
                    zpay_deployment = zpay_provider.load_deployment_config()
                    zpay_allowed_channels = zpay_merchant.allowed_channels

                    def zpay_query(order_no: str) -> ZPayOrderQueryResult:
                        # provider 返回通用 OrderQueryResult；这里显式适配成
                        # sweep 契约的专有应答类（字段逐一搬运，类型全程具体）。
                        generic = zpay_provider.query_order(
                            merchant=zpay_merchant,
                            deployment=zpay_deployment,
                            merchant_order_no=order_no,
                        )
                        return ZPayOrderQueryResult(
                            paid=generic.paid,
                            merchant_order_no=generic.merchant_order_no,
                            provider_trade_no=generic.provider_trade_no,
                            amount_fen=generic.amount_fen,
                            channel=generic.channel,
                            response_digest=generic.response_digest,
                        )

                except ValueError:
                    logger.info("recharge sweep: zpay channel not configured")
                # 长尾段慢频档（评审 P1：高频窗出窗 ≠ 资金责任截止）：到期随
                # 本轮顺带跑；advisory lock 保证同刻全集群只有一个在跑，节流
                # 状态是进程内的近似即可。
                long_tail = _recharge_long_tail_due()
                outcome = sweep_pending_recharge_orders(
                    conn,
                    wechat_query_order=wechat_query,
                    zpay_query_order=zpay_query,
                    zpay_allowed_channels=tuple(zpay_allowed_channels)
                    if zpay_allowed_channels
                    else None,
                    long_tail=long_tail,
                    # 轮转游标缺省随机页（sweep 内部生成）：查单失败的单不会
                    # 饿死后面的掉单，且不与调度节奏走样。
                )
            finally:
                raw.execute(
                    "SELECT pg_advisory_unlock(hashtext(%s))",
                    (_RECHARGE_SWEEP_LOCK_NAMESPACE,),
                )
    except Exception as exc:  # noqa: BLE001 - 兜底维护失败绝不打断任务循环
        logger.warning("recharge order sweep failed: %s", type(exc).__name__)
        return
    logger.info(
        "recharge order sweep: %d queried, %d settled, %d unpaid, %d skipped, %d closed; "
        "closed-scan native %d queried/%d settled/%d unpaid/%d skipped, zpay %d queried/"
        "%d settled/%d unpaid/%d skipped; long-tail native %d queried/%d settled/%d "
        "unpaid/%d skipped, zpay %d queried/%d settled/%d unpaid/%d skipped",
        outcome.queried,
        outcome.settled,
        outcome.unpaid,
        outcome.skipped,
        outcome.closed,
        outcome.closed_native.queried,
        outcome.closed_native.settled,
        outcome.closed_native.unpaid,
        outcome.closed_native.skipped,
        outcome.closed_zpay.queried,
        outcome.closed_zpay.settled,
        outcome.closed_zpay.unpaid,
        outcome.closed_zpay.skipped,
        outcome.tail_native.queried,
        outcome.tail_native.settled,
        outcome.tail_native.unpaid,
        outcome.tail_native.skipped,
        outcome.tail_zpay.queried,
        outcome.tail_zpay.settled,
        outcome.tail_zpay.unpaid,
        outcome.tail_zpay.skipped,
    )


def _worker_concurrency(cli_value: int | None = None) -> int:
    """单进程可同时推进的任务数：CLI 优先，其次环境变量，默认 1（串行）。"""
    if cli_value is not None:
        return max(1, cli_value)
    raw = os.environ.get(_WORKER_CONCURRENCY_ENV, "").strip()
    if not raw:
        return 1
    try:
        return max(1, int(raw))
    except ValueError:
        logger.warning("invalid %s=%r, falling back to 1", _WORKER_CONCURRENCY_ENV, raw)
        return 1


def _run_video_task(
    lease: AnalysisTaskLease | ReplicaPromptTaskLease,
    *,
    storage: StorageAdapter,
    analysis_provider: VideoAnalysisProvider | None = None,
) -> None:
    family = "replica_prompt" if isinstance(lease, ReplicaPromptTaskLease) else "analysis"
    cost_id = ""
    usage: float | None = None

    def record_response() -> None:
        nonlocal usage
        # 先记用量，回执事务失败时仍能在失败处理里补记已知成本。
        usage = 1
        with _worker_transaction() as conn:
            complete_operation_cost(conn, record_id=cost_id, usage_amount=1)

    def prepare(conn: BusinessConnection) -> _Perform:
        nonlocal cost_id
        work: ReplicaPromptTaskWork | AnalysisTaskWork
        if isinstance(lease, ReplicaPromptTaskLease):
            work = prepare_replica_prompt_task(conn, lease=lease, storage=storage)
        else:
            work = prepare_analysis_task(
                conn, lease=lease, storage=storage, provider=analysis_provider
            )
        cost_id = begin_operation_cost(
            conn,
            source_type=f"{family}_task",
            source_id=f"{lease.id}:{lease.attempt}",
            subject="video_analysis_768p",
            user_id=lease.created_by_user_id,
            resolution="768P",
            metadata={"resolution_basis": "default_generation_tier"},
        )
        return partial(perform, work)

    def perform(work: ReplicaPromptTaskWork | AnalysisTaskWork) -> _Publish:
        nonlocal usage
        with (
            billing_context(
                lease.id, user_id=lease.created_by_user_id, source_kind=f"{family}_task"
            ),
            external_call_context(family.upper(), lease.id, attempt=lease.attempt),
        ):
            if isinstance(work, ReplicaPromptTaskWork):
                payload = perform_replica_prompt_task(work, on_provider_result=record_response)
                finish = partial(complete_replica_prompt_task, work=work, payload=payload)
            else:
                result = perform_analysis_task(work, on_provider_result=record_response)
                finish = partial(complete_analysis_task, work=work, result=result)
        usage = 1

        def publish(conn: BusinessConnection) -> tuple[str, str] | None:
            complete_operation_cost(conn, record_id=cost_id, usage_amount=usage)
            finish(conn)
            return (
                None if isinstance(lease, ReplicaPromptTaskLease) else (lease.project_id, lease.id)
            )

        return publish

    def fail(exc: Exception) -> _FailureWrite:
        def write(conn: BusinessConnection) -> None:
            complete_operation_cost(conn, record_id=cost_id, usage_amount=usage)
            if isinstance(lease, ReplicaPromptTaskLease):
                fail_replica_prompt_task(conn, lease=lease, cause=exc)
            else:
                fail_analysis_task(conn, lease=lease, cause=exc)

        return write

    _execute_media(prepare, fail)


def _run_viral_import(lease: ViralImportLease, storage: StorageAdapter) -> None:
    def prepare(conn: BusinessConnection) -> _Perform:
        work = prepare_viral_import_task(conn, lease=lease, storage=storage)

        def perform() -> _Publish:
            outcome = perform_viral_import_task(work)

            def publish(conn: BusinessConnection) -> tuple[str, str]:
                complete_viral_import_task(conn, lease=lease, outcome=outcome)
                return lease.project_id, lease.id

            return publish

        return perform

    def fail(exc: Exception) -> _FailureWrite:
        return partial(fail_viral_import_task, lease=lease, cause=exc)

    _execute_media(prepare, fail, failure_policy="lease_guarded")


def _perform_oral(
    prepared_oral: OralWorkLease, storage: StorageAdapter, oral_vendor: HiflyClient | None
) -> OralWorkResult:
    with _worker_transaction() as conn:
        try:
            resolved_oral_vendor = oral_vendor or hifly_client_from_settings(conn)
        except HiflySettingsUnavailable:
            resolved_oral_vendor = None
    oral_attempt_id = None
    if resolved_oral_vendor is not None and prepared_oral.kind.endswith("submit"):
        from app.usage_billing import begin_source_attempt

        try:
            with _worker_transaction() as conn:
                from app.tenant_guard import require_company_access

                owner = str(prepared_oral.row["owner_user_id"])
                require_company_access(conn, owner, service=prepared_oral.billing_service)
                oral_attempt_id = begin_source_attempt(
                    conn,
                    prepared_oral.record_id,
                    source_kind=prepared_oral.billing_service,
                    user_id=owner,
                )
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            return OralWorkResult("failed", message="授权已变更，任务未提交")
    if resolved_oral_vendor is None:
        oral_result = _oral_settings_failure(prepared_oral.kind)
    else:
        oral_result = perform_oral_work(
            prepared_oral,
            vendor=resolved_oral_vendor,
            storage=storage,
        )
    if oral_attempt_id:
        from app.usage_billing import complete_attempt

        if prepared_oral.kind != "task_submit" and oral_result.outcome == "submitted":
            with _worker_transaction() as conn:
                complete_attempt(
                    conn,
                    attempt_id=oral_attempt_id,
                    usage=1,
                )
        elif oral_result.outcome in {"failed", "uncertain"}:
            with _worker_transaction() as conn:
                complete_attempt(
                    conn,
                    attempt_id=oral_attempt_id,
                    usage=None,
                )
    return oral_result


def _run_oral(
    oral_lease: OralWorkLease, storage: StorageAdapter, oral_vendor: HiflyClient | None
) -> bool:
    prepared: OralWorkLease | None = None
    result: OralWorkResult | None = None

    def prepare(conn: BusinessConnection) -> _Perform:
        return partial(perform, prepare_oral_work(conn, oral_lease))

    def perform(work: OralWorkLease) -> _Publish:
        nonlocal prepared, result
        prepared = work
        result = _perform_oral(work, storage, oral_vendor)
        return partial(finalize_oral_work, lease=work, result=result)

    def fail(exc: Exception) -> None:
        if not isinstance(exc, OralLeaseLostError):
            raise exc
        # T24：分身或声音在排队期间被删时，只放弃本条，交给租约到期兜底。
        if prepared is None:
            logger.warning(
                "oral work lost before preparation: %s (%s)",
                oral_lease.record_id,
                oral_lease.kind,
            )
            return
        if result is None:
            raise exc
        discard_uncommitted_oral_asset(
            storage,
            result=result,
            actor_id=str(prepared.row.get("owner_user_id") or "") or None,
        )
        logger.warning(
            "oral worker finalize discarded after lease loss: kind=%s",
            prepared.kind,
        )

    _execute_media(prepare, fail)
    return prepared is not None


def _run_script_rewrite(lease: ScriptRewriteTaskLease) -> None:
    submission_started = False

    def prepare(conn: BusinessConnection) -> _Perform:
        return partial(perform, prepare_script_rewrite_task(conn, lease=lease))

    def perform(work: PreparedScriptRewrite) -> _Publish:
        nonlocal submission_started
        with _worker_transaction() as conn:
            mark_script_rewrite_submission_started(
                conn,
                lease=lease,
                service=GEMINI_REWRITE_SERVICE if work.primary else "rewrite",
            )
        submission_started = True

        def start_rewrite_fallback() -> None:
            with _worker_transaction() as conn:
                switch_script_rewrite_to_fallback(conn, lease=work.lease)

        with external_call_context("SCRIPT_REWRITE", lease.id, attempt=lease.attempt):
            result = perform_script_rewrite_task(work, on_fallback=start_rewrite_fallback)
        return partial(complete_script_rewrite_task, lease=lease, result=result)

    def fail(exc: Exception) -> _FailureWrite:
        return partial(
            fail_script_rewrite_task, lease=lease, cause=exc, submission_started=submission_started
        )

    _execute_media(prepare, fail, failure_policy="lease_guarded")


def _run_reconcile(lease: ReconcileOperationLease, provider: H3Provider | None) -> None:
    def prepare(conn: BusinessConnection) -> _Perform:
        work = prepare_generation_reconcile_operation(
            conn,
            lease=lease,
            provider_factory=lambda active, name: (
                provider or h3_provider_for_task(active, name, task_id=lease.task_id)
            ),
        )

        def perform() -> _Publish:
            with (
                billing_context(
                    lease.task_id, user_id=work.created_by_user_id, source_kind="video"
                ),
                external_call_context("VIDEO", lease.task_id, attempt=lease.attempt),
            ):
                outcome = perform_generation_reconcile_operation(work)

            def publish(conn: BusinessConnection) -> None:
                complete_generation_reconcile_operation(conn, work=work, outcome=outcome)

            return publish

        return perform

    def fail(exc: Exception) -> _FailureWrite:
        return partial(fail_generation_reconcile_operation, lease=lease, cause=exc)

    _execute_media(prepare, fail)


@dataclass
class _ImageAttempt:
    """外呼回执、上游实际产量和客户交付是三个不同的事实。"""

    table: ImageTaskTable
    lease: ImageTaskLease
    cost_id: str = ""
    usage: int | None = None
    started: bool = False
    has_receipt: bool = False
    calls: int = 0

    def begin_cost(self, conn: BusinessConnection) -> None:
        if self.cost_id:
            complete_operation_cost(conn, record_id=self.cost_id, usage_amount=None)
        self.calls += 1
        source_id = f"{self.lease.id}:{self.lease.attempt}"
        frame = self.table == "first_frame_tasks"
        self.cost_id = begin_operation_cost(
            conn,
            source_type="first_frame_task" if frame else "character_sheet_task",
            source_id=f"{source_id}:{self.calls}" if frame else source_id,
            subject="first_frame_image" if frame else "character_sheet_image",
            user_id=self.lease.created_by_user_id,
        )

    def before_frame_call(self) -> None:
        with _worker_transaction() as conn:
            self.begin_cost(conn)
        self.started = True

    def record_output(self, count: int) -> None:
        # 首帧落盘和质检可独立重试，先持久化实际产量。
        with _worker_transaction() as conn:
            complete_operation_cost(conn, record_id=self.cost_id, usage_amount=count)
        self.cost_id = ""

    def renew(self, *, quality: bool = False) -> None:
        with _worker_transaction() as conn:
            renew_image_task_lease(
                conn,
                table=self.table,
                lease=self.lease,
                lease_minutes=3 if quality else IMAGE_TASK_LEASE_MINUTES,
            )

    def checkpoint(self, candidates: list[Any]) -> None:
        with _worker_transaction() as conn:
            save_first_frame_task_checkpoint(conn, lease=self.lease, candidates=candidates)

    def save_receipt(self, submission: dict[str, object]) -> None:
        with _worker_transaction() as conn:
            save_first_frame_provider_submission(
                conn, lease=self.lease, submission=submission, cost_record_id=self.cost_id
            )
        self.has_receipt = True

    def resume(self, conn: BusinessConnection, receipt: dict[str, object]) -> None:
        self.has_receipt = self.started = True
        cost_id = str(receipt["cost_record_id"])
        row = conn.execute(
            "SELECT status FROM operation_cost_records WHERE id=%s AND "
            "source_type='first_frame_task' AND source_id LIKE %s AND user_id=%s",
            (cost_id, f"{self.lease.id}:%", self.lease.created_by_user_id),
        ).fetchone()
        if row is None:
            raise RuntimeError("first-frame receipt cost binding is missing")
        if row["status"] == "PENDING":
            self.cost_id = cost_id

    def fail(self, conn: BusinessConnection, exc: Exception) -> None:
        # 无回执的成本只属本次调用，已产出的人物图即使失租也要保留用量。
        if not self.has_receipt:
            complete_operation_cost(conn, record_id=self.cost_id, usage_amount=self.usage)
        fail_image_task(
            conn,
            table=self.table,
            lease=self.lease,
            cause=exc,
            submission_started=self.started,
            receipt_cost_id=self.cost_id if self.has_receipt else "",
        )


def _run_image_task(
    table: ImageTaskTable,
    lease: ImageTaskLease,
    storage: StorageAdapter,
    provider: ImageProvider | None,
    inspector: FirstFrameQualityInspector | None,
) -> None:
    attempt = _ImageAttempt(table, lease)
    cleanup: Callable[[], None] | None = None

    def prepare(conn: BusinessConnection) -> _Perform:
        if table == "first_frame_tasks":
            frame = prepare_first_frame_task(
                conn,
                lease=lease,
                provider=provider or get_image_provider(conn),
                quality_inspector=inspector,
                quality_inspector_factory=lambda: get_first_frame_quality_inspector(conn),
            )
            record_image_task_provider(
                conn,
                table=table,
                lease=lease,
                provider=frame.provider.provider_name,
                model=frame.plan.model,
            )
            if frame.provider_submission is not None:
                attempt.resume(conn, frame.provider_submission)
            return partial(perform_frame, frame)

        sheet = prepare_character_sheet_task(
            conn,
            lease=lease,
            storage=storage,
            provider=provider or get_character_sheet_image_provider(conn),
            quality_inspector=inspector or get_first_frame_quality_inspector(conn),
        )
        record_image_task_provider(
            conn, table=table, lease=lease, provider=sheet.provider.provider_name, model=sheet.model
        )
        attempt.begin_cost(conn)
        return partial(perform_sheet, sheet)

    def perform_sheet(sheet: CharacterSheetTaskPrepared) -> _Publish:
        attempt.started = True
        with external_call_context("CHARACTER_SHEET_IMAGE", lease.id, attempt=lease.attempt):
            generation = perform_character_sheet_task(sheet)
        attempt.usage = 1
        attempt.renew()
        with external_call_context("CHARACTER_SHEET_QUALITY", lease.id, attempt=lease.attempt):
            generation = inspect_character_sheet_task(sheet, generation)

        def publish_sheet(conn: BusinessConnection) -> None:
            complete_operation_cost(conn, record_id=attempt.cost_id, usage_amount=attempt.usage)
            complete_character_sheet_task(
                conn, prepared=sheet, generation=generation, storage=storage
            )

        return publish_sheet

    def perform_frame(frame: FirstFrameTaskPrepared) -> _Publish:
        nonlocal cleanup
        with (
            billing_context(lease.id, user_id=lease.created_by_user_id, source_kind="first_frame"),
            external_call_context("FIRST_FRAME_IMAGE", lease.id, attempt=lease.attempt),
        ):
            work, stored = run_first_frame_task_outside_transaction(
                frame,
                storage=storage,
                before_provider_call=attempt.before_frame_call,
                on_generated_images=attempt.record_output,
                heartbeat=attempt.renew,
                quality_heartbeat=lambda: attempt.renew(quality=True),
                checkpoint_candidates=attempt.checkpoint,
                save_provider_submission=attempt.save_receipt,
            )

        def discard() -> None:
            delete_created_first_frames(storage, stored.created_assets, actor_id=work.actor.id)

        cleanup = discard

        def publish_frame(conn: BusinessConnection) -> tuple[str, str]:
            complete_first_frame_task(conn, prepared=frame, work=work, stored=stored)
            return frame.plan.project_id, lease.id

        return publish_frame

    def fail(exc: Exception) -> _FailureWrite:
        log_image_task_failure(table, lease, exc)
        _sleep_rate_limit_backoff(exc, lease)
        if attempt.has_receipt:
            _sleep_quality_inspector_backoff(exc, lease)
        if cleanup is not None:
            cleanup()
        return partial(attempt.fail, exc=exc)

    _execute_media(prepare, fail)


def _run_maintenance() -> None:
    from app.usage_billing import reconcile_operations

    # 对账是兜底维护，不是任务路径。旧实现放在循环顶部无条件执行，空转时
    # 每个 worker 每秒扫一遍 11 张表，多实例还会成倍重复。现在按周期节流，
    # 并用事务级 advisory lock 保证同一时刻全集群只有一个 worker 真正在跑；
    # 拿不到锁说明别人正在对账，本轮直接跳过。
    if _reconcile_due():
        with _worker_transaction() as reconcile_conn:
            if reconcile_conn.execute(
                "SELECT pg_try_advisory_xact_lock(hashtext(%s))",
                (_RECONCILE_LOCK_NAMESPACE,),
            ).fetchone()[0]:
                reconcile_operations(reconcile_conn)
                # 卡单核对队列（T40）：reconcile 资格条件之外的悬留预留
                # （成功缺时长、未知超时、孤儿源）在这里入队、重查与升级；
                # 与主扫描共用节流和 advisory lock，避免双跑。
                from app.billing_reconciliation import (
                    enqueue_stuck_billing_operations,
                    process_reconciliation_items,
                )

                enqueue_stuck_billing_operations(reconcile_conn)
                process_reconciliation_items(reconcile_conn)
                # UNCERTAIN 自动处置（2026-11-11 极简化 WP-C）：超阈值的转写/改写
                # 不确定任务自动重开新一轮计费（先收口旧轮防双扣，逐候选
                # SAVEPOINT 隔离），与主扫描共用节流和 advisory lock。
                from app.uncertain_auto_reopen import (
                    read_uncertain_auto_reopen_params,
                    reopen_uncertain_script_from_audio_tasks,
                    reopen_uncertain_script_rewrite_tasks,
                )

                params = read_uncertain_auto_reopen_params(reconcile_conn)
                reopen_uncertain_script_from_audio_tasks(
                    reconcile_conn,
                    threshold_minutes=params["threshold_minutes"],
                    max_reopens=params["max_reopens"],
                )
                reopen_uncertain_script_rewrite_tasks(
                    reconcile_conn,
                    threshold_minutes=params["threshold_minutes"],
                    max_reopens=params["max_reopens"],
                )
    # 待支付充值订单兜底（2026-11-15 审计 M3）：查单补账 + 过期关闭。
    # compose 部署没有 systemd maintenance timer，CLI 版 sweep 在生产从未
    # 跑过，挂单 8 天无人处理；这里挂进常驻循环，按自己的周期节流。外呼
    # 支付网关期间不持事务，函数内部自管 autocommit 连接与会话级锁。
    if _recharge_sweep_due():
        _run_recharge_order_sweep_once()


class _Claim[T](Protocol):
    def __call__(self, conn: BusinessConnection, /, *, worker_id: str) -> T | None: ...


# 探测包含过期回收和送达不明的任务。只跳过整组空队列，租约和容量仍由认领事务判断。
_FOLLOW_UP_WORK = """
    SELECT EXISTS (
        SELECT 1 FROM character_generation_tasks WHERE %s AND status IN ('PENDING', 'RUNNING')
        UNION ALL
        SELECT 1 FROM analysis_tasks WHERE status IN ('PENDING', 'RUNNING')
        UNION ALL
        SELECT 1 FROM replica_prompt_tasks WHERE status IN ('PENDING', 'RUNNING')
        UNION ALL
        SELECT 1 FROM script_rewrite_tasks WHERE status IN ('PENDING', 'RUNNING')
        UNION ALL
        SELECT 1 FROM script_from_audio_tasks WHERE status IN ('PENDING', 'RUNNING')
        UNION ALL
        SELECT 1 FROM generation_task_operations
        WHERE action = 'RECONCILE' AND result_status = 'PENDING'
    ) AS earlier,
    EXISTS (SELECT 1 FROM source_frame_tasks WHERE status IN ('PENDING', 'RUNNING')) AS source,
    EXISTS (SELECT 1 FROM first_frame_tasks WHERE status IN ('PENDING', 'RUNNING')) AS frame,
    EXISTS (SELECT 1 FROM character_sheet_tasks
            WHERE status IN ('PENDING', 'RUNNING', 'SUBMISSION_UNCERTAIN')) AS sheet
"""


def _follow_up_work(*, include_views: bool = True) -> tuple[bool, bool, bool, bool]:
    with _worker_transaction() as conn:
        row = conn.execute(_FOLLOW_UP_WORK, (include_views,)).fetchone()
        return row["earlier"], row["source"], row["frame"], row["sheet"]


def _input_work() -> tuple[bool, bool]:
    from app.replica_pipeline import POLL_STATUSES

    # 单独排除空提示词队列。复刻推进能在同轮产生导入任务，不能复用推进前的导入状态。
    with _worker_transaction() as conn:
        row = conn.execute(
            """
            SELECT
                EXISTS (
                    SELECT 1 FROM prompt_optimization_receipts WHERE status = 'PENDING'
                ) AS prompt,
                EXISTS (
                    SELECT 1 FROM replica_pipeline_tasks
                    WHERE status = ANY(%s) AND next_poll_at <= clock_timestamp()
                      AND suspended_at IS NULL
                      AND (locked_until IS NULL OR locked_until <= clock_timestamp())
                    UNION ALL
                    SELECT 1 FROM viral_import_tasks WHERE status IN ('PENDING', 'RUNNING')
                ) AS pipeline_or_import
            """,
            (sorted(POLL_STATUSES),),
        ).fetchone()
        return row["prompt"], row["pipeline_or_import"]


def _render_work() -> tuple[bool, bool]:
    # 导入提交后再看口播和视频。只排除整条空队列，不在这里判断租约、到期时间或容量。
    with _worker_transaction() as conn:
        row = conn.execute(
            """
            SELECT EXISTS (
                SELECT 1 FROM oral_tasks
                WHERE status IN ('QUEUED', 'SUBMITTING', 'RUNNING', 'ARCHIVING')
                UNION ALL
                SELECT 1 FROM oral_avatars
                WHERE submission_state IN ('LOCAL_PENDING', 'SUBMITTING')
                   OR (submission_state = 'SUBMITTED' AND status = 'RUNNING')
                UNION ALL
                SELECT 1 FROM oral_voices
                WHERE submission_state IN ('LOCAL_PENDING', 'SUBMITTING')
                   OR (submission_state = 'SUBMITTED' AND status = 'RUNNING')
            ) AS oral, fair_queue_enabled OR EXISTS (
                SELECT 1 FROM generation_tasks
                WHERE status IN ('PENDING', 'QUEUED', 'SUBMITTING', 'RUNNING', 'ARCHIVING')
                   OR (status = 'SUCCEEDED' AND archive_status = 'ARCHIVE_FAILED')
            ) AS video
            FROM runtime_settings WHERE id = 1
            """
        ).fetchone()
        if row is None:
            raise RuntimeError("runtime settings capacity row is missing")
        return row["oral"], row["video"]


def run_pg_worker_once(
    *,
    worker_id: str,
    storage: StorageAdapter,
    first_frame_storage: StorageAdapter | None = None,
    character_provider: CharacterImageProvider | None = None,
    analysis_provider: VideoAnalysisProvider | None = None,
    generation_provider: H3Provider | None = None,
    image_provider: ImageProvider | None = None,
    first_frame_quality_inspector: FirstFrameQualityInspector | None = None,
    source_frame_extractor: SourceFrameExtractor | None = None,
    source_frame_quality_inspector: SourceFrameQualityInspector | None = None,
    oral_vendor: HiflyClient | None = None,
    max_tasks: int | None = None,
) -> int:
    """Process all currently eligible tasks on the PostgreSQL lane.

    PostgreSQL generation is a durable multi-step state machine.  Claim and
    state writes use short fenced transactions; paid submit, one status poll,
    provider calls run with no database transaction open; generated media is not processed.
    Existing RUNNING/ARCHIVING work is always resumed before a new task, so a
    worker crash cannot turn a known provider task into a second paid POST.
    """
    if max_tasks is not None and max_tasks < 1:
        raise ValueError("max_tasks must be at least 1")
    _cleanup_audio_objects(_worker_transaction, storage)
    # 全自动复刻维护扫描（评审 B-r2#2 接入运行路径）：过期确认 + 开关重开
    # 后的挂起恢复。挂起行按设计不被领取，必须由独立扫描唤醒。
    sweep_replica_pipelines(storage=storage)
    from app import replica_pipeline as rp
    from app.prompt_optimizer import run_prompt_task

    def claim[T](acquire: _Claim[T]) -> T | None:
        with _worker_transaction() as conn:
            return acquire(conn, worker_id=worker_id)

    def inputs(prompt_due: bool) -> Iterator[int]:
        if prompt_due and run_prompt_task(
            _worker_transaction, worker_id=worker_id, storage=storage
        ):
            yield 1
        # 每次按到期顺序重新领取，最多三次就让出其他队列。
        for _ in range(3):
            replica_lease = claim(rp.acquire_replica_pipeline)
            if replica_lease is None:
                break
            try:
                with _worker_transaction() as conn:
                    outcome = _drive_replica_pipeline(conn, replica_lease)
            except Exception as exc:  # noqa: BLE001 - 编排异常不得拖垮 worker
                _log_replica_drive_failure(replica_lease, exc)
                outcome = "failed"
            # 取消收尾仍按原次序计数并让子任务执行取消，只有普通等待能跳过。
            if outcome == "waiting" and replica_lease.status != rp.STATUS_DRAINING:
                continue
            yield 1
            if outcome != "advanced":
                break
            # 先消费新入队的导入、拆解或成片，避免抢先轮询触发退避。
            if replica_lease.status in (rp.STATUS_IMPORTING, rp.STATUS_COMPOSING) or (
                replica_lease.status == rp.STATUS_ENQUEUED and replica_lease.platform != "upload"
            ):
                break
        if (viral := claim(acquire_viral_import_task)) is not None:
            _run_viral_import(viral, storage)
            yield 1

    def cycle() -> Iterator[int]:
        # 除复刻外每类任务每轮至多领取一次。达到限额不预领下一项。
        prompt_due, pipeline_or_import = _input_work()
        if prompt_due or pipeline_or_import:
            yield from inputs(prompt_due)
        oral_due, video_due = _render_work()
        if oral_due and (oral := claim(claim_oral_work)) is not None:
            if not _run_oral(oral, storage, oral_vendor):
                yield 0  # 准备时租约丢失，重新开始一轮，不占用限额。
                return
            yield 1
        # 口播即使只回收过期租约，也可能在认领期间有视频入队。
        if (oral_due or video_due) and (lease := claim(acquire_generation_work)) is not None:
            try:
                with (
                    billing_context(
                        str(lease["id"]), user_id=lease["created_by_user_id"], source_kind="video"
                    ),
                    external_call_context("VIDEO", str(lease["id"]), attempt=lease["attempt"]),
                ):
                    _run_pg_generation_step(
                        lease=lease,
                        first_frame_storage=first_frame_storage or storage,
                        provider_override=generation_provider,
                    )
            except GenerationTaskSupersededError:
                # L1 (M4M5 review): the task gained a paid replacement
                # mid-flight and the late terminal write was discarded by
                # design — the lease left with the write, so this counts
                # as a processed task, not a worker fault.
                logger.info(
                    "generation task superseded while running; late terminal write discarded"
                )
            yield 1
        # 视频认领即使为空也会轮转公平游标。此后再查下游，能看到同轮新任务。
        earlier, source_due, frame_due, sheet_due = _follow_up_work()
        if earlier and (character := claim(acquire_character_generation_task)) is not None:
            _run_view(character, storage, character_provider)
            yield 1
            earlier, source_due, frame_due, sheet_due = _follow_up_work(include_views=False)
        if earlier:
            if (analysis := claim(acquire_analysis_task)) is not None:
                if not _submission_allowed(
                    rp.INTENT_DOMAIN_ANALYSIS,
                    analysis.id,
                    analysis.attempt,
                    on_drain=lambda conn: stop_analysis_task_submission(
                        conn, lease=analysis, draining=True
                    ),
                    on_hold=lambda conn: stop_analysis_task_submission(
                        conn, lease=analysis, draining=False
                    ),
                ):
                    yield 1
                    return
                _run_video_task(analysis, storage=storage, analysis_provider=analysis_provider)
                yield 1
            if (prompt := claim(acquire_replica_prompt_task)) is not None:
                _run_video_task(prompt, storage=storage)
                yield 1
            if (rewrite := claim(acquire_script_rewrite_task)) is not None:
                _run_script_rewrite(rewrite)
                yield 1
            if (audio := claim(acquire_script_from_audio_task)) is not None:
                _run_audio_lease(audio, storage=storage)
                yield 1
            if (reconcile := claim(acquire_generation_reconcile_operation)) is not None:
                _run_reconcile(reconcile, generation_provider)
                yield 1
        if earlier or source_due:
            if _run_pg_source_frame_once(
                worker_id=worker_id,
                storage=storage,
                extractor=source_frame_extractor,
                quality_inspector=source_frame_quality_inspector,
                shared_inspector=first_frame_quality_inspector,
            ):
                yield 1
            # 上游执行期间或交付时可能产生新任务，继续按原顺序认领。
            frame_due = sheet_due = True
        if frame_due and (frame := claim(acquire_first_frame_task)) is not None:
            if not _submission_allowed(
                rp.INTENT_DOMAIN_FIRST_FRAME,
                frame.id,
                frame.attempt,
                on_drain=lambda conn: cancel_first_frame_task_on_drain(conn, lease=frame),
                on_hold=lambda conn: hold_first_frame_task_submission(conn, lease=frame),
            ):
                yield 1
                return
            _run_image_task(
                "first_frame_tasks",
                frame,
                first_frame_storage or storage,
                image_provider,
                first_frame_quality_inspector,
            )
            yield 1
            sheet_due = True
        if sheet_due and (sheet := claim(acquire_character_sheet_task)) is not None:
            _run_image_task(
                "character_sheet_tasks",
                sheet,
                storage,
                image_provider,
                first_frame_quality_inspector,
            )
            yield 1

    processed = 0
    while True:
        _run_maintenance()
        idle = True
        for completed in cycle():
            idle = False
            processed += completed
            if max_tasks is not None and processed >= max_tasks:
                return processed
        if idle:
            return processed


def run_pg_collection_once(*, worker_id: str, storage: StorageAdapter) -> int:
    """Dedicated collector: never run in the customer generation worker pool.

    每轮三件事，顺序有先后：
    1. 定时采集入队——按 ``next_collection_at`` 到点自动入队（关键词采集 +
       共享账单批次），恢复 P1 前被停用的调度；
    2. 共享账单结算——把上一轮已确认的采集请求按成员扣费（供应商一次、客户
       按成员扣，见 ``viral_collection_billing.settle_collection_charges``）；
    3. 消费一个在队任务（关键词采集 / admin 单条归档 / 失败重试）。
    供应商成本仍由 ``meter_call`` 记平台单；客户侧按共享账单批次快照价扣分。
    """
    from app.admin_viral_collection_records import recover_interrupted_search_records
    from app.viral_collection import enqueue_due_viral_collections
    from app.viral_collection_billing import settle_collection_charges
    from app.viral_content_observations import observe_due_homepages

    with _worker_transaction() as business_conn:
        recover_interrupted_search_records(business_conn)
        observe_due_homepages(business_conn)
        enqueue_due_viral_collections(business_conn)
    settle_collection_charges()
    with _worker_transaction() as conn:
        lease = acquire_viral_refresh_task(conn, worker_id=worker_id)
    if lease is None:
        return 0
    _run_pg_viral_refresh(lease, storage)
    return 1


# Content-addressable storage only ever *schedules* byte removal: dropping a
# reference to zero sets ``reclaim_after``, and something has to come back later
# and finish the job. Without this sweep the registry grows forever and deleted
# assets leak their bytes permanently. It runs on an interval rather than every
# round because the grace window is 24h — there is no reason to pay for the scan
# more often than that, and ``FOR UPDATE SKIP LOCKED`` already keeps concurrent
# workers from fighting over the same row.
CONTENT_RECLAIM_INTERVAL_SECONDS = 3600.0
_last_content_reclaim_at = 0.0


_REPLICA_PIPELINE_SWEEP_INTERVAL_SECONDS = 60.0
_last_replica_pipeline_sweep_at = 0.0


def _wake_replica_parent(project_id: str, task_id: str) -> None:
    # 子任务已提交。通知失败时保留原轮询，不能触发报错补偿或重复付费。
    from app.replica_pipeline import wake_for_completed_task

    try:
        with pg_transaction() as raw:
            raw.execute("SET LOCAL lock_timeout = '200ms'")
            wake_for_completed_task(
                BusinessConnection.postgres(raw), project_id=project_id, task_id=task_id
            )
    except Exception:
        logger.warning(
            "replica wake failed, polling retained project=%s task=%s",
            project_id,
            task_id,
            exc_info=True,
        )


def _log_replica_drive_failure(lease: object, exc: Exception) -> None:
    """编排推进异常：带上任务号、状态与阶段留日志，不拖垮 worker。

    异常会让事务回滚、下一轮重试同一阶段；此前只打异常文本，运维无法从
    日志定位是哪条编排任务卡在哪个阶段。
    """
    logger.warning(
        "replica pipeline drive failed: pipeline=%s status=%s stage=%s error=%s: %s",
        getattr(lease, "id", "-"),
        getattr(lease, "status", "-"),
        getattr(lease, "stage", "-"),
        type(exc).__name__,
        exc,
        exc_info=True,
    )


def _drive_replica_pipeline(conn: BusinessConnection, lease: object) -> str:
    """推进一个阶段（生产调用点；测试可桩化）."""
    from app.replica_pipeline_stages import drive_pipeline_once

    return drive_pipeline_once(conn, lease)  # type: ignore[arg-type]


def _upgrade_legacy_uncertain_isolated(conn: BusinessConnection) -> int:
    """旧写法收口单独隔离：某条坏记录让升级抛异常时，不能连带停摆同一事务里的
    过期扫描与挂起恢复——保存点只撤掉这一步。"""
    from app.generation import upgrade_legacy_pending_uncertain

    conn.execute("SAVEPOINT replica_legacy_uncertain_upgrade")
    try:
        return upgrade_legacy_pending_uncertain(conn)
    except Exception:  # noqa: BLE001 - 维护步骤，失败只记日志
        conn.execute("ROLLBACK TO SAVEPOINT replica_legacy_uncertain_upgrade")
        logger.warning("legacy pending-uncertain upgrade failed", exc_info=True)
        return 0
    finally:
        conn.execute("RELEASE SAVEPOINT replica_legacy_uncertain_upgrade")


def sweep_replica_pipelines(
    *, storage: StorageAdapter, conn: BusinessConnection | None = None
) -> dict[str, int]:
    """全自动复刻维护扫描（每 worker 进程 60 秒节流；不阻塞任务路径）.

    - expire：AWAIT_CONFIRM 超过 72h 确认窗口 → EXPIRED（恒跑）；
    - upgrade：旧写法（排队态 + 提交未知错误码）的生成任务升到标准待核对态
      （恒跑，与编排无关的批次也会被收口；失败单独隔离，见
      ``_upgrade_legacy_uncertain_isolated``）；
    - resume：总开关开启时，把挂起行唤醒（清屏障、累计挂起时长、重轮询）——
      关闭→挂起→重开→续跑 的运行链路由此闭环（评审 B-r1#2/B-r2#2）。
    """
    global _last_replica_pipeline_sweep_at
    now = time.monotonic()
    if now - _last_replica_pipeline_sweep_at < _REPLICA_PIPELINE_SWEEP_INTERVAL_SECONDS:
        return {}
    _last_replica_pipeline_sweep_at = now
    from app import replica_pipeline as rp
    from app.replica_pipeline_confirm import expire_pipelines, resume_suspended_pipelines

    result = {"expired": 0, "resumed": 0, "upgraded": 0}
    try:
        with nullcontext(conn) if conn is not None else _worker_transaction() as db:
            result["expired"] = expire_pipelines(db)
            result["upgraded"] = _upgrade_legacy_uncertain_isolated(db)
            if rp.pipeline_enabled(db):
                result["resumed"] = resume_suspended_pipelines(db)
    except Exception:  # noqa: BLE001 - 维护扫描失败绝不阻塞任务路径
        logger.warning("replica pipeline sweep failed", exc_info=True)
        return result
    if result["expired"] or result["resumed"] or result["upgraded"]:
        logger.info(
            "replica pipeline sweep expired=%s resumed=%s upgraded=%s",
            result["expired"],
            result["resumed"],
            result["upgraded"],
        )
    return result


def reclaim_expired_content_objects_throttled(storage: StorageAdapter) -> dict[str, int]:
    """Run the reclaim sweep at most once per hour per worker process."""
    global _last_content_reclaim_at
    now = time.monotonic()
    if now - _last_content_reclaim_at < CONTENT_RECLAIM_INTERVAL_SECONDS:
        return {}
    _last_content_reclaim_at = now
    try:
        with _worker_transaction() as conn:
            result = content_store.reclaim_expired_content_objects(conn, storage)
            from app.viral_copy_uploads import reclaim_staged_uploads

            staging = reclaim_staged_uploads(conn, storage)
            for key in ("deleted", "failed", "skipped"):
                result[key] = result.get(key, 0) + staging[key]
    except Exception:  # noqa: BLE001 - reclaiming is maintenance, never block work
        logger.warning("content reclaim sweep failed", exc_info=True)
        return {}
    if result.get("deleted") or result.get("failed"):
        logger.info(
            "content reclaim sweep deleted=%s failed=%s skipped=%s",
            result["deleted"],
            result["failed"],
            result["skipped"],
        )
    return result


# 告警摘要邮件的定时推送：``notify=1`` 只在有人打开控制台时才触发，夜里无人值守就
# 永远不推。Worker 每轮都会经过这里，按进程节流（10 分钟一次）；真正的「同一小时
# 只发一封」由 ``alert_notify_dedup`` 保证，所以这里节流只是为了少算几次总览。
ALERT_DIGEST_INTERVAL_SECONDS = 600.0
_last_alert_digest_at: float | None = None


def dispatch_alert_digest_throttled() -> None:
    """每个 Worker 进程至多每 10 分钟检查一次告警并按需推送摘要邮件。"""
    global _last_alert_digest_at
    now = time.monotonic()
    if (
        _last_alert_digest_at is not None
        and now - _last_alert_digest_at < ALERT_DIGEST_INTERVAL_SECONDS
    ):
        return
    _last_alert_digest_at = now
    try:
        from app.failure_rate_alerts import dispatch_alert_digest

        dispatch_alert_digest()
    except Exception:  # noqa: BLE001 - 告警推送是旁路，绝不拖住任务处理
        logger.warning("alert digest dispatch failed", exc_info=True)


def run_pg_worker_round(
    *, worker_id: str, max_tasks: int | None = None, viral_collection: bool = False
) -> int:
    try:
        # The media-storage configuration lives in the business database;
        # read it once per round inside a short fenced transaction.
        with _worker_transaction() as conn:
            asset_storage = get_media_storage(conn)
        reclaim_expired_content_objects_throttled(asset_storage)
        dispatch_alert_digest_throttled()
        if viral_collection:
            return run_pg_collection_once(worker_id=worker_id, storage=asset_storage)
        return run_pg_worker_once(
            worker_id=worker_id,
            storage=asset_storage,
            first_frame_storage=asset_storage,
            max_tasks=max_tasks,
        )
    except HTTPException as exc:
        if not _is_quality_settings_failure(exc):
            raise
        logger.warning("visual quality settings unavailable; processing source frames locally")
        with _worker_transaction() as conn:
            asset_storage = get_media_storage(conn)
        return int(
            _run_pg_source_frame_once(
                worker_id=worker_id,
                storage=asset_storage,
                extractor=None,
                quality_inspector=None,
                shared_inspector=None,
            )
        )


def run_forever_pg(
    *,
    worker_id: str,
    idle_seconds: float,
    viral_collection: bool = False,
    concurrency: int = 1,
    stop_requested: Callable[[], bool] | None = None,
) -> None:
    """常驻循环。

    concurrency=1 在调用线程串行执行，每轮处理当前可领取任务。
    concurrency>1 时用线程池并行推进：每个线程各走一整轮（领取 → 调用上游 →
    落库），线程间不共享事务，也不会重复领取同一条任务——领取路径依赖数据库
    上的 FOR UPDATE SKIP LOCKED，本就不要求单线程。

    计费与结算链路（accept_operation / finish_operation / finalize_*_billing）
    不做任何改动：其正确性来自事务、唯一键与条件更新，同样不依赖单线程前提。

    并发度须不超过 VIDEO_REPLICA_PG_POOL_MAX，否则线程会在连接池上排队等待。

    ``stop_requested``（上线评审 P1-3）：优雅停机开关。SIGTERM 后**正在进行的
    一轮照常跑完**（付费调用的提交/结算绝不在一半停下），但不再开始新一轮；
    任务若在停机中被认领，认领即提交的 SUBMITTING 保证崩溃恢复语义不变。
    """

    def _stopping() -> bool:
        return stop_requested is not None and stop_requested()

    def run_round(slot_id: str) -> int:
        try:
            return run_pg_worker_round(worker_id=slot_id, viral_collection=viral_collection)
        except HTTPException as exc:
            code = exc.detail.get("code") if isinstance(exc.detail, dict) else exc.detail
            logger.error("generation worker configuration unavailable: %s", code)
        except Exception:
            logger.exception("generation worker iteration failed")
        return 0

    if concurrency > 1:
        logger.info("generation worker concurrency=%d instance=%s", concurrency, worker_id)
    pool_context = (
        ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="gen-worker")
        if concurrency > 1
        else nullcontext(None)
    )
    listener = None
    processed = 0
    try:
        with pool_context as pool:
            while not _stopping():
                # 先订阅再查库，避免扫描结束与等待之间的入队丢失。
                if not processed and listener is None and idle_seconds > 0 and not viral_collection:
                    listener = _listen_for_generation()
                    if _stopping():
                        break
                if pool is None:
                    processed = run_round(worker_id)
                else:
                    futures = [
                        pool.submit(run_round, f"{worker_id}-{i}") for i in range(concurrency)
                    ]
                    processed = sum(future.result() for future in as_completed(futures))
                if processed == 0:
                    listener = _idle_wait(idle_seconds, _stopping, listener)
    finally:
        if listener is not None:
            listener.close()


def _listen_for_generation() -> psycopg.Connection | None:
    # 常驻监听独占连接，不能挤占业务池或持有空闲事务。
    listener = None
    try:
        dsn = resolve_database_config().dsn
        if not dsn:
            raise RuntimeError("Missing PostgreSQL DSN")
        listener = psycopg.connect(
            dsn,
            autocommit=True,
            connect_timeout=2,
            options="-c statement_timeout=2000",
        )
        listener.execute(f"LISTEN {GENERATION_WORK_CHANNEL}")
        return listener
    except Exception as exc:
        if listener is not None:
            listener.close()
        logger.warning("生成任务监听不可用，将按原间隔扫描（%s）", type(exc).__name__)
        return None


def _idle_wait(
    idle_seconds: float, stopping: Callable[[], bool], listener: psycopg.Connection | None = None
) -> psycopg.Connection | None:
    """通知只提示重查，超时仍需回收租约、执行维护及轮转公平游标。"""
    deadline = time.monotonic() + max(0.0, idle_seconds)
    while not stopping():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        interval = min(remaining, 0.2)
        if listener is None:
            time.sleep(interval)
            continue
        try:
            with closing(listener.notifies(timeout=interval, stop_after=1)) as notifications:
                if next(notifications, None) is not None:
                    break
        except (psycopg.Error, OSError, ValueError) as exc:
            logger.warning("生成任务监听中断，将按原间隔扫描（%s）", type(exc).__name__)
            listener.close()
            listener = None
    return listener


@contextmanager
def _shutdown_signals() -> Iterator[Callable[[], bool]]:
    """SIGINT/SIGTERM 只置位不中断：跑完在途一轮，然后退出、不再开新一轮。

    与 publish_worker 同款（M1 评审对齐）：Event.set() 在信号打断其不可重入
    条件锁时可能死锁，所以处理器只写一个 nonlocal 布尔。
    """
    previous: dict[int, Any] = {}
    requested = False

    def request_stop(_signum: int, _frame: FrameType | None) -> None:
        nonlocal requested
        requested = True

    def is_requested() -> bool:
        return requested

    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous[signum] = signal.getsignal(signum)
            signal.signal(signum, request_stop)
        yield is_requested
    finally:
        for restored_signum, handler in previous.items():
            signal.signal(restored_signum, handler)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run local Video Replica generation tasks")
    parser.add_argument(
        "--once", action="store_true", help="process current eligible tasks then exit"
    )
    parser.add_argument("--idle-seconds", type=float, default=1.0)
    parser.add_argument(
        "--viral-collection",
        action="store_true",
        help="run only explicitly queued viral archive tasks (scheduled collection is disabled)",
    )
    parser.add_argument(
        "--worker-id", help="logical worker label; each startup adds a unique suffix"
    )
    parser.add_argument(
        "--max-tasks",
        type=int,
        help="with --once, stop after processing this many generation/character tasks",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        help=(
            "tasks this process advances in parallel; overrides "
            f"${_WORKER_CONCURRENCY_ENV}, default 1 (serial)"
        ),
    )
    args = parser.parse_args()
    if args.concurrency is not None and args.concurrency < 1:
        parser.error("--concurrency must be at least 1")
    if args.max_tasks is not None and not args.once:
        parser.error("--max-tasks requires --once")

    worker_id = new_worker_instance_id("generation-worker", args.worker_id)
    logging.basicConfig(
        level=logging.INFO,
        format=f"%(asctime)s %(levelname)s worker_id={worker_id} %(message)s",
    )
    logger.info("generation worker starting instance=%s", worker_id)

    # T05: resolve the database mode first so customer production fails closed
    # before any SQLite file is touched.
    config = resolve_database_config()
    validate_customer_production(config)
    from app.bootstrap import (
        assert_customer_production_security,
        check_customer_production_runtime_dependencies,
    )
    from app.db_pg import is_customer_production

    assert_customer_production_security()
    if config.mode is DatabaseMode.POSTGRESQL:
        # PG worker runtime (T25/T26): prove readiness (pool + server round-trip),
        # then run the fair-queue task loop. Each task runs in the two-phase
        # claim/work shape of run_pg_worker_once (M5 review P1-1): the claim
        # transaction COMMITS the SUBMITTING transition, so a crash after the
        # claim does NOT roll the lease back — the expiry sweeper moves the
        # task to SUBMISSION_UNCERTAIN (a manual reconciliation gate) and a
        # paid provider call is never silently re-fired.
        if is_customer_production():
            ready = check_customer_production_runtime_dependencies()
        else:
            ready = check_pg_ready()
        if ready is None:  # pragma: no cover - customer gate always returns PG info
            raise RuntimeError("PostgreSQL worker readiness check returned no result")
        logger.info(
            "PostgreSQL worker runtime ready (pool_max=%d, server_now=%s)",
            ready.pool_size,
            ready.server_now.isoformat(),
        )
        if args.once:
            try:
                processed = run_pg_worker_round(
                    worker_id=worker_id,
                    max_tasks=args.max_tasks,
                    viral_collection=args.viral_collection,
                )
            finally:
                close_pg_pool()
                logger.info("generation worker stopped instance=%s", worker_id)
            logger.info("PostgreSQL worker processed %s task(s)", processed)
            return
        try:
            with _shutdown_signals() as stop_requested:
                run_forever_pg(
                    worker_id=worker_id,
                    idle_seconds=args.idle_seconds,
                    viral_collection=args.viral_collection,
                    concurrency=_worker_concurrency(args.concurrency),
                    stop_requested=stop_requested,
                )
        finally:
            close_pg_pool()
            logger.info("generation worker stopped instance=%s", worker_id)
        return

    # CW-025: resolve_database_config() 全环境 fail-closed 后，SQLite 分支 unreachable。
    # CW-030 已移除 Worker 的 SQLite 业务入口（run_sqlite_worker_round/run_forever）；
    # 本 RuntimeError 是防御性断言：如果走到这里，说明 resolve_database_config() 有 bug。
    raise RuntimeError(
        "generation_worker: SQLite online path is unreachable after CW-025; "
        "this indicates a bug in resolve_database_config(). "
        "Worker SQLite business logic removal is tracked by CW-030."
    )


if __name__ == "__main__":
    main()
