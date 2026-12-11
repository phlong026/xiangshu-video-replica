import {
  type AnalysisTask,
  fetchAnalysisVersionById,
  getAnalysisTask,
  getAssetDownloadUrl,
  getLatestProjectShotCards,
  readAnalysisPayload,
  readShotCardPayload,
  waitForAnalysisTask,
} from "../api";
import type { DiagnosisReplicaAnalysis, StudioDraft } from "./types";

export function diagnosisVideoPromptScope(draft: StudioDraft) {
  const binding = draft.diagnosisAnalysis;
  const final = draft.finalSnapshot;
  const version = final?.promptVersion;
  const payload = version?.payload;
  if (
    !binding?.resultVersionId ||
    !draft.firstFrameSelectionVersionId ||
    !draft.firstFrameId ||
    !draft.frameConfirmed ||
    !final?.shotCardVersionId ||
    !version ||
    !payload ||
    final.versionId !== version.id ||
    draft.projectId !== binding.projectId ||
    draft.sourceAssetId !== binding.assetId ||
    draft.analysisTaskId !== binding.taskId ||
    draft.tailFrameId ||
    version.project_id !== binding.projectId ||
    payload.source_analysis_version_id !== binding.resultVersionId ||
    payload.shot_card_version_id !== final.shotCardVersionId ||
    payload.first_frame_selection_version_id !==
      draft.firstFrameSelectionVersionId ||
    payload.first_frame_asset_id !== draft.firstFrameId ||
    typeof payload.prompt_text !== "string" ||
    payload.prompt_text !== draft.prompt
  ) {
    return undefined;
  }
  return {
    analysis_id: binding.resultVersionId,
    shot_card_version_id: final.shotCardVersionId,
    first_frame_selection_version_id: draft.firstFrameSelectionVersionId,
  };
}

export async function readDiagnosisReplicaAnalysis(
  binding: DiagnosisReplicaAnalysis,
  signal: AbortSignal,
  onTask: (task: AnalysisTask) => void,
) {
  const matchesTask = (task: AnalysisTask) =>
    task.id === binding.taskId &&
    task.project_id === binding.projectId &&
    task.asset_id === binding.assetId;
  const verifyTask = (task: AnalysisTask) => {
    signal.throwIfAborted();
    if (!matchesTask(task)) {
      throw new Error(
        "拆解任务与已确认的参考视频不一致，请返回诊断报告重新选择。",
      );
    }
    if (task.status === "FAILED") {
      throw new Error(
        task.error_code === "ANALYSIS_TASK_CANCELLED"
          ? "此前确认的拆解已取消，请返回诊断报告重新选择。"
          : "此前确认的拆解没有可用结果，请返回诊断报告重新选择。",
      );
    }
  };

  let task = await getAnalysisTask(binding.taskId);
  verifyTask(task);
  onTask(task);
  if (task.status === "PENDING" || task.status === "RUNNING") {
    task = await waitForAnalysisTask(binding.taskId, (updated) => {
      if (!signal.aborted && matchesTask(updated)) onTask(updated);
    });
    verifyTask(task);
  }
  if (task.status !== "SUCCEEDED" || !task.result_version_id) {
    throw new Error("这次拆解还没有可读取的结果版本，可稍后重试读取。");
  }
  if (
    binding.resultVersionId !== undefined &&
    task.result_version_id !== binding.resultVersionId
  ) {
    throw new Error("拆解结果版本已变化，请返回诊断报告重新选择。");
  }
  const resultId = task.result_version_id;
  const version = await fetchAnalysisVersionById(resultId);
  signal.throwIfAborted();
  if (
    version.id !== resultId ||
    version.kind !== "analysis" ||
    version.project_id !== binding.projectId ||
    version.asset_id !== binding.assetId
  ) {
    throw new Error(
      "拆解结果与已确认的参考视频不一致，请返回诊断报告重新选择。",
    );
  }
  const analysis = readAnalysisPayload(version);
  if (!analysis)
    throw new Error("这次拆解的分析内容暂不可用，可稍后重试读取。");

  const [shotVersion, { url }] = await Promise.all([
    getLatestProjectShotCards(binding.projectId, resultId),
    getAssetDownloadUrl(binding.assetId, { fresh: true }),
  ]);
  signal.throwIfAborted();
  if (!url?.trim()) throw new Error("已确认的参考视频暂不可用，可重试读取。");
  const shotCards = shotVersion ? readShotCardPayload(shotVersion) : null;
  if (
    shotVersion &&
    (shotVersion.kind !== "shot_card" ||
      shotVersion.project_id !== binding.projectId ||
      shotVersion.asset_id !== binding.assetId ||
      shotCards?.source_analysis_version_id !== resultId)
  ) {
    throw new Error("保存的分镜与已确认的拆解版本不一致，可重试读取。");
  }
  return {
    version,
    shotVersion,
    shotCards,
    analysis,
    url,
  };
}
