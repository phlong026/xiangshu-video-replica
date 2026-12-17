import type { GenerationTaskSummary } from "../api";
import type { ReplicaReview } from "../ReplicaReviewNotice";
import type { StudioTask } from "./types";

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

/** 轮询、任务详情和就地预览必须选择同一条成片，复核结论不能跨结果复用。 */
export function currentBatchResult<T extends GenerationTaskSummary>(
  tasks: T[],
): T | undefined {
  const live = tasks.filter(
    (item) =>
      item.status === "SUCCEEDED" &&
      !item.superseded_by_task_id &&
      (item.result_asset_id || item.direct_result_available),
  );
  return live.find((item) => item.result_asset_id) ?? live[0];
}

export function resultReview(
  item?: GenerationTaskSummary,
): ReplicaReview | undefined {
  if (
    item?.quality_status !== "REPLICA_REVIEW_PASSED" &&
    item?.quality_status !== "REPLICA_REVIEW_REQUIRED"
  )
    return undefined;
  return {
    quality_status: item.quality_status,
    quality_issue_codes: item.quality_issue_codes,
  };
}
