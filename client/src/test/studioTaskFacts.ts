import type {
  GenerationBatchListItem,
  OralTaskRecord,
  ReplicaPipelineListItem,
} from "../api";
import type { StudioTask, TaskFacts } from "../studio/types";

// 旧展示样本只在测试入口转为列表响应，生产端只接受原始事实。
export function batchFixture(task: StudioTask): GenerationBatchListItem {
  const linked = task.backendKind === "replica_pipeline";
  const count = task.deliverableCount ?? (task.resultId ? 1 : 0);
  const quantity = task.quantity ?? 1;
  return {
    id: linked ? task.batchId : task.id,
    replica_pipeline_id: linked ? task.id : undefined,
    project_id: task.projectId,
    created_by_user_id: task.createdByUserId,
    display_name: task.title,
    creation_kind: task.type === "视频复刻" ? "replica" : "independent",
    created_at: task.submitted,
    updated_at: task.updatedAt ?? task.submitted,
    quantity,
    status:
      {
        completed: "SUCCEEDED",
        failed: "FAILED",
        queued: "QUEUED",
        partial: "COMPLETED_WITH_FAILURES",
        uncertain: "NEEDS_ATTENTION",
      }[task.status as string] ?? "RUNNING",
    progress: {
      total_count: quantity,
      terminal_count: count,
      progress_percent: task.progress ?? 0,
      counts: { succeeded: count },
    },
    tasks: task.resultId
      ? [{ status: "SUCCEEDED", result_asset_id: task.resultId }]
      : [],
    credits: task.credits && {
      charged_credits: task.credits.charged,
      refunded_credits: task.credits.refunded,
    },
  } as unknown as GenerationBatchListItem;
}

export function replicaFixture(task: StudioTask): ReplicaPipelineListItem {
  return {
    id: task.id,
    batchId: task.batchId,
    projectId: task.projectId,
    title: task.title,
    sourceTitle: task.title,
    platform:
      task.sourcePlatform ??
      (task.sourceLabel === "视频号" ? "wechat_channels" : "douyin"),
    videoId: task.sourceVideoId ?? task.sourceAssetId ?? null,
    durationSeconds: task.durationSeconds,
    coverUrl: task.poster,
    status:
      task.status === "completed"
        ? "DELIVERED"
        : task.status === "queued"
          ? "ENQUEUED"
          : (task.backendStatus ?? "GENERATING"),
    createdAt: task.submitted,
    updatedAt: task.updatedAt ?? task.submitted,
    stageDetail: { sourceAssetId: task.sourceAssetId },
    sourceFrameAssetId: task.sourceFrameAssetId,
    firstFrame: task.firstFrame,
    reviewState: task.submissionUncertain ? "submission_uncertain" : undefined,
    feeSummary: task.feeSummary,
    progress: {
      step: task.progressStep ?? 1,
      total: task.progressTotal ?? 5,
      label: task.progressLabel ?? "生成中",
    },
  } as unknown as ReplicaPipelineListItem;
}

export function oralFixture(task: StudioTask): OralTaskRecord {
  return {
    id: task.backendId ?? task.id.replace(/^oral-/, ""),
    status: task.status === "completed" ? "SUCCEEDED" : "RUNNING",
    mode: "TTS",
    title: task.title,
    created_at: task.submitted,
    result_asset_id: task.resultId,
  } as OralTaskRecord;
}

export function taskFactsFixture(tasks: readonly StudioTask[]): TaskFacts {
  const batches: GenerationBatchListItem[] = [];
  const replicas: ReplicaPipelineListItem[] = [];
  const oral: OralTaskRecord[] = [];
  for (const task of tasks) {
    if (task.backendKind === "oral_task") oral.push(oralFixture(task));
    else if (task.backendKind === "replica_pipeline" && task.progressTotal) {
      if (!replicas.some((row) => row.id === task.id))
        replicas.push(replicaFixture(task));
      if (task.batchId && task.resultId) batches.push(batchFixture(task));
    } else batches.push(batchFixture(task));
  }
  return {
    batches,
    replicas,
    oral,
    order: tasks.map((task) => task.id),
    replicaUnavailable: tasks.some((task) => task.syncUnavailable),
  };
}
