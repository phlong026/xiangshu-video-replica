-- 在业务 PostgreSQL 16 上用 psql -X -v ON_ERROR_STOP=1 -f 本文件执行。
-- 仅读取复刻运行状态。只展示汇总及最多 30 条异常的任务尾号，不输出姓名、素材、提示词或外部回执。
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '8s';
SET LOCAL lock_timeout = '1s';
SET LOCAL TIME ZONE 'Asia/Shanghai';

SELECT now() AS observed_at, version_num AS schema_version,
       COALESCE((SELECT replica_pipeline_enabled FROM runtime_settings WHERE id = 1), false)
           AS pipeline_enabled
FROM alembic_version;

-- 同一个受理批次按主任务计数。旧客户端和一次总价任务分组，未完成任务单列。
SELECT CASE WHEN stage_detail ? 'totalAuthorization' THEN 'total' ELSE 'legacy' END AS consent,
       status, count(*) AS pipelines,
       count(*) FILTER (WHERE created_at >= now() - interval '24 hours') AS last_24h,
       count(*) FILTER (WHERE suspended_at IS NOT NULL) AS suspended
FROM replica_pipeline_tasks
WHERE created_at >= now() - interval '7 days'
GROUP BY 1, 2 ORDER BY 1, 3 DESC, 2;

-- 按主任务统计失败原因。仅聚合内部错误码，避免把原始异常或请求正文带出数据库。
WITH recent AS (
    SELECT status, split_part(stage, ':', 1) AS phase,
           COALESCE(stage_detail->>'generationReviewCode', stage_detail->>'failureCode',
                    CASE WHEN stage_detail->>'uncertain' = 'true' THEN 'SUBMISSION_UNCERTAIN' END)
               AS code
    FROM replica_pipeline_tasks
    WHERE created_at >= now() - interval '7 days'
      AND (status IN ('FAILED', 'DRAINING', 'NEEDS_REVIEW', 'NEEDS_REVIEW_SETTLED')
           OR (status = 'GENERATING' AND stage_detail->>'uncertain' = 'true'))
)
SELECT status, phase, CASE WHEN length(code) BETWEEN 1 AND 80
          AND translate(code, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_', '') = ''
          THEN code ELSE 'UNCLASSIFIED' END AS reason, count(*) AS pipelines
FROM recent GROUP BY 1, 2, 3 ORDER BY 4 DESC, 1, 2, 3 LIMIT 30;

-- 主任务创建至交付的墙钟时间包含排队和用户等待。只看已交付样本，结合上面的在途数量判断。
SELECT CASE WHEN stage_detail ? 'totalAuthorization' THEN 'total' ELSE 'legacy' END AS consent,
       count(*) AS delivered_with_timing,
       round(percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM finished_at - created_at))) AS p50_seconds,
       round(percentile_cont(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM finished_at - created_at))) AS p95_seconds
FROM replica_pipeline_tasks
WHERE created_at >= now() - interval '7 days'
  AND status = 'DELIVERED' AND finished_at >= created_at
GROUP BY 1 ORDER BY 1;

-- 仅统计整轮首帧质检不通过的任务。同一主任务的多张候选可能有多个原因，不能加总当作失败数。
WITH reviews AS (
    SELECT p.id, CASE WHEN v.payload_json IS JSON OBJECT
                     THEN v.payload_json::jsonb->'candidates' END AS candidates
    FROM replica_pipeline_tasks p
    JOIN first_frame_tasks f ON f.id = p.first_frame_task_id AND f.project_id = p.project_id
    JOIN versions v ON v.id = f.result_version_id AND v.project_id = p.project_id
    WHERE p.created_at >= now() - interval '7 days'
      AND p.stage_detail->>'failureCode' = 'FIRST_FRAME_QUALITY_REJECTED'
), issues AS (
    SELECT id, candidate#>'{quality,issue_codes}' AS codes
    FROM reviews CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(candidates) = 'array' THEN candidates ELSE '[]'::jsonb END
    ) AS candidate
)
SELECT code AS inspection_reason, count(DISTINCT id) AS pipelines, count(*) AS occurrences
FROM issues CROSS JOIN LATERAL jsonb_array_elements_text(
    CASE WHEN jsonb_typeof(codes) = 'array' THEN codes ELSE '[]'::jsonb END
) AS code
WHERE length(code) BETWEEN 1 AND 80 AND translate(code, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_', '') = ''
GROUP BY code ORDER BY 2 DESC, 1 LIMIT 20;

-- 这里单独按成片子任务计数，避免一条主任务下有多条成片时放大主任务总数。
SELECT t.status, CASE WHEN length(t.error_code) BETWEEN 1 AND 80
          AND translate(t.error_code, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_', '') = ''
          THEN t.error_code ELSE 'UNCLASSIFIED' END AS reason,
       count(*) AS current_batch_tasks,
       count(*) FILTER (WHERE t.provider_task_id IS NOT NULL) AS with_receipt
FROM replica_pipeline_tasks p
JOIN generation_batches b ON b.id = p.batch_id AND b.project_id = p.project_id
    AND b.created_by_user_id = p.owner_user_id
JOIN generation_tasks t ON t.batch_id = b.id
WHERE p.created_at >= now() - interval '7 days'
  AND (t.status IN ('FAILED', 'SUBMISSION_UNCERTAIN', 'NEEDS_ATTENTION')
       OR t.archive_status = 'ARCHIVE_FAILED'
       OR (t.status = 'PENDING' AND t.error_code = 'SUBMISSION_UNCERTAIN'))
GROUP BY 1, 2 ORDER BY 3 DESC, 1, 2 LIMIT 30;

-- 全部在途任务按调度截止时间排查。updated_at 在每次领取时都会变化，不能用来推断阶段耗时。
WITH pending AS (
    SELECT p.id, p.status, p.next_poll_at, p.created_at, p.suspended_at, p.locked_until,
           f.id AS frame_id, f.status AS frame_status,
           CASE WHEN f.result_json IS JSON OBJECT
                THEN COALESCE(jsonb_typeof(f.result_json::jsonb->'provider_submission') = 'object', false)
           WHEN f.id IS NOT NULL THEN false END AS has_frame_receipt,
           CASE
               WHEN f.status = 'SUBMISSION_UNCERTAIN' THEN 'FRAME_REVIEW'
               WHEN p.status IN ('GENERATING', 'NEEDS_REVIEW')
                    AND (p.stage_detail->>'uncertain' = 'true' OR p.status = 'NEEDS_REVIEW')
                   THEN 'GENERATION_REVIEW'
               WHEN p.suspended_at IS NOT NULL THEN 'SUSPENDED'
               WHEN p.locked_until < now() THEN 'LEASE_OVERDUE'
               WHEN p.locked_until IS NULL AND p.next_poll_at < now() - interval '5 minutes'
                   THEN 'POLL_OVERDUE'
               WHEN p.status = 'DRAINING' THEN 'DRAINING'
           END AS signal
    FROM replica_pipeline_tasks p
    LEFT JOIN first_frame_tasks f ON f.id = p.first_frame_task_id AND f.project_id = p.project_id
    WHERE p.status IN ('ENQUEUED','IMPORTING','ANALYZING','SCRIPT_VERSIONING','FIRST_FRAMING',
                       'COMPOSING','GENERATING','NEEDS_REVIEW','DRAINING')
)
SELECT right(p.id, 8) AS task_suffix, p.status, p.signal,
       floor(extract(epoch FROM now() - p.created_at) / 60) AS age_minutes,
       p.frame_status, p.has_frame_receipt,
       COALESCE((SELECT sum(o.reserved_credits) FROM billing_operations o
                 WHERE o.service = 'first_frame' AND o.source_id = p.frame_id
                   AND o.state = 'PENDING'), 0) AS frame_reserved_credits,
       count(*) OVER () AS signal_total
FROM pending p WHERE p.signal IS NOT NULL ORDER BY p.created_at, p.id LIMIT 30;

-- 在途首帧没有绑定到本轮主任务或没有原计费记录，应先查实，不能直接补扣或人工重排。
SELECT f.status, count(*) AS unbound_or_unbilled
FROM first_frame_tasks f
WHERE f.status IN ('PENDING', 'RUNNING', 'SUBMISSION_UNCERTAIN')
  AND split_part(f.idempotency_key, ':', 1) = 'pipeline'
  AND split_part(f.idempotency_key, ':', 3) = 'first_frame'
  AND (NOT EXISTS (SELECT 1 FROM replica_pipeline_tasks p WHERE p.first_frame_task_id = f.id
                   AND p.id = split_part(f.idempotency_key, ':', 2) AND p.project_id = f.project_id)
       OR NOT EXISTS (SELECT 1 FROM billing_operations o WHERE o.source_id = f.id
                      AND o.service = 'first_frame'))
GROUP BY f.status ORDER BY f.status;

-- 只核对当前主任务直接绑定的拆解与首帧。用户实际结算、在途预占和内部调用成本分开。
WITH sources AS (
    SELECT p.owner_user_id, s.service, s.source_id
    FROM replica_pipeline_tasks p
    CROSS JOIN LATERAL (VALUES ('analysis', p.analysis_task_id),
                               ('first_frame', p.first_frame_task_id)) AS s(service, source_id)
    WHERE p.created_at >= now() - interval '7 days' AND s.source_id IS NOT NULL
    GROUP BY 1, 2, 3
)
SELECT o.service, o.state, count(*) AS operations, count(DISTINCT o.source_id) AS child_tasks,
       COALESCE(sum(o.charged_credits) FILTER (WHERE o.state = 'SUCCEEDED'), 0) AS settled,
       COALESCE(sum(o.reserved_credits) FILTER (WHERE o.state = 'PENDING'), 0) AS reserved
FROM sources s JOIN billing_operations o ON o.user_id = s.owner_user_id
    AND o.source_id = s.source_id AND o.service = s.service
GROUP BY 1, 2 ORDER BY 1, 2;

-- 已结束的首帧仍挂着待确认的调用成本。不可据此补扣客户积分或把未知用量算成零。
SELECT f.status AS frame_status, o.status AS cost_status, a.state AS attempt_status,
       count(DISTINCT f.id) AS affected_frames, count(DISTINCT o.id) AS cost_records
FROM replica_pipeline_tasks p
JOIN first_frame_tasks f ON f.id = p.first_frame_task_id AND f.project_id = p.project_id
    AND f.created_by_user_id = p.owner_user_id
JOIN operation_cost_records o ON o.source_type = 'first_frame_task'
    AND o.user_id = p.owner_user_id AND split_part(o.source_id, ':', 1) = f.id
LEFT JOIN billing_attempts a ON a.id = o.billing_attempt_id
WHERE p.created_at >= now() - interval '7 days' AND f.status IN ('FAILED', 'SUCCEEDED', 'CANCELLED')
  AND (o.status = 'PENDING' OR a.state = 'PENDING')
GROUP BY 1, 2, 3 ORDER BY 1, 2, 3;
ROLLBACK;
