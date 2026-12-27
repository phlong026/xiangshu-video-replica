import type {
  DeliveryTask,
  GenerationTask,
  ReplicaPipelineStatus,
} from "../api";
import type { StudioTask } from "./types";

const REPLICA_TERMINAL_STATUS: Record<string, StudioTask["status"]> = {
  DELIVERED: "completed",
  DELIVERED_PARTIAL: "partial",
  FAILED: "failed",
  CANCELLED: "cancelled",
  EXPIRED: "failed",
};

// NEEDS_REVIEW_SETTLED 仍有可能通过原任务的结果恢复而交付。
export function replicaStopsPolling(status: string) {
  return Object.hasOwn(REPLICA_TERMINAL_STATUS, status);
}

export function replicaTaskStatus(status: string): StudioTask["status"] {
  const normalized = status.toUpperCase();
  if (replicaStopsPolling(normalized))
    return REPLICA_TERMINAL_STATUS[normalized];
  if (
    normalized === "NEEDS_REVIEW" ||
    normalized === "NEEDS_REVIEW_SETTLED" ||
    normalized === "AWAIT_CONFIRM"
  )
    return "uncertain";
  return normalized === "ENQUEUED" ? "queued" : "running";
}

// 复刻行的 batchId 只用于读取成片；取消、改名、详情都定位主任务。
export function taskBackendId(task: StudioTask) {
  return (
    task.backendId ||
    (task.backendKind === "generation_batch" && task.batchId) ||
    task.id
  );
}

export function taskIsActive(task: StudioTask) {
  return task.status === "running" || task.status === "queued";
}

// 待核对仍需刷新，但任务中心把它放在待处理页签。
export function taskNeedsRefresh(task: StudioTask) {
  return taskIsActive(task) || task.status === "uncertain";
}

// 关联批次也使用复刻 ID，只有主任务携带阶段进度。
export function isReplicaPrimary(task: StudioTask) {
  return (
    task.backendKind === "replica_pipeline" && task.progressTotal !== undefined
  );
}

/** 复刻阶段由主任务决定，关联批次只补主任务缺失的字段。 */
export function mergeReplicaTask(
  pipeline: StudioTask,
  batch?: Partial<StudioTask>,
) {
  if (!batch || pipeline.batchId !== batch.batchId) return pipeline;
  return {
    ...pipeline,
    deliverableCount: pipeline.deliverableCount ?? batch.deliverableCount,
    resultId: pipeline.resultId ?? batch.resultId,
    credits: pipeline.credits ?? batch.credits,
    quantity: pipeline.quantity ?? batch.quantity,
    poster: pipeline.poster ?? batch.poster,
    createdByUserId: pipeline.createdByUserId ?? batch.createdByUserId,
  };
}

export function mergeReplicaRefresh(previous: StudioTask, next: StudioTask) {
  const sameBatch = previous.batchId === next.batchId;
  if (next.syncUnavailable && !isReplicaPrimary(next)) {
    // 仅收到批次页时，可补同一批的交付，但不能替主任务改绑。
    if (sameBatch) {
      return {
        ...next,
        ...previous,
        deliverableCount: next.deliverableCount ?? previous.deliverableCount,
        resultId: next.resultId ?? previous.resultId,
        credits: next.credits ?? previous.credits,
        poster: previous.poster ?? next.poster,
        syncUnavailable: true,
      };
    }
    if (isReplicaPrimary(previous))
      return { ...previous, syncUnavailable: true };
  }
  const prior = sameBatch ? previous : undefined;
  const sameProject =
    next.projectId === undefined || next.projectId === previous.projectId;
  return {
    ...prior,
    ...next,
    sourceAssetId:
      next.sourceAssetId ?? (sameProject ? previous.sourceAssetId : undefined),
    sourceFrameAssetId:
      next.sourceFrameAssetId ??
      (sameProject ? previous.sourceFrameAssetId : undefined),
    feeSummary: next.feeSummary ?? prior?.feeSummary,
  };
}

/** 首屏保留服务端的同时间顺序，历史翻页按 ID 稳定排列。 */
export function mergeTaskPages(
  tasks: StudioTask[],
  source: "initial" | "history",
) {
  const pipelines = new Map<string, StudioTask>();
  const linked = new Map<string, StudioTask>();
  const batches = new Map<string, StudioTask>();
  for (const task of tasks) {
    if (isReplicaPrimary(task)) {
      pipelines.set(task.id, task);
    } else if (task.batchId) {
      batches.set(task.batchId, task);
    }
  }
  for (const pipeline of pipelines.values()) {
    if (pipeline.batchId) linked.set(pipeline.batchId, pipeline);
  }
  const merged = new Map<string, StudioTask>();
  for (const task of tasks) {
    const pipeline =
      pipelines.get(task.id) ??
      (task.batchId ? linked.get(task.batchId) : undefined);
    const id = pipeline?.id ?? task.id;
    if (merged.has(id)) continue;
    const batch = pipeline?.batchId ? batches.get(pipeline.batchId) : undefined;
    merged.set(id, pipeline ? mergeReplicaTask(pipeline, batch) : task);
  }
  return [...merged.values()].sort((left, right) => {
    const byTime =
      (Date.parse(right.submitted) || 0) - (Date.parse(left.submitted) || 0);
    return (
      byTime || (source === "history" ? left.id.localeCompare(right.id) : 0)
    );
  });
}

/** 成片可能先于主任务状态恢复。旧版单条复刻没有返回生成数量。 */
export function replicaDeliverySyncLabel(
  task: ReplicaPipelineStatus | StudioTask,
) {
  const status = "backendStatus" in task ? task.backendStatus : task.status;
  const quantity = task.quantity ?? 1;
  if (
    status === "NEEDS_REVIEW_SETTLED" &&
    quantity > 0 &&
    (task.deliverableCount ?? 0) >= quantity
  )
    return "成片已恢复，正在同步";
  return undefined;
}

/** 未知回执只在对应的在途阶段生效，旧任务的历史标记不能覆盖已交付结果。 */
export function replicaSubmissionReviewLabel(
  pipeline: Pick<
    ReplicaPipelineStatus,
    "status" | "firstFrame" | "reviewState" | "stageDetail"
  >,
) {
  if (
    (pipeline.status === "FIRST_FRAMING" || pipeline.status === "DRAINING") &&
    pipeline.firstFrame?.reviewState === "submission_uncertain"
  )
    return "首帧结果待核对";
  if (
    (pipeline.status === "GENERATING" || pipeline.status === "NEEDS_REVIEW") &&
    (pipeline.reviewState === "submission_uncertain" ||
      pipeline.stageDetail?.uncertain === true)
  )
    return "成片结果待核对";
  return undefined;
}

export function isGenerationTask(task: Pick<StudioTask, "backendKind">) {
  return (
    task.backendKind === "generation_batch" ||
    task.backendKind === "replica_pipeline"
  );
}

/** 任务是否已有可预览 / 下载 / 保存的成片：生成批次按可交付条数判断，
 * 部分完成或待核对的批次里已成功的成片同样可用，不能只认「已完成」。 */
export function taskHasDeliverable(
  task: Pick<StudioTask, "status" | "backendKind" | "deliverableCount">,
): boolean {
  if (task.status === "completed") return true;
  return isGenerationTask(task) && (task.deliverableCount ?? 0) > 0;
}

/** 轮询、任务详情和就地预览必须选择同一条成片。 */
export function currentBatchResult<T extends DeliveryTask>(
  tasks: T[],
): T | undefined {
  let direct: T | undefined;
  for (const item of tasks) {
    if (item.status !== "SUCCEEDED" || item.superseded_by_task_id) continue;
    if (item.result_asset_id) return item;
    if (item.direct_result_available) direct ??= item;
  }
  return direct;
}

export function hasGenerationResultSource(
  task: Pick<
    GenerationTask,
    "direct_result_available" | "result_asset_id" | "archive_status"
  >,
): boolean {
  return Boolean(
    task.direct_result_available ||
      (task.result_asset_id && task.archive_status === "ARCHIVED"),
  );
}
