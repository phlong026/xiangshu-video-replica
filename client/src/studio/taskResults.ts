import type { ReplicaPipelineStatus } from "../api";
import type { StudioTask } from "./types";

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

/** 任务是否已有可预览 / 下载 / 保存的成片：生成批次按可交付条数判断，
 * 部分完成或待核对的批次里已成功的成片同样可用，不能只认「已完成」。 */
export function taskHasDeliverable(
  task: Pick<StudioTask, "status" | "backendKind" | "deliverableCount">,
): boolean {
  if (task.status === "completed") return true;
  return (
    (task.backendKind === "generation_batch" ||
      task.backendKind === "replica_pipeline") &&
    (task.deliverableCount ?? 0) > 0
  );
}
