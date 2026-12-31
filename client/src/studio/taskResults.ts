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

/** 轮到客户操作的一键复刻：机器已停，客户不动就一直等。展示与筛选按「待处理」
 * 归口，不计入「进行中」或「待核对」（评审 F07）。 */
export function taskNeedsCustomer(task: StudioTask) {
  return task.pendingAction !== undefined;
}

function taskInFlight(task: StudioTask) {
  return task.status === "running" || task.status === "queued";
}

export function taskIsActive(task: StudioTask) {
  return !taskNeedsCustomer(task) && taskInFlight(task);
}

// 待核对仍需刷新，但任务中心把它放在待处理页签。轮到客户操作的复刻轮询状态
// 仍是进行中：客户可能在原项目处理，任务中心要跟着刷新，不能因为不占「进行中」
// 就停止轮询。
export function taskNeedsRefresh(task: StudioTask) {
  return taskInFlight(task) || task.status === "uncertain";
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

// 仅复用冻结行的时间值，未冻结的行可能在两次排序间被更新。
const submittedTimes = new WeakMap<StudioTask, number>();

function submittedTime(task: StudioTask) {
  const cached = submittedTimes.get(task);
  if (cached !== undefined) return cached;
  const value = Date.parse(task.submitted) || 0;
  if (Object.isFrozen(task)) submittedTimes.set(task, value);
  return value;
}

/** 首屏保留服务端的同时间顺序，历史翻页按 ID 稳定排列。 */
export function mergeTaskPages(
  tasks: StudioTask[],
  source: "initial" | "history" | "poll",
  oral: StudioTask[] = [],
  order?: readonly string[],
) {
  const pipelines = new Map<string, StudioTask>();
  const linked = new Map<string, StudioTask>();
  for (const task of tasks) {
    if (isReplicaPrimary(task)) pipelines.set(task.id, task);
  }
  for (const pipeline of pipelines.values()) {
    if (pipeline.batchId) linked.set(pipeline.batchId, pipeline);
  }
  const batches = new Map<string, StudioTask>();
  if (linked.size) {
    for (const task of tasks) {
      if (task.batchId && !isReplicaPrimary(task) && linked.has(task.batchId))
        batches.set(task.batchId, task);
    }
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
  if (order) {
    // 轮询时口播和批次共用已有顺序。直接消费去重后的索引，避免重建整表。
    for (const task of oral) merged.set(task.id, task);
    const known: StudioTask[] = [];
    for (const id of order) {
      const task = merged.get(id);
      if (task) known.push(task);
      merged.delete(id);
    }
    return [...merged.values(), ...known];
  }
  const rows = [...merged.values()];
  if (source === "poll") return rows.concat(oral);
  // 服务端列表通常已排好序。比较同一时间戳时沿用原始顺序。
  rows.sort((left, right) => {
    const byTime =
      left.submitted === right.submitted
        ? 0
        : submittedTime(right) - submittedTime(left);
    return (
      byTime || (source === "history" ? left.id.localeCompare(right.id) : 0)
    );
  });
  return oral.length ? rows.concat(oral) : rows;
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
  tasks: readonly T[],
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
