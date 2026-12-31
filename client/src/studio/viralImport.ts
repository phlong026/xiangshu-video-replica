import {
  createViralImportTask,
  getViralImportTask,
  type ViralImportPurpose,
} from "../api";
import type {
  CopyExtractionOptions,
  CopyExtractionSource,
  ReplicaSource,
  StudioContextValue,
  StudioVideo,
} from "./types";

const inMemoryKeys = new Map<string, string>();

function importStorageKey(accountId: string, actionKey: string) {
  return `studio:viral-import:${accountId}:${actionKey}`;
}

export class ViralImportPollingTimeoutError extends Error {}

export function previousViralImportIdempotencyKey(
  accountId: string,
  actionKey: string,
) {
  const key = importStorageKey(accountId, actionKey);
  try {
    return window.sessionStorage.getItem(key) ?? inMemoryKeys.get(key);
  } catch {
    return inMemoryKeys.get(key);
  }
}

export function viralImportIdempotencyKey(
  accountId: string,
  actionKey: string,
): string {
  const previous = previousViralImportIdempotencyKey(accountId, actionKey);
  if (previous) return previous;
  const storageKey = importStorageKey(accountId, actionKey);
  const key = crypto.randomUUID();
  try {
    window.sessionStorage.setItem(storageKey, key);
  } catch {
    inMemoryKeys.set(storageKey, key);
  }
  return key;
}

export function clearViralImportIdempotencyKey(
  accountId: string,
  actionKey: string,
  expectedKey: string,
) {
  const storageKey = importStorageKey(accountId, actionKey);
  try {
    if (window.sessionStorage.getItem(storageKey) === expectedKey) {
      window.sessionStorage.removeItem(storageKey);
    }
  } catch {
    // The in-memory fallback below still keeps this tab correct.
  }
  if (inMemoryKeys.get(storageKey) === expectedKey) {
    inMemoryKeys.delete(storageKey);
  }
}

/** 前端等待超时只说明服务端导入慢，任务仍在后台跑：保留幂等键，下次点击接回同一任务。 */
export const VIRAL_IMPORT_POLLING_TIMEOUT_MESSAGE =
  "导入仍在后台进行，稍后再点一次会接回同一导入任务，不会重复创建。";

export function shouldClearViralImportIdempotencyKey(error: unknown) {
  // 轮询超时不清键（FIX-09）：早先清键后再点会建出新的导入任务和一个空壳项目，
  // 而原任务稍后完成却再也没有人接收结果。
  if (error instanceof ViralImportPollingTimeoutError) return false;
  if (!error || typeof error !== "object") return false;
  if ("retryable" in error && error.retryable === false) return true;
  if (!("status" in error) || typeof error.status !== "number") return false;
  return error.status >= 400 && error.status < 500;
}

function viralCopySource(
  video: StudioVideo,
  returnTo: "viral" | "workbench",
): CopyExtractionSource {
  return {
    title: video.title.trim() || "未命名视频",
    viral:
      video.platformKey && video.nativeId
        ? {
            platform: video.platformKey,
            label: video.platform,
            videoId: video.nativeId,
            studioId: video.id,
            returnTo,
          }
        : undefined,
  };
}

export type ImportedSource = { projectId: string; sourceAssetId: string };

// 工作台、详情和口播共用一个导入协议。调用方只拥有当前操作和展示状态。
export async function importViralSource(
  video: ReplicaSource,
  purpose: ViralImportPurpose,
  accountId: string,
  isCurrent: () => boolean,
  resolvedKey?: string,
): Promise<ImportedSource | undefined> {
  const { platformKey, nativeId } = video;
  if (!platformKey || !nativeId) throw new Error("该视频缺少可导入的平台标识");
  const action = `${platformKey}:${nativeId}:${purpose}`;
  const key = resolvedKey ?? viralImportIdempotencyKey(accountId, action);
  const clear = () => clearViralImportIdempotencyKey(accountId, action, key);
  try {
    let task = await createViralImportTask(platformKey, nativeId, purpose, key);
    for (let attempt = 0; isCurrent(); attempt++) {
      if (task.status === "FAILED") {
        if (task.retryable === false) clear();
        throw new Error(
          task.errorMessage ||
            task.error ||
            task.message ||
            (resolvedKey !== undefined
              ? "参考素材导入失败"
              : "导入任务执行失败"),
        );
      }
      if (task.status === "SUCCEEDED") {
        const { projectId, sourceAssetId } = task;
        if (!projectId || !sourceAssetId) {
          clear();
          throw new Error("导入任务缺少项目或素材结果");
        }
        if (purpose === "copy" ? !task.canTranscribe : !task.canAnalyze) {
          clear();
          throw new Error(
            purpose === "copy"
              ? "该来源暂不支持提取文案"
              : "该来源暂不支持视频复刻",
          );
        }
        return { projectId, sourceAssetId };
      }
      if (attempt === 120)
        throw new ViralImportPollingTimeoutError(
          VIRAL_IMPORT_POLLING_TIMEOUT_MESSAGE,
        );
      const taskId = task.taskId ?? task.id;
      if (!taskId) throw new Error("导入任务缺少任务 ID");
      await new Promise<void>((resolve) => window.setTimeout(resolve, 1000));
      if (!isCurrent()) return;
      task = await getViralImportTask(taskId);
    }
  } catch (error) {
    if (isCurrent() && shouldClearViralImportIdempotencyKey(error)) clear();
    throw error;
  }
}

// 已有转写结果也从这里交给创作页，不重新导入或刷新项目。口播只取素材，不触发跳转。
export function enterViralCreation(
  studio: StudioContextValue,
  origin: "workbench" | "viral-detail",
  video: StudioVideo,
  purpose: ViralImportPurpose,
  source: ImportedSource,
  options?: CopyExtractionOptions,
) {
  const { projectId, sourceAssetId } = source;
  const patch = { projectId, sourceAssetId, sourceId: sourceAssetId };
  const fromHome = origin === "workbench";
  if (purpose === "replica") {
    studio.patchDraft(patch);
    if (fromHome) studio.refresh();
    studio.navigate("replica", { selectedVideoId: video.id, returnTo: origin });
    return;
  }
  const returnTo =
    fromHome || studio.state.returnTo === "workbench" ? "workbench" : "viral";
  studio.patchDraft(
    { ...patch, copyExtractionSource: viralCopySource(video, returnTo) },
    { persistNow: true },
  );
  if (fromHome && !options?.task) studio.refresh();
  if (options?.task || options?.restart)
    studio.extractScriptFromUpload(
      projectId,
      sourceAssetId,
      undefined,
      options,
    );
  else studio.extractScriptFromUpload(projectId, sourceAssetId);
}
