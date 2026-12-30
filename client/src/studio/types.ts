import type {
  BatchDelivery,
  CurrentUser,
  GenerationBatch,
  GenerationBatchListItem,
  GenerationVersion,
  IndependentCapabilities,
  OralTaskRecord,
  OralVoiceLanguage,
  Project,
  ReplicaPipelineListItem,
  ReplicaPipelineStatus,
  SavedPromptItem,
  ScriptFromAudioTask,
} from "../api";

import type { WorkspaceShellProps } from "../workspace-shell";
import type { CopyExtractionProgress } from "./copyExtractionProgress";

export type StudioPage =
  | "workbench"
  | "viral"
  | "viral-detail"
  | "account-diagnosis"
  | "copy"
  | "replica"
  | "long-replica"
  | "replacement"
  | "video"
  | "reference"
  | "oral"
  | "tasks"
  | "works"
  | "task-detail"
  | "people"
  | "person-ip"
  | "person-photos"
  | "person-avatars"
  | "person-voices"
  | "materials"
  | "publishing"
  | "settings"
  | "profile";
export type AssetKind = "image" | "video" | "audio";
export type StudioAsset = {
  id: string;
  materialId?: string;
  assetId?: string;
  generationTaskId?: string;
  name: string;
  kind: AssetKind;
  url?: string;
  poster?: string;
  duration?: string;
  /** 数值时长（秒）：供参考选取/上传路径做 ≤15s 拦截比较；未知时为 undefined。 */
  durationSeconds?: number;
  group: string;
  personId?: string;
  /** MATERIAL-UX-03：归属对象显示名与创建/大小信息（供卡片 meta 与详情三行）。 */
  personName?: string;
  projectId?: string;
  projectTitle?: string;
  createdAt?: string;
  sizeBytes?: number;
  /** MATERIAL-UX-05：用户侧标签（详情可编辑，卡片展示前 2 个）。 */
  tags?: string[];
  /** MATERIAL-UX-08：宽高与比例（存量素材可能缺省，前端优雅降级）。 */
  width?: number;
  height?: number;
  aspectRatio?: number;
  /** MATERIAL-UX-07：音频用途三态（oral_audio / voice_clone / reference）。 */
  audioPurpose?: "oral_audio" | "voice_clone" | "reference";
  composite?: boolean;
  previewAssetId?: string;
  characterViews?: { assetId: string; viewType: string }[];
  contactSheetId?: string;
  contactSheetUrl?: string;
  source: string;
  saved: boolean;
  delivery?: "stored" | "direct";
  allowedUses?: string[];
  allowedActions?: string[];
};
export type StudioAvatar = {
  id: string;
  name: string;
  imageId: string;
  ready: boolean;
  status?: "PENDING" | "RUNNING" | "READY" | "FAILED";
  submissionState?:
    | "LOCAL_PENDING"
    | "SUBMITTING"
    | "SUBMITTED"
    | "SUBMISSION_UNKNOWN"
    | "FAILED";
  error?: string;
  origin: "视频制作" | "照片制作";
  duration: string;
};
export type StudioVoice = {
  id: string;
  name: string;
  confirmed: boolean;
  isDefault?: boolean;
  status?: "PENDING" | "RUNNING" | "READY" | "FAILED";
  submissionState?:
    | "LOCAL_PENDING"
    | "SUBMITTING"
    | "SUBMITTED"
    | "SUBMISSION_UNKNOWN"
    | "FAILED";
  error?: string;
  url?: string;
  /** 试听样本资产 id；卡片上直接播放，由它换取签名播放地址。 */
  demoAssetId?: string;
  /** 以下为扁平字段而非嵌套对象：状态轮询按字段 === 判断是否变化。 */
  language?: OralVoiceLanguage;
  speechRate?: number;
  volume?: number;
  pitch?: number;
};
export type StudioPerson = {
  id: string;
  name: string;
  role: string;
  portrait?: string;
  /** 封面加载失败时只为该视角重新读取签名，不重载整个人物库。 */
  portraitAssetId?: string;
  version: number;
  scope: string;
  audience: string;
  expression: string;
  audience_needs?: string;
  factual_background?: string;
  sample_script?: string;
  forbidden_claims?: string;

  sheetId?: string;
  sceneLookCount: number;
  photoIds: string[];
  photoCount?: number;
  avatars: StudioAvatar[];
  voices: StudioVoice[];
};
export type StudioVideo = {
  homepageFeatured?: boolean;
  homepageStartsAt?: string | null;
  homepageEndsAt?: string | null;
  /** 已推送到客户前端的发布标记（管理员上传/手工推送后非空）。 */
  pushedAt?: string | null;
  availability?: "available" | "hidden" | "unavailable";
  /** 当前账号的收藏状态；旧响应和审核样例可缺省。 */
  isFavorite?: boolean;
  /** 首页精选置顶顺序；数值越小越靠前，空值表示未置顶。 */
  homepageRank?: number | null;
  id: string;
  title: string;
  author: string;
  platform: "抖音" | "视频号" | "小红书";
  category: string;
  poster: string;
  videoUrl?: string;
  duration: string;
  likes: number | null;
  statisticsUpdatedAt?: string | null;
  statisticsCheckedAt?: string | null;
  statisticsStatus?: "updated" | "partial" | "failed" | "unknown";
  statisticsSource?: string | null;
  collections: number | null;
  shares: number | null;
  description: string;
  /** C4 重启：爆款数据源规范化字段（列表/详情按平台展示，审核样例可缺省）。 */
  platformKey?: "douyin" | "wechat_channels" | "xiaohongshu";
  nativeId?: string;
  authorAvatar?: string | null;
  verified?: boolean;
  comments?: number | null;
  publishedAt?: number | null;
  publishedDisplay?: string | null;
  likeDisplay?: string | null;
  tags?: string[];
  hasPlayableAudio?: boolean;
  /** 「查看详情」已购买：同账号同视频只扣一次，卡片据此免报价。 */
  detailCharged?: boolean;
  /** 爆款源视频时长（毫秒）：详情页按时长分流复刻入口（≤15s 才可复刻）。 */
  durationMs?: number;
  playUrl?: string | null;
};
export type StudioViralTiming = {
  platformKey: NonNullable<StudioVideo["platformKey"]>;
  serverTime?: string | null;
  nextChangeAt?: string | null;
  /** 该平台响应抵达客户端的时间（毫秒）；分别记录，避免聚合等待延后排期。 */
  receivedAt: number;
};
export type ReplicaSource = Pick<
  StudioVideo,
  "id" | "title" | "durationMs" | "platformKey" | "nativeId"
>;
export type StudioTask = {
  draftSnapshot?: StudioDraft;
  id: string;
  backendKind?: "generation_batch" | "oral_task" | "replica_pipeline";
  backendId?: string;
  backendStatus?: string;
  billingStatus?: string;
  /** 本批已落账的积分去向（实扣 / 退回）；旧服务端不返回时为 undefined。 */
  credits?: { charged: number; refunded: number };
  retryAction?: "archive-retry";
  /** 口播成片可按需领取，任务列表只保留可用标记。 */
  directOralResult?: boolean;
  title: string;
  type: "视频复刻" | "人物置换" | "视频生成" | "数字人口播";
  status:
    | "running"
    | "queued"
    | "failed"
    | "completed"
    /** 批次已结束，部分成片可交付、其余失败（失败部分已自动退回积分）。 */
    | "partial"
    | "uncertain"
    | "cancelled";
  /** 生成批次中已可交付（已归档或直链可用）的成片条数；口播任务不填。 */
  deliverableCount?: number;
  quantity?: number | null;
  canRegenerate?: boolean;
  /** 批次提交者；委派项目里可见他人提交的批次，但只有提交者本人能取消。 */
  createdByUserId?: string;
  progress?: number;
  /** 后台复刻主任务的真实阶段，不用虚构百分比。 */
  progressLabel?: string;
  submissionUncertain?: boolean;
  /** 一键复刻轮到客户操作（选首帧 / 确认分镜 / 确认费用）：机器已停，客户不动就一直等。 */
  pendingAction?: "first_frame_choice" | "storyboard_review" | "confirm_quote";
  progressStep?: number;
  progressTotal?: number;
  updatedAt?: string;
  /** 最近一次复刻列表取数确实失败；不用时间猜测断网。 */
  syncUnavailable?: boolean;
  sourceLabel?: string;
  durationSeconds?: number | null;
  sourceAssetId?: string;
  /** 复刻来源的平台与原视频号（本地上传时只有 sourceAssetId）：任务详情内嵌的
   * 处理卡片按来源找回在途的复刻任务。 */
  sourcePlatform?: string;
  sourceVideoId?: string;
  sourceFrameAssetId?: string;
  feeSummary?: ReplicaPipelineStatus["feeSummary"];
  failure?: ReplicaPipelineStatus["failure"];
  firstFrame?: NonNullable<ReplicaPipelineStatus["firstFrame"]> & {
    candidateAssetIds?: string[];
  };
  submitted: string;
  poster?: string;
  resultId?: string;
  batchId?: string | null;
  /** 独立创作批次无项目归属（null）。 */
  projectId?: string | null;
  driverMode?: "text" | "audio";
  ipId?: string;
  avatarId?: string;
  voiceId?: string;
  audioId?: string;
  scriptVersion?: number;
  /** 服务端记录的实际口播正文，用于基于历史任务创建新稿。 */
  scriptText?: string;
};
export type StudioStats = {
  today_completed: number;
  running: number;
  queued: number;
  needs_attention: number;
  total_completed: number;
};
export type UploadedSource = {
  projectId: string;
  assetId: string;
  durationSeconds?: number;
  project?: Project;
  asset?: StudioAsset;
  analysisTaskId?: string;
  analysisTaskStatus?: string;
};

export type PersonAssetLoad = {
  assets: StudioAsset[];
  errors: string[];
  loaded: number;
  total: number;
};

export type ReplicaFact = (ReplicaPipelineListItem | ReplicaPipelineStatus) & {
  delivery?: ReplicaPipelineStatus["delivery"];
  stageDetail?: ReplicaPipelineStatus["stageDetail"];
  feeSummary?: ReplicaPipelineStatus["feeSummary"];
  syncUnavailable?: boolean;
  detailDelivery?: boolean;
};

// 精简交付缺少子任务 ID，只用于成片投影，列表保留原始归档和成本字段。
// 投影按对象身份复用，进度、积分与交付变更都必须替换整个批次。
type Snapshot<T> = T extends object
  ? { readonly [K in keyof T]: Snapshot<T[K]> }
  : T;
export type BatchFact<T = GenerationBatch | GenerationBatchListItem> = Snapshot<
  T & { delivery?: BatchDelivery }
>;

export type TaskFacts = {
  batches?: BatchFact<GenerationBatchListItem>[];
  replicas?: ReplicaFact[];
  oral?: OralTaskRecord[];
  // 深链接或面板刷新后仍在任务中心展示的批次，与当前列表按 ID 互斥。
  details?: BatchFact[];
  replicaUnavailable?: boolean;
  // 轮询保持已展示任务的位置，只记录顺序，不复制任务字段。
  order?: string[];
  history?: boolean;
  previews?: Record<
    string,
    {
      batchId?: string | null;
      previous?: string;
      resultId: string;
      generationTaskId?: string;
    }
  >;
  hiddenReviewIds?: string[];
};

export type StudioStore = {
  taskFacts?: TaskFacts;
  people: StudioPerson[];
  assets: StudioAsset[];
  /** 素材库图片（视频生成页首帧/尾帧/参考素材的素材库选择来源）。 */
  materials: StudioAsset[];
  videos: StudioVideo[];
  /** 独立的人工精选集合，普通榜单/解析结果不能替换它。 */
  homepageVideos?: StudioVideo[];
  projects: Project[];
  errors: string[];
  loading: boolean;
  /** 平台侧真实统计（/api/studio/stats）；加载失败或审核模式为 null。 */
  stats: StudioStats | null;
  pagination?: {
    people?: { nextCursor: string | null; total: number };
    scenes?: Record<string, { loaded: number; total: number }>;
    generationTasks?: { nextCursor: string | null; total: number };
    replicaTasks?: { nextCursor: string | null; total: number };
    oralTasks?: { loaded: number; total: number };
  };
};
export type StudioData = StudioStore & {
  readonly tasks: readonly StudioTask[];
  readonly generationBatches?: readonly BatchFact<GenerationBatchListItem>[];
};
export type StudioScript = {
  resultKind?: "extracted" | "rewritten" | "manual";
  rewriteTaskId?: string;
  id: string;
  title: string;
  original: string;
  text: string;
  version: number;
  confirmed: boolean;
  ipId?: string;
  sourceProjectId?: string;
  sourceKind?: "viral" | "project" | "link" | "upload";
  /** 云端保存记录的最后更新时间（ISO）；仅「我的文案」列表回填，供列表页展示。 */
  updatedAt?: string;
};
export type CopyExtractionSource = {
  title: string;
  viral?: {
    platform: NonNullable<StudioVideo["platformKey"]>;
    label: StudioVideo["platform"];
    videoId: string;
    studioId: string;
    returnTo: "viral" | "workbench";
  };
};

export type CopyExtractionOptions = {
  task?: ScriptFromAudioTask;
  restart?: boolean;
};

export type StudioDraft = {
  /** 兼容历史音频任务快照；进入创作工作区时统一使用文案驱动。 */
  driverMode?: "text" | "audio";
  /** 独立视频生成批次的用户可见名称。 */
  videoName?: string;
  pendingRewrite?: {
    scopeKey: string;
    resultText: string;
    taskId?: string;
    requestKey?: string;
    startedAt?: number;
  };
  rewriteCandidate?: { scopeKey: string; text: string };
  rewriteMethod?: "ip" | "custom";
  rewriteInstructions?: string;
  rewriteLength?: "original" | "100" | "200" | "300" | "custom";
  rewriteWordCount?: number;
  id: string;
  ipId?: string;
  sourceId?: string;
  /** 上传来源视频的资产 id：提取文案（script-from-audio）管线输入。 */
  sourceAssetId?: string;
  copyExtractionSource?: CopyExtractionSource;
  copyExtractionReceipt?: {
    taskId: string;
    chargedCredits?: number;
    reused?: boolean;
    pending?: boolean;
  };
  copyExtractionError?: string;
  /** 来源时长随草稿保存，离开工作台后仍能按同一来源继续复刻。 */
  sourceDurationSeconds?: number;
  analysisTaskId?: string;
  analysisTaskStatus?: string;
  projectId?: string;
  selectedShotId: string;
  originalImageId?: string;
  imageId?: string;
  firstFrameId?: string;
  /** 已确认源画面，用于判断是否需要填写中段帧开场衔接。 */
  sourceFrameSelectionVersionId?: string;
  sourceFrameTimestampSeconds?: number;
  /** 人物置换流程交接的已确认首帧版本。 */
  firstFrameSelectionVersionId?: string;
  tailFrameId?: string;
  avatarId?: string;
  voiceId?: string;
  audioId?: string;
  script: StudioScript;
  /** 当前脚本是否包含尚未发布为项目版本的本地编辑，包括主动清空。 */
  scriptEdited?: boolean;
  prompt: string;
  /** 参考生视频的正文（H3 Ref2VA 六段式）：与文/图生视频的集成描述分仓，
   * 两种实现方式不共用一段文字，切页签也不会互相覆盖。 */
  referencePrompt?: string;
  /** 复刻准备保留拆解依据，最终提示词独立存于 prompt。 */
  replicaSourcePrompt?: string;
  /** 新提示词对应的项目、来源、文案与拆解内容，供交接前校验。 */
  replicaPromptBasis?: string;
  /** 内容准备变更后，须显式交接最新提示词与采用首帧。 */
  replicaPreparationPending?: boolean;
  /** 已合成终稿指纹用于重进页面时判断 finalReady；可选版本保留开场与时间线选择。
   * 旧草稿可能只有指纹，恢复时不能因为默认值初始化而清掉它。 */
  finalSnapshot?: {
    promptVersion?: GenerationVersion;
    inputKey: string;
    versionId: string;
    scriptVersionId: string;
    shotCardVersionId: string;
  };
  /** 当前 Prompt 是否包含尚未保存为项目版本的本地编辑，包括主动清空。 */
  promptEdited?: boolean;
  referenceIds: string[];
  referencePurposes?: Record<string, string>;
  promptBindingsStale?: boolean;
  importedPromptContext?: SavedPromptItem["generation_context"];
  resolution: string;
  ratio: string;
  duration: number;
  count: number;
  frameConfirmed: boolean;
  style: "standard";
  subtitles: boolean;
  quoteRevision: number;
  /** 最近一次独立创作提交的批次 id：预览区就地展示生成进度。 */
  videoBatchId?: string;
};
export type PickerKind =
  | "person"
  | "image"
  | "original-frame"
  | "first-frame"
  | "tail-frame"
  | "reference"
  | "avatar"
  | "voice"
  | "audio"
  | "voice-audio"
  | "avatar-photo";
export type StudioPublishDraft = {
  id: string;
  assetId: string;
  coverId?: string;
  /** 未单独填写时跟随发布标题；独立标题不反改发布文案。 */
  coverTitleOverride?: string;
  coverTemplateId?: string;
  /** 只保存已应用图片的输入快照，用于重开草稿后识别过期封面。 */
  appliedCoverGeneration?: {
    assetId: string;
    templateId: string;
    title: string;
  };
  platform: "抖音" | "视频号" | "小红书" | "快手";
  /** Server-side publish account id (publish_browser_accounts); "" when unset. */
  account: string;
  title: string;
  description: string;
  tags: string[];
  /** ISO timestamp for a scheduled delivery; absent = publish immediately. */
  scheduledAt?: string;
};
export type StudioState = {
  /** 自动复刻的分镜复核入口；仅影响当前项目的保存反馈。 */
  storyboardReviewProjectId?: string;
  page: StudioPage;
  draft: StudioDraft;
  selectedVideoId?: string;
  selectedTaskId?: string;
  selectedTaskKind?: "generation_batch" | "oral_task" | "replica_pipeline";
  selectedTaskBackendId?: string;
  selectedAssetId?: string;
  returnTo?: StudioPage;
  copyAnchor?: string;
  /** ADM-17：爆款卡片「去复刻」直达意图——进详情后自动发起一次复刻导入。 */
  viralReplicateIntent?: boolean;
  /** 爆款卡片「提取文案」直达详情页费用和提取入口。 */
  viralExtractIntent?: boolean;
  /** 工作台识别到账号主页链接后带过来的原文；诊断页用它做初始输入。 */
  accountDiagnosisInput?: string;
  /** 诊断报告「一键拆解」直达意图：带上作品链接进工作台自动发起复刻导入。 */
  replicateIntentLink?: string;
  selectedPersonId?: string;
  savedScripts: StudioScript[];
  favorites: string[];
  publishDrafts?: StudioPublishDraft[];
};
export type LivePanel =
  | "projects"
  | "characters"
  | "tasks"
  | "profile"
  | "wallet"
  | "analysis";
export type StudioContextValue = {
  /** 在发起请求时捕获账号，换号或工作台卸载后旧回执失效。 */
  captureAccount?: () => () => boolean;
  /** 同一事件内读取刚写入的草稿，不等待 React 下一次渲染。 */
  readDraft?: () => StudioDraft;
  extractionProgress?: CopyExtractionProgress;
  readHomepage?: typeof import("./live").loadViralVideos;
  requireLogin?: () => void;
  state: StudioState;
  data: StudioData;
  review: boolean;
  user: CurrentUser;
  videoCapabilities?: IndependentCapabilities;
  videoCapabilitiesStatus?: "loading" | "ready" | "error";
  retryVideoCapabilities?: () => void;
  referenceAssetsPending?: boolean;
  referenceAssetsError?: boolean;
  retryReferenceAssets?: () => void;
  draftSaveStatus?: "idle" | "dirty" | "saving" | "saved" | "error";
  /** 客户侧充值弹窗依赖的会话与凭据；未登录/内部评审时为 undefined。 */
  customerAccount?: WorkspaceShellProps["customerAccount"];
  navigate: (page: StudioPage, patch?: Partial<StudioState>) => void;
  patchDraft: (
    patch: Partial<StudioDraft>,
    options?: { persistNow?: boolean },
  ) => void;
  patchState: (patch: Partial<StudioState>) => void;
  updateData: (
    update: (
      data: StudioStore,
    ) => StudioStore & { tasks?: never; generationBatches?: never },
  ) => void;
  notify: (message: string) => void;
  openPicker: (kind: PickerKind) => void;
  openLive: (
    panel: LivePanel,
    character?: { identityId: string; tab: "base" | "scenes" },
  ) => void;
  requestGeneration: (kind: StudioTask["type"]) => void;
  saveDraft: () => void;
  /** 放弃云端存着的「上次内容」（含本地未保存文本）。重来入口必须调它，
   * 只清内存的话下次打开软件旧内容又会被恢复回来。 */
  discardSavedDraft: () => void;
  /** 确认终稿：云端保存成功后置 confirmed；项目已有分镜时再同步项目脚本。 */
  confirmFinalDraft: () => void;
  /** 上传来源视频 → 提取文案（script-from-audio）→ 回填草稿并跳文案工坊。
   * 正文随本人任务直出（2026-11-11 共享文案缓存退役）；转写费落在 ASR 科目。 */
  extractScriptFromUpload: (
    projectId?: string,
    assetId?: string,
    preparedTaskId?: string,
    options?: CopyExtractionOptions,
  ) => void;
  refresh: () => void;
};
