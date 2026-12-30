"""全自动复刻编排器 M4：确认点资金闸门（方案 §4）.

确认点 = 唯一一次付费授权：
- 进入 AWAIT_CONFIRM 时冻结报价快照（quote_snapshot：档位/时长/名额/金额上限/
  产物指纹/单价快照）——72 小时确认窗口的授权基准；
- 用户确认时携带**当前有效**报价凭证（quote_token，300s 有效期）与实际所见
  金额上限——服务端校验凭证、快照指纹与金额上限三方一致后才建批次；任何
  不一致（旧页面、过期报价、目录变更）都要求重新展示，绝不静默按新价授权
  （评审 r1#1）；
- 确认是单一事务：非锁定读→锁 projects→锁 pipeline→持锁重验→校验凭证→
  锁提示词→建批次（含资金预占）→回填 batch_id/GENERATING（评审 r1#2/r8#2）。

批次请求自带报价校验与预占（generation.create_generation_batch 内部
validate_quote + 预占），本模块不重复扣费逻辑。
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import cast

from app import replica_pipeline as rp
from app.db_portable import BusinessConnection, BusinessRow
from app.replica_pipeline_stages import _stage_detail

# 确认卡有效期（方案 §4.1：报价凭证 300s，过期前端重新核价）。
QUOTE_WINDOW_SECONDS = 300


def _sync_replica_batch_title(
    conn: BusinessConnection, batch_id: str, detail: dict[str, object]
) -> None:
    title = detail.get("customTitle") or detail.get("sourceTitle")
    if isinstance(title, str) and title.strip():
        conn.execute(
            "UPDATE generation_batches SET display_name = %s, updated_at = now() WHERE id = %s",
            (title.strip()[:120], batch_id),
        )


def _confirm_error(code: str, message: str, status_code: int = 409) -> rp.ReplicaPipelineError:
    return rp.ReplicaPipelineError(status_code, code, message)


def _first_frame_asset_id(detail: dict[str, object]) -> str | None:
    first_frame = detail.get("firstFrame")
    if isinstance(first_frame, dict):
        value = first_frame.get("firstFrameAssetId")
        if isinstance(value, str) and value:
            return value
    return None


def quote_fingerprint(
    *,
    prompt_version_id: str,
    shot_card_version_id: str,
    script_version_id: str,
    first_frame_asset_id: str,
    resolution: str,
    duration_seconds: int,
    quantity: int,
) -> str:
    """产物指纹：用户看到的这一组输入的唯一标识（评审 r1#1）."""
    payload = "|".join(
        (
            prompt_version_id,
            shot_card_version_id,
            script_version_id,
            first_frame_asset_id,
            resolution,
            str(duration_seconds),
            str(quantity),
        )
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def freeze_confirm_quote(
    conn: BusinessConnection,
    *,
    row: BusinessRow,
    owner_user_id: str,
    duration_seconds: int,
) -> dict[str, object]:
    """进入 AWAIT_CONFIRM 前冻结授权基准（金额上限/档位/名额/指纹/报价凭证）.

    使用本次实际编译的时长，不因素材库元数据刷新而生成另一份报价。
    """
    from app.generation import generation_price_quote

    detail = _stage_detail(row)
    prompt_version_id = detail.get("promptVersionId")
    shot_card_version_id = detail.get("shotCardVersionId")
    script_version_id = detail.get("scriptVersionId")
    if not isinstance(script_version_id, str) or not script_version_id:
        script_version_id = str(row["script_version_id"] or "")
    first_frame_asset_id = _first_frame_asset_id(detail)
    if not (
        isinstance(prompt_version_id, str)
        and isinstance(shot_card_version_id, str)
        and isinstance(script_version_id, str)
        and isinstance(first_frame_asset_id, str)
    ):
        raise _confirm_error("CONFIRM_INPUT_INCOMPLETE", "确认点输入不完整。")
    quote = generation_price_quote(
        conn,
        resolution="768P",
        duration_seconds=duration_seconds,
        quantity=1,
        user_id=owner_user_id,
    )
    snapshot = {
        "schemaVersion": 1,
        "resolution": "768P",
        "durationSeconds": duration_seconds,
        "quantity": 1,
        "priceTier": quote.price_tier,
        "unitCredits": quote.unit_credits,
        "estimatedCredits": quote.estimated_credits,
        "maxCredits": quote.estimated_credits,
        "estimatedPriceFen": quote.estimated_price_fen,
        "fingerprint": quote_fingerprint(
            prompt_version_id=prompt_version_id,
            shot_card_version_id=shot_card_version_id,
            script_version_id=script_version_id,
            first_frame_asset_id=first_frame_asset_id,
            resolution="768P",
            duration_seconds=duration_seconds,
            quantity=1,
        ),
        "frozenAt": datetime.now(UTC).isoformat(),
    }
    return snapshot


def expire_confirmation_if_due(conn: BusinessConnection, row: BusinessRow) -> bool:
    """维护期间冻结确认窗口。由调用方决定过期更新的提交边界。"""
    awaiting_since = row["awaiting_since"]
    if awaiting_since is None or not rp.pipeline_enabled(conn):
        return False
    # 项目锁可能等到窗口结束，按拿锁后的语句时间判定，和过期扫描同一边界。
    due = conn.execute(
        "SELECT %s::timestamptz <= statement_timestamp() - (%s * interval '1 second') AS expired",
        (awaiting_since, rp.CONFIRM_WINDOW_SECONDS),
    ).fetchone()
    if due is None or not due["expired"]:
        return False
    conn.execute(
        "UPDATE replica_pipeline_tasks SET status = %s, finished_at = now(), "
        "updated_at = now() WHERE id = %s AND status = %s",
        (rp.STATUS_EXPIRED, row["id"], rp.STATUS_AWAIT_CONFIRM),
    )
    return True


def _create_confirmed_batch(
    conn: BusinessConnection,
    *,
    pipeline_id: str,
    project_id: str,
    owner_user_id: str,
    detail: dict[str, object],
    prompt_version_id: str,
    first_frame_asset_id: str,
    duration_seconds: int,
    quote_token: str | None,
    max_credits: int,
    generation_snapshot: dict[str, object] | None = None,
) -> str:
    from app.auth import CurrentUser
    from app.generation import (
        GenerationBatchRequest,
        create_generation_batch,
        lock_prompt_version,
    )

    actor = CurrentUser(
        id=owner_user_id,
        username=owner_user_id,
        display_name=owner_user_id,
        role="customer",
    )
    lock_prompt_version(
        conn, project_id=project_id, prompt_version_id=prompt_version_id, actor=actor
    )
    pricing = {}
    key_suffix = "confirm"
    if generation_snapshot is not None:
        pricing["authorized_pricing_snapshot"] = generation_snapshot
        key_suffix = "authorized-generation"
    batch = create_generation_batch(
        conn,
        project_id=project_id,
        actor=actor,
        request=GenerationBatchRequest(
            quote_token=quote_token,
            max_credits=max_credits,
            quantity=1,
            prompt_version_id=prompt_version_id,
            first_frame_asset_id=first_frame_asset_id,
            output_duration_seconds=duration_seconds,
            resolution="768P",
            ratio="adaptive",
            provider="metaso",
            idempotency_key=f"pipeline:{pipeline_id}:{key_suffix}",
        ),
        provider_client=None,
        **pricing,
    )
    batch_id = str(batch.id)
    _sync_replica_batch_title(conn, batch_id, detail)
    return batch_id


def confirm_pipeline(
    conn: BusinessConnection,
    *,
    pipeline_id: str,
    owner_user_id: str,
    quote_token: str,
    max_credits: int,
    expected_fingerprint: str,
) -> dict[str, object]:
    """确认并建批次（单一事务；调用方负责 BEGIN/COMMIT 与失败回滚）.

    锁序（评审 r8#2）：按归属锁 projects → 锁 pipeline → 持锁重验。
    """
    row = rp.lock_owned_pipeline(conn, pipeline_id, owner_user_id)
    project_id = str(row["project_id"])
    if str(row["status"]) != rp.STATUS_AWAIT_CONFIRM:
        raise _confirm_error("REPLICA_PIPELINE_NOT_AWAITING", "该任务当前不在待确认状态。")
    detail = _stage_detail(row)
    if expire_confirmation_if_due(conn, row):
        raise _confirm_error("REPLICA_PIPELINE_EXPIRED", "确认窗口已过期，请重新发起。", 410)
    if detail.get("uncertain") is True:
        raise _confirm_error("REPLICA_PIPELINE_UNCERTAIN", "存在未对账的提交，暂时不可确认。")
    if detail.get("revokedReason"):
        raise _confirm_error("REPLICA_PIPELINE_REVOKED", "该任务已撤销。")
    snapshot = row["quote_snapshot"]
    if not isinstance(snapshot, dict):
        raise _confirm_error("REPLICA_PIPELINE_QUOTE_MISSING", "报价快照缺失，请重新发起。")
    # 三方一致性：快照指纹 / 用户所见指纹 / 当前输入指纹。
    frozen_fingerprint = str(snapshot.get("fingerprint") or "")
    if not frozen_fingerprint or expected_fingerprint != frozen_fingerprint:
        raise _confirm_error(
            "REPLICA_PIPELINE_QUOTE_STALE", "内容已变化，请刷新确认页重新核价。", 422
        )
    current_fingerprint = _current_fingerprint(conn, row, detail)
    if current_fingerprint != frozen_fingerprint:
        raise _confirm_error(
            "REPLICA_PIPELINE_QUOTE_STALE", "内容已变化，请刷新确认页重新核价。", 422
        )
    frozen_max = snapshot.get("maxCredits")
    if not isinstance(frozen_max, int) or max_credits > frozen_max:
        raise _confirm_error(
            "REPLICA_PIPELINE_QUOTE_STALE", "授权金额与冻结报价不一致，请刷新后重试。", 422
        )
    duration_seconds = int(snapshot.get("durationSeconds") or 0)
    # 时长档位能力：冻结时 generation_price_quote 已按 tariff 校验（长档
    #    未启用即 422 无报价），confirm 不重复查询同一档位目录——批次创建
    #    内部也会再走一次报价校验，不存在绕过路径。
    prompt_version_id = str(detail.get("promptVersionId") or "")
    if not prompt_version_id:
        raise _confirm_error("REPLICA_PIPELINE_PROMPT_MISSING", "提示词版本缺失。")
    first_frame_asset_id = _first_frame_asset_id(detail)
    if first_frame_asset_id is None:
        raise _confirm_error("REPLICA_PIPELINE_FIRST_FRAME_MISSING", "首帧缺失。")
    batch_id = _create_confirmed_batch(
        conn,
        pipeline_id=pipeline_id,
        project_id=project_id,
        owner_user_id=owner_user_id,
        detail=detail,
        prompt_version_id=prompt_version_id,
        first_frame_asset_id=first_frame_asset_id,
        duration_seconds=duration_seconds,
        quote_token=quote_token,
        max_credits=max_credits,
    )
    conn.execute(
        """
        UPDATE replica_pipeline_tasks SET status = %s, stage = %s, batch_id = %s,
            confirmed_at = now(), updated_at = now(), next_poll_at = now(),
            quote_token = %s
        WHERE id = %s AND status = %s
        """,
        (
            rp.STATUS_GENERATING,
            rp.STAGE_GENERATE,
            batch_id,
            quote_token,
            pipeline_id,
            rp.STATUS_AWAIT_CONFIRM,
        ),
    )
    return {"pipelineId": pipeline_id, "batchId": batch_id, "status": rp.STATUS_GENERATING}


def auto_confirm_authorized_pipeline(
    conn: BusinessConnection,
    *,
    lease: rp.ReplicaPipelineLease,
    detail: dict[str, object],
    prompt_version_id: str,
    duration_seconds: int,
) -> dict[str, object]:
    """用已持久化的一次总价授权自动创建成片批次。

    新链路不等待第二次前端确认。锁序固定为 project → pipeline，且批次、
    资金预占与父编排状态在同一个 savepoint/外层事务中推进。
    """
    from app.replica_pipeline_authorization import load_total_authorization

    conn.execute("SAVEPOINT replica_authorized_generation")
    try:
        # 既有确认、取消和删除路径都以项目行为第一把锁。
        project = conn.execute(
            "SELECT id FROM projects WHERE id = %s AND owner_user_id = %s FOR UPDATE",
            (lease.project_id, lease.owner_user_id),
        ).fetchone()
        if project is None:
            raise _confirm_error("REPLICA_PIPELINE_NOT_FOUND", "编排项目不存在。", 404)
        locked = conn.execute(
            "SELECT * FROM replica_pipeline_tasks WHERE id = %s FOR UPDATE", (lease.id,)
        ).fetchone()
        if locked is None:
            raise _confirm_error("REPLICA_PIPELINE_NOT_FOUND", "编排任务不存在。", 404)
        row = cast(BusinessRow, locked)
        if (
            str(row["owner_user_id"]) != lease.owner_user_id
            or str(row["project_id"]) != lease.project_id
            or str(row["status"]) != rp.STATUS_COMPOSING
            or int(row["attempt"] or 0) != lease.attempt
            or str(row["locked_by"] or "") != lease.worker_id
        ):
            raise _confirm_error("REPLICA_PIPELINE_LEASE_LOST", "编排任务状态已变化。")
        current_detail = _stage_detail(row)
        # 授权必须来自已锁父行，不信任调用栈传入的 JSON。
        authorization = load_total_authorization(
            conn,
            detail=current_detail,
            pipeline_id=lease.id,
            actor_user_id=lease.owner_user_id,
            expected_duration_seconds=duration_seconds,
        )
        if authorization is None:
            raise _confirm_error("REPLICA_AUTHORIZATION_MISSING", "一次总价授权缺失。")
        rp.require_pipeline_enabled(conn)
        first_frame_asset_id = _first_frame_asset_id(current_detail)
        if first_frame_asset_id is None:
            raise _confirm_error("REPLICA_PIPELINE_FIRST_FRAME_MISSING", "首帧缺失。")
        current_script_version_id = current_detail.get("scriptVersionId")
        if not isinstance(current_script_version_id, str) or not current_script_version_id:
            current_script_version_id = str(row["script_version_id"] or "")
        # 只接受已锁行上的分镜/文案/首帧；script 旧行只存独立列，
        # 按 compose 的同一回落规则取值，不把 caller JSON 当成证据。
        if (
            detail.get("shotCardVersionId") != current_detail.get("shotCardVersionId")
            or detail.get("scriptVersionId") != current_script_version_id
            or _first_frame_asset_id(detail) != first_frame_asset_id
        ):
            raise _confirm_error("REPLICA_AUTHORIZATION_MISMATCH", "分镜输入已改变。")
        current_detail["scriptVersionId"] = current_script_version_id
        current_detail["promptVersionId"] = prompt_version_id
        current_detail["outputDurationSeconds"] = duration_seconds
        generation_snapshot = cast(dict[str, object], authorization["generationSnapshot"])
        batch_id = _create_confirmed_batch(
            conn,
            pipeline_id=lease.id,
            project_id=lease.project_id,
            owner_user_id=lease.owner_user_id,
            detail=current_detail,
            prompt_version_id=prompt_version_id,
            first_frame_asset_id=first_frame_asset_id,
            duration_seconds=duration_seconds,
            quote_token=None,
            max_credits=int(str(generation_snapshot["credits"])),
            generation_snapshot=generation_snapshot,
        )
        current_detail["authorizedGenerationBatchId"] = batch_id
        moved = conn.execute(
            """
            UPDATE replica_pipeline_tasks
            SET status = %s, stage = %s, batch_id = %s, prompt_version_id = %s,
                confirmed_at = now(), updated_at = now(), next_poll_at = now(),
                stage_retry_no = 0, locked_by = NULL, locked_until = NULL,
                stage_detail = %s
            WHERE id = %s AND status = %s AND attempt = %s AND locked_by = %s
              AND locked_until IS NOT NULL AND locked_until > clock_timestamp()
            """,
            (
                rp.STATUS_GENERATING,
                rp.STAGE_GENERATE,
                batch_id,
                prompt_version_id,
                json.dumps(current_detail, ensure_ascii=False),
                lease.id,
                rp.STATUS_COMPOSING,
                lease.attempt,
                lease.worker_id,
            ),
        ).rowcount
        if moved != 1:
            raise _confirm_error("REPLICA_PIPELINE_LEASE_LOST", "编排任务租约已失效。")
        conn.execute("RELEASE SAVEPOINT replica_authorized_generation")
        return {"pipelineId": lease.id, "batchId": batch_id, "status": rp.STATUS_GENERATING}
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT replica_authorized_generation")
        conn.execute("RELEASE SAVEPOINT replica_authorized_generation")
        raise


def _current_fingerprint(
    conn: BusinessConnection, row: BusinessRow, detail: dict[str, object]
) -> str:
    prompt_version_id = str(detail.get("promptVersionId") or "")
    shot_card_version_id = str(detail.get("shotCardVersionId") or "")
    script_version_id = str(detail.get("scriptVersionId") or row["script_version_id"] or "")
    first_frame_asset_id = _first_frame_asset_id(detail) or ""
    snapshot = row["quote_snapshot"] if isinstance(row["quote_snapshot"], dict) else {}
    return quote_fingerprint(
        prompt_version_id=prompt_version_id,
        shot_card_version_id=shot_card_version_id,
        script_version_id=script_version_id,
        first_frame_asset_id=first_frame_asset_id,
        resolution=str(snapshot.get("resolution") or "768P"),
        duration_seconds=int(snapshot.get("durationSeconds") or 0),
        quantity=int(snapshot.get("quantity") or 1),
    )


def cancel_pipeline(
    conn: BusinessConnection, *, pipeline_id: str, owner_user_id: str
) -> dict[str, object]:
    """确认候选首帧或成片费用前放弃，保留已有产物。

    已结算/未收口的费用按既有结算规则处理；分镜/文案/提示词全部保留，
    可随时转手动链路接管（方案 §4.3/§5.3）。
    """
    project_id = rp.lock_pipeline_project(conn, pipeline_id, owner_user_id)
    moved = conn.execute(
        """
        UPDATE replica_pipeline_tasks SET status = %s, finished_at = now(),
            updated_at = now(), next_poll_at = now(),
            stage_detail = COALESCE(stage_detail, '{}'::jsonb)
                || jsonb_build_object('revokedReason', 'user_cancelled')
        WHERE id = %s AND owner_user_id = %s AND project_id = %s AND (
            status = %s OR (
                status = %s AND jsonb_typeof(stage_detail #> '{firstFrame,review}') = 'object'
            ) OR (
                status = %s AND jsonb_typeof(stage_detail->'storyboardReview') = 'object'
            )
        )
        """,
        (
            rp.STATUS_CANCELLED,
            pipeline_id,
            owner_user_id,
            project_id,
            rp.STATUS_AWAIT_CONFIRM,
            rp.STATUS_FIRST_FRAMING,
            rp.STATUS_ANALYZING,
        ),
    ).rowcount
    if moved != 1:
        raise _confirm_error("REPLICA_PIPELINE_NOT_AWAITING", "该任务当前不在待确认状态。")
    return {"pipelineId": pipeline_id, "status": rp.STATUS_CANCELLED}


def expire_pipelines(conn: BusinessConnection, *, limit: int = 50) -> int:
    """独立过期扫描（方案 §3.2.3 + 人工等待超时收口）.

    - AWAIT_CONFIRM 进入时刻用不可变的 ``awaiting_since``（72h 期限）；
    - 一次授权链路下进入 ``storyboardReview`` 或 ``firstFrame.review`` 的任务
      已退出 worker 主动轮询，由此处按 ``HUMAN_REVIEW_WAIT_SECONDS``（2h）统一
      收口失败并释放用户唯一在途名额；老行缺失起点时先补记当前时间开始计时。

    总开关关闭期间客户无法操作（confirm / 选图均要求可用），计时一并冻结。
    """
    if not rp.pipeline_enabled(conn):
        return 0
    expired = conn.execute(
        """
        UPDATE replica_pipeline_tasks SET status = %s, finished_at = now(),
            updated_at = now(), next_poll_at = now()
        WHERE id IN (
            SELECT id FROM replica_pipeline_tasks
            WHERE status = %s
                AND COALESCE(awaiting_since, updated_at)
                    <= statement_timestamp() - (%s * interval '1 second')
            ORDER BY COALESCE(awaiting_since, updated_at) LIMIT %s
            FOR UPDATE SKIP LOCKED
        ) AND status = %s
        RETURNING id
        """,
        (
            rp.STATUS_EXPIRED,
            rp.STATUS_AWAIT_CONFIRM,
            rp.CONFIRM_WINDOW_SECONDS,
            limit,
            rp.STATUS_AWAIT_CONFIRM,
        ),
    ).fetchall()
    total = len(expired)
    remaining = max(0, limit - total)
    if remaining <= 0:
        return total
    # 兼容存量行：若进入人工等待时未记起点，先补记起点开始计时，不突然误杀。
    conn.execute(
        """
        UPDATE replica_pipeline_tasks
        SET stage_detail = jsonb_set(
            stage_detail,
            '{firstFrame,review,reviewSince}',
            to_jsonb(statement_timestamp()),
            true
        )
        WHERE status = %s
          AND jsonb_typeof(stage_detail #> '{firstFrame,review}') = 'object'
          AND jsonb_typeof(stage_detail -> 'totalAuthorization') = 'object'
          AND COALESCE(stage_detail #>> '{firstFrame,review,reviewSince}', '') = ''
          AND suspended_at IS NULL
        """,
        (rp.STATUS_FIRST_FRAMING,),
    )
    conn.execute(
        """
        UPDATE replica_pipeline_tasks
        SET stage_detail = jsonb_set(
            stage_detail,
            '{storyboardReview,storyboardReviewSince}',
            to_jsonb(statement_timestamp()),
            true
        )
        WHERE status = %s
          AND jsonb_typeof(stage_detail -> 'storyboardReview') = 'object'
          AND jsonb_typeof(stage_detail -> 'totalAuthorization') = 'object'
          AND COALESCE(stage_detail #>> '{storyboardReview,storyboardReviewSince}', '') = ''
          AND suspended_at IS NULL
        """,
        (rp.STATUS_ANALYZING,),
    )
    # 过期超时的人工选首帧（只针对一次总价授权链路，与分镜等待期限对齐）。
    ff_expired = conn.execute(
        """
        UPDATE replica_pipeline_tasks
        SET status = %s,
            stage = stage || ':failed',
            finished_at = now(),
            updated_at = now(),
            next_poll_at = now(),
            locked_by = NULL,
            locked_until = NULL,
            stage_detail = (COALESCE(stage_detail, '{}'::jsonb)
                - 'pollWaitCount' - 'reviewWakePending')
                || jsonb_build_object(
                    'failureCode', 'FIRST_FRAME_REVIEW_TIMEOUT',
                    'failureMessage',
                    '首帧候选等待选择超时，已释放排队名额，可重新发起或在原项目继续。',
                    'retryable', false
                )
        WHERE id IN (
            SELECT id FROM replica_pipeline_tasks
            WHERE status = %s
              AND suspended_at IS NULL
              AND jsonb_typeof(stage_detail #> '{firstFrame,review}') = 'object'
              AND jsonb_typeof(stage_detail -> 'totalAuthorization') = 'object'
              AND (stage_detail #>> '{firstFrame,review,reviewSince}') IS NOT NULL
              AND (stage_detail #>> '{firstFrame,review,reviewSince}')::timestamptz
                    <= statement_timestamp() - (%s * interval '1 second')
            ORDER BY (stage_detail #>> '{firstFrame,review,reviewSince}')::timestamptz
            LIMIT %s
            FOR UPDATE SKIP LOCKED
        ) AND status = %s
        RETURNING id
        """,
        (
            rp.STATUS_FAILED,
            rp.STATUS_FIRST_FRAMING,
            rp.HUMAN_REVIEW_WAIT_SECONDS,
            remaining,
            rp.STATUS_FIRST_FRAMING,
        ),
    ).fetchall()
    total += len(ff_expired)
    remaining = max(0, limit - total)
    if remaining <= 0:
        return total
    sb_expired = conn.execute(
        """
        UPDATE replica_pipeline_tasks
        SET status = %s,
            stage = stage || ':failed',
            finished_at = now(),
            updated_at = now(),
            next_poll_at = now(),
            locked_by = NULL,
            locked_until = NULL,
            stage_detail = (COALESCE(stage_detail, '{}'::jsonb)
                - 'pollWaitCount' - 'reviewWakePending')
                || jsonb_build_object(
                    'failureCode', 'STORYBOARD_REVIEW_REQUIRED',
                    'failureMessage', '分镜一致性校验未通过，等待人工复核超时，请转手动复核。',
                    'retryable', false
                )
        WHERE id IN (
            SELECT id FROM replica_pipeline_tasks
            WHERE status = %s
              AND suspended_at IS NULL
              AND jsonb_typeof(stage_detail -> 'storyboardReview') = 'object'
              AND jsonb_typeof(stage_detail -> 'totalAuthorization') = 'object'
              AND (stage_detail #>> '{storyboardReview,storyboardReviewSince}') IS NOT NULL
              AND (stage_detail #>> '{storyboardReview,storyboardReviewSince}')::timestamptz
                    <= statement_timestamp() - (%s * interval '1 second')
            ORDER BY (stage_detail #>> '{storyboardReview,storyboardReviewSince}')::timestamptz
            LIMIT %s
            FOR UPDATE SKIP LOCKED
        ) AND status = %s
        RETURNING id
        """,
        (
            rp.STATUS_FAILED,
            rp.STATUS_ANALYZING,
            rp.HUMAN_REVIEW_WAIT_SECONDS,
            remaining,
            rp.STATUS_ANALYZING,
        ),
    ).fetchall()
    total += len(sb_expired)
    return total


def resume_suspended_pipelines(conn: BusinessConnection, *, limit: int = 50) -> int:
    """worker 重开扫描：同一事务恢复父轮询与三个子任务域的领取资格。

    同时扫描仅子任务被 hold 的关开窗口，以及未知提交完成对账后留下的
    hold。先锁父行、跳过竞争者，再复用单条恢复，避免两条路径语义分叉。
    """
    if limit <= 0:
        return 0
    candidates = conn.execute(
        """
        SELECT p.id FROM replica_pipeline_tasks p
        WHERE p.status = ANY(%s) AND (
            p.suspended_at IS NOT NULL OR (
                (p.status = %s OR (
                    p.status = ANY(%s)
                    AND (p.stage_detail -> 'uncertain') IS DISTINCT FROM 'true'::jsonb
                    AND COALESCE(p.stage_detail ->> 'revokedReason', '') = ''
                    AND NOT EXISTS (
                        SELECT 1 FROM generation_tasks t WHERE t.batch_id = p.batch_id
                        AND (t.status IN ('SUBMISSION_UNCERTAIN', 'NEEDS_ATTENTION')
                             OR t.error_code = 'LEASE_EXPIRED_NEEDS_ATTENTION')
                    )
                )) AND (
                    EXISTS (SELECT 1 FROM analysis_tasks t WHERE t.id = p.analysis_task_id
                        AND t.status = 'PENDING' AND t.error_code = 'REPLICA_PIPELINE_SUSPENDED')
                    OR EXISTS (SELECT 1 FROM first_frame_tasks t WHERE t.id = p.first_frame_task_id
                        AND t.status = 'PENDING' AND t.error_code = 'REPLICA_PIPELINE_SUSPENDED')
                    OR EXISTS (SELECT 1 FROM generation_tasks t WHERE t.batch_id = p.batch_id
                        AND t.status = 'PENDING' AND t.error_code = 'REPLICA_PIPELINE_SUSPENDED')
                )
            )
        )
        ORDER BY p.suspended_at NULLS LAST, p.id LIMIT %s
        FOR UPDATE OF p SKIP LOCKED
        """,
        (sorted(rp.POLL_STATUSES), rp.STATUS_DRAINING, sorted(rp.SUBMIT_PERMIT_STATUSES), limit),
    ).fetchall()
    return sum(rp.resume_from_suspension(conn, str(row["id"])) for row in candidates)


def confirm_quote_payload(row: BusinessRow) -> dict[str, object]:
    """GET 状态接口的报价展示载荷（M7 消费；也供前端确认卡渲染）."""
    snapshot = row["quote_snapshot"]
    if not isinstance(snapshot, dict):
        return {"quoteReady": False}
    payload: dict[str, object] = {"quoteReady": True}
    for key in (
        "resolution",
        "durationSeconds",
        "quantity",
        "priceTier",
        "unitCredits",
        "estimatedCredits",
        "maxCredits",
        "estimatedPriceFen",
        "fingerprint",
        "frozenAt",
    ):
        payload[key] = snapshot.get(key)
    return payload


__all__ = [
    "QUOTE_WINDOW_SECONDS",
    "cancel_pipeline",
    "confirm_pipeline",
    "confirm_quote_payload",
    "expire_pipelines",
    "freeze_confirm_quote",
    "quote_fingerprint",
]
