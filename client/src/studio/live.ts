import {
  archiveGenerationTask,
  type BatchDelivery,
  type CurrentUser,
  cancelGenerationBatch,
  cancelOralTask,
  cancelReplicaPipeline,
  capturePromptSession,
  completeVideoUpload,
  createGenerationBatch,
  createGenerationResultPreviewUrl,
  createGenerationTaskPreviewUrl,
  createMaterialUploadIntent,
  createProject,
  createScriptFromAudioTask,
  createScriptVersion,
  createVideoUploadIntent,
  defaultBatchProvider,
  deleteGenerationBatch,
  deleteOralTask,
  deleteProject,
  deleteStudioDraft,
  downloadMaterialAsset,
  fetchReplicaPipeline,
  type GenerationBatch,
  type GenerationBatchInput,
  type GenerationBatchListItem,
  type GenerationRatio,
  getAssetDownloadUrl,
  getCachedCharacterAssetUrl,
  getGenerationBatch,
  getLatestProjectAnalysis,
  getLatestProjectShotCards,
  getLatestScriptFromAudioTask,
  getLatestScriptVersion,
  getOralTask,
  getScriptFromAudioTask,
  getStudioDraft,
  getStudioStats,
  hideReplicaPipeline,
  listCharacterSceneLooksPage,
  listGenerationBatches,
  listMaterials,
  listOralAvatars,
  listOralTasksPage,
  listOralVoices,
  listProjects,
  listReplicaPipelines,
  listSimpleCharacterLibraryPage,
  listStudioSavedScripts,
  listViralVideos,
  type MaterialItem,
  type OralAvatarRecord,
  type OralTaskRecord,
  type OralVoiceRecord,
  type Project,
  putMaterial,
  readAnalysisPayload,
  renameGenerationBatch,
  renameReplicaPipeline,
  resolveMaterials,
  retryOralTaskArchive,
  type SimpleLibraryEntry,
  type StudioDraftCloudRecord,
  type StudioDraftKind,
  type StudioSavedScriptInput,
  saveStudioDraft,
  saveStudioSavedScript,
  uploadReferenceVideo,
  type ViralVideoItem,
} from "../api";
import { resolveManagedMediaUrl } from "../apiBase";
import {
  clearIdempotencyRecord,
  restoreIdempotencyRecord,
  restoreOrCreateIdempotencyRecord,
} from "../useGenerationDrafts";
import { hasRef2vaStructure } from "./referencePrompt";
import { createDraft } from "./state";
import {
  currentBatchResult,
  hasGenerationResultSource,
  mergeReplicaTask,
  mergeTaskPages,
  replicaSubmissionReviewLabel,
  replicaTaskStatus,
  taskBackendId,
  taskNeedsRefresh,
} from "./taskResults";
import type {
  BatchFact,
  PersonAssetLoad,
  ReplicaFact,
  StudioAsset,
  StudioAvatar,
  StudioData,
  StudioDraft,
  StudioPerson,
  StudioScript,
  StudioStats,
  StudioStore,
  StudioTask,
  StudioVideo,
  StudioViralTiming,
  StudioVoice,
  TaskFacts,
  UploadedSource,
} from "./types";
import { readAppliedOptimization } from "./usePromptOptimization";

const projectLimit = 24;
const personLimit = 8;
const projectPreviewLimit = 8;
const sceneLimit = 12;
// 飞影 V2 文档：完整口播音频(create_by_audio)≤100MB；视频分身上限在 PeoplePages 单独定义。
const MAX_ORAL_AUDIO_BYTES = 100 * 1024 * 1024;

type FrozenReplicaRequest = {
  storageKey: string;
  fingerprint: string;
  idempotencyKey: string;
  projectId: string;
  request: GenerationBatchInput;
};

const frozenReplicaRequests = new Map<string, FrozenReplicaRequest>();
const frozenReplicaRequestsByContext = new Map<string, FrozenReplicaRequest>();

function replicaRequestContextKey(projectId: string, fingerprint: string) {
  return `${projectId}:${fingerprint}`;
}

function clearFrozenReplicaRequest(frozen: FrozenReplicaRequest) {
  const saved = restoreIdempotencyRecord(frozen.storageKey);
  if (saved?.key === frozen.idempotencyKey)
    clearIdempotencyRecord(frozen.storageKey, saved);
  if (frozenReplicaRequests.get(frozen.idempotencyKey) === frozen) {
    frozenReplicaRequests.delete(frozen.idempotencyKey);
  }
  const contextKey = replicaRequestContextKey(
    frozen.projectId,
    frozen.fingerprint,
  );
  if (frozenReplicaRequestsByContext.get(contextKey) === frozen) {
    frozenReplicaRequestsByContext.delete(contextKey);
  }
}

function errorText(error: unknown) {
  return error instanceof Error && error.message.trim()
    ? error.message.trim()
    : "未知错误";
}

const materialSourceLabels: Record<MaterialItem["source"], string> = {
  upload: "我的上传",
  project: "项目素材",
  character: "人物库",
  oral: "口播成片",
  generation: "生成结果",
};

function materialDuration(seconds: number | null) {
  if (seconds === null) return undefined;
  const rounded = Math.max(0, Math.round(seconds));
  return `${String(Math.floor(rounded / 60)).padStart(2, "0")}:${String(
    rounded % 60,
  ).padStart(2, "0")}`;
}

export function studioAssetFromMaterial(item: MaterialItem): StudioAsset {
  return {
    id: item.asset_id ?? item.id,
    materialId: item.id,
    assetId: item.asset_id ?? undefined,
    generationTaskId: item.generation_task_id ?? undefined,
    name: item.title,
    kind: item.media_type,
    duration: materialDuration(item.duration_seconds),
    durationSeconds: item.duration_seconds ?? undefined,
    group: item.group,
    personId: item.person_id ?? undefined,
    personName: item.person_name ?? undefined,
    projectId: item.project_id ?? undefined,
    projectTitle: item.project_title ?? undefined,
    createdAt: item.created_at,
    sizeBytes: item.size_bytes ?? undefined,
    tags: item.tags ?? [],
    width: item.width ?? undefined,
    height: item.height ?? undefined,
    aspectRatio: item.aspect_ratio ?? undefined,
    audioPurpose: item.audio_purpose ?? undefined,
    source: materialSourceLabels[item.source],
    saved: item.saved,
    composite: item.composite ?? false,
    previewAssetId: item.preview_asset_id ?? undefined,
    characterViews: item.character_views?.map((view) => ({
      assetId: view.asset_id,
      viewType: view.view_type,
    })),
    delivery: item.delivery,
    allowedUses: item.allowed_uses,
    allowedActions: item.allowed_actions,
  };
}

export type OralAudioPurpose = "oral_audio" | "voice_clone";

export const VOICE_CLONE_EXTENSIONS = [
  "mp3",
  "m4a",
  "wav",
  "wma",
  "wmv",
  "aac",
  "flac",
  "ogg",
  "opus",
  "aiff",
  "aif",
  "amr",
];
export const VOICE_CLONE_ACCEPT = VOICE_CLONE_EXTENSIONS.map(
  (extension) => `.${extension}`,
).join(",");

export function validateOralAudioFile(
  file: File,
  purpose: OralAudioPurpose = "oral_audio",
) {
  const extension = file.name.toLowerCase().split(".").pop();
  const allowed = purpose === "voice_clone" ? VOICE_CLONE_EXTENSIONS : ["mp3"];
  if (!extension || !allowed.includes(extension)) {
    return purpose === "voice_clone"
      ? "请选择 MP3、M4A、WAV、WMA、AAC、FLAC、OGG、OPUS、AIFF/AIF、AMR 音频或带音轨的 WMV 文件。"
      : "完整口播音频仅支持 MP3。";
  }
  if (file.size <= 0) return "上传文件不能为空。";
  // 完整口播音频按飞影文档限 100MB；声音克隆样本的外层校验已限 20MB，这里兜底放宽。
  const sizeLimit =
    purpose === "oral_audio" ? MAX_ORAL_AUDIO_BYTES : 200 * 1024 * 1024;
  if (file.size > sizeLimit) {
    return purpose === "oral_audio"
      ? "完整口播音频不能超过 100 MB。"
      : "上传文件不能超过 200 MB。";
  }
  return undefined;
}

export function readAudioDuration(file: File): Promise<number> {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const audio = document.createElement("audio");
    const cleanup = () => {
      clearTimeout(timer);
      audio.onloadedmetadata = null;
      audio.onerror = null;
      audio.removeAttribute("src");
      URL.revokeObjectURL(url);
    };
    // Some WebViews cannot decode Windows audio containers; callers may defer to server probing.
    const timer = setTimeout(() => {
      cleanup();
      reject(new Error("读取音频时长超时。"));
    }, 10_000);
    audio.preload = "metadata";
    audio.onloadedmetadata = () => {
      const duration = audio.duration;
      cleanup();
      if (Number.isFinite(duration) && duration > 0) resolve(duration);
      else reject(new Error("无法读取音频时长，请重新选择声音文件。"));
    };
    audio.onerror = () => {
      cleanup();
      reject(new Error("无法读取音频时长，请重新选择声音文件。"));
    };
    audio.src = url;
  });
}

/** 探测本机视频时长（秒）：R2V 参考视频上传前用于 ≤15s 拦截，与 readAudioDuration 同构。 */
export function readVideoDuration(file: File): Promise<number> {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const video = document.createElement("video");
    const cleanup = () => {
      video.removeAttribute("src");
      URL.revokeObjectURL(url);
    };
    video.preload = "metadata";
    video.onloadedmetadata = () => {
      const duration = video.duration;
      cleanup();
      if (Number.isFinite(duration) && duration > 0) resolve(duration);
      else reject(new Error("无法读取视频时长，请重新选择 MP4 或 MOV 文件。"));
    };
    video.onerror = () => {
      cleanup();
      reject(new Error("无法读取视频时长，请重新选择 MP4 或 MOV 文件。"));
    };
    video.src = url;
  });
}

/** 参考素材缩略图的本地兜底（REFERENCE-MATERIAL-PREVIEW）：把刚选中的视频文件
 * 在浏览器里抽一帧 JPEG data URL。服务端首帧缩略图（MATERIAL-THUMBS-B）是主
 * 通道；这里保证「上传后立刻可见」，并覆盖服务端抽帧失败/历史素材的情况。
 * 纯本地、无网络、失败只返回 undefined，绝不影响上传结果。 */
export function readVideoFirstFrame(
  file: File,
  maxWidth = 480,
): Promise<string | undefined> {
  return new Promise((resolve) => {
    const url = URL.createObjectURL(file);
    const video = document.createElement("video");
    let settled = false;
    const finish = (value?: string) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      video.onloadeddata = null;
      video.onerror = null;
      video.removeAttribute("src");
      URL.revokeObjectURL(url);
      resolve(value);
    };
    const timer = setTimeout(() => finish(), 5_000);
    video.preload = "auto";
    video.muted = true;
    video.playsInline = true;
    video.onloadeddata = () => {
      try {
        const sourceWidth = video.videoWidth || maxWidth;
        const sourceHeight = video.videoHeight || Math.round(maxWidth * 0.5625);
        const scale = Math.min(1, maxWidth / sourceWidth);
        const canvas = document.createElement("canvas");
        canvas.width = Math.max(1, Math.round(sourceWidth * scale));
        canvas.height = Math.max(1, Math.round(sourceHeight * scale));
        const context = canvas.getContext("2d");
        if (!context) return finish();
        context.drawImage(video, 0, 0, canvas.width, canvas.height);
        finish(canvas.toDataURL("image/jpeg", 0.72));
      } catch {
        finish();
      }
    };
    video.onerror = () => finish();
    video.src = url;
  });
}

function draftAssetIds(draft: StudioDraft): string[] {
  return [
    draft.sourceAssetId,
    draft.originalImageId,
    draft.imageId,
    draft.firstFrameId,
    draft.tailFrameId,
    draft.audioId,
    ...draft.referenceIds,
  ].filter((id): id is string => Boolean(id));
}

// 各入口共享签发结果的顺序与失败降级，生成任务预览仅用于恢复创作草稿。
export async function previewStudioAssets(
  assets: StudioAsset[],
  source: "draft" | "publishing" | "picker",
) {
  const previews = await Promise.allSettled(
    assets.map(async (asset) => {
      if (source === "publishing" && !asset.allowedActions?.includes("preview"))
        return;
      if (asset.assetId) return (await getAssetDownloadUrl(asset.assetId)).url;
      if (source === "draft" && asset.generationTaskId)
        return createGenerationTaskPreviewUrl(asset.generationTaskId);
    }),
  );
  return {
    assets: assets.map((asset, index) => ({
      ...asset,
      url:
        previews[index].status === "fulfilled"
          ? previews[index].value
          : undefined,
    })),
    previewFailed: previews.some((result) => result.status === "rejected"),
  };
}

function requireCurrentOperation(isCurrent?: () => boolean) {
  if (isCurrent && !isCurrent())
    throw new DOMException("操作已取消", "AbortError");
}

/** 草稿只保存物理资产 ID；恢复时由服务端重新校验归属并补齐元数据。 */
export async function resolveDraftAssets(
  ids: string[],
  source: "draft" | "publishing",
  isCurrent?: () => boolean,
) {
  const materialIds = [...new Set(ids)].map((id) =>
    id.startsWith("asset:") ? id : `asset:${id}`,
  );
  const resolved = materialIds.length
    ? await resolveMaterials(materialIds)
    : { items: [], unavailable_ids: [] };
  requireCurrentOperation(isCurrent);
  const previews = await previewStudioAssets(
    resolved.items.map(studioAssetFromMaterial),
    source,
  );
  return { ...resolved, ...previews };
}

export async function loadDraftMaterials(draft: StudioDraft) {
  const { assets, unavailable_ids } = await resolveDraftAssets(
    draftAssetIds(draft),
    "draft",
  );
  return {
    assets,
    unavailableIds: unavailable_ids.map((id) =>
      id.startsWith("asset:") ? id.slice("asset:".length) : id,
    ),
  };
}

export async function loadTaskPreview(
  task: StudioTask,
): Promise<StudioAsset | undefined> {
  // 历史口播成片按资产取签名地址，新任务的直链只在详情页主动领取。
  if (task.backendKind === "oral_task" && task.resultId) {
    const url = (await getAssetDownloadUrl(task.resultId)).url;
    return {
      id: task.resultId,
      name: `${task.title} · 成片`,
      kind: "video",
      url,
      group: "任务结果",
      source: "任务中心",
      saved: true,
    };
  }
  if (task.backendKind === "oral_task") return undefined;
  if (!task.batchId) return undefined;

  const batch = await getGenerationBatch(task.batchId);
  const result = currentBatchResult(batch.tasks);
  if (!result) return undefined;

  let assetId = result.result_asset_id;
  if (result.prompt_snapshot?.output_duration_seconds === 30) {
    // 历史已保存成片也要过时长校验，并把新资产编号传给后续下载、发布。
    const verified = await archiveGenerationTask(result.id);
    if (!verified.result_asset_id) {
      throw new Error(
        "30 秒成片交付校验尚未完成，请重试；不会重新生成或扣费。",
      );
    }
    assetId = verified.result_asset_id;
  }
  const direct = !assetId && result.direct_result_available;
  const url = direct
    ? await createGenerationTaskPreviewUrl(result.id)
    : await createGenerationResultPreviewUrl(assetId as string);
  return {
    id: direct ? `direct-task-${result.id}` : (assetId as string),
    ...(direct
      ? { generationTaskId: result.id, delivery: "direct" as const }
      : {}),
    name: `${task.title} · 首个可用结果`,
    kind: "video",
    url,
    group: "任务结果",
    source: "任务中心",
    saved: !direct,
  };
}

export async function loadProjectDraft(
  project: Project,
): Promise<{ draft: StudioDraft; errors: string[] }> {
  const draft = createDraft();
  draft.projectId = project.id;
  draft.sourceId =
    project.reference_asset_id ?? project.script_source_asset_id ?? undefined;
  draft.script.title = project.name;

  const [analysisResult, scriptResult, shotResult] = await Promise.allSettled([
    project.analysis_status === "READY"
      ? getLatestProjectAnalysis(project.id)
      : Promise.resolve(undefined),
    getLatestScriptVersion(project.id),
    project.analysis_status === "READY"
      ? getLatestProjectShotCards(project.id)
      : Promise.resolve(null),
  ]);
  const errors: string[] = [];
  let original = "";
  const analysisVersion =
    analysisResult.status === "fulfilled" ? analysisResult.value : undefined;

  if (analysisResult.status === "rejected") {
    errors.push(`读取项目拆解结果失败：${errorText(analysisResult.reason)}`);
  } else if (analysisResult.value) {
    original = readAnalysisPayload(analysisResult.value)?.original_script ?? "";
  }
  if (shotResult.status === "rejected") {
    errors.push(`读取项目分镜原文失败：${errorText(shotResult.reason)}`);
  } else if (
    typeof shotResult.value?.payload?.original_script === "string" &&
    (!analysisVersion ||
      shotResult.value.payload.source_analysis_version_id ===
        analysisVersion.id)
  ) {
    // 人工确认过的分段台词优先于旧分析；空串表示当前分镜没有口播。
    original = shotResult.value.payload.original_script;
  }

  draft.script.original = original;
  draft.script.text = "";
  draft.script.resultKind = "extracted";
  if (scriptResult.status === "rejected") {
    errors.push(`读取项目已保存文案失败：${errorText(scriptResult.reason)}`);
  } else {
    const state = scriptResult.value;
    const fullText = state.version?.payload.full_text;
    if (!state.stale && state.version && typeof fullText === "string") {
      draft.script.id = state.version.id;
      draft.script.text = fullText;
      draft.script.resultKind = "manual";
      draft.script.version = state.version.version_number;
    }
  }
  draft.script.confirmed = false;

  return { draft, errors };
}

async function signedUrl(
  assetId: string,
  loader: (id: string) => Promise<{ url: string }>,
): Promise<string | undefined> {
  return (await loader(assetId)).url || undefined;
}

function projectAsset(project: Project, url?: string): StudioAsset | undefined {
  if (
    !project.reference_asset_id ||
    project.reference_upload_status !== "READY"
  )
    return undefined;
  return {
    id: project.reference_asset_id,
    name: `${project.name} · 来源视频`,
    kind: "video",
    url,
    group: project.name,
    source: "项目上传",
    saved: project.reference_upload_status === "READY",
  };
}

async function loadProjects(): Promise<{
  projects: Project[];
  assets: StudioAsset[];
  errors: string[];
}> {
  const projects = (await listProjects({ limit: projectLimit })).slice(
    0,
    projectLimit,
  );
  const previewProjects = projects
    .filter(
      (project) =>
        project.reference_asset_id &&
        project.reference_upload_status === "READY",
    )
    .slice(0, projectPreviewLimit);
  const previews = await Promise.allSettled(
    previewProjects.map(async (project) => ({
      project,
      url: await signedUrl(
        project.reference_asset_id as string,
        getAssetDownloadUrl,
      ),
    })),
  );
  const previewUrls = new Map<string, string | undefined>();
  const errors: string[] = [];
  previews.forEach((result, index) => {
    const project = previewProjects[index];
    if (!project?.reference_asset_id) return;
    if (result.status === "fulfilled") {
      previewUrls.set(project.reference_asset_id, result.value.url);
    } else {
      errors.push(
        `读取项目预览“${project.name}”失败：${errorText(result.reason)}`,
      );
    }
  });
  const assets = projects
    .map((project) =>
      projectAsset(
        project,
        project.reference_asset_id
          ? previewUrls.get(project.reference_asset_id)
          : undefined,
      ),
    )
    .filter((asset): asset is StudioAsset => Boolean(asset));
  return { projects, assets, errors };
}

function basePerson(
  entry: SimpleLibraryEntry,
  portrait?: string,
  avatars: StudioAvatar[] = [],
  voices: StudioVoice[] = [],
): StudioPerson {
  return {
    id: entry.identity_id,
    name: entry.display_name,
    role: entry.role,
    portrait,
    portraitAssetId:
      entry.views.find((view) => view.view_type === "FRONT_FACE")?.asset_id ??
      entry.views[0]?.asset_id,
    version: entry.version_number ?? 0,
    scope: entry.service_scope,
    audience: entry.target_audience,
    expression: entry.expression_style,
    audience_needs: entry.audience_needs ?? "",
    factual_background: entry.factual_background ?? "",
    sample_script: entry.sample_script ?? "",
    forbidden_claims: entry.forbidden_claims ?? "",

    sheetId: entry.contact_sheet_asset_id ?? undefined,
    sceneLookCount: entry.scene_look_count,
    photoIds: [],
    avatars,
    voices,
  };
}

type OralIdentityAssets = {
  avatars: StudioAvatar[];
  voices: StudioVoice[];
  assets: StudioAsset[];
  errors: string[];
};

function oralStatusLabel(
  status: OralAvatarRecord["status"],
  submissionState: OralAvatarRecord["submission_state"],
): string {
  if (submissionState === "SUBMISSION_UNKNOWN") return "提交结果待核对";
  if (status === "READY") return "已就绪";
  if (status === "FAILED") return "制作失败";
  return "制作中";
}

async function loadOralIdentityAssets(
  identityId: string,
): Promise<OralIdentityAssets> {
  const [avatarResult, voiceResult] = await Promise.allSettled([
    listOralAvatars(identityId),
    listOralVoices(identityId),
  ]);
  const errors: string[] = [];
  const avatarRows =
    avatarResult.status === "fulfilled" ? avatarResult.value : [];
  const voiceRows = voiceResult.status === "fulfilled" ? voiceResult.value : [];
  if (avatarResult.status === "rejected") {
    errors.push(`读取口播分身失败：${errorText(avatarResult.reason)}`);
  }
  if (voiceResult.status === "rejected") {
    errors.push(`读取声音档案失败：${errorText(voiceResult.reason)}`);
  }

  const sourceAssets = new Map<
    string,
    { name: string; kind: "image" | "video" | "audio"; source: string }
  >();
  for (const avatar of avatarRows) {
    sourceAssets.set(avatar.source_asset_id, {
      name: `${avatar.title} · 制作素材`,
      kind: avatar.source_kind === "IMAGE" ? "image" : "video",
      source: "口播分身",
    });
  }
  for (const voice of voiceRows) {
    sourceAssets.set(voice.source_asset_id, {
      name: `${voice.title} · 声音样本`,
      kind: "audio",
      source: "声音档案",
    });
    if (voice.demo_asset_id) {
      sourceAssets.set(voice.demo_asset_id, {
        name: `${voice.title} · 试听`,
        kind: "audio",
        source: "声音档案",
      });
    }
  }
  const sourceEntries = [...sourceAssets.entries()];
  const previews = await Promise.allSettled(
    sourceEntries.map(([assetId]) => signedUrl(assetId, getAssetDownloadUrl)),
  );
  const previewUrls = new Map<string, string>();
  sourceEntries.forEach(([assetId, descriptor], index) => {
    const preview = previews[index];
    if (preview?.status === "fulfilled" && preview.value) {
      previewUrls.set(assetId, preview.value);
    } else if (preview?.status === "rejected") {
      errors.push(`读取“${descriptor.name}”失败：${errorText(preview.reason)}`);
    }
  });

  return {
    avatars: avatarRows.map((avatar) => ({
      id: avatar.id,
      name: avatar.title,
      imageId: avatar.source_asset_id,
      ready: avatar.status === "READY",
      status: avatar.status,
      submissionState: avatar.submission_state,
      error: avatar.error_message ?? undefined,
      origin: avatar.source_kind === "IMAGE" ? "照片制作" : "视频制作",
      duration: oralStatusLabel(avatar.status, avatar.submission_state),
    })),
    voices: voiceRows.map((voice) =>
      studioVoice(
        voice,
        voice.demo_asset_id ? previewUrls.get(voice.demo_asset_id) : undefined,
      ),
    ),
    assets: sourceEntries.map(([id, descriptor]) => ({
      id,
      name: descriptor.name,
      kind: descriptor.kind,
      url: previewUrls.get(id),
      group: descriptor.source,
      personId: identityId,
      source: descriptor.source,
      saved: true,
    })),
    errors,
  };
}

function studioVoice(voice: OralVoiceRecord, url?: string): StudioVoice {
  return {
    id: voice.id,
    name: voice.title,
    confirmed:
      voice.status === "READY" && Boolean(voice.confirmed) && Boolean(url),
    status: voice.status,
    submissionState: voice.submission_state,
    error: voice.error_message ?? undefined,
    url,
    demoAssetId: voice.demo_asset_id ?? undefined,
    language: voice.language,
    speechRate: voice.speech_rate,
    volume: voice.volume,
    pitch: voice.pitch,
  };
}

export async function loadStudioVoice(
  voice: OralVoiceRecord,
): Promise<StudioVoice> {
  const url = voice.demo_asset_id
    ? await signedUrl(voice.demo_asset_id, getAssetDownloadUrl)
    : undefined;
  return studioVoice(voice, url);
}

async function loadPeople(): Promise<{
  people: StudioPerson[];
  assets: StudioAsset[];
  errors: string[];
  nextCursor: string | null;
  total: number;
}> {
  const page = await listSimpleCharacterLibraryPage({ limit: personLimit });
  return loadPeopleEntries(page.items, page.next_cursor, page.total);
}

type SettledEntryData = [
  PromiseSettledResult<string | undefined>,
  PromiseSettledResult<string | undefined>,
  PromiseSettledResult<OralIdentityAssets>,
];

export async function loadPeopleEntries(
  entries: SimpleLibraryEntry[],
  nextCursor: string | null,
  total: number,
) {
  const errors: string[] = [];
  const people: StudioPerson[] = [];
  const assets: StudioAsset[] = [];

  // 各人物的签名地址与口播资产互不依赖：先全部并发取回，再按原顺序组装。早先逐个
  // await，首屏耗时随人数线性增长（FIX-16）；组装仍按列表顺序，错误顺序也不变。
  const fetched = await Promise.all(
    entries.map((entry): Promise<SettledEntryData> => {
      const face =
        entry.views.find((view) => view.view_type === "FRONT_FACE") ??
        entry.views[0];
      return Promise.allSettled([
        face
          ? signedUrl(face.asset_id, getCachedCharacterAssetUrl)
          : Promise.resolve(undefined),
        entry.contact_sheet_asset_id
          ? signedUrl(entry.contact_sheet_asset_id, getCachedCharacterAssetUrl)
          : Promise.resolve(undefined),
        loadOralIdentityAssets(entry.identity_id),
      ]);
    }),
  );
  for (const [index, entry] of entries.entries()) {
    const requests = fetched[index];
    if (!requests) continue;
    const portrait =
      requests[0].status === "fulfilled" ? requests[0].value : undefined;
    const sheetUrl =
      requests[1].status === "fulfilled" ? requests[1].value : undefined;
    if (requests[0].status === "rejected") {
      errors.push(
        `读取人物头像“${entry.display_name}”失败：${errorText(requests[0].reason)}`,
      );
    }
    if (requests[1].status === "rejected") {
      errors.push(
        `读取人物五视图“${entry.display_name}”失败：${errorText(requests[1].reason)}`,
      );
    }
    const oral =
      requests[2].status === "fulfilled"
        ? requests[2].value
        : { avatars: [], voices: [], assets: [], errors: [] };
    if (requests[2].status === "rejected") {
      errors.push(
        `读取人物口播资产“${entry.display_name}”失败：${errorText(requests[2].reason)}`,
      );
    }
    errors.push(...oral.errors);
    people.push(basePerson(entry, portrait, oral.avatars, oral.voices));
    assets.push(...oral.assets);
    if (entry.contact_sheet_asset_id) {
      assets.push({
        id: entry.contact_sheet_asset_id,
        name: `${entry.display_name} · 基础五视图`,
        kind: "image",
        url: sheetUrl,
        group: "基础五视图",
        personId: entry.identity_id,
        composite: true,
        source: "人物库",
        saved: entry.status === "PUBLISHED",
      });
    }
  }
  return { people, assets, errors, nextCursor, total };
}

export async function loadMorePeople(cursor: string) {
  const page = await listSimpleCharacterLibraryPage({
    limit: personLimit,
    cursor,
  });
  return loadPeopleEntries(page.items, page.next_cursor, page.total);
}

type BatchStatusView = Pick<GenerationBatchListItem, "status" | "progress"> & {
  needs_attention_count?: number;
};

/** 已可交付的成片条数：服务端只把「已归档 / 直链可用」的成功任务计入 succeeded。 */
function batchDeliverableCount(
  batch: Pick<GenerationBatchListItem, "progress">,
) {
  return batch.progress.counts.succeeded ?? 0;
}

/** 批次状态 → 任务中心展示态。
 *
 * 列表与详情共用服务端 progress 计数（needs_attention 已排除被付费重生成替代的
 * 子任务、也不含普通失败），保证同一批次在两处显示一致。
 * - 提交结果不确定 / 付费成片未能入库：积分冻结待核对，显示「待核对」而不是
 *   「失败」，避免用户误以为失败而重复提交、再次预扣。
 * - 部分子任务成功、其余失败：显示「部分完成」，成功的成片照常可看。 */
export function studioTaskStatus(batch: BatchStatusView): StudioTask["status"] {
  const status = batch.status.toUpperCase();
  if (status === "CANCELLED") return "cancelled";
  if (
    status === "SUBMISSION_UNCERTAIN" ||
    status === "NEEDS_ATTENTION" ||
    (batch.progress.counts.needs_attention ??
      batch.needs_attention_count ??
      0) > 0
  )
    return "uncertain";
  if (status === "SUCCEEDED") return "completed";
  if (status === "COMPLETED_WITH_FAILURES")
    return batchDeliverableCount(batch) > 0 ? "partial" : "failed";
  if (status === "FAILED") return "failed";
  if (status === "PENDING" || status === "QUEUED") return "queued";
  return "running";
}

/** 批次创作通道 → 任务中心类型页签文案（I13 类型保真）。
 * 服务端 058 起在 generation_batches.creation_kind 记录创建通道；
 * 未知通道回退到"视频生成"保持旧数据可见。 */
export const CREATION_KIND_LABELS: Record<string, StudioTask["type"]> = {
  replica: "视频复刻",
  independent: "视频生成",
  replacement: "人物置换",
};

/** 服务端批次的积分去向 → 任务上的精简形状；旧服务端没有该字段时保持 undefined。 */
function taskCredits(
  credits: { charged_credits: number; refunded_credits: number } | undefined,
): StudioTask["credits"] {
  return credits
    ? { charged: credits.charged_credits, refunded: credits.refunded_credits }
    : undefined;
}

function batchDelivery(batch: NonNullable<BatchFact["delivery"]>) {
  return {
    batchId: batch.id,
    quantity: batch.quantity,
    deliverableCount: batchDeliverableCount(batch),
    credits: taskCredits(batch.credits),
    resultId: currentBatchResult(batch.tasks)?.result_asset_id ?? undefined,
  };
}

export function studioTask(batch: BatchFact): StudioTask {
  const item = "created_at" in batch ? batch : undefined;
  const pipelineId = item?.replica_pipeline_id || undefined;
  return {
    id: pipelineId || batch.id,
    backendKind: pipelineId ? "replica_pipeline" : "generation_batch",
    backendId: pipelineId || batch.id,
    backendStatus: batch.status,
    ...batchDelivery(batch.delivery ?? batch),
    projectId: batch.project_id,
    title: batch.display_name?.trim() || batch.project_name || batch.id,
    type: CREATION_KIND_LABELS[batch.creation_kind] ?? "视频生成",
    status: studioTaskStatus(batch),
    ...(item && { createdByUserId: item.created_by_user_id }),
    progress: batch.progress.progress_percent,
    submitted: item
      ? item.created_at
      : (batch.tasks.find((task) => task.submitted_at)?.submitted_at ?? "—"),
  };
}

const REPLICA_SOURCE_LABELS: Record<string, string> = {
  douyin: "抖音",
  wechat_channels: "视频号",
  xiaohongshu: "小红书",
  upload: "本地上传",
};

function replicaTask(pipeline: ReplicaFact): StudioTask {
  const reviewLabel = replicaSubmissionReviewLabel(pipeline);
  const progress = pipeline.progress ?? {
    step: 0,
    total: 5,
    label: "读取任务状态",
  };
  const source = pipeline.stageDetail?.sourceAssetId;
  return {
    id: pipeline.id,
    backendKind: "replica_pipeline",
    backendId: pipeline.id,
    backendStatus: pipeline.status,
    ...(pipeline.syncUnavailable && { syncUnavailable: true }),
    batchId: pipeline.batchId,
    canRegenerate: pipeline.canRegenerate,
    quantity: pipeline.quantity,
    deliverableCount: pipeline.deliverableCount,
    projectId: pipeline.projectId,
    title: pipeline.title || pipeline.sourceTitle || "复刻视频",
    type: "视频复刻",
    status:
      reviewLabel || pipeline.awaitingAction
        ? "uncertain"
        : replicaTaskStatus(pipeline.status),
    submissionUncertain: Boolean(reviewLabel),
    shortRef: pipeline.shortRef,
    awaitingAction: pipeline.awaitingAction,
    storyboardIssues: pipeline.storyboardIssues,
    progress: undefined,
    progressLabel: reviewLabel ?? progress.label,
    progressStep: progress.step,
    progressTotal: progress.total,
    submitted: pipeline.createdAt,
    updatedAt: pipeline.updatedAt || pipeline.createdAt,
    sourceLabel: REPLICA_SOURCE_LABELS[pipeline.platform] ?? pipeline.platform,
    durationSeconds: pipeline.durationSeconds,
    poster: pipeline.coverUrl,
    failure: pipeline.failure,
    feeSummary: pipeline.feeSummary,
    sourceAssetId:
      typeof source === "string" && source
        ? source
        : pipeline.platform === "upload"
          ? (pipeline.videoId ?? undefined)
          : undefined,
    sourceFrameAssetId:
      pipeline.projectId === null ? undefined : pipeline.sourceFrameAssetId,
    firstFrame: pipeline.firstFrame
      ? {
          ...pipeline.firstFrame,
          candidateAssetIds: pipeline.firstFrame.candidates?.map(
            (candidate) => candidate.assetId,
          ),
        }
      : undefined,
  };
}

/** 任务中心"取消任务"：仅服务端判定为仍可取消（全部任务未认领）的
 * 排队批次会成功，其余状态返回明确错误由调用方提示。 */
export async function cancelStudioTask(
  task: StudioTask,
): Promise<{ billingStatus?: string }> {
  if (task.backendKind === "oral_task") {
    if (task.backendStatus !== "QUEUED") {
      throw new Error("只有仍在排队的口播任务可以取消。");
    }
    const result = await cancelOralTask(taskBackendId(task));
    return { billingStatus: result.billing_status ?? undefined };
  }
  if (task.backendKind === "replica_pipeline") {
    const result = await cancelReplicaPipeline(taskBackendId(task));
    return { billingStatus: result.status };
  }
  await cancelGenerationBatch(taskBackendId(task));
  return {};
}

export async function renameStudioGenerationTask(
  task: StudioTask,
  displayName: string,
): Promise<StudioTask> {
  const name = displayName.trim();
  if (!name) throw new Error("视频名称不能为空。");
  if (task.backendKind === "replica_pipeline") {
    const updated = await renameReplicaPipeline(taskBackendId(task), name);
    return { ...task, title: updated.title };
  }
  if (task.backendKind !== "generation_batch") {
    throw new Error("当前任务类型不支持重命名。");
  }
  return studioTask(await renameGenerationBatch(taskBackendId(task), name));
}

/** 任务中心「删除」：仅把任务从本账号列表隐藏（普通批次写
 * ``customer_batch_visibility``、口播任务写 ``customer_oral_task_visibility``、
 * 已结束的一键复刻写 ``studio_notification_preferences.hidden_replica_pipelines``），
 * 不取消进行中的任务、不删生成结果、不影响已产生的计费记录。 */
export async function removeStudioGenerationTask(
  task: StudioTask,
): Promise<void> {
  if (task.backendKind === "oral_task") {
    await deleteOralTask(taskBackendId(task));
    return;
  }
  if (task.backendKind === "replica_pipeline") {
    await hideReplicaPipeline(taskBackendId(task));
    return;
  }
  if (task.backendKind !== "generation_batch") {
    throw new Error("当前任务类型不支持从列表移除。");
  }
  await deleteGenerationBatch(taskBackendId(task));
}

async function loadGenerationTasks() {
  // The authenticated server scope includes delegated project tasks; filtering
  // by creator here would silently hide work the current customer can access.
  const [batchResult, replicaResult] = await Promise.allSettled([
    loadMoreGenerationTasks(),
    loadMoreReplicaTasks(),
  ]);
  if (batchResult.status === "rejected" && replicaResult.status === "rejected")
    throw batchResult.reason;
  const empty = { items: [], nextCursor: null, total: 0 };
  const page = batchResult.status === "fulfilled" ? batchResult.value : empty;
  const replicaPage =
    replicaResult.status === "fulfilled" ? replicaResult.value : empty;
  const errors: string[] = [];
  if (batchResult.status === "rejected")
    errors.push(`读取任务失败：${errorText(batchResult.reason)}`);
  if (replicaResult.status === "rejected")
    errors.push(`读取复刻任务失败：${errorText(replicaResult.reason)}`);
  return {
    batches:
      batchResult.status === "fulfilled"
        ? batchResult.value.batches
        : undefined,
    replicas: replicaPage.items,
    replicaUnavailable: replicaResult.status === "rejected",
    generationTasks: { nextCursor: page.nextCursor, total: page.total },
    replicaTasks: {
      nextCursor: replicaPage.nextCursor,
      total: replicaPage.total,
    },
    errors,
  };
}

/** 首屏按组重试。轮询整轮失败时保留旧数据，单边失败时仍接收另一边的新结果。 */
async function loadTasks(poll = false) {
  const [generationResult, oralResult] = await Promise.allSettled(
    poll
      ? [loadGenerationTasks(), loadMoreOralTasks()]
      : [retryOnce(loadGenerationTasks), retryOnce(loadMoreOralTasks)],
  );
  if (
    poll &&
    generationResult.status === "rejected" &&
    oralResult.status === "rejected"
  ) {
    throw generationResult.reason;
  }
  const generation =
    generationResult.status === "fulfilled"
      ? generationResult.value
      : undefined;
  const oral = oralResult.status === "fulfilled" ? oralResult.value : undefined;
  const errors = generation?.errors ?? [];
  if (generationResult.status === "rejected")
    errors.push(`读取任务失败：${errorText(generationResult.reason)}`);
  if (oralResult.status === "rejected")
    errors.push(`读取口播任务失败：${errorText(oralResult.reason)}`);
  return {
    taskFacts: {
      batches: generation?.batches,
      replicas: generation?.replicas,
      replicaUnavailable: generation?.replicaUnavailable,
      oral: oral?.items,
    } satisfies TaskFacts,
    errors,
    pagination: {
      generationTasks: generation?.generationTasks ?? {
        nextCursor: null,
        total: 0,
      },
      replicaTasks: generation?.replicaTasks ?? { nextCursor: null, total: 0 },
      oralTasks: { loaded: oral?.loaded ?? 0, total: oral?.total ?? 0 },
    },
  };
}

export async function reloadTasks(_currentUser: CurrentUser) {
  return loadTasks(true);
}

/** 每轮最多补刷几条翻页加载出来的进行中任务，避免历史很多时一次打出一串请求。 */
const STALE_TASK_REFRESH_LIMIT = 10;

/** 轮询只取第一页；「加载更多」出来的旧任务若仍在进行中，按 ID 逐条补刷（FIX-07），
 * 否则它们会永远停在旧状态。单条失败静默跳过，下一轮再试。 */
export async function refreshStaleTasks(
  previous: readonly StudioTask[],
  refreshed: readonly StudioTask[],
  replicaUnavailable = false,
) {
  const refreshedIds = new Set(refreshed.map((task) => task.id));
  const requests: Promise<TaskDetail>[] = [];
  for (const task of previous) {
    if (
      !task.backendKind ||
      (replicaUnavailable && task.backendKind === "replica_pipeline") ||
      refreshedIds.has(task.id) ||
      !taskNeedsRefresh(task)
    )
      continue;
    requests.push(loadStudioTaskDetail(task.backendKind, taskBackendId(task)));
    if (requests.length === STALE_TASK_REFRESH_LIMIT) break;
  }
  const results = await Promise.allSettled(requests);
  return results.flatMap((result) =>
    result.status === "fulfilled" ? [result.value] : [],
  );
}

/** Workbench quick upload: create a project, PUT the raw video to cloud
 * storage through the presigned intent, and hand back the source identity so
 * 后续复刻/文案提取都拿这个来源继续，而不是把大视频当解析输入。 */
export async function uploadWorkbenchSourceVideo(
  file: File,
  onProgress: (percent: number) => void,
  signal?: AbortSignal,
  purpose: "replica" | "script" | "replica_prompt" = "replica",
): Promise<UploadedSource> {
  const base = file.name.replace(/\.(mp4|mov|m4a|mp3|wav|aac)$/i, "").trim();
  signal?.throwIfAborted();
  const sessionCurrent = capturePromptSession();
  const project = await createProject((base || file.name).slice(0, 120));
  try {
    signal?.throwIfAborted();
    const intent = await createVideoUploadIntent(project.id, file, purpose);
    signal?.throwIfAborted();
    // 命中去重复用时没有 complete 这一步，自动拆解任务随意图回执带回（FIX-08）。
    let analysisTaskId: string | undefined =
      intent.analysis_task_id ?? undefined;
    let analysisTaskStatus: string | undefined =
      intent.analysis_task_status ?? undefined;
    let assetId = intent.asset_id;
    let durationSeconds: number | undefined;
    if (intent.upload_required !== false) {
      await uploadReferenceVideo(intent, file, onProgress, signal);
      signal?.throwIfAborted();
      const completed = await completeVideoUpload(intent.asset_id);
      signal?.throwIfAborted();
      assetId = completed.asset_id;
      durationSeconds = completed.metadata?.duration_seconds;
      analysisTaskId = completed.analysis_task_id ?? undefined;
      analysisTaskStatus = completed.analysis_task_status ?? undefined;
    } else {
      // 去重素材已完成上传，免费读取元数据即可；重复 complete 会重复处理引用。
      const resolved = await resolveMaterials([`asset:${assetId}`]).catch(
        () => undefined,
      );
      signal?.throwIfAborted();
      durationSeconds =
        resolved?.items.find((item) => item.asset_id === assetId)
          ?.duration_seconds ?? undefined;
    }
    // 桌面端可能只上传抽出的音轨：它只能用于提取文案，服务端也不把它算作
    // 复刻参考视频。本地状态与服务端口径保持一致，否则刷新后项目「来源」凭空消失。
    const audioOnly = /\.(m4a|mp3|wav|aac)$/i.test(file.name);
    const uploadedProject: Project = audioOnly
      ? { ...project, script_source_asset_id: assetId }
      : {
          ...project,
          reference_asset_id: assetId,
          reference_upload_status: "READY",
        };
    // 上传路径不经过 loadProjects，拿不到签名预览地址；缺了它左栏来源视频只能退化成
    // 纯文字占位。取不到地址与 loadProjects 的降级一致，不阻断已经成功的上传。
    const url = await signedUrl(assetId, getAssetDownloadUrl).catch(
      () => undefined,
    );
    signal?.throwIfAborted();
    return {
      projectId: project.id,
      assetId,
      durationSeconds,
      project: uploadedProject,
      asset: audioOnly
        ? {
            id: assetId,
            name: `${project.name} · 来源音轨`,
            kind: "audio",
            url,
            group: project.name,
            source: "项目上传",
            saved: true,
          }
        : projectAsset(uploadedProject, url),
      analysisTaskId,
      analysisTaskStatus,
    };
  } catch (cause: unknown) {
    // 失败上传不留孤儿项目：项目只为这次上传而建，上传没成行就只是项目
    // 列表里的一个空壳。清理是尽力而为，不掩盖原始错误。
    // 离开页面或重选文件也会中止上传；身份未变时仍清理空项目，换账号则停止清理。
    if (sessionCurrent()) await deleteProject(project.id).catch(() => {});
    throw cause;
  }
}

const ORAL_TASK_STATUS: Record<OralTaskRecord["status"], StudioTask["status"]> =
  {
    QUEUED: "queued",
    SUBMITTING: "queued",
    RUNNING: "running",
    ARCHIVING: "running",
    SUBMISSION_UNCERTAIN: "uncertain",
    ARCHIVE_FAILED: "uncertain",
    SUCCEEDED: "completed",
    FAILED: "failed",
    CANCELLED: "cancelled",
  };

function oralTask(row: OralTaskRecord): StudioTask {
  return {
    id: `oral-${row.id}`,
    backendKind: "oral_task",
    backendId: row.id,
    backendStatus: row.status,
    billingStatus: row.billing_status ?? undefined,
    retryAction: row.available_actions?.includes("archive_retry")
      ? "archive-retry"
      : undefined,
    batchId: undefined,
    title: row.title,
    type: "数字人口播",
    status: ORAL_TASK_STATUS[row.status] ?? "running",
    submitted: row.created_at,
    resultId: row.result_asset_id ?? undefined,
    directOralResult:
      row.status === "SUCCEEDED" &&
      !row.result_asset_id &&
      row.available_actions?.includes("direct_result"),
    driverMode: row.mode === "AUDIO" ? "audio" : "text",
    ipId: row.identity_id,
    avatarId: row.avatar_id,
    voiceId: row.voice_id ?? undefined,
    audioId: row.audio_asset_id ?? undefined,
    scriptText: row.script_text ?? undefined,
  };
}

export async function loadMoreGenerationTasks(cursor?: string) {
  const page = await listGenerationBatches(
    cursor ? { limit: 20, cursor } : { limit: 20 },
  );
  const batches = Array.isArray(page.items) ? page.items : [];
  return {
    batches,
    nextCursor: typeof page.next_cursor === "string" ? page.next_cursor : null,
    total: page.total ?? batches.length,
  };
}

function projectReplica(row: ReplicaFact) {
  const task = replicaTask(row);
  const delivery = row.delivery?.id === row.batchId ? row.delivery : undefined;
  if (delivery) return mergeReplicaTask(task, batchDelivery(delivery));
  // 同批详情与复刻失联时，由关联批次提供最新交付计数。
  if (row.detailDelivery || row.syncUnavailable)
    task.deliverableCount = undefined;
  return task;
}

// 轮询、编辑和详情更新都会替换变动的事实对象。只复用同一来源的纯投影，
// 让未变的历史批次随原对象一起回收，避免同 ID 跨账号串行。
const batchTasks = new WeakMap<BatchFact, StudioTask>();

function projectBatch(row: BatchFact): StudioTask {
  const cached = batchTasks.get(row);
  if (cached) return cached;
  const task = studioTask(row);
  if (task.credits) Object.freeze(task.credits);
  batchTasks.set(row, Object.freeze(task));
  return task;
}

/** 只有这里把服务端事实转换成任务中心的展示行。 */
export function selectTasks(
  facts: TaskFacts = {},
  review?: readonly StudioTask[],
) {
  let rows: StudioTask[];
  if (review) {
    rows = review.filter((task) => !facts.hiddenReviewIds?.includes(task.id));
  } else {
    const replicas = (facts.replicas ?? []).map(projectReplica);
    const generation = (facts.batches ?? []).map((row) => {
      const task = projectBatch(row);
      return facts.replicaUnavailable && row.replica_pipeline_id
        ? { ...task, syncUnavailable: true }
        : task;
    });
    const oral = (facts.oral ?? []).map(oralTask);
    const combined = [
      ...replicas,
      ...generation,
      ...(facts.details ?? []).map(projectBatch),
    ];
    rows =
      facts.history && !facts.order
        ? mergeTaskPages([...combined, ...oral], "history")
        : mergeTaskPages(
            combined,
            facts.order ? "poll" : "initial",
            oral,
            facts.order,
          );
  }
  if (!facts.previews) return rows;
  const sources = new Map<string, BatchFact["tasks"]>();
  if (
    Object.values(facts.previews).some((preview) => preview.generationTaskId)
  ) {
    for (const row of facts.batches ?? []) sources.set(row.id, row.tasks);
    for (const row of facts.details ?? []) sources.set(row.id, row.tasks);
  }
  return rows.map((task) => {
    const preview = facts.previews?.[task.id];
    if (
      !preview ||
      preview.batchId !== task.batchId ||
      preview.previous !== task.resultId
    )
      return task;
    const source = task.batchId && sources.get(task.batchId);
    if (
      preview.generationTaskId &&
      source &&
      currentBatchResult(source)?.id !== preview.generationTaskId
    )
      return task;
    return { ...task, resultId: preview.resultId };
  });
}

function appendRows<T extends { id: string }>(first: T[], tail: T[]) {
  const seen = new Set(first.map((item) => item.id));
  return [...first, ...tail.filter((item) => !seen.has(item.id))];
}

// 只索引活动页，留住请求期间改名、隐藏或更新的行。
function reconcilePollRows<T extends { id: string }>(
  start: T[] = [],
  current: T[] = [],
  fresh: T[] = [],
) {
  if (start === current) return fresh;
  const before = new Map(start.map((row) => [row.id, row]));
  const now = new Map(current.map((row) => [row.id, row]));
  return fresh.flatMap((row) => {
    const latest = now.get(row.id);
    if (latest === before.get(row.id)) return [row];
    return latest ? [latest] : [];
  });
}

function refreshReplica(previous: ReplicaFact, next: ReplicaFact): ReplicaFact {
  const sameProject =
    next.projectId === undefined || next.projectId === previous.projectId;
  const sameBatch = next.batchId === previous.batchId;
  const prior = sameProject ? previous.stageDetail : undefined;
  const stageDetail = next.stageDetail;
  return {
    ...next,
    sourceFrameAssetId:
      next.sourceFrameAssetId ??
      (sameProject ? previous.sourceFrameAssetId : undefined),
    stageDetail:
      stageDetail?.sourceAssetId || !prior?.sourceAssetId
        ? stageDetail
        : { ...stageDetail, sourceAssetId: prior.sourceAssetId },
    ...(sameBatch && {
      syncUnavailable: next.syncUnavailable ?? previous.syncUnavailable,
      delivery: next.delivery ?? previous.delivery,
      detailDelivery: next.detailDelivery ?? previous.detailDelivery,
      feeSummary: next.feeSummary ?? previous.feeSummary,
    }),
  };
}

export function findBatch(
  facts: TaskFacts | undefined,
  id: string | undefined,
) {
  return (
    facts?.batches?.find((row) => row.id === id) ??
    facts?.details?.find((row) => row.id === id)
  );
}

function findDetail(facts: TaskFacts, { kind, row }: TaskDetail) {
  if (kind === "generation_batch") return findBatch(facts, row.id);
  const rows = kind === "oral_task" ? facts.oral : facts.replicas;
  return rows?.find((item) => item.id === row.id);
}

export function mergeTaskPoll(
  start: StudioStore | StudioData,
  current: StudioStore,
  page: { taskFacts: TaskFacts; pagination: StudioStore["pagination"] },
  stale: TaskDetail[] = [],
) {
  const before = start.taskFacts ?? {};
  const old = current.taskFacts ?? {};
  const fresh = page.taskFacts;
  // 只比较首屏，避免无变化时遍历和重建全部历史任务。
  const unchanged = <T>(
    rows: T[] | undefined,
    incoming: T[] | undefined,
    merge?: (old: T, row: T) => T,
  ) =>
    !incoming ||
    incoming.every((row, index) => {
      const previous = rows?.[index];
      if (row === previous) return true;
      return (
        previous !== undefined &&
        JSON.stringify(previous) ===
          JSON.stringify(merge ? merge(previous, row) : row)
      );
    });
  if (
    !stale.length &&
    !fresh.replicaUnavailable &&
    !old.replicaUnavailable &&
    (!fresh.batches || old.batches) &&
    unchanged(old.batches, fresh.batches) &&
    unchanged(old.oral, fresh.oral) &&
    unchanged(old.replicas, fresh.replicas, refreshReplica)
  )
    return current;
  // 详情页可以引入首屏之外的批次，删除或改名后同样要拒绝旧轮询。
  const removed = new Set<string>();
  if (before.details !== old.details && before.details?.length) {
    for (const row of before.details) removed.add(row.id);
    for (const row of old.batches ?? []) removed.delete(row.id);
    for (const row of old.details ?? []) removed.delete(row.id);
  }
  const batches = reconcilePollRows(
    before.batches,
    old.batches,
    fresh.batches,
  ).filter((row) => !removed.has(row.id));
  const replicas = reconcilePollRows(
    before.replicas,
    old.replicas,
    fresh.replicas,
  );
  const oral = reconcilePollRows(before.oral, old.oral, fresh.oral);
  const previous = new Map(old.replicas?.map((row) => [row.id, row]));
  const listed = new Set(batches.map((row) => row.id));
  const nextReplicas = appendRows(replicas, old.replicas ?? []).map((row) => {
    const prior = previous.get(row.id);
    const updated = prior && prior !== row ? refreshReplica(prior, row) : row;
    if (updated.batchId && listed.has(updated.batchId) && updated.delivery)
      return {
        ...updated,
        delivery: undefined,
        detailDelivery: true,
        syncUnavailable: fresh.replicaUnavailable || updated.syncUnavailable,
      };
    return fresh.replicaUnavailable
      ? { ...updated, syncUnavailable: true }
      : updated;
  });
  // 复用发起请求时的展示顺序，期间发生增删或翻页时从最新事实重算。
  const prior =
    old.order ??
    (current.taskFacts === start.taskFacts && "tasks" in start
      ? start.tasks
      : selectTasks(old)
    ).map((row) => row.id);
  const known = new Set(prior);
  const added = selectTasks({ batches, replicas, oral }).flatMap((row) =>
    known.has(row.id) ? [] : [row.id],
  );
  const facts: TaskFacts = {
    ...old,
    batches: fresh.batches
      ? appendRows(batches, old.batches ?? [])
      : old.batches,
    replicas: nextReplicas,
    oral: appendRows(oral, old.oral ?? []),
    replicaUnavailable: fresh.replicaUnavailable,
    order: added.length ? [...added, ...prior] : prior,
  };
  if (facts.details && batches.length) {
    facts.details = facts.details.filter((row) => !listed.has(row.id));
  }
  let next: StudioStore = {
    ...current,
    taskFacts: facts,
    pagination:
      fresh.batches && !old.batches
        ? {
            ...current.pagination,
            generationTasks: page.pagination?.generationTasks,
          }
        : current.pagination,
  };
  for (const detail of stale) {
    if (
      before !== old &&
      findDetail(before, detail) !== findDetail(old, detail)
    )
      continue;
    next = updateTaskDetail(next, detail);
  }
  return next;
}

export function mergeTaskHistory(
  data: StudioStore,
  page:
    | { oral: Awaited<ReturnType<typeof loadMoreOralTasks>> }
    | { replica: Awaited<ReturnType<typeof loadMoreReplicaTasks>> },
): StudioStore {
  const facts = data.taskFacts ?? {};

  return {
    ...data,
    taskFacts: {
      ...facts,
      order: undefined,
      history: true,
      ...("oral" in page
        ? { oral: appendRows(facts.oral ?? [], page.oral.items) }
        : {
            replicas: appendRows<ReplicaFact>(
              page.replica.items,
              facts.replicas ?? [],
            ),
          }),
    },
    pagination: {
      ...data.pagination,
      ...("oral" in page
        ? { oralTasks: { loaded: page.oral.loaded, total: page.oral.total } }
        : {
            replicaTasks: {
              nextCursor: page.replica.nextCursor,
              total: page.replica.total,
            },
          }),
    },
  };
}

export function mergeGenerationPage(
  data: StudioStore,
  page: Awaited<ReturnType<typeof loadMoreGenerationTasks>>,
  mode: "append" | "replace" | "refresh",
) {
  const facts = data.taskFacts ?? {};
  const previous = facts.batches ?? [];
  const append = mode === "append";
  const batches = append
    ? appendRows(previous, page.batches)
    : mode === "refresh"
      ? appendRows<BatchFact<GenerationBatchListItem>>(page.batches, previous)
      : page.batches;
  const ids = new Set(batches.map((row) => row.id));
  return {
    ...data,
    taskFacts: {
      ...facts,
      batches,
      replicas: facts.replicas?.map((row) =>
        row.batchId && ids.has(row.batchId) && row.delivery
          ? { ...row, delivery: undefined, detailDelivery: true }
          : row,
      ),
      details: (mode === "replace"
        ? appendRows(previous, facts.details ?? [])
        : facts.details
      )?.filter((row) => !ids.has(row.id)),
      order: append
        ? undefined
        : (facts.order ?? selectTasks(facts).map((task) => task.id)),
      history: append,
    },
    pagination: {
      ...data.pagination,
      generationTasks:
        mode === "refresh" && previous.length >= 20
          ? data.pagination?.generationTasks
          : { nextCursor: page.nextCursor, total: page.total },
    },
  };
}

/** 页面只提交已经确认的操作，列表、深链和复刻关联由这里一起更新。 */
export function applyTaskEdit(
  data: StudioStore,
  task: StudioTask,
  edit: "hide" | "hideReview" | { title: string },
): StudioStore {
  const facts = data.taskFacts ?? {};
  const id = taskBackendId(task);
  if (edit === "hideReview") {
    const hiddenReviewIds = [...(facts.hiddenReviewIds ?? []), task.id];
    return { ...data, taskFacts: { ...facts, hiddenReviewIds } };
  }
  if (task.backendKind === "generation_batch")
    return updateGenerationBatch(
      data,
      id,
      edit === "hide" ? null : { display_name: edit.title },
    );
  if (edit === "hide") {
    const oral = facts.oral?.filter((row) => row.id !== id);
    return { ...data, taskFacts: { ...facts, oral } };
  }
  const rename = <T extends BatchFact>(row: T) =>
    "replica_pipeline_id" in row && row.replica_pipeline_id === task.id
      ? { ...row, display_name: edit.title }
      : row;
  const batches = facts.batches?.map(rename);
  const details = facts.details?.map(rename);
  const replicas = facts.replicas?.map((row) =>
    row.id === task.id ? { ...row, title: edit.title } : row,
  );
  return { ...data, taskFacts: { ...facts, batches, details, replicas } };
}

/** 当前详情只覆盖同批次的运行字段，保留列表专有的项目、创建者和复刻关联。 */
export function updateGenerationBatch(
  data: StudioStore,
  id: string,
  change:
    | GenerationBatch
    | BatchDelivery
    | { display_name: string | null }
    | null,
): StudioStore {
  const facts = data.taskFacts ?? {};
  const detail = change && "progress" in change ? change : undefined;
  let hasBatch = false;
  const update = <T extends BatchFact>(rows: T[] | undefined) => {
    if (!change) return rows?.filter((row) => row.id !== id);
    return rows?.map((row) => {
      if (row.id !== id) return row;
      hasBatch = true;
      if (!("progress" in change))
        return { ...row, display_name: change.display_name };
      if (!("status" in change)) return { ...row, delivery: change };
      return {
        ...row,
        delivery: undefined,
        status: change.status,
        progress: change.progress,
        tasks: change.tasks,
        credits: change.credits ?? row.credits,
        needs_attention_count: change.progress.counts.needs_attention,
        has_results: change.tasks.some(hasGenerationResultSource),
      };
    });
  };
  const batches = update(facts.batches);
  const details = update(facts.details);
  return {
    ...data,
    taskFacts: {
      ...facts,
      batches,
      details,
      replicas: detail
        ? facts.replicas?.map((row) =>
            row.batchId === id
              ? {
                  ...row,
                  delivery: hasBatch ? undefined : detail,
                  detailDelivery: true,
                }
              : row,
          )
        : facts.replicas,
    },
  };
}

export function updateTaskDetail(
  data: StudioStore,
  detail: TaskDetail,
  start?: TaskFacts,
): StudioStore {
  const facts = data.taskFacts ?? {};
  const id = detail.row.id;
  const order = facts.order ?? selectTasks(facts).map((row) => row.id);
  const displayId = detail.kind === "oral_task" ? `oral-${id}` : id;
  const nextOrder = order.includes(displayId) ? order : [...order, displayId];
  if (detail.kind === "generation_batch") {
    if (findBatch(facts, id))
      return updateGenerationBatch(data, id, detail.row);
    const next = {
      ...data,
      taskFacts: {
        ...facts,
        order: nextOrder,
        details: [detail.row, ...(facts.details ?? [])],
      },
    };
    return facts.replicas?.some((row) => row.batchId === id)
      ? updateGenerationBatch(next, id, detail.row)
      : next;
  }
  if (detail.kind === "oral_task") {
    const previous = facts.oral?.find((row) => row.id === id);
    const row = previous
      ? { ...detail.row, created_at: previous.created_at }
      : detail.row;
    return {
      ...data,
      taskFacts: {
        ...facts,
        order: nextOrder,
        oral: appendRows([row], facts.oral ?? []),
      },
    };
  }
  const previous = facts.replicas?.find((row) => row.id === id);
  const initial = start?.replicas?.find((row) => row.id === id);
  const row = {
    ...(previous ? refreshReplica(previous, detail.row) : detail.row),
    syncUnavailable: false,
  };
  if (start && previous && previous.title !== initial?.title)
    row.title = previous.title;
  const next = {
    ...data,
    taskFacts: {
      ...facts,
      order: nextOrder,
      replicas: appendRows<ReplicaFact>([row], facts.replicas ?? []),
    },
  };
  const delivery = row.delivery;
  if (delivery && delivery.id === row.batchId)
    return updateGenerationBatch(next, delivery.id, delivery);
  return next;
}

export async function loadMoreReplicaTasks(cursor?: string) {
  const page = await listReplicaPipelines(
    cursor ? { limit: 20, cursor } : { limit: 20 },
  );
  return page;
}

export async function loadMoreOralTasks(offset = 0) {
  const page = await listOralTasksPage({ limit: 20, offset });
  return {
    items: page.items,
    loaded: offset + page.items.length,
    total: page.total ?? offset + page.items.length,
  };
}

export type TaskDetail =
  | { kind: "generation_batch"; row: GenerationBatch }
  | { kind: "oral_task"; row: OralTaskRecord }
  | { kind: "replica_pipeline"; row: ReplicaFact };

export async function loadStudioTaskDetail(
  kind: TaskDetail["kind"],
  id: string,
): Promise<TaskDetail> {
  if (kind === "oral_task") return { kind, row: await getOralTask(id) };
  if (kind === "generation_batch")
    return { kind, row: await getGenerationBatch(id) };
  const row = await fetchReplicaPipeline(id, true);
  if (!row.batchId || row.delivery?.id === row.batchId) return { kind, row };
  return {
    kind,
    row: { ...row, delivery: await getGenerationBatch(row.batchId) },
  };
}

export function detailTask(detail: TaskDetail) {
  if (detail.kind === "oral_task") return oralTask(detail.row);
  if (detail.kind === "generation_batch") return studioTask(detail.row);
  return projectReplica(detail.row);
}

export async function retryStudioTask(task: StudioTask): Promise<void> {
  if (task.backendKind !== "oral_task" || !task.retryAction) {
    throw new Error("当前任务状态不支持重试。");
  }
  const taskId = taskBackendId(task);
  if (task.retryAction === "archive-retry") {
    await retryOralTaskArchive(taskId);
    return;
  }
  throw new Error("当前任务状态不支持重试。");
}

export async function downloadStudioTaskResult(
  task: StudioTask,
): Promise<void> {
  if (task.backendKind !== "oral_task" || !task.resultId) {
    throw new Error("当前任务没有可下载的口播成片。");
  }
  await downloadMaterialAsset(task.resultId, `${task.title}.mp4`);
}

function formatViralDuration(durationMs: number): string {
  const totalSeconds = Math.max(0, Math.round(durationMs / 1000));
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
}

export function studioVideoFromViral(item: ViralVideoItem): StudioVideo {
  return {
    id: `${item.platform}-${item.videoId}`,
    title: item.title,
    author: item.author,
    platform: (
      {
        douyin: "抖音",
        wechat_channels: "视频号",
        xiaohongshu: "小红书",
      } as const
    )[item.platform],
    category: item.category,
    // 转存后的封面是站内相对路径，桌面端页面 origin 不是 API origin。
    poster: item.coverUrl ? resolveManagedMediaUrl(item.coverUrl) : "",
    duration: formatViralDuration(item.durationMs),
    durationMs: item.durationMs,
    likes: item.likes,
    collections: item.collects,
    shares: item.shares,
    description: item.sourceDescription ?? "",
    platformKey: item.platform,
    nativeId: item.videoId,
    authorAvatar: item.authorAvatar,
    verified: item.verified,
    comments: item.comments,
    statisticsUpdatedAt: item.statisticsUpdatedAt,
    statisticsCheckedAt: item.statisticsCheckedAt,
    statisticsStatus: item.statisticsStatus,
    statisticsSource: item.statisticsSource,
    publishedAt: item.publishedAt,
    publishedDisplay: item.publishedDisplay,
    likeDisplay: item.likeDisplay,
    tags: item.tags,
    homepageFeatured: Boolean(item.homepageFeatured),
    homepageRank: item.homepageRank ?? null,
    homepageStartsAt: item.homepageStartsAt ?? null,
    homepageEndsAt: item.homepageEndsAt ?? null,
    pushedAt: item.pushedAt ?? null,
    availability: item.availability,
    isFavorite: item.isFavorite,
    hasPlayableAudio: item.hasPlayableAudio,
    detailCharged: item.detailCharged === true,
    playUrl: item.playUrl,
  };
}

/** 首页推荐只读取管理员已推送的精选内容；某个平台失败不阻塞其余工作区。 */
export async function loadViralVideos(): Promise<{
  videos: StudioVideo[];
  errors: string[];
  timing?: StudioViralTiming[];
}> {
  const platforms = ["douyin", "wechat_channels", "xiaohongshu"] as const;
  const results = await Promise.allSettled(
    platforms.map(async (platformKey) => {
      const result = await listViralVideos(platformKey, "hot", {
        featuredOnly: true,
      });
      // 独立记录每个平台的响应时刻，后续等待其他平台不能重置其服务端时钟。
      return { ...result, receivedAt: Date.now() };
    }),
  );
  const labels = ["抖音", "视频号", "小红书"];
  const videos: StudioVideo[] = [];
  const errors: string[] = [];
  const timing: StudioViralTiming[] = [];
  results.forEach((result, index) => {
    if (result.status === "fulfilled") {
      videos.push(...result.value.items.map(studioVideoFromViral));
      timing.push({
        platformKey: platforms[index],
        serverTime: result.value.serverTime ?? null,
        nextChangeAt: result.value.nextChangeAt ?? null,
        receivedAt: result.value.receivedAt,
      });
    } else {
      errors.push(`读取${labels[index]}爆款失败：${errorText(result.reason)}`);
    }
  });
  return { videos, errors, timing };
}

/** MATERIAL-PERF-C（P0-6）：失败切片重试一次（400ms 退避）——启动 allSettled
 * 扇出里任何一片瞬时失败都会把对应数据降级为空数组且无自动重试，用户只能
 * 重进页面。这里给每个切片一次自动补救机会，最终语义仍由 allSettled 兜底。 */
async function retryOnce<T>(factory: () => Promise<T>): Promise<T> {
  try {
    return await factory();
  } catch {
    await new Promise((resolve) => setTimeout(resolve, 400));
    return factory();
  }
}

export async function loadStudioData(
  _currentUser: CurrentUser,
  options: Parameters<typeof loadStudioEntities>[0] = {},
): Promise<StudioStore> {
  const [taskData, entities] = await Promise.all([
    loadTasks(),
    loadStudioEntities(options),
  ]);
  return {
    ...entities,
    taskFacts: taskData.taskFacts,
    errors: [...entities.errors, ...taskData.errors],
    pagination: { ...entities.pagination, ...taskData.pagination },
  };
}

export async function loadStudioEntities(
  options: {
    includeViral?: boolean;
    readHomepage?: typeof loadViralVideos;
  } = {},
): Promise<Omit<StudioStore, "taskFacts">> {
  const results = await Promise.allSettled([
    retryOnce(loadProjects),
    retryOnce(loadPeople),
    retryOnce(getStudioStats),
    options.includeViral === false
      ? Promise.resolve({ videos: [], errors: [] })
      : retryOnce(options.readHomepage ?? loadViralVideos),
    retryOnce(loadVideoMaterialMetadata),
  ]);
  const [
    projectsResult,
    peopleResult,
    statsResult,
    viralResult,
    materialsResult,
  ] = results;
  const errors: string[] = [];
  const projectData =
    projectsResult.status === "fulfilled"
      ? projectsResult.value
      : { projects: [], assets: [], errors: [] };
  const peopleData =
    peopleResult.status === "fulfilled"
      ? peopleResult.value
      : { people: [], assets: [], errors: [], nextCursor: null, total: 0 };
  // 统计加载失败不打断工作区：指标卡回退为 "—"，重试路径会再次拉取。
  const stats = statsResult.status === "fulfilled" ? statsResult.value : null;

  if (projectsResult.status === "rejected") {
    errors.push(`读取项目失败：${errorText(projectsResult.reason)}`);
  }
  errors.push(...projectData.errors);
  if (peopleResult.status === "rejected") {
    errors.push(`读取人物失败：${errorText(peopleResult.reason)}`);
  }
  errors.push(...peopleData.errors);
  if (viralResult.status === "rejected") {
    errors.push(`读取爆款视频失败：${errorText(viralResult.reason)}`);
  } else {
    errors.push(...viralResult.value.errors);
  }
  // 素材库加载失败不打断工作区：视频生成页的选择器退化为仅已加载资产。
  const materials =
    materialsResult.status === "fulfilled" ? materialsResult.value : [];

  return {
    people: peopleData.people,
    assets: [...projectData.assets, ...peopleData.assets],
    materials,
    videos: [],
    homepageVideos:
      viralResult.status === "fulfilled" ? viralResult.value.videos : [],
    projects: projectData.projects,
    errors,
    loading: false,
    stats,
    pagination: {
      people: {
        nextCursor: peopleData.nextCursor,
        total: peopleData.total,
      },
      scenes: {},
    },
  };
}

/** 启动阶段读取图片/视频/音频素材元数据（R2V 参考支持三类混合）；预览地址由实际可见的选择器按页签发。 */
async function loadVideoMaterialMetadata(): Promise<StudioAsset[]> {
  const page = await listMaterials({ pageSize: 60 });
  return page.items.map(studioAssetFromMaterial);
}

// 发布封面必须有预览且离页后应停止后续请求。创作上传只需保留已登记的素材。
export async function uploadStudioMaterial(
  file: File,
  input: {
    group: string;
    audioPurpose?: StudioAsset["audioPurpose"];
    durationSeconds?: number;
  },
  onProgress: (progress: number) => void,
  signal?: AbortSignal,
  coverIsCurrent?: () => boolean,
): Promise<StudioAsset> {
  const intent = await createMaterialUploadIntent(file, {
    title: file.name,
    ...input,
  });
  requireCurrentOperation(coverIsCurrent);
  const material = await putMaterial(intent, file, onProgress, signal);
  const asset = studioAssetFromMaterial(material);
  requireCurrentOperation(coverIsCurrent);
  const id = coverIsCurrent ? asset.id : asset.assetId;
  if (!id) return asset;
  try {
    asset.url = (await getAssetDownloadUrl(id)).url;
  } catch (cause) {
    if (coverIsCurrent) throw cause;
  }
  return asset;
}

/** 静默轮询用的统计刷新：失败返回 null，由调用方保留旧值。 */
export async function reloadStats(): Promise<StudioStats | null> {
  try {
    return await getStudioStats();
  } catch {
    return null;
  }
}

/** 云端草稿恢复结果：草稿 + 我的文案列表。 */
export type CloudDraftRestore = {
  draft: StudioDraft;
  /** 服务端记录的最后更新时间，恢复提示据此判断草稿是否已经太旧。 */
  updatedAt: string;
  /** 服务端 revision：后续保存与放弃都按它围栏（T35），迟到旧写写不回来。 */
  revision: number;
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

/** 把云端 JSON payload 还原为 StudioDraft；结构不完整时返回 null 而不是抛错，
 * 云端草稿必须永远不阻塞工作区进入。 */
function draftFromPayload(payload: unknown): StudioDraft | null {
  if (!isRecord(payload)) return null;
  const script = payload.script;
  const base = createDraft();
  if (!isRecord(script) || typeof script.text !== "string") return null;
  const merged: StudioDraft = {
    ...base,
    ...(payload as Partial<StudioDraft>),
    script: {
      ...base.script,
      ...(script as Partial<StudioScript>),
    },
    promptEdited:
      typeof payload.promptEdited === "boolean"
        ? payload.promptEdited
        : typeof payload.prompt === "string" && payload.prompt.length > 0,
    scriptEdited:
      typeof payload.scriptEdited === "boolean"
        ? payload.scriptEdited
        : [script.title, script.original, script.text].some(
            (value) => typeof value === "string" && value.length > 0,
          ),
  };
  merged.rewriteMethod = payload.rewriteMethod === "custom" ? "custom" : "ip";
  merged.rewriteInstructions =
    typeof payload.rewriteInstructions === "string"
      ? payload.rewriteInstructions
      : "";
  merged.rewriteLength = ["100", "200", "300", "custom"].includes(
    String(payload.rewriteLength),
  )
    ? (payload.rewriteLength as StudioDraft["rewriteLength"])
    : "original";
  if (!["extracted", "rewritten", "manual"].includes(String(script.resultKind)))
    delete merged.script.resultKind;
  merged.rewriteWordCount =
    typeof payload.rewriteWordCount === "number" &&
    Number.isInteger(payload.rewriteWordCount) &&
    payload.rewriteWordCount >= 1 &&
    payload.rewriteWordCount <= 5000
      ? payload.rewriteWordCount
      : undefined;
  merged.driverMode = "text";
  merged.style = "standard";
  // 分仓迁移：升级前参考生视频的六段式正文就存在 prompt 里，分仓后参考页会看起来
  // 被清空。只搬结构明确的六段式——文/图模式的集成描述不含段名，不会被误搬；
  // 搬完 prompt 是空的，promptEdited 也要跟着复位，否则文图页会挡着不肯写新稿。
  // 判据用 payload 有没有 referencePrompt 键：线上老草稿没有这个键，new 客户端
  // 即使留空也会写上（createDraft 的默认值会掩盖「键不存在」这一点）。
  if (
    !Object.hasOwn(payload, "referencePrompt") &&
    typeof merged.prompt === "string" &&
    hasRef2vaStructure(merged.prompt)
  ) {
    merged.referencePrompt = merged.prompt;
    merged.prompt = "";
    merged.promptEdited = false;
  }
  return merged;
}

/** 读取云端工作草稿（copy 工作区）。无草稿（404）返回 undefined，
 * 其余错误抛给调用方决定提示方式。 */
export async function loadCloudDraft(): Promise<CloudDraftRestore | undefined> {
  let record: Awaited<ReturnType<typeof getStudioDraft>>;
  try {
    record = await getStudioDraft("copy");
  } catch (cause: unknown) {
    if (
      cause &&
      typeof cause === "object" &&
      "status" in cause &&
      (cause as { status?: number }).status === 404
    ) {
      return undefined;
    }
    throw cause;
  }
  const draft = draftFromPayload(record.payload);
  if (!draft) return undefined;
  draft.script.confirmed = record.script_confirmed;
  return { draft, updatedAt: record.updated_at, revision: record.revision };
}

/** 放弃云端工作草稿。草稿已不存在（404）也算放弃成功——用户要的是「这次
 * 别再给我恢复」，服务端那行在不在不影响结论；其余错误抛给调用方提示，
 * 否则会出现「点了放弃、下次打开又回来」的静默失败。
 * 返回放弃后的墓碑版本号（T35）：后续保存携带它，服务端才能区分真正的新稿
 * 与放弃前发出的迟到旧写。 */
export async function discardCloudDraft(): Promise<number> {
  try {
    const record = await deleteStudioDraft("copy" satisfies StudioDraftKind);
    return record.revision;
  } catch (cause: unknown) {
    if (
      cause &&
      typeof cause === "object" &&
      "status" in cause &&
      (cause as { status?: number }).status === 404
    ) {
      return 0;
    }
    throw cause;
  }
}

/** 云端草稿自动保存。携带 expectedRevision 做版本围栏（T35）：放弃后的迟到
 * 旧写在服务端必然错位 409，真正的新稿凭墓碑版本号复活。 */
export async function persistCloudDraft(
  draft: StudioDraft,
  expectedRevision?: number,
): Promise<StudioDraftCloudRecord> {
  return saveStudioDraft(
    "copy" satisfies StudioDraftKind,
    draft as unknown as Record<string, unknown>,
    draft.script.confirmed,
    expectedRevision,
  );
}

/** 我的文案列表：云端记录 → StudioScript（confirmed 不持久化，回填后需重新确认终稿）。 */
export function savedScriptFromRecord(record: {
  script_id: string;
  title: string;
  text: string;
  original: string | null;
  version: number;
  ip_id?: string | null;
  source_project_id?: string | null;
  source_kind?: string | null;
  updated_at?: string;
}): StudioScript {
  return {
    resultKind: "manual",
    id: record.script_id,
    title: record.title,
    original: record.original ?? "",
    text: record.text,
    version: record.version,
    confirmed: false,
    ipId: record.ip_id ?? undefined,
    sourceProjectId: record.source_project_id ?? undefined,
    // 与服务端 studio_drafts.py 的 source_kind 契约对齐：
    // Literal["viral", "project", "link", "upload"]，其余值一律丢弃。
    sourceKind:
      record.source_kind === "viral" ||
      record.source_kind === "project" ||
      record.source_kind === "link" ||
      record.source_kind === "upload"
        ? record.source_kind
        : undefined,
    updatedAt: record.updated_at || undefined,
  };
}

/** 智能兜底标题：取正文第一行、压缩空白后截 28 字。标题留空的稿子若一律存成
 * 「未命名文案」，列表里全是无意义的重复行，扫一眼认不出哪篇是哪篇；用首行
 * 当标题，列表展示与保存落库共用同一个口径。 */
export function fallbackCopyTitle(
  text: string | null | undefined,
  fallback = "未命名文案",
): string {
  const firstLine = (text ?? "")
    .split("\n")
    .map((line) => line.trim())
    .find(Boolean);
  if (!firstLine) return fallback;
  const compact = firstLine.replace(/\s+/g, " ");
  return compact.length > 28 ? `${compact.slice(0, 28)}…` : compact;
}

export async function loadSavedScriptList(): Promise<StudioScript[]> {
  const records = await listStudioSavedScripts();
  return records.map(savedScriptFromRecord);
}

export async function persistSavedScript(
  script: StudioScript,
  sourceProjectId: string | undefined = script.sourceProjectId,
  ipId?: string,
): Promise<void> {
  const input: StudioSavedScriptInput = {
    script_id: script.id,
    // 标题留空时按正文首行起一个可辨认的兜底标题，不再存「未命名文案」。
    title: script.title || fallbackCopyTitle(script.text),
    text: script.text,
    original: script.original || null,
    version: script.version,
    ip_id: ipId ?? script.ipId ?? null,
    source_project_id: sourceProjectId ?? null,
    source_kind: script.sourceKind ?? (sourceProjectId ? "project" : null),
  };
  await saveStudioSavedScript(input);
}

export type ProjectScriptPublishResult =
  | "published"
  | "not-applicable"
  | "failed";

/** 终稿显式发布到项目脚本版本（C7 衔接点）。没有镜头卡表示当前稿只完成了
 * 工坊确认，尚未进入复刻分镜阶段；该状态不是发布失败。 */
export async function publishScriptVersion(
  projectId: string,
  text: string,
): Promise<ProjectScriptPublishResult> {
  try {
    const shotCards = await getLatestProjectShotCards(projectId);
    if (!shotCards) return "not-applicable";
    await createScriptVersion(projectId, {
      source: "custom",
      text,
      shot_card_version_id: shotCards.id,
    });
    return "published";
  } catch {
    return "failed";
  }
}

export type { PersonAssetLoad } from "./types";

export async function loadPersonAssets(
  identityId: string,
  offset = 0,
): Promise<PersonAssetLoad> {
  try {
    const page = await listCharacterSceneLooksPage(identityId, {
      limit: sceneLimit,
      offset,
    });
    const scenes = page.items;
    const selected = scenes
      .map((scene) => ({
        scene,
        view:
          scene.views.find((view) => view.view_type === "FRONT_FACE") ??
          scene.views[0],
      }))
      .filter((item) =>
        Boolean(item.view || item.scene.contact_sheet_asset_id),
      );
    const previews = await Promise.allSettled(
      selected.map(({ view }) =>
        view
          ? signedUrl(view.asset_id, getCachedCharacterAssetUrl)
          : Promise.resolve(undefined),
      ),
    );
    const errors: string[] = [];
    const sheets = await Promise.allSettled(
      selected.map(({ scene }) =>
        scene.contact_sheet_asset_id
          ? signedUrl(scene.contact_sheet_asset_id, getCachedCharacterAssetUrl)
          : Promise.resolve(undefined),
      ),
    );
    const assets = selected.map(({ scene, view }, index): StudioAsset => {
      const sheet = sheets[index];
      if (sheet?.status === "rejected")
        errors.push(
          `读取场景合成图“${scene.scene_name}”失败：${errorText(sheet.reason)}`,
        );
      const preview = previews[index];
      let url: string | undefined;
      if (preview?.status === "fulfilled") {
        url = preview.value;
      } else if (preview?.status === "rejected") {
        errors.push(
          `读取场景图片“${scene.scene_name}”失败：${errorText(preview.reason)}`,
        );
      }
      return {
        id: view?.asset_id ?? scene.contact_sheet_asset_id,
        name: scene.scene_name,
        kind: "image",
        url,
        group: "场景形象照",
        personId: identityId,
        composite: false,
        contactSheetId: scene.contact_sheet_asset_id || undefined,
        contactSheetUrl:
          sheets[index]?.status === "fulfilled"
            ? sheets[index].value
            : undefined,
        source: "人物库场景造型",
        allowedUses: view ? ["reference", "first_frame"] : ["reference"],
        saved: Boolean(scene.published_at),
      };
    });
    return {
      assets,
      errors,
      loaded: offset + scenes.length,
      total: page.total,
    };
  } catch (error) {
    throw new Error(`读取人物场景形象照失败：${errorText(error)}`);
  }
}

/** 提取文案管线（script-from-audio）：提交任务 → 每 2 秒轮询 → 终态返回。
 * 成功即返回转写正文——正文随本人任务直出（2026-11-11 共享文案缓存退役），
 * 不再有「爆款任务置空等 claim」的口径。失败抛出带服务端文案的 Error
 * （含 SUBMISSION_UNCERTAIN）。 */
export type ScriptExtractionResult = {
  text: string;
  taskId: string;
  chargedCredits?: number;
  reused?: boolean;
  projectId?: string;
  sourceAssetId?: string;
};

function scriptExtractionResult(
  task: Awaited<ReturnType<typeof getScriptFromAudioTask>>,
  reused = false,
): ScriptExtractionResult {
  return {
    text: task.result?.text ?? "",
    taskId: task.id,
    chargedCredits: task.charged_credits ?? undefined,
    reused,
    projectId: task.project_id,
    sourceAssetId: task.source_asset_id,
  };
}

export async function extractScriptFromUpload(
  projectId: string,
  assetId: string,
  restart = false,
  onAccepted?: (
    task: Awaited<ReturnType<typeof getScriptFromAudioTask>>,
  ) => void,
  onProgress?: (detail: string) => void,
): Promise<ScriptExtractionResult> {
  const submitted = await createScriptFromAudioTask(
    projectId,
    assetId,
    crypto.randomUUID(),
    !restart,
  );
  if (submitted.status === "SUCCEEDED")
    return scriptExtractionResult(submitted, !restart);
  onAccepted?.(submitted);
  return awaitScriptFromAudioTask(submitted.id, undefined, onProgress);
}

/** 轮询既有提取任务直到终态（2s × 150 = 5 分钟上限，长音频异步转写兜底）。 */
export async function awaitScriptFromAudioTask(
  taskId: string,
  initial?: Awaited<ReturnType<typeof getScriptFromAudioTask>>,
  onProgress?: (detail: string) => void,
): Promise<ScriptExtractionResult> {
  const maxAttempts = 150;
  for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
    const task =
      attempt === 0 && initial
        ? initial
        : await new Promise<void>((resolve) =>
            window.setTimeout(resolve, 2000),
          ).then(() => getScriptFromAudioTask(taskId));
    if (task.status === "SUCCEEDED" && task.result) {
      return scriptExtractionResult(task, initial?.status === "SUCCEEDED");
    }
    if (task.status === "FAILED" || task.status === "SUBMISSION_UNCERTAIN") {
      throw new Error(task.error_message || "文案提取失败，请稍后重试。");
    }
    // 任务没有真实进度字段，把排队/转写状态同步到进度横幅，让等待可见。
    onProgress?.(
      task.status === "PENDING" ? "转写任务排队中…" : "正在转写音频为文案…",
    );
  }
  throw new Error("文案仍在后台提取，请返回文案工坊恢复本次任务。");
}

export async function loadLatestScriptFromUpload(
  projectId: string,
  assetId?: string,
  taskId?: string,
) {
  const task = taskId
    ? await getScriptFromAudioTask(taskId)
    : await getLatestScriptFromAudioTask(projectId, assetId);
  return task
    ? {
        id: task.id,
        status: task.status,
        result: task.result,
        errorMessage: task.error_message ?? undefined,
        sourceAssetId: task.source_asset_id ?? undefined,
        chargedCredits: task.charged_credits ?? undefined,
      }
    : null;
}

/** 复刻一键生成：冻结当前可见文本与素材 → 原子建批。 */
export async function runReplicaGeneration(
  projectId: string,
  input: {
    promptText: string;
    currentUserId?: string;
    finalPromptVersionId?: string;
    scriptVersionId?: string;
    originalScriptText: string;
    confirmedScriptText?: string;
    shotCardVersionId: string;
    firstFrameAssetId: string;
    outputDurationSeconds: number;
    resolution: "768P" | "2K";
    ratio: GenerationRatio;
    quantity: number;
    idempotencyKey: string;
    isCurrent?: () => boolean;
  },
): Promise<GenerationBatch> {
  const { idempotencyKey, isCurrent, ...stableInput } = input;
  const fingerprint = JSON.stringify(stableInput);
  const contextKey = replicaRequestContextKey(projectId, fingerprint);
  const storageKey = `replica.submission/${input.currentUserId ?? "legacy"}/${contextKey}`;
  const saved = restoreIdempotencyRecord(storageKey);
  const frozen =
    frozenReplicaRequests.get(idempotencyKey) ??
    frozenReplicaRequestsByContext.get(contextKey) ??
    (saved
      ? {
          storageKey,
          projectId,
          fingerprint,
          idempotencyKey: saved.key,
          request: saved.request,
        }
      : null);
  if (frozen) {
    if (frozen.projectId !== projectId || frozen.fingerprint !== fingerprint) {
      throw new Error("复刻提交参数已变化，请重新确认费用后再试。");
    }
    if (isCurrent && !isCurrent()) {
      throw new Error("复刻页面已变化，本次旧提交已停止。");
    }
    const batch = await createGenerationBatch(projectId, frozen.request);
    clearFrozenReplicaRequest(frozen);
    return batch;
  }
  if (!input.promptText.trim() || Array.from(input.promptText).length > 7000) {
    throw new Error("请输入 1–7000 字的提示词。");
  }
  if (!input.finalPromptVersionId || !input.scriptVersionId) {
    throw new Error("请先确认文案与首帧并合成最终提示词，再核对费用提交。");
  }
  if (isCurrent && !isCurrent()) {
    throw new Error("复刻页面已变化，本次旧提交已停止。");
  }
  const request: GenerationBatchInput = {
    quantity: input.quantity,
    prompt_text: input.promptText,
    prompt_context: {
      source: "manual",
      ...readAppliedOptimization(
        `${input.currentUserId}:${projectId}`,
        input.promptText,
        {
          script_version_id: input.scriptVersionId,
          shot_card_version_id: input.shotCardVersionId,
        },
      ),
      shot_card_version_id: input.shotCardVersionId,
      script_version_id: input.scriptVersionId,
      final_prompt_version_id: input.finalPromptVersionId,
    },
    first_frame_asset_id: input.firstFrameAssetId,
    output_duration_seconds: input.outputDurationSeconds,
    resolution: input.resolution,
    ratio: input.ratio,
    idempotency_key: idempotencyKey,
    provider: defaultBatchProvider(),
    fake_audio_quality: "ok",
  };
  const { idempotency_key: preferredKey, ...requestBody } = request;
  const record = restoreOrCreateIdempotencyRecord(
    storageKey,
    requestBody,
    null,
    preferredKey,
  );
  if (!record) throw new Error("已有提交待恢复，请先核对任务记录。");
  const prepared = {
    storageKey,
    fingerprint,
    idempotencyKey,
    projectId,
    request,
  };
  frozenReplicaRequests.set(idempotencyKey, prepared);
  frozenReplicaRequestsByContext.set(contextKey, prepared);
  const batch = await createGenerationBatch(projectId, request);
  clearFrozenReplicaRequest(prepared);
  return batch;
}
