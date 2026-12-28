import type { GenerationRatio, ShotCard } from "./../api";
import type {
  PersonAssetLoad,
  StudioAsset,
  StudioDraft,
  StudioPage,
  StudioPerson,
  StudioScript,
  StudioState,
  StudioStore,
  StudioTask,
  UploadedSource,
} from "./types";

// 路由、恢复和编辑共用一个快照。同一事件内连续操作也能读到前一步的结果。
export function createStudioWorkspaceState(
  accountId: string,
  initial: StudioState,
) {
  let snapshot = initial;
  const listeners = new Set<() => void>();
  return {
    accountId,
    getSnapshot: () => snapshot,
    readDraft: () => snapshot.draft,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    update(change: (previous: StudioState) => StudioState) {
      const next = change(snapshot);
      if (next !== snapshot) {
        snapshot = next;
        for (const listener of listeners) listener();
      }
      return next;
    },
  };
}

export function hasCopyResult(script: StudioScript): boolean {
  if (script.resultKind === "extracted") return false;
  if (script.resultKind === "rewritten" || script.resultKind === "manual")
    return true;
  return (
    script.confirmed ||
    Boolean(script.text.trim() && script.text.trim() !== script.original.trim())
  );
}

export const pageTitles: Record<StudioPage, string> = {
  workbench: "工作台",
  viral: "爆款视频",
  "viral-detail": "爆款视频详情",
  "account-diagnosis": "账号诊断",
  copy: "文案工坊",
  replica: "视频拆解",
  "long-replica": "长视频拆解",
  replacement: "人物置换",
  video: "视频生成 · 文/图生视频",
  reference: "视频生成 · 参考生视频",
  oral: "数字人口播",
  tasks: "任务中心",
  works: "全部成片",
  "task-detail": "任务详情与结果",
  people: "人物库",
  "person-ip": "人物详情",
  "person-photos": "人物详情",
  "person-avatars": "人物详情",
  "person-voices": "人物详情",
  materials: "素材库",
  publishing: "发布管理",
  settings: "系统设置",
  profile: "用户档案",
};

export function normalizeStudioPage(
  page: StudioPage | "oral-audio" | "analytics",
): StudioPage {
  if (page === "oral-audio") return "oral";
  if (page === "analytics") return "workbench";
  return page;
}

/** 旧草稿可能仍有音频模式；恢复与交接只保留文案驱动，素材引用不受影响。 */
export function normalizeOralDraft(draft: StudioDraft): StudioDraft {
  return draft.driverMode === "text" ? draft : { ...draft, driverMode: "text" };
}

export function routeFromHash(hash: string): StudioPage {
  return studioRouteFromHash(hash).page;
}

const selectableStateKeys = [
  "selectedVideoId",
  "selectedTaskId",
  "selectedTaskKind",
  "selectedTaskBackendId",
  "selectedAssetId",
  "selectedPersonId",
  "returnTo",
  "copyAnchor",
] as const;

function decodeRouteId(value: string) {
  try {
    return decodeURIComponent(value);
  } catch {
    return "";
  }
}

export function studioRouteFromHash(hash: string): Pick<
  StudioState,
  (typeof selectableStateKeys)[number]
> & {
  page: StudioPage;
} {
  const value = hash.replace(/^#/, "");
  const [path, query = ""] = value.split("?", 2);
  const raw = path.replace(/^studio\//, "");
  const aliases: Record<string, StudioPage> = {
    projects: "replica",
    characters: "people",
    wallet: "profile",
    "oral-audio": "oral",
    analytics: "workbench",
  };
  const params = new URLSearchParams(query);
  const result: ReturnType<typeof studioRouteFromHash> = {
    page: Object.hasOwn(aliases, raw)
      ? aliases[raw]
      : Object.hasOwn(pageTitles, raw)
        ? (raw as StudioPage)
        : "workbench",
    selectedVideoId: undefined,
    selectedTaskId: undefined,
    selectedTaskKind: undefined,
    selectedTaskBackendId: undefined,
    selectedAssetId: undefined,
    selectedPersonId: undefined,
    returnTo: undefined,
  };
  const taskMatch = raw.match(
    /^task-detail\/(generation_batch|oral_task|replica_pipeline)\/([^/]+)$/,
  );
  if (taskMatch) {
    const kind = taskMatch[1] as
      | "generation_batch"
      | "oral_task"
      | "replica_pipeline";
    const backendId = decodeRouteId(taskMatch[2] ?? "");
    result.page = "task-detail";
    result.selectedTaskKind = kind;
    result.selectedTaskBackendId = backendId;
    result.selectedTaskId =
      kind === "oral_task" ? `oral-${backendId}` : backendId;
  }
  result.selectedVideoId = params.get("video") ?? undefined;
  result.selectedAssetId = params.get("asset") ?? undefined;
  result.selectedPersonId = params.get("person") ?? undefined;
  const returnTo = params.get("returnTo");
  if (returnTo === "oral-audio" || returnTo === "analytics") {
    result.returnTo = normalizeStudioPage(returnTo);
  } else if (returnTo && Object.hasOwn(pageTitles, returnTo)) {
    result.returnTo = returnTo as StudioPage;
  }
  if (result.page === "copy")
    result.copyAnchor = params.get("copySource") ?? undefined;
  return result;
}

export function studioHashForState(state: StudioState): string {
  const params = new URLSearchParams();
  if (state.selectedVideoId && state.page === "viral-detail")
    params.set("video", state.selectedVideoId);
  if (state.selectedAssetId && state.page === "materials")
    params.set("asset", state.selectedAssetId);
  if (state.selectedPersonId && state.page.startsWith("person-"))
    params.set("person", state.selectedPersonId);
  if (state.returnTo)
    params.set("returnTo", normalizeStudioPage(state.returnTo));
  if (state.page === "copy" && state.copyAnchor)
    params.set("copySource", state.copyAnchor);
  const path =
    state.page === "task-detail" &&
    state.selectedTaskKind &&
    state.selectedTaskBackendId
      ? `task-detail/${state.selectedTaskKind}/${encodeURIComponent(state.selectedTaskBackendId)}`
      : normalizeStudioPage(state.page);
  const query = params.toString();
  return `#studio/${path}${query ? `?${query}` : ""}`;
}

const DEFAULT_DRAFT_DURATION = 8;
const blankDrafts = new WeakSet<StudioDraft>();

function withVideoDurationDefault(
  draft: StudioDraft,
  page: StudioPage,
): StudioDraft {
  // 本机空稿在首次进入独立创作时设置默认值，恢复草稿时以已保存的时长为准。
  return (page === "video" || page === "reference") &&
    blankDrafts.has(draft) &&
    !draft.projectId &&
    !draft.sourceId &&
    draft.duration === DEFAULT_DRAFT_DURATION
    ? { ...draft, duration: 15 }
    : draft;
}

export function navigateStudioState(
  state: StudioState,
  page: StudioPage | "oral-audio",
  patch: Partial<StudioState> = {},
): StudioState {
  const nextPage = normalizeStudioPage(page);
  const keepTaskContext =
    nextPage === "task-detail" || patch.returnTo === "task-detail";
  const keepPersonContext = nextPage.startsWith("person-");
  return {
    ...state,
    viralReplicateIntent: false,
    viralExtractIntent: false,
    // 直达意图是单发的：不在 patch 里就清掉，避免残留旧意图在换页时误触发。
    replicateIntentLink: undefined,
    selectedVideoId: undefined,
    copyAnchor: undefined,
    selectedTaskId: keepTaskContext ? state.selectedTaskId : undefined,
    selectedTaskKind: keepTaskContext ? state.selectedTaskKind : undefined,
    selectedTaskBackendId: keepTaskContext
      ? state.selectedTaskBackendId
      : undefined,
    selectedAssetId: undefined,
    selectedPersonId: keepPersonContext ? state.selectedPersonId : undefined,
    ...patch,
    returnTo: patch.returnTo ? normalizeStudioPage(patch.returnTo) : undefined,
    draft: normalizeOralDraft(
      patch.draft ?? withVideoDurationDefault(state.draft, nextPage),
    ),
    page: nextPage,
  };
}

export function draftCopyAnchor(draft: StudioDraft): string | undefined {
  const source = draft.copyExtractionSource;
  if (!source || !draft.sourceAssetId) return undefined;
  return source.viral
    ? `viral:${source.viral.platform}:${source.viral.videoId}`
    : `file:${draft.sourceAssetId}`;
}

export function blankScript(title = ""): StudioScript {
  return {
    id: `script-${crypto.randomUUID()}`,
    title,
    original: "",
    text: "",
    version: 1,
    confirmed: false,
  };
}

export function createDraft(): StudioDraft {
  const draft: StudioDraft = {
    id: `draft-${crypto.randomUUID()}`,
    videoName: "未命名视频",
    driverMode: "text",
    selectedShotId: "shot-2",
    script: blankScript(),
    scriptEdited: false,
    prompt: "",
    referencePrompt: "",
    promptEdited: false,
    referenceIds: [],
    resolution: "768P",
    ratio: "9:16",
    duration: DEFAULT_DRAFT_DURATION,
    count: 1,
    frameConfirmed: false,
    style: "standard",
    subtitles: false,
    quoteRevision: 0,
  };
  blankDrafts.add(draft);
  return draft;
}

export function createState(
  page: StudioPage | "oral-audio" = "workbench",
): StudioState {
  const normalizedPage = normalizeStudioPage(page);
  return {
    page: normalizedPage,
    draft: withVideoDurationDefault(createDraft(), normalizedPage),
    savedScripts: [],
    favorites: [],
  };
}

export function withImportedProject(
  state: StudioState,
  imported: StudioDraft,
): StudioState {
  if (imported.projectId && imported.projectId === state.draft.projectId) {
    const current = state.draft.script;
    const newer =
      !state.draft.scriptEdited &&
      imported.script.text &&
      (imported.script.id !== current.id ||
        imported.script.version > current.version);
    return {
      ...state,
      draft: {
        ...normalizeOralDraft(state.draft),
        sourceId: imported.sourceId,
        script: newer ? imported.script : current,
      },
    };
  }
  return {
    ...state,
    draft: normalizeOralDraft(imported),
    selectedVideoId: undefined,
    selectedTaskId: undefined,
    selectedTaskKind: undefined,
    selectedTaskBackendId: undefined,
    selectedAssetId: undefined,
    selectedPersonId: undefined,
    returnTo: undefined,
  };
}

export function draftFromTask(task: StudioTask): StudioDraft {
  const fresh = createDraft();
  const snapshot = task.draftSnapshot;
  const ipId = task.ipId ?? snapshot?.ipId;
  const driverMode = task.driverMode ?? snapshot?.driverMode ?? "text";
  return {
    ...fresh,
    ...snapshot,
    id: fresh.id,
    projectId: task.projectId ?? snapshot?.projectId,
    ipId,
    driverMode: "text",
    avatarId: task.avatarId ?? snapshot?.avatarId,
    voiceId:
      driverMode === "audio" ? undefined : (task.voiceId ?? snapshot?.voiceId),
    audioId: task.audioId ?? snapshot?.audioId,
    script: {
      ...(snapshot?.script ?? fresh.script),
      id: fresh.script.id,
      title: task.title,
      text: task.scriptText ?? snapshot?.script.text ?? "",
      ipId,
      version: 1,
      confirmed: false,
    },
    scriptEdited: true,
    quoteRevision: 0,
  };
}

export function oralSelection(
  people: StudioPerson[],
  { ipId, avatarId, voiceId }: Partial<StudioDraft>,
) {
  const person = ipId ? people.find((item) => item.id === ipId) : undefined;
  const avatar = person?.avatars.find(
    (item) => item.id === avatarId && item.ready && item.origin === "视频制作",
  );
  const voice = person?.voices.find(
    (item) => item.id === voiceId && item.confirmed,
  );
  return { person, avatar, voice };
}

export function patchStudioDraft(
  draft: StudioDraft,
  patch: Partial<StudioDraft>,
  people: StudioPerson[] = [],
): StudioDraft {
  const changed = (key: keyof StudioDraft) =>
    Object.hasOwn(patch, key) && patch[key] !== draft[key];
  const source = changed("sourceId");
  const project = source || changed("projectId");
  const person = changed("ipId");
  const first = changed("firstFrameId");
  const text = patch.script && patch.script.text !== draft.script.text;
  const next = {
    ...draft,
    ...patch,
    driverMode: "text" as const,
    id: draft.id,
    quoteRevision: draft.quoteRevision + 1,
  };
  const refs = patch.referenceIds;
  const bindingChanged =
    first ||
    changed("tailFrameId") ||
    (refs &&
      (refs.length !== draft.referenceIds.length ||
        refs.some((id, i) => id !== draft.referenceIds[i])));
  if (
    bindingChanged &&
    (/<(Picture|Video|Audio)\s+\d+>|@\d+/.test(draft.prompt) ||
      /<(Picture|Video|Audio)\s+\d+>|@\d+/.test(draft.referencePrompt ?? ""))
  )
    next.promptBindingsStale = true;
  if (
    (Object.hasOwn(patch, "prompt") ||
      Object.hasOwn(patch, "referencePrompt")) &&
    patch.promptBindingsStale === undefined
  )
    next.promptBindingsStale = false;
  if (
    project ||
    person ||
    changed("rewriteMethod") ||
    changed("rewriteInstructions") ||
    changed("rewriteLength") ||
    changed("rewriteWordCount")
  ) {
    next.pendingRewrite = undefined;
    next.rewriteCandidate = undefined;
  }
  // 来源、项目、人物各自拥有不同的下游结果。交接只接受本次显式带来的值。
  if (source) {
    next.projectId = patch.projectId;
    next.sourceAssetId = patch.sourceAssetId;
    next.sourceDurationSeconds = patch.sourceDurationSeconds;
    next.originalImageId = patch.originalImageId;
    next.tailFrameId = patch.tailFrameId;
    next.audioId = patch.audioId;
    if (!Object.hasOwn(patch, "referenceIds")) next.referenceIds = [];
  }
  if (project) {
    next.analysisTaskId = patch.analysisTaskId;
    next.analysisTaskStatus = patch.analysisTaskStatus;
    next.sourceFrameSelectionVersionId = patch.sourceFrameSelectionVersionId;
    next.sourceFrameTimestampSeconds = patch.sourceFrameTimestampSeconds;
    next.copyExtractionSource = patch.copyExtractionSource;
    next.copyExtractionReceipt = patch.copyExtractionReceipt;
    next.copyExtractionError = patch.copyExtractionError;
    next.replicaSourcePrompt = patch.replicaSourcePrompt;
    next.replicaPromptBasis = patch.replicaPromptBasis;
    next.replicaPreparationPending = patch.replicaPreparationPending;
    next.finalSnapshot = patch.finalSnapshot;
    if (!Object.hasOwn(patch, "prompt")) next.prompt = "";
    if (!Object.hasOwn(patch, "referencePrompt")) next.referencePrompt = "";
    if (!Object.hasOwn(patch, "promptEdited")) next.promptEdited = false;
    if (!Object.hasOwn(patch, "scriptEdited")) next.scriptEdited = false;
    if (!patch.script) next.script = blankScript();
  } else {
    if (
      patch.script &&
      patch.scriptEdited === undefined &&
      (text ||
        patch.script.title !== draft.script.title ||
        patch.script.original !== draft.script.original)
    )
      next.scriptEdited = true;
    if (changed("prompt") && patch.promptEdited === undefined)
      next.promptEdited = true;
  }
  if (person) {
    // 仅显式交接且属于新人物的可用资产可以保留。
    const { avatar, voice } = oralSelection(people, patch);
    next.imageId = patch.imageId;
    next.voiceId = patch.voiceId ? voice?.id : undefined;
    next.avatarId = patch.avatarId ? avatar?.id : undefined;
  }
  if (project || person || first || changed("imageId")) {
    next.firstFrameId = patch.firstFrameId;
    next.firstFrameSelectionVersionId = patch.firstFrameSelectionVersionId;
    if (!Object.hasOwn(patch, "frameConfirmed")) next.frameConfirmed = false;
  }
  if (project || person || text)
    next.script = { ...next.script, confirmed: false };
  if (
    !Object.hasOwn(patch, "replicaPreparationPending") &&
    next.replicaSourcePrompt !== undefined &&
    (changed("replicaSourcePrompt") || text)
  )
    next.replicaPreparationPending = true;
  return next;
}

export function buildOralInput(draft: StudioDraft, people?: StudioPerson[]) {
  if (!draft.script.confirmed || !draft.script.text.trim())
    throw new Error("请先在文案工坊确认终稿");
  if (!draft.ipId || !draft.avatarId)
    throw new Error("请选择人物与可用口播分身");
  if (!draft.voiceId) throw new Error("请选择已确认声音");
  if (people) {
    const { avatar, voice } = oralSelection(people, draft);
    if (!avatar) throw new Error("请选择当前人物已就绪的口播分身");
    if (!voice) throw new Error("请选择当前人物已确认的声音");
  }
  return {
    draftId: draft.id,
    mode: "text" as const,
    ipId: draft.ipId,
    avatarId: draft.avatarId,
    voiceId: draft.voiceId,
    scriptId: draft.script.id,
    scriptVersion: draft.script.version,
    style: "standard",
    subtitles: draft.subtitles,
  };
}

export function sourceDraft(source?: Partial<UploadedSource>) {
  return {
    projectId: source?.projectId,
    sourceId: source?.assetId,
    sourceAssetId: source?.assetId,
    sourceDurationSeconds: source?.durationSeconds,
    firstFrameId: undefined,
    firstFrameSelectionVersionId: undefined,
    analysisTaskId: source?.analysisTaskId,
    analysisTaskStatus: source?.analysisTaskStatus,
  };
}

export function withUploadedSource(
  data: StudioStore,
  { project, asset }: UploadedSource,
): StudioStore {
  return {
    ...data,
    projects: project
      ? [project, ...data.projects.filter((p) => p.id !== project.id)]
      : data.projects,
    assets: asset
      ? [asset, ...data.assets.filter((a) => a.id !== asset.id)]
      : data.assets,
  };
}

export function newEntries<T extends { id: string }>(
  existing: T[],
  incoming: T[],
) {
  const known = new Set(existing.map((item) => item.id));
  return incoming.filter((item) => !known.has(item.id));
}

// 重新解析的素材以服务端为准，不能沿用旧的下载地址。
export function replaceAssets(current: StudioAsset[], incoming: StudioAsset[]) {
  return [...newEntries(incoming, current), ...incoming];
}

export function withPersonScenes(
  current: StudioStore,
  personId: string,
  result: PersonAssetLoad,
  mode: "open" | "refresh" | "more",
): StudioStore {
  const { assets, loaded, total } = result;
  const scene = (asset: StudioAsset) => asset.source === "人物库场景造型";
  const added = mode === "more" ? newEntries(current.assets, assets) : assets;
  const photos =
    mode === "open" ? assets.filter((asset) => !asset.composite) : added;
  const photoIds = photos.map((asset) => asset.id);
  // 首次读取只覆盖同编号素材，生成或删除后的刷新则替换此人的完整造型列表。
  const previous =
    mode === "refresh"
      ? current.assets.filter(
          (asset) => asset.personId !== personId || !scene(asset),
        )
      : mode === "open"
        ? newEntries(assets, current.assets)
        : current.assets;
  return {
    ...current,
    assets: [...previous, ...added],
    people: current.people.map((person) => {
      if (person.id !== personId) return person;
      if (mode === "more")
        return {
          ...person,
          photoCount: total,
          photoIds: [...person.photoIds, ...photoIds],
        };
      return {
        ...person,
        photoIds,
        photoCount: total,
        sceneLookCount: mode === "open" ? assets.filter(scene).length : total,
      };
    }),
    pagination: {
      ...current.pagination,
      scenes: { ...current.pagination?.scenes, [personId]: { loaded, total } },
    },
    errors: [...current.errors, ...result.errors],
  };
}

// ---- C2 独立创作（视频生成页）----

/** 把新读取的素材并入列表：保留已有签名地址，避免同一次会话内重复取地址。 */
export function mergeStudioAssets(
  current: StudioAsset[],
  incoming: StudioAsset[],
): StudioAsset[] {
  const merged = new Map(current.map((asset) => [asset.id, asset]));
  for (const asset of incoming) {
    const existing = merged.get(asset.id);
    merged.set(asset.id, {
      ...existing,
      ...asset,
      url: existing?.url ?? asset.url,
    });
  }
  return [...merged.values()];
}

export const SUPPORTED_VIDEO_RATIOS = [
  "adaptive",
  "21:9",
  "16:9",
  "4:3",
  "1:1",
  "3:4",
  "9:16",
] as const;

export const DEFAULT_MAX_REFERENCE_IMAGES = 8;
export const DEFAULT_MAX_REFERENCE_VIDEOS = 3;
export const DEFAULT_MAX_REFERENCE_AUDIOS = 3;

/** R2V 参考视频/音频时长上下限（秒）：上传前前端探测拦截，选取时对已知时长拦截。
 *  下限与生成端 independent.py 的 2–15 秒门禁对齐，避免提交时才被 422 拦下。 */
export const MIN_REFERENCE_MEDIA_SECONDS = 2;
export const MAX_REFERENCE_MEDIA_SECONDS = 15;
export const MAX_REFERENCE_FILES = 12;

export type ReferenceLimits = {
  maxReferenceImages?: number;
  maxReferenceVideos?: number;
  maxReferenceAudios?: number;
};

export function frameAsset(data: StudioStore, id?: string) {
  if (!id) return;
  return (
    data.assets.find((asset) => asset.id === id) ??
    data.materials.find((asset) => asset.id === id)
  );
}

export function isReferenceAsset(asset: StudioAsset): boolean {
  return (
    asset.delivery !== "direct" &&
    (asset.allowedUses === undefined || asset.allowedUses.includes("reference"))
  );
}

// 后来的素材授权覆盖同 ID 的旧工作台快照。
export function referenceAssetsById(
  availableAssets: StudioAsset[],
  materials: StudioAsset[],
  wanted?: Set<string>,
) {
  const byId = new Map<string, StudioAsset>();
  if (wanted?.size === 0) return byId;
  for (const list of [availableAssets, materials])
    for (const asset of list)
      if (!wanted || wanted.has(asset.id)) byId.set(asset.id, asset);
  return byId;
}

/**
 * R2V 参考素材统一混合列表校验：一个 referenceIds 里可混合图片/视频/音频，
 * 按资产 kind 分流后各自计数、各自套用上限（默认图 8 / 视频 3 / 音频 3），
 * 去重、剔除失效引用，并按选择顺序裁剪出可提交的整理结果。与后端
 * independent.py 的 _validate_reference_kind_limits 保持一致的每类上限语义。
 */
export function validateReferences(
  referenceIds: string[],
  availableAssets: StudioAsset[],
  limits: ReferenceLimits = {},
  materials: StudioAsset[] = [],
) {
  const assetById = referenceAssetsById(
    availableAssets,
    materials,
    new Set(referenceIds),
  );
  const seen = new Set<string>();
  const assets: StudioAsset[] = [];
  const images: StudioAsset[] = [];
  const videos: StudioAsset[] = [];
  const audios: StudioAsset[] = [];
  const invalidDurations = new Set<string>();
  let overDurationCount = 0;
  let underDurationCount = 0;
  let invalidCount = 0;
  let duplicateCount = 0;

  for (const id of referenceIds) {
    if (seen.has(id)) {
      duplicateCount += 1;
      continue;
    }
    seen.add(id);
    const asset = assetById.get(id);
    if (!asset || !isReferenceAsset(asset)) {
      invalidCount += 1;
      continue;
    }
    assets.push(asset);
    if (asset.kind === "image") images.push(asset);
    else if (asset.kind === "video") videos.push(asset);
    else audios.push(asset);
    // 视频/音频参考时长越界即视为问题素材；时长未知（undefined）放行。
    if (asset.kind !== "image" && asset.durationSeconds !== undefined) {
      if (asset.durationSeconds > MAX_REFERENCE_MEDIA_SECONDS) {
        overDurationCount++;
        invalidDurations.add(id);
      } else if (asset.durationSeconds < MIN_REFERENCE_MEDIA_SECONDS) {
        underDurationCount++;
        invalidDurations.add(id);
      }
    }
  }

  const imageLimit = Math.max(
    0,
    Math.floor(limits.maxReferenceImages ?? DEFAULT_MAX_REFERENCE_IMAGES),
  );
  const videoLimit = Math.max(
    0,
    Math.floor(limits.maxReferenceVideos ?? DEFAULT_MAX_REFERENCE_VIDEOS),
  );
  const audioLimit = Math.max(
    0,
    Math.floor(limits.maxReferenceAudios ?? DEFAULT_MAX_REFERENCE_AUDIOS),
  );

  const imageOverCount = Math.max(0, images.length - imageLimit);
  const videoOverCount = Math.max(0, videos.length - videoLimit);
  const audioOverCount = Math.max(0, audios.length - audioLimit);
  const overLimitCount = imageOverCount + videoOverCount + audioOverCount;

  const issues: string[] = [];
  if (assets.length > MAX_REFERENCE_FILES)
    issues.push(`参考素材合计最多 ${MAX_REFERENCE_FILES} 项，请移除部分素材。`);
  if (invalidCount > 0)
    issues.push(
      `参考素材仅支持图片、视频或音频，旧草稿中有 ${invalidCount} 项无效素材。`,
    );
  if (duplicateCount > 0)
    issues.push(
      `参考素材不能重复选择，旧草稿中有 ${duplicateCount} 项重复素材。`,
    );
  if (imageOverCount > 0)
    issues.push(
      `当前最多选择 ${imageLimit} 张参考图，旧草稿已超出 ${imageOverCount} 张。`,
    );
  if (videoOverCount > 0)
    issues.push(
      `当前最多选择 ${videoLimit} 个参考视频，旧草稿已超出 ${videoOverCount} 个。`,
    );
  if (audioOverCount > 0)
    issues.push(
      `当前最多选择 ${audioLimit} 个参考音频，旧草稿已超出 ${audioOverCount} 个。`,
    );
  if (overDurationCount > 0)
    issues.push(
      `参考视频/音频时长不能超过 ${MAX_REFERENCE_MEDIA_SECONDS} 秒，旧草稿中有 ${overDurationCount} 项超时素材。`,
    );
  if (underDurationCount > 0)
    issues.push(
      `参考视频/音频时长不能短于 ${MIN_REFERENCE_MEDIA_SECONDS} 秒，旧草稿中有 ${underDurationCount} 项过短素材。`,
    );
  for (const [label, media] of [
    ["视频", videos],
    ["音频", audios],
  ] as const) {
    const seconds = media.reduce(
      (total, asset) => total + (asset.durationSeconds ?? 0),
      0,
    );
    if (seconds > MAX_REFERENCE_MEDIA_SECONDS)
      issues.push(
        `参考${label}累计时长不能超过 15 秒，请移除部分素材或裁剪后重试。`,
      );
  }

  // 整理：按选择顺序保留，每类裁剪到各自上限；时长越界素材一并移除。
  const kept = { image: 0, video: 0, audio: 0 };
  const max = { image: imageLimit, video: videoLimit, audio: audioLimit };
  const seconds = { video: 0, audio: 0 };
  const repairIds: string[] = [];
  for (const { id, kind, durationSeconds } of assets) {
    if (repairIds.length >= MAX_REFERENCE_FILES) break;
    if (invalidDurations.has(id) || !(kept[kind] < max[kind])) continue;
    if (kind !== "image") {
      const total = seconds[kind] + (durationSeconds ?? 0);
      if (!(total <= MAX_REFERENCE_MEDIA_SECONDS)) continue;
      seconds[kind] = total;
    }
    kept[kind]++;
    repairIds.push(id);
  }

  return {
    assets,
    images,
    videos,
    audios,
    referenceIds: assets.map((asset) => asset.id),
    imageIds: images.map((asset) => asset.id),
    videoIds: videos.map((asset) => asset.id),
    audioIds: audios.map((asset) => asset.id),
    imageCount: images.length,
    videoCount: videos.length,
    audioCount: audios.length,
    imageLimit,
    videoLimit,
    audioLimit,
    invalidCount,
    duplicateCount,
    overLimitCount,
    overDurationCount,
    underDurationCount,
    issues,
    repairIds,
  };
}

export function referenceSelectionIssue(
  selection: ReturnType<typeof validateReferences>,
  asset: StudioAsset,
) {
  if (selection.issues.length) return "请先整理旧草稿中的无效参考素材。";
  if (selection.referenceIds.includes(asset.id))
    return "该参考素材已选择，请勿重复添加。";
  const { kind, durationSeconds } = asset;
  if (
    kind !== "image" &&
    durationSeconds !== undefined &&
    (durationSeconds > MAX_REFERENCE_MEDIA_SECONDS ||
      durationSeconds < MIN_REFERENCE_MEDIA_SECONDS)
  ) {
    const media = kind === "video" ? "视频" : "音频";
    return `参考${media}须为 ${MIN_REFERENCE_MEDIA_SECONDS}–${MAX_REFERENCE_MEDIA_SECONDS} 秒，请裁剪后再选取。`;
  }
  const limit = selection[`${kind}Limit`];
  if (selection[`${kind}Count`] >= limit) {
    const unit = {
      image: "张参考图",
      video: "个参考视频",
      audio: "个参考音频",
    };
    return `当前最多选择 ${limit} ${unit[kind]}。`;
  }
}

// 编辑器区分首尾帧，生成接口将首尾帧都作为图生视频提交。
const generationMode = {
  Ref2VA: "r2v",
  FL2VA: "i2v",
  I2VA: "i2v",
  L2VA: "l2v",
  T2VA: "t2v",
} as const;

export function videoIntent(page: StudioPage, draft: StudioDraft) {
  const { firstFrameId, tailFrameId, ratio } = draft;
  const reference = page === "reference";
  const promptMode = reference
    ? "Ref2VA"
    : firstFrameId
      ? tailFrameId
        ? "FL2VA"
        : "I2VA"
      : tailFrameId
        ? "L2VA"
        : "T2VA";
  const mode = generationMode[promptMode];
  return {
    mode,
    promptMode,
    prompt: reference ? (draft.referencePrompt ?? "") : draft.prompt,
    ratio: resolveSubmittedRatio(mode, ratio),
  } as const;
}

/**
 * 按生成模式算出真正提交给后端的画面比例，与供应商契约及后端
 * build_h3_request 的归一逻辑保持一致（2026-09-19 对 MiniMax-H3 真实核对）：
 *  - 图生（i2v/l2v）：恒为 adaptive——供应商按首帧图片比例渲染，用户选具体
 *    值会被静默忽略，这里直接归一，避免提交一个不会生效的比例（BUG-2）。
 *  - 文生（t2v）：供应商要求具体比例、不接受 adaptive；用户值为自动/无效时
 *    回落默认竖屏 9:16（BUG-1）。
 *  - 参考生（r2v）：尊重用户选择，默认/无效时为 adaptive。
 */
export function resolveSubmittedRatio(
  mode: "t2v" | "i2v" | "l2v" | "r2v",
  draftRatio: string,
): GenerationRatio {
  const selected = (SUPPORTED_VIDEO_RATIOS as readonly string[]).includes(
    draftRatio,
  )
    ? (draftRatio as GenerationRatio)
    : null;
  const concrete =
    selected !== null && selected !== "adaptive" ? selected : null;
  if (mode === "i2v" || mode === "l2v") return "adaptive";
  if (mode === "t2v") return concrete ?? "9:16";
  return selected ?? "adaptive";
}

/** 把分镜卡拼成可读的反推提示词文本（可编辑、可另存为自定义提示词）。 */
export function buildReplicaPromptText(
  shots: ShotCard[],
  originalScript: string,
): string {
  const lines: string[] = [];
  shots.forEach((shot, index) => {
    lines.push(
      `【镜头 ${index + 1}】${shot.start_time.toFixed(1)}s–${shot.end_time.toFixed(1)}s`,
    );
    if (shot.shot_type) {
      lines.push(
        `景别/构图：${shot.shot_type}${shot.composition ? ` · ${shot.composition}` : ""}`,
      );
    }
    if (shot.camera_motion) lines.push(`运镜：${shot.camera_motion}`);
    if (shot.subject) lines.push(`主体：${shot.subject}`);
    if (shot.action) lines.push(`动作：${shot.action}`);
    if (shot.scene) lines.push(`场景：${shot.scene}`);
    if (shot.spoken_text) lines.push(`台词：${shot.spoken_text}`);
    if (shot.transition) lines.push(`转场：${shot.transition}`);
    lines.push("");
  });
  if (originalScript.trim()) {
    lines.push("【原片口播稿】", originalScript.trim());
  }
  return lines.join("\n").trim();
}
