import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  createIndependentVideoTask,
  createOralTask,
  createPromptOptimization,
  customerGetWallet,
  customerVisibleErrorMessage,
  type DiagnosisVideoRecovery,
  defaultBatchProvider,
  type GenerationBatch,
  type GenerationPriceQuote,
  type GenerationRatio,
  getAssetDownloadUrl,
  getGenerationBatch,
  getGenerationPriceQuote,
  getIndependentCapabilities,
  getLatestGenerationPrompt,
  getOralPrice,
  getPromptOptimization,
  getWallet,
  type IndependentCapabilities,
  listMaterials,
  type OralPrice,
  type Project,
  readDiagnosisVideoRecovery,
  registerDiagnosisVideoReceipt,
  resolveDiagnosisVideoRecovery,
  submitDiagnosisVideoReceipt,
} from "../api";
import { BrandIdentity } from "../BrandIdentity";
import { CustomerCenterPage } from "../customer/CustomerCenterPage";
import { DesktopDownload } from "../customer/DesktopDownload";
import { isInsufficientCredits } from "../insufficientCredits";
import {
  discountSourceLabel,
  formatDiscountZhe,
} from "../rechargePackageDisplay";
import { SettingsPanel } from "../SettingsPanel";
import type { WorkspaceShellProps } from "../workspace-shell";
import { AccountDiagnosisPage } from "./AccountDiagnosisPage";
import {
  MaterialsPage,
  PublishPage,
  ViralDetailPage,
  ViralPage,
} from "./ContentPages";
import {
  CopyPage,
  customerDurationMax,
  normalizeCustomerDuration,
  OralPage,
  ReplacementPage,
  ReplicaPage,
  VideoPage,
} from "./CreationPages";
import { createCloudDraftQueue } from "./cloudDraftQueue";
import { StudioContext, useStudio } from "./context";
import {
  beginCopyExtractionProgress,
  endCopyExtractionProgress,
} from "./copyExtractionProgress";
import { diagnosisVideoPromptScope } from "./diagnosisReplicaAnalysis";
import { clearCreationDraftResidue } from "./draftResidue";
import { LiveWorkspacePanel } from "./LiveWorkspacePanel";
import { LongReplicaPage } from "./LongReplicaPage";
import {
  awaitScriptFromAudioTask,
  type CloudDraftRestore,
  discardCloudDraft,
  extractScriptFromUpload as extractScriptFromUploadLive,
  loadCloudDraft,
  loadDraftMaterials,
  loadLatestScriptFromUpload,
  loadPersonAssets,
  loadProjectDraft,
  loadSavedScriptList,
  loadStudioData,
  mergePolledTasks,
  persistCloudDraft,
  persistSavedScript,
  publishScriptVersion,
  refreshStaleTasks,
  reloadStats,
  reloadTasks,
  sameTasks,
  studioAssetFromMaterial,
} from "./live";
import {
  ProfilePage,
  type StudioAccountSummary,
  TaskDetailPage,
  TasksPage,
  WorkbenchPage,
} from "./MainPages";
import { MessageCenter } from "./MessageCenter";
import { PeoplePage, PersonPage } from "./PeoplePages";
import { projectSourceAssetId } from "./projectSource";
import {
  isCurrentQuote,
  isQuoteRejection,
  watchQuoteExpiry,
} from "./quoteConfirmation";
import { constrainReferenceVideoPrompt } from "./referencePrompt";
import {
  buildOralInput,
  createDraft,
  createState,
  DEFAULT_MAX_REFERENCE_AUDIOS,
  DEFAULT_MAX_REFERENCE_IMAGES,
  DEFAULT_MAX_REFERENCE_VIDEOS,
  draftCopyAnchor,
  hasCopyResult,
  isReferenceAsset,
  MAX_REFERENCE_MEDIA_SECONDS,
  MIN_REFERENCE_MEDIA_SECONDS,
  mergeStudioAssets,
  navigateStudioState,
  normalizeOralDraft,
  normalizeStudioPage,
  patchStudioDraft,
  resolveSubmittedRatio,
  resolveVideoMode,
  studioHashForState,
  studioRouteFromHash,
  validateReferences,
  withImportedProject,
} from "./state";
import type {
  LivePanel,
  PickerKind,
  StudioAsset,
  StudioContextValue,
  StudioData,
  StudioDraft,
  StudioPage,
  StudioState,
  StudioTask,
} from "./types";
import { Button, Empty, Hint, Icon, Media, StudioDialog } from "./ui";
import { WorkspaceSearch } from "./WorkspaceSearch";
import "./studio.css";

type Props = WorkspaceShellProps & {
  reviewData?: StudioData;
  initialState?: StudioState;
};

type QuoteStatus = "idle" | "loading" | "ready" | "error";

type GenerationQuoteInput = {
  resolution: "768P" | "2K";
  duration_seconds: number;
  quantity: number;
};

type SubmissionEnvelope = { fingerprint: string; key: string };
type WalletSummary = Pick<
  StudioAccountSummary,
  "walletStatus" | "availableCredits"
>;

// LEFTOVER-ON-OPEN：太旧的草稿连问都不问——上个月的半截活儿弹出来只是噪音。
// 超时只是不再提示，绝不静默删除：那是用户的内容，删除必须由用户点。
const DRAFT_PROMPT_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000;

/** 草稿是否新到值得打断用户。时间戳解析不出来时按「值得」处理：
 * 宁可多问一次，也不要把还热乎的草稿悄悄藏起来。 */
function shouldPromptRestore(restore: CloudDraftRestore): boolean {
  const savedAt = Date.parse(restore.updatedAt);
  if (Number.isNaN(savedAt)) return true;
  return Date.now() - savedAt <= DRAFT_PROMPT_MAX_AGE_MS;
}

function formatDraftSavedAt(updatedAt: string): string {
  const savedAt = Date.parse(updatedAt);
  if (Number.isNaN(savedAt)) return "";
  return new Date(savedAt).toLocaleString("zh-CN", {
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

// 侧边栏折叠是设备级偏好：仅存本地，不上服务端。
const SIDEBAR_COLLAPSED_KEY = "studio.sidebar.collapsed";

function readSidebarCollapsed(): boolean {
  try {
    return window.localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === "1";
  } catch {
    return false;
  }
}

function persistSidebarCollapsed(collapsed: boolean) {
  try {
    window.localStorage.setItem(SIDEBAR_COLLAPSED_KEY, collapsed ? "1" : "0");
  } catch {
    // 存储不可用（隐私模式等）时静默降级为会话内状态
  }
}

function quoteMatchesInput(
  quote: GenerationPriceQuote | null,
  input: GenerationQuoteInput,
): quote is GenerationPriceQuote {
  return Boolean(
    isCurrentQuote(quote) &&
      quote.resolution === input.resolution &&
      quote.duration_seconds === input.duration_seconds &&
      quote.quantity === input.quantity &&
      quote.estimated_seconds === input.duration_seconds * input.quantity,
  );
}

function videoQuoteInput(
  draft: StudioDraft,
  durationMax: number,
): GenerationQuoteInput {
  return {
    resolution: draft.resolution === "2K" ? "2K" : "768P",
    // P1-4：非法时长钳位（与复刻路径同口径），不再静默回落 8 秒——
    // 报价与提交同源归一，用户看到的时长即实际生成时长。
    // 上限随长档 capabilities（16-30 秒）与分辨率（2K 恒 15）联动。
    duration_seconds: normalizeCustomerDuration(draft.duration, durationMax),
    quantity: draft.count === 2 || draft.count === 4 ? draft.count : 1,
  };
}

function diagnosisVideoConfirmationKey(
  userId: string,
  page: StudioState["page"],
  draft: StudioDraft,
  quote: GenerationQuoteInput,
): string | undefined {
  const binding = draft.diagnosisAnalysis;
  if (!binding) return undefined;
  const mode = resolveVideoMode(
    page,
    Boolean(draft.firstFrameId),
    Boolean(draft.tailFrameId),
  );
  return JSON.stringify([
    userId,
    page,
    draft.id,
    draft.projectId,
    binding.confirmationDraftId,
    binding.projectId,
    binding.assetId,
    binding.taskId,
    binding.resultVersionId,
    draft.sourceAssetId,
    draft.analysisTaskId,
    draft.sourceFrameSelectionVersionId,
    draft.firstFrameId,
    draft.firstFrameSelectionVersionId,
    draft.tailFrameId,
    draft.frameConfirmed,
    draft.finalSnapshot?.shotCardVersionId,
    draft.finalSnapshot?.scriptVersionId,
    draft.finalSnapshot?.versionId,
    draft.finalSnapshot?.inputKey,
    draft.prompt,
    draft.videoName?.trim(),
    draft.promptBindingsStale,
    mode,
    resolveSubmittedRatio(mode, draft.ratio),
    quote.resolution,
    quote.duration_seconds,
    quote.quantity,
  ]);
}

const DIAGNOSIS_CONFIRMATION_CHANGED =
  "创作内容已更新，请核对新草稿后重新确认费用。";

const emptyData: StudioData = {
  people: [],
  assets: [],
  materials: [],
  videos: [],
  tasks: [],
  projects: [],
  errors: [],
  loading: true,
  stats: null,
};
const TASKS_POLL_INTERVAL_MS = 20_000;
// 飞影 V2 文档：颜色为 #RRGGBB（旧版误用 0xRRGGBB），坐标字段为 st_pos_x/st_pos_y。
const ORAL_SUBTITLE_PRESET = {
  st_show: true,
  st_font_size: 30,
  st_primary_color: "#FFFFFF",
  st_outline_color: "#000000",
};

function savedDraftScope(accountId: string, draft: StudioDraft) {
  return JSON.stringify([accountId, draft]);
}
const creationPages = new Set<StudioPage>([
  "replica",
  "long-replica",
  "replacement",
  "video",
  "reference",
  "oral",
]);
export const navGroups: {
  label?: string;
  pages: { id: StudioPage; title: string; icon: string }[];
}[] = [
  {
    pages: [
      { id: "workbench", title: "工作台", icon: "home" },
      { id: "tasks", title: "任务列表", icon: "tasks" },
    ],
  },
  {
    label: "创作",
    pages: [
      // 爆款视频（2026-11-17 恢复）：只展示管理员后台上传/推送的内容；
      // 客户列表接口已放开，抓取类接口（source/search/统计补采）仍保持 410。
      { id: "viral", title: "爆款视频", icon: "fire" },
      // 账号诊断与爆款视频成对：一个看别人，一个看自己。
      { id: "account-diagnosis", title: "账号诊断", icon: "chart" },
      { id: "copy", title: "文案工坊", icon: "pen" },
      { id: "replica", title: "视频创作", icon: "video" },
    ],
  },
  {
    label: "资产",
    pages: [
      { id: "people", title: "人物库", icon: "person" },
      { id: "materials", title: "素材库", icon: "folder" },
    ],
  },
  {
    label: "分发",
    pages: [{ id: "publishing", title: "发布管理", icon: "upload" }],
  },
];

function WorkspaceUserAvatar({
  currentUser,
  review,
}: {
  currentUser: Props["currentUser"];
  review: boolean;
}) {
  if (review) {
    return <img className="studio-user-avatar" src="/studio/li.png" alt="" />;
  }
  return (
    <span className="studio-user-initial">
      {currentUser.display_name?.slice(0, 1) ||
        currentUser.username?.slice(0, 1) ||
        "我"}
    </span>
  );
}

export function StudioWorkspace({
  currentUser,
  customerAccount,
  customerWallet,
  reviewData,
  initialState,
}: Props) {
  // Profile polling can return a new object with identical identity fields.
  // Keep those refreshes from replacing assets underneath playing media.
  const workspaceUser = useMemo(
    () => ({
      id: currentUser.id,
      username: currentUser.username,
      display_name: currentUser.display_name,
      role: currentUser.role,
    }),
    [
      currentUser.id,
      currentUser.username,
      currentUser.display_name,
      currentUser.role,
    ],
  );
  // Review is an explicit development entry; failed requests never enable it.
  const review = Boolean(import.meta.env.DEV && reviewData);
  const [state, setState] = useState<StudioState>(() => {
    if (initialState)
      return {
        ...initialState,
        page: normalizeStudioPage(initialState.page),
        returnTo: initialState.returnTo
          ? normalizeStudioPage(initialState.returnTo)
          : undefined,
        draft: normalizeOralDraft(initialState.draft),
      };
    const route = studioRouteFromHash(window.location.hash);
    return { ...createState(route.page), ...route };
  });
  useEffect(() => {
    const [path, query = ""] = window.location.hash
      .replace(/^#(?:studio\/)?/, "")
      .split("?", 2);
    if (
      path === "analytics" ||
      new URLSearchParams(query).get("returnTo") === "analytics"
    ) {
      window.history.replaceState(null, "", studioHashForState(state));
    }
  }, [state]);
  const studioPageRef = useRef(state.page);
  studioPageRef.current = state.page;
  const [data, setData] = useState<StudioData>(() =>
    review && reviewData ? reviewData : emptyData,
  );
  // 任务轮询在定时器闭包里读取最新任务清单（含「加载更多」出来的历史任务）。
  const tasksRef = useRef(data.tasks);
  tasksRef.current = data.tasks;
  const [revision, setRevision] = useState(0);
  const [notice, setNotice] = useState("");
  const noticeTimerRef = useRef<number>(undefined);
  const [picker, setPicker] = useState<PickerKind>();
  const [livePanel, setLivePanel] = useState<LivePanel>();
  const [characterTarget, setCharacterTarget] = useState<{
    identityId: string;
    tab: "base" | "scenes";
  }>();
  const [handoffBatch, setHandoffBatch] = useState<GenerationBatch | null>(
    null,
  );
  const [generation, setGeneration] = useState<StudioTask["type"]>();
  const generationRef = useRef<StudioTask["type"] | undefined>(undefined);
  const generationDialogRevisionRef = useRef(0);
  const videoConfirmationRef = useRef<
    { diagnosisKey: string | undefined } | undefined
  >(undefined);
  const mountedRef = useRef(true);
  const [menuOpen, setMenuOpen] = useState(false);
  const menuButtonRef = useRef<HTMLButtonElement>(null);
  const closeMenu = () => {
    setMenuOpen(false);
    menuButtonRef.current?.focus();
  };
  const [sidebarCollapsed, setSidebarCollapsed] =
    useState(readSidebarCollapsed);
  const toggleSidebarCollapsed = () => {
    const next = !sidebarCollapsed;
    persistSidebarCollapsed(next);
    setSidebarCollapsed(next);
  };
  const [search, setSearch] = useState("");
  const [showSearch, setShowSearch] = useState(false);
  const [walletRevision, setWalletRevision] = useState(0);
  const walletRequestRef = useRef<{
    userId: string;
    revision: number;
  } | null>(null);
  const walletStore = customerAccount?.store ?? customerWallet?.store;
  const onWalletSessionExpired =
    customerAccount?.onSessionExpired ?? customerWallet?.onSessionExpired;
  const [walletSummary, setWalletSummary] = useState<WalletSummary>(() => ({
    walletStatus: review
      ? "ready"
      : walletStore || currentUser.role !== "customer"
        ? "loading"
        : "unknown",
    availableCredits: review ? 2680 : null,
  }));
  const retryWallet = useCallback(
    () => setWalletRevision((value) => value + 1),
    [],
  );
  const accountSummary: StudioAccountSummary = {
    ...walletSummary,
    retryWallet,
    retryProfile: customerAccount
      ? () => void customerAccount.onRefreshProfile()
      : undefined,
    profile: customerAccount?.profile ?? null,
    profileLoadError: customerAccount?.profileLoadError ?? "",
  };
  const [oralBudget, setOralBudget] = useState<{
    seconds: number;
    credits: number;
  }>();
  const [oralQuote, setOralQuote] = useState<OralPrice | null>(null);
  const [oralPriceFen, setOralPriceFen] = useState<number | null>(null);
  const [oralPriceCredits, setOralPriceCredits] = useState<number | null>(null);
  const [oralQuoteStatus, setOralQuoteStatus] = useState<QuoteStatus>("idle");
  const [oralQuoteError, setOralQuoteError] = useState("");
  const [oralQuoteRevision, setOralQuoteRevision] = useState(0);
  const [oralSubmitting, setOralSubmitting] = useState(false);
  // ---- 视频生成（C2 独立创作）----
  const [videoCapabilities, setVideoCapabilities] =
    useState<IndependentCapabilities>();
  const [videoCapabilitiesStatus, setVideoCapabilitiesStatus] = useState<
    "loading" | "ready" | "error"
  >(review ? "ready" : "loading");
  const [videoCapabilitiesRevision, setVideoCapabilitiesRevision] = useState(0);
  const [referenceAssetsPending, setReferenceAssetsPending] = useState(false);
  const [referenceAssetsError, setReferenceAssetsError] = useState(false);
  const [videoQuote, setVideoQuote] = useState<GenerationPriceQuote | null>(
    null,
  );
  const [videoQuoteStatus, setVideoQuoteStatus] = useState<QuoteStatus>("idle");
  const [videoQuoteError, setVideoQuoteError] = useState("");
  const [videoQuoteRevision, setVideoQuoteRevision] = useState(0);
  const [videoSubmitting, setVideoSubmitting] = useState(false);
  const [videoSubmitError, setVideoSubmitError] = useState("");
  const [videoSubmitRejected, setVideoSubmitRejected] = useState(false);
  const [videoRecovery, setVideoRecovery] =
    useState<DiagnosisVideoRecovery | null>(null);
  const [videoRecoveryError, setVideoRecoveryError] = useState("");
  const [videoRecoveryRevision, setVideoRecoveryRevision] = useState(0);
  const [generationVideoName, setGenerationVideoName] = useState("");
  const operationRef = useRef(0);
  const loadedPeopleRef = useRef(new Set<string>());
  const dataAccountRef = useRef(workspaceUser.id);
  const restoredAssetsRef = useRef<StudioAsset[]>([]);
  const oralSubmittingRef = useRef(false);
  const videoSubmittingRef = useRef(false);
  const oralSubmitAttemptRef = useRef(0);
  const videoSubmitAttemptRef = useRef(0);
  const oralSubmissionRef = useRef<SubmissionEnvelope | null>(null);
  const videoSubmissionRef = useRef<SubmissionEnvelope | null>(null);
  const currentUserRoleRef = useRef(currentUser.role);
  const permissionGenerationRef = useRef(0);
  // LEFTOVER-ON-OPEN：读回来但还没回填的上次草稿，等用户决定恢复还是放弃。
  const [restoreCandidate, setPendingRestore] = useState<
    (CloudDraftRestore & { accountId: string }) | null
  >(null);
  // 换号后的首帧仍可能留着旧 state，不能先替新账号记下「已提醒」。
  const pendingRestore =
    restoreCandidate?.accountId === currentUser.id ? restoreCandidate : null;
  // 提醒横幅每天只打扰一次、展示 5 秒后自动收起：草稿本身原样保留，当天
  // 不再重复提示，次日登录再提示一次。手动「恢复/放弃」不受影响。
  const [restorePromptVisible, setRestorePromptVisible] = useState(false);
  const [discardBusy, setDiscardBusy] = useState(false);
  const [restoreError, setRestoreError] = useState("");
  const [draftReadRevision, setDraftReadRevision] = useState(0);
  const [draftReadErrorAccount, setDraftReadErrorAccount] = useState<string>();
  if (currentUserRoleRef.current !== currentUser.role) {
    currentUserRoleRef.current = currentUser.role;
    permissionGenerationRef.current += 1;
    operationRef.current += 1;
    generationDialogRevisionRef.current += 1;
    oralSubmitAttemptRef.current += 1;
    videoSubmitAttemptRef.current += 1;
  }
  const notify = useCallback((message: string) => {
    window.clearTimeout(noticeTimerRef.current);
    setNotice(message);
    noticeTimerRef.current = window.setTimeout(() => setNotice(""), 3000);
  }, []);

  useEffect(() => () => window.clearTimeout(noticeTimerRef.current), []);

  useEffect(() => {
    const request = { userId: currentUser.id, revision: walletRevision };
    walletRequestRef.current = request;
    if (review) {
      setWalletSummary({
        walletStatus: "ready",
        availableCredits: 2680,
      });
      return;
    }
    if (!walletStore || !onWalletSessionExpired) {
      if (currentUser.role !== "customer") {
        setWalletSummary({ walletStatus: "loading", availableCredits: null });
        void getWallet()
          .then((wallet) => {
            if (request !== walletRequestRef.current) return;
            setWalletSummary({
              walletStatus: "ready",
              availableCredits: wallet.available_credits,
            });
          })
          .catch(() => {
            if (request !== walletRequestRef.current) return;
            setWalletSummary({ walletStatus: "error", availableCredits: null });
          });
        return () => {
          if (walletRequestRef.current === request) {
            walletRequestRef.current = null;
          }
        };
      }
      setWalletSummary({
        walletStatus: "unknown",
        availableCredits: null,
      });
      return;
    }
    setWalletSummary({
      walletStatus: "loading",
      availableCredits: null,
    });
    void walletStore
      .loadSessionToken()
      .then((token) => {
        if (request !== walletRequestRef.current) return null;
        if (!token) {
          onWalletSessionExpired();
          throw new Error("登录已失效");
        }
        return customerGetWallet({ kind: "session", token });
      })
      .then((wallet) => {
        if (!wallet || request !== walletRequestRef.current) return;
        setWalletSummary({
          walletStatus: "ready",
          availableCredits: wallet.available_credits,
        });
      })
      .catch(() => {
        if (request !== walletRequestRef.current) return;
        setWalletSummary({
          walletStatus: "error",
          availableCredits: null,
        });
      });
    return () => {
      if (walletRequestRef.current === request) walletRequestRef.current = null;
    };
  }, [
    currentUser.id,
    currentUser.role,
    onWalletSessionExpired,
    review,
    walletRevision,
    walletStore,
  ]);

  // ---- 云端草稿（C7）----
  // 编辑后防抖自动保存；恢复只在用户尚未做任何编辑时生效，绝不覆盖进行中的输入。
  const DRAFT_AUTOSAVE_DELAY_MS = 2000;
  const latestDraftRef = useRef(state.draft);
  generationRef.current = generation;
  const closeGenerationDialog = useCallback(() => {
    generationDialogRevisionRef.current += 1;
    generationRef.current = undefined;
    videoConfirmationRef.current = undefined;
    setGeneration(undefined);
  }, []);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      generationDialogRevisionRef.current += 1;
    };
  }, []);
  const draftTouchedRef = useRef(false);
  const draftSaveTimerRef = useRef<number | undefined>(undefined);
  // 云端草稿的服务端 revision（T35）：读取、保存、放弃都会刷新它；每次写入
  // 携带它做围栏，放弃后迟到的旧写在服务端必然错位 409。队列串行写入，所以
  // 这里在写入执行时（而非入队时）读取，天然取到前一次写入推进后的版本。
  const lastDraftRevisionRef = useRef<number | undefined>(undefined);

  const [cloudDraftQueue] = useState(() =>
    createCloudDraftQueue((draft: StudioDraft) => {
      const accountGeneration = draftAccountGenerationRef.current;
      const record = persistCloudDraft(draft, lastDraftRevisionRef.current);
      return record.then((saved) => {
        if (accountGeneration === draftAccountGenerationRef.current)
          lastDraftRevisionRef.current = saved.revision;
      });
    }),
  );
  const saveOperationRef = useRef(0);
  const saveMountedRef = useRef(false);
  const saveAccountRef = useRef(currentUser.id);
  const draftAccountGenerationRef = useRef(0);
  const savePermissionGenerationRef = useRef(permissionGenerationRef.current);
  const saveScopeRef = useRef(savedDraftScope(currentUser.id, state.draft));
  const renderedSaveScope = savedDraftScope(currentUser.id, state.draft);
  const renderedPermissionGeneration = permissionGenerationRef.current;
  useLayoutEffect(() => {
    if (
      saveAccountRef.current === currentUser.id &&
      saveScopeRef.current === renderedSaveScope &&
      savePermissionGenerationRef.current === renderedPermissionGeneration
    )
      return;
    if (saveAccountRef.current !== currentUser.id) {
      // 单独记录换号，既挡住 A→B→A 的旧回执，也不把普通编辑当成换号。
      draftAccountGenerationRef.current += 1;
      lastDraftRevisionRef.current = undefined;
      setDiscardBusy(false);
    }
    if (
      saveAccountRef.current !== currentUser.id ||
      currentUserRoleRef.current === "auditor"
    ) {
      draftTouchedRef.current = false;
    }
    window.clearTimeout(draftSaveTimerRef.current);
    draftSaveTimerRef.current = undefined;
    saveAccountRef.current = currentUser.id;
    saveScopeRef.current = renderedSaveScope;
    savePermissionGenerationRef.current = renderedPermissionGeneration;
    saveOperationRef.current += 1;
  }, [currentUser.id, renderedPermissionGeneration, renderedSaveScope]);
  const referenceAssetsRequestRef = useRef(0);
  const referenceAssetsDraftRef = useRef<StudioDraft | undefined>(undefined);
  useEffect(() => {
    saveMountedRef.current = true;
    return () => {
      saveMountedRef.current = false;
      saveOperationRef.current += 1;
      window.clearTimeout(draftSaveTimerRef.current);
    };
  }, []);
  const persistCloudDraftForScope = useCallback(
    (draft: StudioDraft, accountId: string, isCurrent: () => boolean) =>
      cloudDraftQueue.persist(
        savedDraftScope(accountId, draft),
        draft,
        accountId,
        isCurrent,
      ),
    [cloudDraftQueue],
  );
  const scheduleDraftSave = useCallback(
    (draft: StudioDraft) => {
      if (review || currentUserRoleRef.current === "auditor") return;
      const accountId = currentUser.id;
      const expectedScope = savedDraftScope(accountId, draft);
      const operation = saveOperationRef.current;
      const permissionGeneration = permissionGenerationRef.current;
      window.clearTimeout(draftSaveTimerRef.current);
      draftSaveTimerRef.current = window.setTimeout(() => {
        if (
          !saveMountedRef.current ||
          currentUserRoleRef.current === "auditor" ||
          permissionGenerationRef.current !== permissionGeneration ||
          operation !== saveOperationRef.current ||
          accountId !== saveAccountRef.current ||
          expectedScope !== saveScopeRef.current
        )
          return;
        void persistCloudDraftForScope(draft, accountId, () =>
          Boolean(
            saveMountedRef.current &&
              currentUserRoleRef.current !== "auditor" &&
              permissionGenerationRef.current === permissionGeneration &&
              operation === saveOperationRef.current &&
              accountId === saveAccountRef.current &&
              expectedScope === saveScopeRef.current,
          ),
        ).catch((cause: unknown) => {
          if (
            saveMountedRef.current &&
            currentUserRoleRef.current !== "auditor" &&
            permissionGenerationRef.current === permissionGeneration &&
            operation === saveOperationRef.current &&
            accountId === saveAccountRef.current &&
            expectedScope === saveScopeRef.current
          ) {
            const code = (cause as { code?: string } | null)?.code;
            if (code === "STUDIO_DRAFT_TOMBSTONED") {
              // 云端刚被放弃（T35 墓碑围栏）：本窗口停止自动保存，内容留在本机，
              // 不再对每次编辑重复撞 409。
              saveOperationRef.current += 1;
              notify("云端草稿刚被放弃，本次修改只保留在本机。");
              return;
            }
            if (code === "STUDIO_DRAFT_CONFLICT") {
              saveOperationRef.current += 1;
              notify("云端草稿已在其他窗口更新，本窗口暂停自动保存。");
              return;
            }
            notify("云端草稿保存失败，内容仍在本机，请稍后继续编辑。");
          }
        });
      }, DRAFT_AUTOSAVE_DELAY_MS);
    },
    [review, currentUser.id, notify, persistCloudDraftForScope],
  );

  useEffect(() => {
    if (currentUser.role !== "auditor") return;
    window.clearTimeout(draftSaveTimerRef.current);
    draftSaveTimerRef.current = undefined;
    generationRef.current = undefined;
    oralSubmissionRef.current = null;
    videoSubmissionRef.current = null;
    setVideoRecovery(null);
    oralSubmittingRef.current = false;
    videoSubmittingRef.current = false;
    setPicker(undefined);
    setGeneration(undefined);
    setOralSubmitting(false);
    setVideoSubmitting(false);
  }, [currentUser.role]);

  const restoreDraftAssets = useCallback(
    async (draft: StudioDraft) => {
      const request = ++referenceAssetsRequestRef.current;
      referenceAssetsDraftRef.current = draft;
      setReferenceAssetsPending(true);
      setReferenceAssetsError(false);
      try {
        const restored = await loadDraftMaterials(draft);
        if (
          request !== referenceAssetsRequestRef.current ||
          latestDraftRef.current.id !== draft.id
        )
          return;
        setReferenceAssetsPending(false);
        restoredAssetsRef.current = restored.assets;
        setData((previous) => ({
          ...previous,
          assets: mergeStudioAssets(previous.assets, restored.assets),
        }));
        if (restored.unavailableIds.length) {
          notify("草稿已恢复，部分原素材已不可用，请重新选择。");
        }
      } catch {
        if (
          request !== referenceAssetsRequestRef.current ||
          latestDraftRef.current.id !== draft.id
        )
          return;
        setReferenceAssetsPending(false);
        setReferenceAssetsError(true);
      }
    },
    [notify],
  );

  const retryReferenceAssets = useCallback(() => {
    const draft = referenceAssetsDraftRef.current;
    if (!draft || draft.id !== latestDraftRef.current.id) return;
    void restoreDraftAssets(draft);
  }, [restoreDraftAssets]);

  // Draft recovery is opt-in. A transient read failure is not an empty draft.
  useEffect(() => {
    void draftReadRevision;
    if (review) return;
    const role = currentUser.role;
    let active = true;
    const permission = permissionGenerationRef.current;
    const current = () =>
      active &&
      role === currentUserRoleRef.current &&
      permission === permissionGenerationRef.current;
    const previousRevision = lastDraftRevisionRef.current;
    setPendingRestore(null);
    setRestoreError("");
    setDraftReadErrorAccount(undefined);
    void loadCloudDraft()
      .then((restore) => {
        if (!current() || lastDraftRevisionRef.current !== previousRevision)
          return;
        lastDraftRevisionRef.current = restore ? restore.revision : undefined;
        if (!restore || draftTouchedRef.current) return;
        const route = studioRouteFromHash(window.location.hash);
        if (
          route.copyAnchor &&
          route.copyAnchor === draftCopyAnchor(restore.draft)
        ) {
          const draft = normalizeOralDraft(restore.draft);
          latestDraftRef.current = draft;
          setState((previous) => ({ ...previous, draft }));
          void restoreDraftAssets(draft);
        } else if (shouldPromptRestore(restore)) {
          setPendingRestore({ ...restore, accountId: currentUser.id });
        }
      })
      .catch(() => {
        if (current()) setDraftReadErrorAccount(currentUser.id);
      });
    void loadSavedScriptList()
      .then((saved) => {
        if (current() && saved.length)
          setState((previous) => ({ ...previous, savedScripts: saved }));
      })
      .catch(() => {});
    return () => {
      active = false;
      referenceAssetsRequestRef.current += 1;
    };
  }, [
    review,
    currentUser.id,
    currentUser.role,
    draftReadRevision,
    restoreDraftAssets,
  ]);

  // 「上次未完成的工作」提醒：每天只展示一次、5 秒后自动收起。展示即记账
  // （localStorage 存当天日期），手动「恢复/放弃」与自动收起都算已提醒；
  // 草稿本体不动，次日登录再次提示。
  useEffect(() => {
    if (review || !pendingRestore) {
      setRestorePromptVisible(false);
      return;
    }
    const todayKey = () => {
      const now = new Date();
      return `${now.getFullYear()}-${now.getMonth() + 1}-${now.getDate()}`;
    };
    const storageKey = `studio.restorePrompt.lastShown/${encodeURIComponent(currentUser.id)}`;
    const lastShownDay = window.localStorage.getItem(storageKey);
    if (lastShownDay === todayKey()) {
      setRestorePromptVisible(false);
      return;
    }
    window.localStorage.setItem(storageKey, todayKey());
    setRestorePromptVisible(true);
    const timer = window.setTimeout(
      () => setRestorePromptVisible(false),
      5_000,
    );
    return () => window.clearTimeout(timer);
  }, [review, pendingRestore, currentUser.id]);

  /** 已排队/在途的自动保存必须先作废，否则删掉云端那行之后，
   * 迟到的一次 PUT 会把同一份旧草稿原样写回来。 */
  const cancelPendingDraftSave = useCallback(() => {
    window.clearTimeout(draftSaveTimerRef.current);
    draftSaveTimerRef.current = undefined;
    saveOperationRef.current += 1;
  }, []);

  /** 放弃上次内容：云端那一行与本地未保存文本一起清。
   * T35：DELETE 返回墓碑版本号后才有资格作废排队中的写入——放弃失败时保留
   * 自动保存能力（用户被告知重试），放弃成功后在途/排队的旧写全部静默吞掉，
   * 不再把旧内容写回服务端（真正的写回由服务端墓碑围栏兜底拒绝）。 */
  const discardStoredDraft = useCallback(async () => {
    cancelPendingDraftSave();
    const accountGeneration = draftAccountGenerationRef.current;
    const revision = await discardCloudDraft();
    cloudDraftQueue.discard(currentUser.id);
    if (
      mountedRef.current &&
      accountGeneration === draftAccountGenerationRef.current
    )
      lastDraftRevisionRef.current = revision;
    clearCreationDraftResidue(currentUser.id);
  }, [cancelPendingDraftSave, cloudDraftQueue, currentUser.id]);

  /** 页面级重来入口（复刻页「开始新的复刻」等）用的放弃：即发即忘，
   * 失败只提示，不阻塞页面自己的清空动作。 */
  const discardSavedDraft = () => {
    if (review || currentUserRoleRef.current === "auditor") return;
    const accountGeneration = draftAccountGenerationRef.current;
    draftTouchedRef.current = false;
    setPendingRestore(null);
    void discardStoredDraft().catch(() => {
      if (
        mountedRef.current &&
        accountGeneration === draftAccountGenerationRef.current
      )
        notify("云端上次内容未能清除，请稍后重试。");
    });
  };

  const acceptPendingRestore = () => {
    const restore = pendingRestore;
    if (!restore) return;
    setPendingRestore(null);
    setRestoreError("");
    lastDraftRevisionRef.current = restore.revision;
    const draft = normalizeOralDraft(restore.draft);
    latestDraftRef.current = draft;
    setState((previous) => {
      const next = { ...previous, draft };
      window.history.replaceState(null, "", studioHashForState(next));
      return next;
    });
    notify("已恢复上次云端草稿，请核对内容并确认终稿。");
    void restoreDraftAssets(draft);
  };

  // 放弃只删「上次存下的那份」，不动用户这次已经敲进去的内容——
  // 提示还挂着时用户完全可能已经开始写新的了。
  const discardPendingRestore = () => {
    if (currentUserRoleRef.current === "auditor" || discardBusy) return;
    const accountGeneration = draftAccountGenerationRef.current;
    const isCurrentAccount = () =>
      mountedRef.current &&
      accountGeneration === draftAccountGenerationRef.current;
    setDiscardBusy(true);
    setRestoreError("");
    void discardStoredDraft()
      .then(() => {
        if (!isCurrentAccount()) return;
        setPendingRestore(null);
        notify("上次内容已清除，这次从空白开始。");
      })
      .catch(() => {
        if (isCurrentAccount())
          setRestoreError("未能清除上次内容，请检查网络后重试。");
      })
      .finally(() => {
        if (isCurrentAccount()) setDiscardBusy(false);
      });
  };
  // 自动保存始终跟随最新草稿：导入项目、任务快照回填等不经 patchDraft 的
  // 路径也在这里并入追踪。
  useEffect(() => {
    latestDraftRef.current = state.draft;
    const restoringDraft = referenceAssetsDraftRef.current;
    if (restoringDraft && restoringDraft.id !== state.draft.id) {
      referenceAssetsRequestRef.current += 1;
      referenceAssetsDraftRef.current = undefined;
      setReferenceAssetsPending(false);
      setReferenceAssetsError(false);
    }
    if (draftTouchedRef.current) scheduleDraftSave(state.draft);
  }, [state.draft, scheduleDraftSave]);
  // 获取服务端按秒预算；按实际成功时长结算，最多扣受理时预留的积分。
  useEffect(() => {
    void oralQuoteRevision;
    setOralQuote(null);
    if (review || generation !== "数字人口播") {
      setOralPriceFen(null);
      setOralQuoteStatus("idle");
      setOralQuoteError("");
      return;
    }
    let active = true;
    setOralPriceFen(null);
    setOralQuoteStatus("loading");
    setOralQuoteError("");
    void getOralPrice({ script_text: state.draft.script.text })
      .then((price) => {
        if (active) {
          if (!isCurrentQuote(price)) {
            setOralQuoteStatus("error");
            setOralQuoteError("口播报价已失效，请重新获取并确认。");
            return;
          }
          setOralQuote(price);
          setOralPriceFen(price.unit_price_fen);
          setOralPriceCredits(price.unit_credits ?? null);
          setOralBudget(
            price.budget_seconds !== undefined &&
              price.estimated_credits !== undefined
              ? {
                  seconds: price.budget_seconds,
                  credits: price.estimated_credits,
                }
              : undefined,
          );
          setOralQuoteStatus("ready");
        }
      })
      .catch((cause: unknown) => {
        if (active) {
          setOralPriceFen(null);
          setOralQuoteStatus("error");
          setOralQuoteError(
            customerVisibleErrorMessage(cause, "口播报价读取失败，请重试。"),
          );
        }
      });
    return () => {
      active = false;
    };
  }, [review, generation, oralQuoteRevision, state.draft.script.text]);

  const retryOralQuote = useCallback(
    () => setOralQuoteRevision((value) => value + 1),
    [],
  );

  // 视频生成能力探测（扩展模式是否开放、单批上限）；审核模式不探测。
  // biome-ignore lint/correctness/useExhaustiveDependencies: 修订号专门用于用户点击后重新发起能力请求。
  useEffect(() => {
    if (review) return;
    let active = true;
    setVideoCapabilities(undefined);
    setVideoCapabilitiesStatus("loading");
    void getIndependentCapabilities()
      .then((capabilities) => {
        if (active) {
          setVideoCapabilities(capabilities);
          setVideoCapabilitiesStatus("ready");
        }
      })
      .catch(() => {
        if (active) {
          setVideoCapabilities(undefined);
          setVideoCapabilitiesStatus("error");
        }
      });
    return () => {
      active = false;
    };
  }, [review, videoCapabilitiesRevision]);

  const retryVideoCapabilities = useCallback(
    () => setVideoCapabilitiesRevision((value) => value + 1),
    [],
  );

  // 视频生成确认弹窗：按分辨率/时长/条数拉取按秒报价；草稿参数变化自动刷新。
  // P1-4：与提交/报价同源钳位（4–30，2K 恒 15），三处不得再出现「非法 → 8」旁路。
  const videoResolution: GenerationQuoteInput["resolution"] =
    state.draft.resolution === "2K" ? "2K" : "768P";
  const videoDurationMax = customerDurationMax(
    videoCapabilities,
    videoResolution,
  );
  const videoDuration = normalizeCustomerDuration(
    state.draft.duration,
    videoDurationMax,
  );
  const videoCount =
    state.draft.count === 2 || state.draft.count === 4 ? state.draft.count : 1;
  const currentVideoQuoteInput: GenerationQuoteInput = {
    resolution: videoResolution,
    duration_seconds: videoDuration,
    quantity: videoCount,
  };
  const displayedDiagnosisVideoKey = diagnosisVideoConfirmationKey(
    currentUser.id,
    state.page,
    state.draft,
    currentVideoQuoteInput,
  );
  const diagnosisVideoConfirmationChanged =
    generation === "视频生成" &&
    videoConfirmationRef.current?.diagnosisKey !== displayedDiagnosisVideoKey;
  useEffect(() => {
    if (!diagnosisVideoConfirmationChanged) return;
    closeGenerationDialog();
    notify(DIAGNOSIS_CONFIRMATION_CHANGED);
  }, [closeGenerationDialog, diagnosisVideoConfirmationChanged, notify]);
  const videoQuoteReady =
    videoQuoteStatus === "ready" &&
    quoteMatchesInput(videoQuote, currentVideoQuoteInput);
  const diagnosisDraftId = state.draft.diagnosisAnalysis?.confirmationDraftId;
  const diagnosisPromptId = state.draft.finalSnapshot?.versionId;
  const canQuoteVideo =
    displayedDiagnosisVideoKey === undefined ||
    videoRecovery?.status === "empty";
  const canReplayDiagnosisVideo = videoRecovery?.status === "pending";
  const recoveredVideo = videoRecovery?.status === "accepted";
  const refreshVideoRecovery = useCallback(() => {
    setVideoRecovery(null);
    setVideoRecoveryError("");
    setVideoRecoveryRevision((value) => value + 1);
  }, []);
  useEffect(() => {
    void videoRecoveryRevision;
    if (
      review ||
      generation !== "视频生成" ||
      !displayedDiagnosisVideoKey ||
      diagnosisVideoConfirmationChanged
    )
      return;
    if (!diagnosisDraftId || !diagnosisPromptId) {
      setVideoRecoveryError("此草稿缺少诊断作品确认，请返回诊断报告重新确认。");
      return;
    }
    let active = true;
    void readDiagnosisVideoRecovery(diagnosisDraftId, diagnosisPromptId)
      .then((recovery) => {
        if (active) setVideoRecovery(recovery);
      })
      .catch((cause: unknown) => {
        if (active)
          setVideoRecoveryError(
            customerVisibleErrorMessage(
              cause,
              "暂时无法核对原视频提交，请重试。",
            ),
          );
      });
    return () => {
      active = false;
    };
  }, [
    diagnosisDraftId,
    diagnosisPromptId,
    diagnosisVideoConfirmationChanged,
    displayedDiagnosisVideoKey,
    generation,
    review,
    videoRecoveryRevision,
  ]);
  // 套餐折扣（后端「取更优」后随报价带出）：费用行标注折后口径。
  const videoQuoteDiscountZhe = videoQuoteReady
    ? formatDiscountZhe(videoQuote?.discount_rate)
    : null;
  const videoQuoteDiscountSource = videoQuoteReady
    ? discountSourceLabel(videoQuote?.discount_source)
    : null;
  // 长档费率可由后台独立配置，不能用固定倍数替代当前报价。
  const videoQuoteTierNote =
    videoQuoteReady && videoQuote?.price_tier === "16-30s"
      ? "长视频档独立定价，按输出秒数和生成数量计费"
      : null;
  const videoQuoteDiscountNote = videoQuoteDiscountZhe
    ? `已享${videoQuoteDiscountZhe}优惠${videoQuoteDiscountSource ? `（${videoQuoteDiscountSource}）` : ""}`
    : null;
  useEffect(() => {
    void videoQuoteRevision;
    if (review || generation !== "视频生成" || !canQuoteVideo) {
      setVideoQuote(null);
      setVideoQuoteStatus("idle");
      setVideoQuoteError("");
      return;
    }
    let active = true;
    setVideoQuote(null);
    setVideoQuoteStatus("loading");
    setVideoQuoteError("");
    const input = {
      resolution: videoResolution,
      duration_seconds: videoDuration,
      quantity: videoCount,
    };
    void getGenerationPriceQuote(input)
      .then((quote) => {
        if (!active) return;
        if (!quoteMatchesInput(quote, input)) {
          setVideoQuoteStatus("error");
          setVideoQuoteError("视频报价参数与当前生成参数不一致，请重新获取。");
          return;
        }
        setVideoQuote(quote);
        setVideoQuoteStatus("ready");
      })
      .catch((cause: unknown) => {
        if (active) {
          setVideoQuote(null);
          setVideoQuoteStatus("error");
          setVideoQuoteError(
            customerVisibleErrorMessage(cause, "视频报价读取失败，请重试。"),
          );
        }
      });
    return () => {
      active = false;
    };
  }, [
    canQuoteVideo,
    review,
    generation,
    videoDuration,
    videoResolution,
    videoCount,
    videoQuoteRevision,
  ]);

  const retryVideoQuote = useCallback(
    () => setVideoQuoteRevision((value) => value + 1),
    [],
  );

  useEffect(
    () =>
      watchQuoteExpiry(videoQuote, () => {
        setVideoQuote(null);
        setVideoQuoteStatus("error");
        setVideoQuoteError("视频报价已过期，请重新获取并确认后再提交。");
      }),
    [videoQuote],
  );

  useEffect(
    () =>
      watchQuoteExpiry(oralQuote, () => {
        setOralQuote(null);
        setOralQuoteStatus("error");
        setOralQuoteError("口播报价已过期，请重新获取并确认后再提交。");
      }),
    [oralQuote],
  );

  const submitOralTask = async () => {
    if (currentUserRoleRef.current === "auditor") {
      notify("当前账号为只读权限，不能提交生成。");
      return;
    }
    if (
      oralSubmittingRef.current ||
      generationRef.current !== "数字人口播" ||
      oralQuoteStatus !== "ready" ||
      oralPriceFen === null ||
      !isCurrentQuote(oralQuote)
    ) {
      if (!oralSubmittingRef.current) {
        setOralQuoteStatus("error");
        setOralQuoteError("请重新获取并确认口播报价后再提交。");
        notify("请先取得有效口播报价后再提交。");
      }
      return;
    }
    const dialogRevision = generationDialogRevisionRef.current;
    const permissionGeneration = permissionGenerationRef.current;
    const attempt = ++oralSubmitAttemptRef.current;
    const draft = latestDraftRef.current;
    const draftFingerprint = JSON.stringify(draft);
    const page = studioPageRef.current;
    const stillAuthorized = () =>
      mountedRef.current &&
      currentUserRoleRef.current !== "auditor" &&
      permissionGenerationRef.current === permissionGeneration;
    const isCurrent = () =>
      stillAuthorized() &&
      generationDialogRevisionRef.current === dialogRevision &&
      generationRef.current === "数字人口播" &&
      studioPageRef.current === page &&
      JSON.stringify(latestDraftRef.current) === draftFingerprint;
    oralSubmittingRef.current = true;
    setOralSubmitting(true);
    try {
      const input = buildOralInput(draft);
      const request = {
        identityId: input.ipId,
        avatarId: input.avatarId,
        title: draft.script.title.trim() || "未命名口播",
        mode: "TTS" as const,
        voiceId: input.voiceId,
        scriptText: draft.script.text,
        ...(input.subtitles ? { subtitle: ORAL_SUBTITLE_PRESET } : {}),
      };
      const fingerprint = JSON.stringify(request);
      if (oralSubmissionRef.current?.fingerprint !== fingerprint) {
        oralSubmissionRef.current = {
          fingerprint,
          key: crypto.randomUUID(),
        };
      }
      const result = await createOralTask({
        ...request,
        idempotencyKey: oralSubmissionRef.current.key,
        quoteToken: oralQuote.quote_token,
        maxCredits: oralQuote.max_credits,
      });
      // 权限类失效（卸载、切成只读审计员、权限世代变化）仍然完全静默，不能给
      // 已失去权限的会话弹提示或跳转。
      if (!stillAuthorized()) return;
      if (isCurrent()) {
        oralSubmissionRef.current = null;
        closeGenerationDialog();
        if (result.status === "FAILED") {
          notify("口播任务提交未成功，请核对素材后重试。");
        } else {
          notify("口播任务已提交，可在任务中心查看进度。");
          navigate("tasks");
          refresh();
        }
      } else if (result.status !== "FAILED") {
        // 仅界面上下文变了（弹窗被关闭重开、草稿被改）：服务端已受理并预扣，
        // 不能静默吞掉（FIX-11）。保留幂等键：同内容再次提交会回放原任务而不是
        // 重复扣费；内容改了则指纹不同，本来就是一次新的提交。
        notify("口播任务已提交，可在任务中心查看进度。");
        refresh();
      }
    } catch (cause: unknown) {
      if (isCurrent()) {
        notify(
          customerVisibleErrorMessage(cause, "口播任务提交失败，请稍后重试。"),
        );
        if (isQuoteRejection(cause)) {
          setOralQuote(null);
          setOralQuoteStatus("error");
          setOralQuoteError("报价已改变或过期，请重新获取并确认后再提交。");
        }
        // 服务端已给出需要多少积分；把钱包侧栏一并打开，省掉用户自己找入口。
        if (isInsufficientCredits(cause)) openLive("wallet");
      }
    } finally {
      if (oralSubmitAttemptRef.current === attempt) {
        oralSubmittingRef.current = false;
        setOralSubmitting(false);
      }
    }
  };
  const refresh = useCallback(() => {
    setRevision((value) => value + 1);
    setWalletRevision((value) => value + 1);
  }, []);

  // 一句话需求 → 标准六段式：复用服务端提示词优化（按次计费），提交被结构
  // 门禁拦下时由 submitVideoTask 自动调用一次。
  const autoOptimizeReferencePrompt = async (
    draft: StudioDraft,
  ): Promise<string | null> => {
    let result = await createPromptOptimization({
      route: "reference",
      duration_seconds: normalizeCustomerDuration(
        draft.duration,
        customerDurationMax(
          videoCapabilities,
          draft.resolution === "2K" ? "2K" : "768P",
        ),
      ),
      ratio: draft.ratio as GenerationRatio,
      resolution: draft.resolution === "2K" ? "2K" : "768P",
      project_id: draft.projectId ?? null,
      references: draft.referenceIds.map((assetId) => ({
        asset_id: assetId,
        purpose: draft.referencePurposes?.[assetId] || "unspecified",
      })),
      prompt_text: draft.referencePrompt ?? "",
      idempotency_key: crypto.randomUUID(),
      editor_revision: 1,
    });
    const deadline = Date.now() + 12 * 60 * 1000;
    while (result.status === "PENDING" || result.status === "RUNNING") {
      if (Date.now() > deadline)
        throw new Error("优化任务超时，请稍后手动重试。");
      await new Promise((resolve) => setTimeout(resolve, 1500));
      result = await getPromptOptimization(result.task_id);
    }
    if (result.status !== "SUCCEEDED") return null;
    return result.result?.prompt_text ?? null;
  };

  const referenceDraftError = (draft: StudioDraft): string | undefined => {
    if (referenceAssetsPending) return "草稿参考图仍在恢复，请稍后重试。";
    if (referenceAssetsError) return "草稿参考图读取失败，请先重试。";
    if (videoCapabilitiesStatus === "error")
      return "视频生成能力读取失败，请先重试。";
    if (!videoCapabilities) return "视频生成能力尚未读取完成，请稍后重试。";
    if (!videoCapabilities.r2v_enabled) return "该模式暂未开放，敬请期待。";
    const validation = validateReferences(
      draft.referenceIds,
      [...data.assets, ...data.materials],
      {
        maxReferenceImages: videoCapabilities.max_reference_images,
        maxReferenceVideos: videoCapabilities.max_reference_videos,
        maxReferenceAudios: videoCapabilities.max_reference_audios,
      },
    );
    if (validation.issues[0]) return validation.issues[0];
    if (validation.referenceIds.length === 0) return "请至少选择一个参考素材";
    return undefined;
  };

  const submitVideoTask = async (autoOptimizeRetried = false) => {
    if (currentUserRoleRef.current === "auditor") {
      notify("当前账号为只读权限，不能提交生成。");
      return;
    }
    if (videoSubmittingRef.current || generationRef.current !== "视频生成")
      return;
    const draft = latestDraftRef.current;
    if (draft.replicaPreparationPending) {
      notify("请先完成复刻准备并交接新提示词与采用首帧。");
      return;
    }
    const draftFingerprint = JSON.stringify(draft);
    const page = studioPageRef.current;
    const dialogRevision = generationDialogRevisionRef.current;
    const permissionGeneration = permissionGenerationRef.current;
    const attempt = ++videoSubmitAttemptRef.current;
    const accountGeneration = draftAccountGenerationRef.current;
    const stillAuthorized = () =>
      mountedRef.current &&
      currentUserRoleRef.current !== "auditor" &&
      permissionGenerationRef.current === permissionGeneration &&
      draftAccountGenerationRef.current === accountGeneration;
    const isCurrent = () =>
      stillAuthorized() &&
      generationDialogRevisionRef.current === dialogRevision &&
      generationRef.current === "视频生成" &&
      studioPageRef.current === page &&
      JSON.stringify(latestDraftRef.current) === draftFingerprint;
    if (draft.promptBindingsStale) {
      notify("请先核对当前提示词与参考素材的绑定。");
      return;
    }
    const quoteInput = videoQuoteInput(
      draft,
      customerDurationMax(
        videoCapabilities,
        draft.resolution === "2K" ? "2K" : "768P",
      ),
    );
    const diagnosisKey = diagnosisVideoConfirmationKey(
      currentUser.id,
      page,
      draft,
      quoteInput,
    );
    if (videoConfirmationRef.current?.diagnosisKey !== diagnosisKey) {
      closeGenerationDialog();
      notify(DIAGNOSIS_CONFIRMATION_CHANGED);
      return;
    }
    if (!canQuoteVideo) return;
    const currentQuote =
      videoQuoteStatus === "ready" && quoteMatchesInput(videoQuote, quoteInput)
        ? videoQuote
        : null;
    if (!currentQuote) {
      setVideoQuoteStatus("error");
      setVideoQuoteError("请重新获取并确认当前参数的视频报价后再提交。");
      notify("请先取得与当前参数一致的视频报价后再提交。");
      return;
    }
    videoSubmittingRef.current = true;
    setVideoSubmitting(true);
    setVideoSubmitError("");
    setVideoSubmitRejected(false);
    let submissionStarted = false;
    let registrationStarted = false;
    try {
      const mode = resolveVideoMode(
        state.page,
        Boolean(draft.firstFrameId),
        Boolean(draft.tailFrameId),
      );
      if (mode === "l2v")
        throw new Error("仅尾帧生成尚待验证，可先编辑或优化提示词。");
      if (mode === "r2v") {
        const error = referenceDraftError(draft);
        if (error) throw new Error(error);
      }
      const request = {
        display_name: generationVideoName.trim() || "未命名视频",
        mode,
        prompt_text:
          mode === "r2v"
            ? constrainReferenceVideoPrompt(draft.referencePrompt ?? "")
            : draft.prompt,
        first_frame_asset_id:
          mode === "i2v" ? (draft.firstFrameId ?? null) : null,
        last_frame_asset_id:
          mode === "i2v" && videoCapabilities?.last_frame_enabled !== false
            ? (draft.tailFrameId ?? null)
            : null,
        reference_asset_ids: mode === "r2v" ? draft.referenceIds : [],
        output_duration_seconds: normalizeCustomerDuration(
          draft.duration,
          customerDurationMax(
            videoCapabilities,
            draft.resolution === "2K" ? "2K" : "768P",
          ),
        ),
        resolution:
          draft.resolution === "2K" ? ("2K" as const) : ("768P" as const),
        ratio: resolveSubmittedRatio(mode, draft.ratio),
        quantity: draft.count === 2 || draft.count === 4 ? draft.count : 1,
        provider: defaultBatchProvider(),
      };
      let result: GenerationBatch;
      if (draft.diagnosisAnalysis) {
        const originId = draft.diagnosisAnalysis.confirmationDraftId;
        if (!originId || !diagnosisKey)
          throw new Error("此草稿缺少诊断作品确认，请返回诊断报告重新确认。");
        const scope = diagnosisVideoPromptScope(draft);
        if (!scope || mode !== "i2v") {
          throw new Error("请回到复刻台核对本次诊断的首帧、分镜和终稿。");
        }
        const saved = await getLatestGenerationPrompt(
          draft.diagnosisAnalysis.projectId,
          scope,
        );
        if (!isCurrent()) return;
        const version = saved.version;
        const snapshot = draft.finalSnapshot;
        if (
          saved.stale ||
          !version ||
          !snapshot ||
          version.id !== snapshot.versionId ||
          !diagnosisVideoPromptScope({
            ...draft,
            finalSnapshot: { ...snapshot, promptVersion: version },
          }) ||
          version.payload.output_duration_seconds !==
            request.output_duration_seconds ||
          version.payload.resolution !== request.resolution ||
          version.payload.ratio !== request.ratio
        ) {
          throw new Error("已确认的终稿或规格已变化，请回到复刻台重新合成。");
        }
        const video = {
          ...request,
          idempotency_key: crypto.randomUUID(),
          quote_token: currentQuote.quote_token,
          max_credits: currentQuote.max_credits,
        };
        // 恢复云稿时需要能找到原回执，先保存绑定和名称再登记付费确认。
        await persistCloudDraftForScope(
          { ...draft, videoName: request.display_name },
          currentUser.id,
          isCurrent,
        );
        if (!isCurrent()) return;
        registrationStarted = true;
        const receipt = await registerDiagnosisVideoReceipt(
          originId,
          version.id,
          video,
        );
        if (!receipt.receipt_id)
          throw new Error("视频确认凭证未返回，请核对原提交。");
        if (!isCurrent()) return;
        submissionStarted = true;
        result = await submitDiagnosisVideoReceipt(receipt.receipt_id, video);
      } else {
        const fingerprint = JSON.stringify(request);
        if (videoSubmissionRef.current?.fingerprint !== fingerprint) {
          videoSubmissionRef.current = {
            fingerprint,
            key: crypto.randomUUID(),
          };
        }
        submissionStarted = true;
        result = await createIndependentVideoTask({
          ...request,
          idempotency_key: videoSubmissionRef.current.key,
          quote_token: currentQuote.quote_token,
          max_credits: currentQuote.max_credits,
        });
      }
      if (!stillAuthorized()) return;
      if (isCurrent()) {
        videoSubmissionRef.current = null;
        closeGenerationDialog();
        patchDraft({
          videoBatchId: result.id,
          videoName: request.display_name,
        });
        notify("视频生成任务已提交，可在预览区查看进度。");
        refresh();
      } else {
        // 同口播：任务已创建并预扣，界面上下文变了也要告知用户（FIX-11）；
        // 保留幂等键，同参数再次提交回放原批次。
        notify("视频生成任务已提交，可在任务中心查看进度。");
        refresh();
      }
    } catch (cause: unknown) {
      if (isCurrent()) {
        // 参考生视频「一句话需求直接生成」：结构门禁（422）拦下后自动按参考
        // 素材生成标准六段式提示词（含 1 次优化计费，已 notify），然后重提一次；
        // 仍不成立才交回常规错误处理，避免用户手动来回点。
        const retryMode = resolveVideoMode(
          page,
          Boolean(draft.firstFrameId),
          Boolean(draft.tailFrameId),
        );
        const { code: errorCode, status: errorStatus } = (cause ?? {}) as {
          code?: string;
          status?: number;
        };
        if (
          !autoOptimizeRetried &&
          retryMode === "r2v" &&
          errorStatus === 422 &&
          (errorCode === "H3_STRUCTURE_INVALID" ||
            errorCode === "SHOT_SEQUENCE_INVALID")
        ) {
          notify(
            "提示词还不是标准六段式：正在按参考素材自动生成标准提示词（含 1 次提示词优化计费），完成后自动提交。",
          );
          // 释放提交锁：重提发生在本次尝试的 catch 里，锁还握在本次手上，
          // 不先放掉会在 submitVideoTask 的并发守卫处静默返回。
          videoSubmittingRef.current = false;
          setVideoSubmitting(false);
          try {
            const optimized = await autoOptimizeReferencePrompt(draft);
            if (!isCurrent()) return;
            if (optimized) {
              patchDraft({ referencePrompt: optimized });
              void submitVideoTask(true);
              return;
            }
            notify(
              "自动优化未能生成标准提示词，请手动点击「生成标准提示词」后重试。",
            );
          } catch (optimizeCause: unknown) {
            notify(
              customerVisibleErrorMessage(
                optimizeCause,
                "自动优化失败，请手动生成标准提示词后再提交。",
              ),
            );
          }
        }
        const message = customerVisibleErrorMessage(
          cause,
          "视频生成任务提交失败，请稍后重试。",
        );
        setVideoSubmitError(message);
        // Validation runs before task creation and billing; transport errors
        // remain uncertain and keep the existing idempotent retry guidance.
        const receiptExpired = errorCode === "DIAGNOSIS_VIDEO_RECEIPT_EXPIRED";
        const receiptRejection =
          Boolean(diagnosisKey) &&
          (errorStatus === 404 || errorStatus === 409 || errorStatus === 422) &&
          (errorCode?.startsWith("DIAGNOSIS_VIDEO_") ||
            errorCode?.startsWith("DIAGNOSIS_CREATION_") ||
            errorCode === "FIRST_FRAME_SELECTION_SUPERSEDED" ||
            errorCode === "SHOT_CARD_STALE" ||
            errorCode === "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND");
        const definitelyRejected = isQuoteRejection(cause) || receiptRejection;
        if (
          diagnosisKey &&
          (submissionStarted ||
            (registrationStarted &&
              (!definitelyRejected ||
                errorCode === "DIAGNOSIS_VIDEO_RECOVERY_REQUIRED")))
        )
          refreshVideoRecovery();
        if (isQuoteRejection(cause) || receiptExpired) {
          setVideoQuote(null);
          setVideoQuoteStatus("error");
          setVideoQuoteError("报价已改变或过期，请重新获取并确认后再提交。");
        }
        setVideoSubmitRejected(
          !submissionStarted ||
            definitelyRejected ||
            (cause instanceof Error &&
              "status" in cause &&
              cause.status === 422),
        );
      }
    } finally {
      if (videoSubmitAttemptRef.current === attempt) {
        videoSubmittingRef.current = false;
        setVideoSubmitting(false);
      }
    }
  };

  const openRecoveredVideo = (recovery: DiagnosisVideoRecovery) => {
    if (!recovery.batch_id) return;
    closeGenerationDialog();
    patchDraft({
      videoBatchId: recovery.batch_id,
      ...(recovery.display_name ? { videoName: recovery.display_name } : {}),
    });
    notify("已恢复原视频生成任务，可在预览区查看进度。");
    refresh();
  };

  const resolveRecoveredVideo = async (action: "retry" | "discard") => {
    if (
      currentUserRoleRef.current === "auditor" ||
      videoSubmittingRef.current ||
      generationRef.current !== "视频生成" ||
      !videoRecovery?.receipt_id ||
      !diagnosisDraftId ||
      !diagnosisPromptId
    )
      return;
    const dialog = generationDialogRevisionRef.current;
    const account = draftAccountGenerationRef.current;
    const permission = permissionGenerationRef.current;
    const draft = latestDraftRef.current;
    const page = studioPageRef.current;
    const attempt = ++videoSubmitAttemptRef.current;
    const isCurrent = () =>
      mountedRef.current &&
      dialog === generationDialogRevisionRef.current &&
      account === draftAccountGenerationRef.current &&
      permission === permissionGenerationRef.current &&
      latestDraftRef.current === draft &&
      studioPageRef.current === page;
    videoSubmittingRef.current = true;
    setVideoSubmitting(true);
    setVideoSubmitError("");
    setVideoSubmitRejected(false);
    try {
      const recovery = await resolveDiagnosisVideoRecovery(
        diagnosisDraftId,
        diagnosisPromptId,
        videoRecovery.receipt_id,
        action,
      );
      if (!isCurrent()) return;
      setVideoRecovery(recovery);
      if (recovery.status === "accepted") openRecoveredVideo(recovery);
      if (recovery.status === "empty") {
        setGenerationVideoName(
          videoRecovery.display_name ?? generationVideoName,
        );
        notify("原确认未受理，可以重新核对费用并确认。");
      }
    } catch (cause) {
      if (isCurrent()) {
        setVideoSubmitError(
          customerVisibleErrorMessage(
            cause,
            "原视频提交暂时无法核对，请重试。",
          ),
        );
        refreshVideoRecovery();
      }
    } finally {
      if (attempt === videoSubmitAttemptRef.current) {
        videoSubmittingRef.current = false;
        setVideoSubmitting(false);
      }
    }
  };

  // biome-ignore lint/correctness/useExhaustiveDependencies: revision explicitly requests a full reload.
  useEffect(() => {
    if (review) return;
    // Every core reload replaces the asset slice, including a same-account
    // profile refresh. Its person cache must be invalidated at the same time.
    loadedPeopleRef.current.clear();
    let active = true;
    const sameAccount = dataAccountRef.current === workspaceUser.id;
    dataAccountRef.current = workspaceUser.id;
    setData((previous) => ({
      ...(sameAccount ? previous : emptyData),
      loading: true,
    }));
    const coreLoad = loadStudioData(workspaceUser, { includeViral: true });
    void coreLoad
      .then((result) => {
        if (active)
          setData((previous) => ({
            ...result,
            videos: previous.videos,
            assets: mergeStudioAssets(result.assets, restoredAssetsRef.current),
          }));
      })
      .catch((cause: unknown) => {
        if (active)
          setData({
            ...emptyData,
            loading: false,
            errors: [
              customerVisibleErrorMessage(cause, "工作区暂不可用，请重试。"),
            ],
          });
      });
    return () => {
      active = false;
    };
    // MATERIAL-PERF-C（P0-5）：bootstrap 只随 user.id 重跑——profile 异步到达
    // 只改 display_name/username，若随整个 workspaceUser 依赖会把首屏全量
    // 加载整体重跑一遍（double bootstrap，第一遍全部作废）。
  }, [review, workspaceUser.id, revision]);

  // Discard in-flight responses after account/role changes and avoid overlapping polls.
  useEffect(() => {
    if (review) return;
    let active = true;
    let running = false;
    const permission = permissionGenerationRef.current;
    const accountGeneration = draftAccountGenerationRef.current;
    const current = () =>
      active &&
      permission === permissionGenerationRef.current &&
      accountGeneration === draftAccountGenerationRef.current;
    const timer = window.setInterval(() => {
      if (document.hidden || running || !current()) return;
      running = true;
      retryWallet();
      const tasks = reloadTasks(currentUser, tasksRef.current).then(
        async (firstPage) => {
          if (!current()) return;
          const stale = await refreshStaleTasks(tasksRef.current, firstPage);
          if (!current()) return;
          setData((previous) => {
            if (!current()) return previous;
            const merged = mergePolledTasks(previous.tasks, [
              ...firstPage,
              ...stale,
            ]);
            return sameTasks(previous.tasks, merged)
              ? previous
              : { ...previous, tasks: merged };
          });
        },
      );
      const stats = reloadStats().then((result) => {
        if (current() && result)
          setData((previous) =>
            current() ? { ...previous, stats: result } : previous,
          );
      });
      void Promise.allSettled([tasks, stats]).then(() => {
        running = false;
      });
    }, TASKS_POLL_INTERVAL_MS);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, [review, currentUser, retryWallet]);

  const personToLoad = state.page.startsWith("person-")
    ? state.selectedPersonId
    : state.draft.ipId;
  useEffect(() => {
    if (
      review ||
      data.loading ||
      !personToLoad ||
      (loadedPeopleRef.current.has(personToLoad) &&
        state.page !== "person-photos")
    )
      return;
    let active = true;
    loadedPeopleRef.current.add(personToLoad);
    void loadPersonAssets(personToLoad)
      .then((result) => {
        if (!active) {
          loadedPeopleRef.current.delete(personToLoad);
          return;
        }
        setData((previous) => ({
          ...previous,
          assets: [
            ...previous.assets.filter(
              (asset) => !result.assets.some((item) => item.id === asset.id),
            ),
            ...result.assets,
          ],
          people: previous.people.map((person) =>
            person.id === personToLoad
              ? {
                  ...person,
                  sceneLookCount: result.assets.filter(
                    (asset) => asset.source === "人物库场景造型",
                  ).length,
                  photoIds: result.assets
                    .filter((asset) => !asset.composite)
                    .map((asset) => asset.id),
                  photoCount: result.total,
                }
              : person,
          ),
          pagination: {
            ...previous.pagination,
            scenes: {
              ...previous.pagination?.scenes,
              [personToLoad]: {
                loaded: result.loaded,
                total: result.total,
              },
            },
          },
          errors: [...previous.errors, ...result.errors],
        }));
        if (result.errors.length) loadedPeopleRef.current.delete(personToLoad);
      })
      .catch((cause: unknown) => {
        loadedPeopleRef.current.delete(personToLoad);
        if (active)
          notify(customerVisibleErrorMessage(cause, "人物场景照片暂不可用"));
      });
    return () => {
      active = false;
    };
  }, [review, data.loading, personToLoad, notify, state.page]);

  useEffect(() => {
    const onHashChange = () => {
      const route = studioRouteFromHash(window.location.hash);
      operationRef.current += 1;
      setState((previous) => navigateStudioState(previous, route.page, route));
      if (livePanel) refresh();
      setLivePanel(undefined);
    };
    window.addEventListener("hashchange", onHashChange);
    window.addEventListener("popstate", onHashChange);
    return () => {
      window.removeEventListener("hashchange", onHashChange);
      window.removeEventListener("popstate", onHashChange);
    };
  }, [livePanel, refresh]);

  const navigate: StudioContextValue["navigate"] = (page, patch = {}) => {
    operationRef.current += 1;
    if (patch.draft?.diagnosisAnalysis) draftTouchedRef.current = true;
    setState((previous) => {
      const nextState = navigateStudioState(previous, page, patch);
      window.history.pushState(null, "", studioHashForState(nextState));
      return nextState;
    });
    setMenuOpen(false);
    setShowSearch(false);
    if (livePanel) refresh();
    setLivePanel(undefined);
    window.scrollTo?.({ top: 0 });
  };
  const patchDraft = (
    patch: Partial<StudioDraft>,
    options?: { persistNow?: boolean },
  ) => {
    if (currentUserRoleRef.current === "auditor") return;
    if (Object.hasOwn(patch, "ipId") && patch.ipId !== state.draft.ipId)
      notify(
        "人物已更换，请重新选择该人物的分身和声音，并核对文案中的自我介绍。",
      );
    draftTouchedRef.current = true;
    const previousDraft = latestDraftRef.current;
    const next = patchStudioDraft(previousDraft, patch);
    if (patch.ipId && patch.ipId !== previousDraft.ipId) {
      const owner = data.people.find((person) => person.id === patch.ipId);
      // Explicit handoffs may select an asset together with its verified owner.
      if (
        patch.avatarId &&
        owner?.avatars.some(
          (avatar) =>
            avatar.id === patch.avatarId &&
            avatar.ready &&
            avatar.origin === "视频制作",
        )
      )
        next.avatarId = patch.avatarId;
      if (
        patch.voiceId &&
        owner?.voices.some(
          (voice) => voice.id === patch.voiceId && voice.confirmed,
        )
      )
        next.voiceId = patch.voiceId;
      next.script = { ...next.script, confirmed: false };
    }
    // 同一事件内换来源后立即提取，异步回填门禁必须读取新作用域。
    latestDraftRef.current = next;
    setState((previous) => ({ ...previous, draft: next }));
    // persistNow：跳转类调用（复刻页「去 AI 视频创作」）要求立即落库——
    // 用户下一屏就可能刷新或退出，这份草稿不能停在 2 秒防抖窗口里。
    // 与自动保存共用同一条云草稿队列；先清掉排队中的旧防抖保存，避免它
    // 携带更旧的快照稍后回写。保存失败保留 touched 标记，后续编辑仍会兜底。
    if (options?.persistNow && !review) {
      const accountId = currentUser.id;
      const permissionGeneration = permissionGenerationRef.current;
      const operation = saveOperationRef.current;
      const draft = next;
      window.clearTimeout(draftSaveTimerRef.current);
      draftSaveTimerRef.current = undefined;
      void persistCloudDraftForScope(draft, accountId, () =>
        Boolean(
          saveMountedRef.current &&
            currentUserRoleRef.current !== "auditor" &&
            permissionGenerationRef.current === permissionGeneration &&
            // 放弃草稿会递增 saveOperationRef（T35）：立即落库的跳转保存
            // 同样不能在放弃之后把旧稿写回云端。
            operation === saveOperationRef.current,
        ),
      ).catch(() => {
        if (mountedRef.current)
          notify("云端草稿保存失败，内容仍在本机，请稍后继续编辑。");
      });
    }
  };
  const extractionDraftId = state.draft.id;
  const extractionProjectId = state.draft.projectId;
  const deliveredExtractionTasksRef = useRef(new Set<string>());
  const extractionAssetId = state.draft.sourceAssetId;
  const restoringTaskId = state.draft.copyExtractionReceipt?.pending
    ? state.draft.copyExtractionReceipt.taskId
    : undefined;
  useEffect(() => {
    if (
      review ||
      !extractionProjectId ||
      !extractionAssetId ||
      extractingRef.current
    ) {
      return;
    }
    let active = true;
    const restorationAccount = saveAccountRef.current;
    const restorationPermission = permissionGenerationRef.current;
    const restorationStillCurrent = () =>
      active &&
      saveMountedRef.current &&
      saveAccountRef.current === restorationAccount &&
      permissionGenerationRef.current === restorationPermission &&
      currentUserRoleRef.current !== "auditor" &&
      latestDraftRef.current.id === extractionDraftId &&
      latestDraftRef.current.projectId === extractionProjectId &&
      latestDraftRef.current.sourceAssetId === extractionAssetId;
    let timer: number | undefined;
    let reportedRunning = false;
    // 恢复轮询必须有界（上线审查 P1-2）：worker 崩溃会把任务永远停在 RUNNING，
    // 无上限的 2s 轮询会一直打到页面关闭，且 extractingRef 永不复位、手动提取
    // 被静默锁死。口径对齐 live.ts awaitScriptFromAudioTask：2s × 150 = 5 分钟。
    const maxRestoreAttempts = 150;
    let restoreAttempts = 0;
    const restore = async () => {
      try {
        const task = await loadLatestScriptFromUpload(
          extractionProjectId,
          extractionAssetId,
          restoringTaskId,
        );
        if (
          !restorationStillCurrent() ||
          !task ||
          (extractingRef.current && !reportedRunning)
        )
          return;
        const current = latestDraftRef.current;
        if (
          current.id !== extractionDraftId ||
          current.projectId !== extractionProjectId ||
          current.sourceAssetId !== extractionAssetId ||
          task.sourceAssetId !== extractionAssetId
        ) {
          return;
        }
        if (task.status === "PENDING" || task.status === "RUNNING") {
          extractingRef.current = true;
          beginCopyExtractionProgress("正在恢复上次文案提取任务…");
          if (!reportedRunning) {
            reportedRunning = true;
            notify("已恢复上次文案提取任务，正在后台继续处理…");
          }
          restoreAttempts += 1;
          if (restoreAttempts >= maxRestoreAttempts) {
            extractingRef.current = false;
            endCopyExtractionProgress();
            notify(
              "上次文案提取任务长时间未完成，已停止自动等待，可稍后点击「提取文案」重试。",
            );
            return;
          }
          timer = window.setTimeout(() => void restore(), 2_000);
          return;
        }
        if (task.status === "SUCCEEDED") {
          extractingRef.current = false;
          endCopyExtractionProgress();
          const deliveryKey = JSON.stringify([saveAccountRef.current, task.id]);
          if (deliveredExtractionTasksRef.current.has(deliveryKey)) return;
          // 正文随本人任务直出（2026-11-11 共享文案缓存退役）：任务成功即含
          // 转写结果，无需再回「获取文案」补一次交付。
          const text = task.result?.text ?? "";
          if (text.trim()) {
            const restored = patchStudioDraft(current, {
              sourceId: extractionAssetId,
              projectId: extractionProjectId,
              sourceAssetId: extractionAssetId,
              copyExtractionError: undefined,
              copyExtractionReceipt:
                current.copyExtractionReceipt?.taskId === task.id &&
                !current.copyExtractionReceipt.pending
                  ? current.copyExtractionReceipt
                  : {
                      taskId: task.id,
                      chargedCredits: task.chargedCredits,
                    },
              script: {
                ...current.script,
                original: text,
                text: hasCopyResult(current.script) ? current.script.text : "",
                resultKind: hasCopyResult(current.script)
                  ? "manual"
                  : "extracted",
                confirmed: false,
              },
              scriptEdited: true,
            });
            draftTouchedRef.current = true;
            latestDraftRef.current = restored;
            setState((previous) => ({ ...previous, draft: restored }));
            notify(
              current.script.text.trim()
                ? "文案提取已完成，已保留你的编辑并补回来源原文。"
                : "文案提取已完成，已恢复到当前草稿。",
            );
          }
          return;
        }
        if (
          task.status === "FAILED" ||
          task.status === "SUBMISSION_UNCERTAIN"
        ) {
          extractingRef.current = false;
          endCopyExtractionProgress();
          notify(task.errorMessage || "上次文案提取失败，可点击提取文案重试。");
        }
      } catch (cause: unknown) {
        extractingRef.current = false;
        if (active) {
          if (reportedRunning) endCopyExtractionProgress();
          notify(
            customerVisibleErrorMessage(
              cause,
              "读取上次文案提取任务失败，可点击提取文案重试。",
            ),
          );
        }
      }
    };
    void restore();
    return () => {
      active = false;
      window.clearTimeout(timer);
      if (reportedRunning) {
        endCopyExtractionProgress();
        extractingRef.current = false;
      }
    };
  }, [
    review,
    extractionDraftId,
    extractionProjectId,
    extractionAssetId,
    restoringTaskId,
    notify,
  ]);
  const openLive: StudioContextValue["openLive"] = (panel, character) => {
    if (panel === "analysis") {
      navigate("replica");
      return;
    }
    if (review) {
      notify(
        "当前为示例审核。此入口在正式登录后打开已实现的上传、分析、人物或账户功能，不调用真实业务接口。",
      );
      return;
    }
    const selectedTask =
      state.page === "task-detail"
        ? data.tasks.find((task) => task.id === state.selectedTaskId)
        : undefined;
    if (panel === "tasks" && selectedTask?.batchId) {
      const operation = ++operationRef.current;
      void getGenerationBatch(selectedTask.batchId)
        .then((batch) => {
          if (operation !== operationRef.current) return;
          setHandoffBatch(batch);
          setLivePanel("tasks");
        })
        .catch((cause: unknown) => {
          if (operation === operationRef.current)
            notify(
              customerVisibleErrorMessage(cause, "无法读取这条任务，请重试。"),
            );
        });
      return;
    }
    setCharacterTarget(character);
    setLivePanel(panel);
  };
  const importProject = async (project: Project) => {
    const operation = ++operationRef.current;
    try {
      const imported = await loadProjectDraft(project);
      if (operation !== operationRef.current) return;
      setState((previous) => {
        return {
          ...withImportedProject(previous, imported.draft),
          page: "replica" as const,
        };
      });
      window.history.pushState(null, "", "#studio/replica");
      setCharacterTarget(undefined);
      setLivePanel(undefined);
      if (imported.errors.length) notify(imported.errors.join("；"));
      else notify("已带入项目来源与已保存文案。请核对内容并确认终稿。");
    } catch (cause) {
      if (operation === operationRef.current)
        notify(customerVisibleErrorMessage(cause, "无法带入项目内容"));
    }
  };
  const requestGeneration = (kind: StudioTask["type"]) => {
    if (
      kind === "视频生成" &&
      latestDraftRef.current.replicaPreparationPending
    ) {
      notify("请先完成复刻准备并交接新提示词与采用首帧。");
      return;
    }
    if (currentUserRoleRef.current === "auditor") {
      notify("当前账号为只读权限，不能提交生成。");
      return;
    }
    try {
      if (kind === "数字人口播") {
        const input = buildOralInput(state.draft);
        const person = data.people.find((item) => item.id === input.ipId);
        if (
          !person?.avatars.some(
            (avatar) =>
              avatar.id === input.avatarId &&
              avatar.ready &&
              avatar.origin === "视频制作",
          )
        )
          throw new Error("请选择当前人物已就绪的口播分身");
        if (
          !person.voices.some(
            (voice) => voice.id === input.voiceId && voice.confirmed,
          )
        )
          throw new Error("请选择当前人物已确认的声音");
      }
      if (kind === "视频生成") {
        if (
          state.draft.diagnosisAnalysis &&
          !diagnosisVideoPromptScope(state.draft)
        ) {
          throw new Error("请回到复刻台核对本次诊断的首帧、分镜和终稿。");
        }
        const mode = resolveVideoMode(
          state.page,
          Boolean(state.draft.firstFrameId),
          Boolean(state.draft.tailFrameId),
        );
        // 参考生视频用六段式正文（referencePrompt），文/图生视频用集成描述（prompt）。
        const promptText =
          mode === "r2v"
            ? (state.draft.referencePrompt ?? "")
            : state.draft.prompt;
        if (!promptText.trim()) {
          throw new Error("请先填写提示词");
        }
        if (!state.draft.videoName?.trim()) {
          throw new Error("请先填写视频名称");
        }
        if (mode === "i2v") {
          const firstFrameId = state.draft.firstFrameId;
          const frame =
            data.assets.find((asset) => asset.id === firstFrameId) ??
            data.materials.find((asset) => asset.id === firstFrameId);
          if (!frame) throw new Error("请选择首帧图片");
          if (
            videoCapabilities &&
            state.draft.tailFrameId &&
            !videoCapabilities.last_frame_enabled
          ) {
            throw new Error("尾帧功能暂未开放，敬请期待。");
          }
        }
        if (mode === "r2v" && state.draft.referenceIds.length === 0) {
          throw new Error("请至少选择一个参考素材");
        }
        if (mode === "r2v") {
          const error = referenceDraftError(state.draft);
          if (error) throw new Error(error);
        }
        if (videoCapabilities) {
          const gated =
            (mode === "t2v" && !videoCapabilities.t2v_enabled) ||
            (mode === "r2v" && !videoCapabilities.r2v_enabled);
          if (gated) {
            throw new Error("该模式暂未开放，敬请期待。");
          }
          if (state.draft.count > videoCapabilities.max_quantity) {
            throw new Error(
              `单批最多生成 ${videoCapabilities.max_quantity} 条视频`,
            );
          }
        }
      }
      if (kind === "数字人口播") {
        setOralPriceFen(null);
        setOralQuoteStatus("loading");
        setOralQuoteError("");
      }
      if (kind === "视频生成") {
        videoConfirmationRef.current = {
          diagnosisKey: displayedDiagnosisVideoKey,
        };
        setVideoRecovery(null);
        setVideoRecoveryError("");
        setGenerationVideoName(state.draft.videoName ?? "");
        setVideoQuote(null);
        setVideoQuoteStatus("loading");
        setVideoQuoteError("");
      }
      generationDialogRevisionRef.current += 1;
      generationRef.current = kind;
      setVideoSubmitError("");
      setVideoSubmitRejected(false);
      setGeneration(kind);
    } catch (cause) {
      notify(cause instanceof Error ? cause.message : "请检查生成原材料");
    }
  };
  const saveDraft = () => {
    if (currentUserRoleRef.current === "auditor") {
      notify("当前账号为只读权限，不能保存或确认创作内容。");
      return;
    }
    if (
      !state.draft.script.text.trim() &&
      !state.draft.prompt.trim() &&
      !state.draft.referencePrompt?.trim() &&
      !state.draft.sourceId
    ) {
      notify("请先填写创作内容。");
      return;
    }
    const draft = state.draft;
    const accountId = currentUser.id;
    const expectedScope = savedDraftScope(accountId, draft);
    const operation = ++saveOperationRef.current;
    const permissionGeneration = permissionGenerationRef.current;
    window.clearTimeout(draftSaveTimerRef.current);
    const isCurrentSave = () =>
      saveMountedRef.current &&
      currentUserRoleRef.current !== "auditor" &&
      permissionGenerationRef.current === permissionGeneration &&
      saveOperationRef.current === operation &&
      saveAccountRef.current === accountId &&
      saveScopeRef.current === expectedScope;
    if (state.page === "video" || state.page === "reference") {
      if (review) {
        notify("已保留在本次工作区，可继续切换页面。");
        return;
      }
      void persistCloudDraftForScope(draft, accountId, isCurrentSave)
        .then(() => {
          if (!isCurrentSave()) return;
          draftTouchedRef.current = false;
          notify("视频草稿已保存到云端，可继续编辑或换设备恢复。");
        })
        .catch(() => {
          if (isCurrentSave())
            notify("云端保存失败，本次仅保留在工作区，请稍后重试。");
        });
      return;
    }
    const script = {
      ...draft.script,
      ipId: draft.ipId,
      sourceProjectId: draft.projectId,
      // 服务端 source_kind 契约为 viral/project/link/upload，无来源项目时归为 upload。
      sourceKind: draft.projectId ? ("project" as const) : ("upload" as const),
    };
    const recordSavedVersion = (cloudSynced: boolean) =>
      setState((previous) => {
        if (savedDraftScope(accountId, previous.draft) !== expectedScope) {
          return previous;
        }
        return {
          ...previous,
          draft: cloudSynced
            ? { ...previous.draft, scriptEdited: false }
            : previous.draft,
          savedScripts: [
            ...previous.savedScripts.filter((item) => item.id !== script.id),
            script,
          ],
        };
      });
    if (review) {
      recordSavedVersion(true);
      notify("已保留在本次工作区，可继续切换页面。");
      return;
    }

    void persistSavedScript(script, draft.projectId, draft.ipId)
      .then(async () => {
        if (!isCurrentSave()) return;
        try {
          await persistCloudDraftForScope(
            {
              ...draft,
              script,
              scriptEdited: false,
            },
            accountId,
            isCurrentSave,
          );
        } catch {
          if (isCurrentSave()) {
            recordSavedVersion(false);
            notify("版本已保存，但云端草稿同步失败，请再次点击保存版本重试。");
          }
          return;
        }
        if (!isCurrentSave()) return;
        draftTouchedRef.current = false;
        recordSavedVersion(true);
        notify("已保存到我的文案，换设备登录也能找回。");
      })
      .catch(() => {
        if (isCurrentSave()) {
          notify("云端保存失败，本次仅保留在工作区，请稍后重试。");
        }
      });
  };
  const confirmFinalDraft = () => {
    if (currentUserRoleRef.current === "auditor") {
      notify("当前账号为只读权限，不能保存或确认创作内容。");
      return;
    }
    const script = { ...state.draft.script, confirmed: true };
    const draft = patchStudioDraft(state.draft, { script });
    const accountId = currentUser.id;
    const previousScope = savedDraftScope(accountId, state.draft);
    const confirmedScope = savedDraftScope(accountId, draft);
    patchDraft({ script });
    if (review) return;
    // 立即持久化终稿（不等防抖），并软发布到项目脚本版本。
    const permissionGeneration = permissionGenerationRef.current;
    void persistCloudDraftForScope(draft, accountId, () =>
      Boolean(
        saveMountedRef.current &&
          currentUserRoleRef.current !== "auditor" &&
          permissionGenerationRef.current === permissionGeneration &&
          saveAccountRef.current === accountId &&
          (saveScopeRef.current === previousScope ||
            saveScopeRef.current === confirmedScope),
      ),
    ).catch(() => {});
    if (!state.draft.projectId) return;
    void publishScriptVersion(state.draft.projectId, script.text).then(
      (result) => {
        if (
          currentUserRoleRef.current === "auditor" ||
          permissionGenerationRef.current !== permissionGeneration
        )
          return;
        // not-applicable = 项目尚无分镜，属正常边界，不提示失败。
        if (result === "failed")
          notify(
            "终稿已确认，但同步到项目脚本版本未成功，可稍后在来源分析中重试。",
          );
      },
    );
  };
  const extractingRef = useRef(false);
  const extractScriptFromUpload = (
    importedProjectId?: string,
    importedAssetId?: string,
    preparedTaskId?: string,
    options?: Parameters<StudioContextValue["extractScriptFromUpload"]>[3],
  ) => {
    if (review) {
      notify("审核示例不调用真实接口。");
      return;
    }
    if (currentUserRoleRef.current === "auditor") {
      notify("当前账号为只读权限，不能提交生成。");
      return;
    }
    if (extractingRef.current) {
      const draft = latestDraftRef.current;
      if (
        options?.task &&
        (options.task.status === "PENDING" ||
          options.task.status === "RUNNING") &&
        extractionProjectId === options.task.project_id &&
        extractionAssetId === options.task.source_asset_id
      ) {
        navigate("copy", {
          returnTo: draft.copyExtractionSource?.viral
            ? "viral-detail"
            : "workbench",
          copyAnchor: draftCopyAnchor(draft),
        });
        return;
      }
      notify("文案提取任务进行中，请等待当前任务完成。");
      return;
    }
    const explicitSource =
      importedProjectId !== undefined || importedAssetId !== undefined;
    // sourceId 存的是展示用来源（资产 ID 或爆款视频 ID），不能当项目 ID 用：
    // 早先 `projectId ?? sourceId` 会拿爆款 ID 去请求 /api/projects/{id}，必然 404。
    const projectId = explicitSource
      ? importedProjectId
      : state.draft.projectId;
    const assetId = explicitSource
      ? importedAssetId
      : (state.draft.sourceAssetId ??
        projectSourceAssetId(
          data.projects.find((project) => project.id === projectId),
        ));
    if (
      !explicitSource &&
      state.draft.sourceId &&
      assetId &&
      state.draft.sourceId !== assetId
    ) {
      // 当前来源是爆款视频（草稿里还残留着上一个项目）：再点「提取文案」会去转写
      // 旧项目的视频并收转写费。来源对不上就停下，让用户回到该视频重新提取。
      notify(
        "当前文案来源是爆款视频，请回到该视频详情页重新提取文案，或重新上传视频。",
      );
      return;
    }
    if (!projectId || !assetId) {
      notify("请先上传视频来源，再提取文案。");
      openLive("projects");
      return;
    }
    let extractionScope = JSON.stringify([
      latestDraftRef.current.id,
      latestDraftRef.current.projectId,
      latestDraftRef.current.sourceId,
      latestDraftRef.current.sourceAssetId,
    ]);
    const extractionAccount = currentUser.id;
    const extractionDraftId = latestDraftRef.current.id;
    const scopeStillCurrent = () => {
      const draft = latestDraftRef.current;
      return (
        saveMountedRef.current &&
        saveAccountRef.current === extractionAccount &&
        permissionGenerationRef.current === permissionGeneration &&
        currentUserRoleRef.current !== "auditor" &&
        (JSON.stringify([
          draft.id,
          draft.projectId,
          draft.sourceId,
          draft.sourceAssetId,
        ]) === extractionScope ||
          (explicitSource &&
            draft.id === extractionDraftId &&
            draft.projectId === projectId &&
            (draft.sourceAssetId ?? draft.sourceId) === assetId))
      );
    };
    extractingRef.current = true;
    const permissionGeneration = permissionGenerationRef.current;
    const copySource = latestDraftRef.current.copyExtractionSource;
    patchDraft({ copyExtractionError: undefined });
    beginCopyExtractionProgress(
      options?.task ? "正在读取提取任务…" : "正在提交转写任务…",
    );
    navigate("copy", {
      returnTo: copySource?.viral ? "viral-detail" : "workbench",
      copyAnchor: draftCopyAnchor(latestDraftRef.current),
    });
    const rememberAccepted: NonNullable<
      Parameters<typeof extractScriptFromUploadLive>[3]
    > = (task) => {
      if (!scopeStillCurrent()) return;
      const acceptedProject = task.project_id;
      const acceptedAsset = task.source_asset_id;
      const nextDraft = latestDraftRef.current;
      patchDraft(
        {
          projectId: acceptedProject,
          sourceId: acceptedAsset,
          sourceAssetId: acceptedAsset,
          copyExtractionSource: copySource,
          copyExtractionReceipt: { taskId: task.id, pending: true },
          script: nextDraft.script,
          scriptEdited: nextDraft.scriptEdited,
        },
        { persistNow: true },
      );
      extractionScope = JSON.stringify([
        nextDraft.id,
        acceptedProject,
        acceptedAsset,
        acceptedAsset,
      ]);
      const nextAnchor = draftCopyAnchor(latestDraftRef.current);
      setState((previous) => {
        if (previous.page !== "copy" || previous.copyAnchor === nextAnchor)
          return previous;
        const next = { ...previous, copyAnchor: nextAnchor };
        window.history.replaceState(null, "", studioHashForState(next));
        return next;
      });
    };
    if (
      options?.task?.status === "PENDING" ||
      options?.task?.status === "RUNNING"
    )
      rememberAccepted(options.task);
    // 爆款链路已经由服务端建好任务（音轨是客户端本地抽的），此时只能轮询那一条，
    // 再提交一次会撞上「一个项目至多一条在制任务」而 409。
    void (
      options?.task
        ? awaitScriptFromAudioTask(options.task.id, options.task)
        : preparedTaskId
          ? awaitScriptFromAudioTask(preparedTaskId)
          : extractScriptFromUploadLive(
              projectId,
              assetId,
              Boolean(options?.restart),
              rememberAccepted,
            )
    )
      .then(
        ({
          text: taskText,
          taskId,
          chargedCredits,
          reused,
          projectId: taskProjectId,
          sourceAssetId: taskAssetId,
        }) => {
          extractingRef.current = false;
          endCopyExtractionProgress();
          if (!scopeStillCurrent()) {
            // FIX-11：任务已被服务端受理、转写费已产生，用户此时切走不能静默丢弃结果。
            // 共享文案缓存退役后正文随本人任务直出，重试必成功——提示用户回原视频
            // 重新提取即可（新任务按本人计一次转写费，不再依赖免费 claim 取回）。
            // M3：登出/切换账号同样不能静默——费已花在原账号上，提示回原账号取回。
            setWalletRevision((value) => value + 1);
            if (saveAccountRef.current === extractionAccount) {
              notify(
                "文案已提取完成。已切换来源，请回到原视频或原项目查看结果。",
              );
            } else {
              notify(
                "转写任务已完成。请登录原账号后回到原视频或原项目查看结果。",
              );
            }
            return;
          }
          const currentDraft = latestDraftRef.current;
          if (!taskText.trim()) {
            // 正文为空说明这次转写没有产出有效文本（如视频无语音），不能把空文案
            // 写进草稿假装交付完成。
            const message =
              "未识别到有效口播，请确认视频包含清晰的人声后再试。";
            patchDraft({ copyExtractionError: message });
            notify(message);
            return;
          }
          const text = taskText;
          const sameSource =
            currentDraft.projectId === (taskProjectId ?? projectId) &&
            (currentDraft.sourceAssetId ?? currentDraft.sourceId) ===
              (taskAssetId ?? assetId);
          const currentScript = sameSource
            ? currentDraft.script
            : createDraft().script;
          deliveredExtractionTasksRef.current.add(
            JSON.stringify([extractionAccount, taskId]),
          );
          patchDraft(
            {
              projectId: taskProjectId ?? projectId,
              sourceId: taskAssetId ?? assetId,
              sourceAssetId: taskAssetId ?? assetId,
              copyExtractionSource: copySource,
              copyExtractionReceipt: { taskId, chargedCredits, reused },
              copyExtractionError: undefined,
              scriptEdited: true,
              script: {
                ...currentScript,
                original: text,
                text: hasCopyResult(currentScript) ? currentScript.text : "",
                resultKind: hasCopyResult(currentScript)
                  ? "manual"
                  : "extracted",
                confirmed: false,
              },
            },
            { persistNow: true },
          );
          setWalletRevision((value) => value + 1);
          notify("文案已提取，请核对原文并选择二创方式。");
        },
      )
      .catch((cause: unknown) => {
        extractingRef.current = false;
        endCopyExtractionProgress();
        if (!scopeStillCurrent()) {
          // M3/Codex r-P2：切账号后轮询用当前账号令牌，读原账号任务会鉴权失败
          // 落进本分支——费已花在原账号，同样不能静默，给出回原账号取回的指引。
          if (saveAccountRef.current !== extractionAccount) {
            notify(
              "转写任务未确认完成。请登录原账号后回到原视频或原项目查询。",
            );
          }
          return;
        }
        setWalletRevision((value) => value + 1);
        const message = customerVisibleErrorMessage(
          cause,
          "文案提取失败，请稍后重试。",
        );
        patchDraft({ copyExtractionError: message });
        notify(message);
      });
  };
  const patchState = useCallback<StudioContextValue["patchState"]>(
    (patch) =>
      setState((previous) => ({
        ...previous,
        ...patch,
        draft: normalizeOralDraft(patch.draft ?? previous.draft),
      })),
    [],
  );
  const context: StudioContextValue = {
    state,
    data,
    review,
    user: currentUser,
    customerAccount,
    videoCapabilities,
    videoCapabilitiesStatus,
    retryVideoCapabilities,
    referenceAssetsPending,
    referenceAssetsError,
    retryReferenceAssets,
    navigate,
    patchDraft,
    patchState,
    updateData: setData,
    notify,
    openPicker: setPicker,
    openLive,
    requestGeneration,
    saveDraft,
    discardSavedDraft,
    confirmFinalDraft,
    extractScriptFromUpload,
    refresh,
  };
  const savedAtLabel = pendingRestore
    ? formatDraftSavedAt(pendingRestore.updatedAt)
    : "";
  // 任务详情沿用任务列表导航高亮，便于查看结果后回到列表。
  const activeNav = state.page.startsWith("person-")
    ? "people"
    : state.page === "task-detail" || state.page === "works"
      ? "tasks"
      : creationPages.has(state.page)
        ? "replica"
        : state.page;
  const activeCount = data.tasks.filter((task) =>
    ["running", "queued"].includes(task.status),
  ).length;
  const closeLive = () => {
    operationRef.current += 1;
    setLivePanel(undefined);
    refresh();
  };
  const visibleNavGroups =
    currentUser.role === "admin"
      ? [
          ...navGroups,
          {
            label: "系统",
            pages: [
              { id: "settings" as const, title: "系统设置", icon: "settings" },
            ],
          },
        ]
      : navGroups;

  const creationWorkspace =
    ["replica", "long-replica", "replacement", "video", "reference"].includes(
      state.page,
    ) && !livePanel;

  return (
    <StudioContext.Provider value={context}>
      <div
        className={`studio-shell ${creationWorkspace ? "studio-shell--creation" : ""} ${state.page === "profile" && customerAccount && !livePanel ? "studio-shell--center" : ""} ${menuOpen ? "studio-shell--menu-open" : ""} ${sidebarCollapsed ? "studio-shell--sidebar-collapsed" : ""}`}
      >
        {menuOpen && (
          <button
            type="button"
            className="studio-menu-backdrop"
            aria-label="关闭导航遮罩"
            onClick={closeMenu}
          />
        )}
        <aside className="studio-sidebar" id="studio-sidebar">
          {menuOpen && (
            <button
              type="button"
              className="studio-menu-close"
              aria-label="关闭导航"
              onClick={closeMenu}
            >
              关闭导航
            </button>
          )}
          <button
            type="button"
            className="studio-brand"
            onClick={() => {
              navigate("workbench");
            }}
          >
            <BrandIdentity />
          </button>
          <nav aria-label="主要导航">
            {visibleNavGroups.map((group, index) => (
              <div
                className="studio-nav-group"
                key={group.label || `main-${index}`}
              >
                {group.label && (
                  <span className="studio-nav-label">{group.label}</span>
                )}
                {group.pages.map((item) => (
                  <button
                    type="button"
                    key={item.id}
                    aria-current={activeNav === item.id ? "page" : undefined}
                    className={activeNav === item.id ? "is-active" : ""}
                    title={sidebarCollapsed ? item.title : undefined}
                    onClick={() => navigate(item.id)}
                  >
                    <Icon name={item.icon} />
                    <span>{item.title}</span>
                    {item.id === "tasks" && activeCount > 0 && (
                      <small>{activeCount}</small>
                    )}
                  </button>
                ))}
              </div>
            ))}
          </nav>
          <button
            type="button"
            className={`studio-account-entry ${state.page === "profile" ? "is-active" : ""}`}
            aria-label={`用户档案，${currentUser.username}`}
            onClick={() => navigate("profile")}
          >
            <WorkspaceUserAvatar currentUser={currentUser} review={review} />
            <span className="studio-account-name" title={currentUser.username}>
              {currentUser.username}
            </span>
          </button>
        </aside>
        <main className={`studio-main studio-route-${state.page}`}>
          <div className="studio-topbar">
            <button
              type="button"
              aria-label={sidebarCollapsed ? "展开侧边栏" : "收起侧边栏"}
              aria-expanded={!sidebarCollapsed}
              aria-controls="studio-sidebar"
              className="studio-sidebar-toggle"
              onClick={toggleSidebarCollapsed}
            >
              <Icon name={sidebarCollapsed ? "chevron" : "back"} />
            </button>
            <button
              type="button"
              aria-label="展开导航"
              aria-expanded={menuOpen}
              aria-controls="studio-sidebar"
              ref={menuButtonRef}
              className="studio-menu-button"
              onClick={() => setMenuOpen((value) => !value)}
            >
              <Icon name="more" />
            </button>
            <form
              className="studio-global-search"
              onSubmit={(event) => {
                event.preventDefault();
                setShowSearch(true);
              }}
            >
              <input
                aria-label="搜索工作区"
                placeholder="搜索文案、人物、素材"
                value={search}
                onChange={(event) => setSearch(event.target.value)}
              />
              <button type="submit" aria-label="搜索">
                <Icon name="search" />
              </button>
            </form>
            <DesktopDownload />
            <MessageCenter />
            <button
              type="button"
              aria-label="用户档案"
              className="studio-top-avatar"
              onClick={() => navigate("profile")}
            >
              <WorkspaceUserAvatar currentUser={currentUser} review={review} />
            </button>
          </div>
          <div className="studio-stage">
            {pendingRestore && (
              <div
                className={`studio-restore-prompt${restorePromptVisible ? "" : " studio-restore-prompt--collapsed"}`}
                role={restorePromptVisible ? "status" : undefined}
              >
                {restorePromptVisible && (
                  <>
                    <Icon name="info" />
                    <span>
                      上次还有没做完的创作
                      {savedAtLabel && `（保存于 ${savedAtLabel}）`}
                      。不恢复就从空白开始。
                    </span>
                  </>
                )}
                <Button variant="outline" onClick={acceptPendingRestore}>
                  恢复上次内容
                </Button>
                <Button
                  variant="quiet"
                  disabled={currentUser.role === "auditor" || discardBusy}
                  onClick={discardPendingRestore}
                >
                  {discardBusy ? "清除中…" : "放弃"}
                </Button>
              </div>
            )}
            {draftReadErrorAccount === currentUser.id && (
              <div className="studio-restore-error" role="alert">
                未能读取云端草稿，当前编辑不会被覆盖。
                <Button
                  variant="quiet"
                  onClick={() => setDraftReadRevision((value) => value + 1)}
                >
                  重试读取草稿
                </Button>
              </div>
            )}
            {restoreError && (
              <p className="studio-restore-error" role="alert">
                {restoreError}
              </p>
            )}
            {data.errors.length > 0 && (
              <div className="studio-errors" role="alert">
                {data.errors.join("；")}
                <Button variant="quiet" onClick={refresh}>
                  重试加载
                </Button>
              </div>
            )}
            {livePanel ? (
              <LiveWorkspacePanel
                panel={livePanel}
                currentUser={currentUser}
                // 只在显式交接（管理形象照/查看五视图）时预选人物。不能兜底读
                // 草稿 ipId：那是创作链路的"最近使用人物"残留，会让「新增人物」
                // 每次都自动弹出上一个人的五视图灯箱。
                characterIdentityId={characterTarget?.identityId}
                characterInitialTab={characterTarget?.tab}
                customerAccount={customerAccount}
                customerWallet={customerWallet}
                handoffBatch={handoffBatch}
                onClose={closeLive}
                onHandoffConsumed={() => {
                  setHandoffBatch(null);
                  refresh();
                }}
                onProjectSelected={(project) => {
                  void importProject(project);
                }}
                onRefresh={refresh}
              />
            ) : (
              <StudioPageContent
                page={state.page}
                accountSummary={accountSummary}
                customerAccount={customerAccount}
              />
            )}
          </div>
          <footer className="studio-version">
            V{__APP_VERSION__} ·{" "}
            {review ? "示例审核 · 不调用业务接口" : "创作工作区"}
          </footer>
        </main>
        {notice && (
          <div className="studio-toast" role="status">
            <Icon name="info" />
            <span>{notice}</span>
            <button
              type="button"
              aria-label="关闭提示"
              onClick={() => setNotice("")}
            >
              <Icon name="close" />
            </button>
          </div>
        )}
        {picker && (
          <StudioPicker kind={picker} onClose={() => setPicker(undefined)} />
        )}
        {generation && !diagnosisVideoConfirmationChanged && (
          <StudioDialog
            title={`生成确认 · ${generation}`}
            onClose={closeGenerationDialog}
          >
            <Hint>
              {review
                ? "当前为效果审核，不会创建真实生成任务，也不会扣费。"
                : generation === "数字人口播"
                  ? "将创建一条数字人口播任务，提交前请核对文案与声音。"
                  : generation === "视频生成"
                    ? "将按提示词与参数创建视频生成任务，按秒计费，提交前请核对。"
                    : "此独立创作接口尚未接入。现有项目复刻可通过已实现的生成流程报价与提交。"}
            </Hint>
            {generation === "视频生成" ? (
              <label className="studio-generation-name">
                <span>视频名称</span>
                <input
                  aria-label="视频名称"
                  maxLength={120}
                  disabled={videoSubmitting || !canQuoteVideo}
                  value={videoRecovery?.display_name ?? generationVideoName}
                  onChange={(event) =>
                    setGenerationVideoName(event.target.value)
                  }
                  placeholder="请输入视频名称"
                />
              </label>
            ) : null}
            <dl className="studio-details">
              {generation === "视频生成" &&
              displayedDiagnosisVideoKey !== undefined ? (
                <>
                  <div>
                    <dt>已确认首帧</dt>
                    <dd>
                      {data.assets.find(
                        (asset) => asset.id === state.draft.firstFrameId,
                      )?.name ??
                        data.materials.find(
                          (asset) => asset.id === state.draft.firstFrameId,
                        )?.name ??
                        "诊断复刻首帧"}
                    </dd>
                  </div>
                  <div>
                    <dt>生成规格</dt>
                    <dd>
                      {videoRecovery?.spec
                        ? `${videoRecovery.spec.resolution} · ${videoRecovery.spec.output_duration_seconds} 秒 · ${videoRecovery.spec.quantity} 条 · ${videoRecovery.spec.ratio}`
                        : `${videoResolution} · ${videoDuration} 秒 · ${videoCount} 条`}
                    </dd>
                  </div>
                  <div>
                    <dt>终稿</dt>
                    <dd>
                      <details>
                        <summary>查看本次提交的提示词</summary>
                        <p>{state.draft.prompt}</p>
                      </details>
                    </dd>
                  </div>
                </>
              ) : null}
              <div>
                <dt>作品</dt>
                <dd>
                  {generation === "视频生成" ? (
                    (
                      videoRecovery?.display_name ?? generationVideoName
                    ).trim() || "未命名视频"
                  ) : generation === "数字人口播" ? (
                    <input
                      aria-label="作品名称"
                      className="studio-generation-title"
                      maxLength={120}
                      onChange={(event) =>
                        patchDraft({
                          script: {
                            ...state.draft.script,
                            title: event.target.value,
                          },
                        })
                      }
                      placeholder="未命名口播"
                      value={state.draft.script.title}
                    />
                  ) : (
                    state.draft.script.title || "未命名创作"
                  )}
                </dd>
              </div>
              <div>
                <dt>费用</dt>
                <dd>
                  {generation === "数字人口播" &&
                  oralQuoteStatus === "ready" &&
                  oralPriceFen !== null
                    ? oralPriceCredits !== null
                      ? `${oralPriceCredits} 积分/秒${oralBudget ? `，预计 ${oralBudget.seconds} 秒，预留 ${oralBudget.credits} 积分` : ""}（按成功时长结算，多余退回，最高不超过本次预留）`
                      : `${(oralPriceFen / 100).toFixed(2)} 元/秒`
                    : generation === "视频生成" &&
                        (canReplayDiagnosisVideo || recoveredVideo)
                      ? `原确认 ${videoRecovery?.max_credits} 积分`
                      : generation === "视频生成" && videoQuoteReady
                        ? videoQuote.estimated_credits !== undefined
                          ? `${videoQuote.estimated_credits} 积分（${videoQuote.unit_credits} 积分/秒 × ${videoQuote.estimated_seconds} 秒）${videoQuoteDiscountNote ? ` · ${videoQuoteDiscountNote}` : ""}${videoQuoteTierNote ? ` · ${videoQuoteTierNote}` : ""}`
                          : `${(videoQuote.estimated_price_fen / 100).toFixed(2)} 元（${videoQuote.unit_price_fen_per_second} 分/秒 × ${videoQuote.estimated_seconds} 秒）${videoQuoteDiscountNote ? ` · ${videoQuoteDiscountNote}` : ""}${videoQuoteTierNote ? ` · ${videoQuoteTierNote}` : ""}`
                        : oralQuoteStatus === "loading" ||
                            videoQuoteStatus === "loading"
                          ? "正在读取服务端报价…"
                          : "待服务端报价"}
                </dd>
              </div>
              <div>
                <dt>提交状态</dt>
                <dd>
                  {generation === "视频生成" && recoveredVideo
                    ? "原提交已受理"
                    : generation === "视频生成" && canReplayDiagnosisVideo
                      ? "原提交结果待核对 · 请核对任务及流水"
                      : generation === "视频生成" && !canQuoteVideo
                        ? videoRecoveryError
                          ? "原提交暂时无法核对"
                          : "正在核对原提交…"
                        : generation === "视频生成" && videoSubmitError
                          ? videoSubmitRejected
                            ? "提交被拒绝 · 未创建任务 · 未扣费"
                            : "提交未成功确认，请核对任务及流水"
                          : "尚未提交 · 未扣费"}
                </dd>
              </div>
            </dl>
            {generation === "视频生成" && videoSubmitError ? (
              <div className="settings-error" role="alert">
                {videoSubmitError}
              </div>
            ) : null}
            {generation === "视频生成" && videoRecoveryError ? (
              <div className="settings-error" role="alert">
                <p>{videoRecoveryError}</p>
                <Button onClick={refreshVideoRecovery} variant="outline">
                  重新核对原提交
                </Button>
              </div>
            ) : null}
            {generation === "视频生成" && canReplayDiagnosisVideo ? (
              <Button
                variant="outline"
                disabled={videoSubmitting}
                onClick={() => void resolveRecoveredVideo("discard")}
              >
                核对并放弃未受理的原提交
              </Button>
            ) : null}
            {generation === "数字人口播" && oralQuoteError ? (
              <div className="settings-error" role="alert">
                <p>{oralQuoteError}</p>
                <Button onClick={retryOralQuote} variant="outline">
                  重新获取口播报价
                </Button>
              </div>
            ) : null}
            {generation === "视频生成" && videoQuoteError ? (
              <div className="settings-error" role="alert">
                <p>{videoQuoteError}</p>
                <Button onClick={retryVideoQuote} variant="outline">
                  重新获取视频报价
                </Button>
              </div>
            ) : null}
            {review ||
            generation === "人物置换" ||
            generation === "视频复刻" ? (
              <Button variant="primary" disabled>
                确认费用并提交
              </Button>
            ) : generation === "视频生成" && recoveredVideo && videoRecovery ? (
              <Button
                variant="primary"
                onClick={() => openRecoveredVideo(videoRecovery)}
              >
                查看原任务
              </Button>
            ) : generation === "视频生成" ? (
              <Button
                variant="primary"
                disabled={
                  videoSubmitting ||
                  (canReplayDiagnosisVideo
                    ? false
                    : !canQuoteVideo ||
                      !videoQuoteReady ||
                      !generationVideoName.trim())
                }
                onClick={() =>
                  canReplayDiagnosisVideo
                    ? void resolveRecoveredVideo("retry")
                    : void submitVideoTask()
                }
              >
                {videoSubmitting
                  ? "提交中…"
                  : canReplayDiagnosisVideo
                    ? "重试原提交"
                    : "确认费用并提交"}
              </Button>
            ) : (
              <Button
                disabled={
                  oralSubmitting ||
                  oralQuoteStatus !== "ready" ||
                  oralPriceFen === null
                }
                variant="primary"
                onClick={() => void submitOralTask()}
              >
                {oralSubmitting ? "提交中…" : "确认费用并提交"}
              </Button>
            )}
            {!review &&
              generation !== "数字人口播" &&
              generation !== "视频生成" && (
                <Button
                  onClick={() => {
                    closeGenerationDialog();
                    navigate("replica");
                  }}
                >
                  进入视频拆解
                </Button>
              )}
          </StudioDialog>
        )}
        {showSearch && (
          <StudioDialog title="搜索工作区" onClose={() => setShowSearch(false)}>
            <WorkspaceSearch
              query={search}
              onClose={() => setShowSearch(false)}
            />
          </StudioDialog>
        )}
      </div>
    </StudioContext.Provider>
  );
}

function StudioPageContent({
  page,
  accountSummary,
  customerAccount,
}: {
  page: StudioPage;
  accountSummary: StudioAccountSummary;
  customerAccount?: WorkspaceShellProps["customerAccount"];
}) {
  switch (page) {
    case "workbench":
      return <WorkbenchPage />;
    case "viral":
      return <ViralPage />;
    case "account-diagnosis":
      return <AccountDiagnosisPage />;
    case "viral-detail":
      return <ViralDetailPage />;
    case "copy":
      return <CopyPage />;
    case "replica":
      return <ReplicaPage />;
    case "long-replica":
      return <LongReplicaPage />;
    case "replacement":
      return <ReplacementPage />;
    case "video":
    case "reference":
      return <VideoPage />;
    case "oral":
      return <OralPage />;
    case "tasks":
      return (
        <>
          <h1>任务列表</h1>
          <TasksPage />
        </>
      );
    case "works":
      return (
        <>
          <h1>全部成片</h1>
          <TasksPage worksOnly />
        </>
      );
    case "task-detail":
      return <TaskDetailPage />;
    case "people":
      return <PeoplePage />;
    case "person-ip":
    case "person-photos":
    case "person-avatars":
    case "person-voices":
      return <PersonPage />;
    case "materials":
      return <MaterialsPage />;
    case "publishing":
      return <PublishPage />;
    case "settings":
      return <StudioSettingsPage />;
    case "profile":
      return customerAccount ? (
        <CustomerCenterPage
          key={customerAccount.profile?.user_id}
          account={customerAccount}
        />
      ) : (
        <ProfilePage accountSummary={accountSummary} />
      );
  }
}

function StudioSettingsPage() {
  const { user } = useStudio();
  if (user.role !== "admin") {
    return (
      <Empty
        title="无权访问系统设置"
        description="服务密钥和运行参数仅允许管理员维护。"
      />
    );
  }
  return (
    <section className="studio-system-settings">
      <h1>系统设置</h1>
      <Hint>密钥仅在本页保存，不要发送到聊天或提交到代码库。</Hint>
      <SettingsPanel />
    </section>
  );
}

export { StudioDialog } from "./ui";

function AudioMaterialPicker({
  onClose,
  onSelect,
  purpose,
}: {
  onClose: () => void;
  onSelect: (asset: StudioAsset) => void;
  purpose: "oral_audio" | "voice_clone";
}) {
  const [query, setQuery] = useState("");
  const [activeQuery, setActiveQuery] = useState("");
  const [page, setPage] = useState(1);
  const [items, setItems] = useState<StudioAsset[]>([]);
  const [hasMore, setHasMore] = useState(false);
  const [status, setStatus] = useState<"loading" | "ready" | "error">(
    "loading",
  );
  const [retryRevision, setRetryRevision] = useState(0);
  const operationRef = useRef(0);

  useEffect(() => {
    void retryRevision;
    const operation = ++operationRef.current;
    setStatus("loading");
    void listMaterials({
      mediaType: "audio",
      query: activeQuery,
      page,
      pageSize: 12,
    })
      .then(async (result) => {
        const usable = result.items.filter(
          (item) =>
            item.status === "ready" &&
            item.asset_id &&
            item.allowed_uses.includes(purpose),
        );
        const urls = await Promise.allSettled(
          usable.map((item) =>
            getAssetDownloadUrl(item.asset_id as string).then(
              (response) => response.url,
            ),
          ),
        );
        if (operation !== operationRef.current) return;
        const next = usable.map((item, index) => ({
          ...studioAssetFromMaterial(item),
          url:
            urls[index]?.status === "fulfilled" ? urls[index].value : undefined,
        }));
        setItems((current) =>
          page === 1 ? next : mergeStudioAssets(current, next),
        );
        setHasMore(result.page * result.page_size < result.total);
        setStatus("ready");
      })
      .catch(() => {
        if (operation === operationRef.current) setStatus("error");
      });
    return () => {
      operationRef.current += 1;
    };
  }, [activeQuery, page, purpose, retryRevision]);

  return (
    <StudioDialog
      title={purpose === "oral_audio" ? "选择完整口播音频" : "选择声音克隆样本"}
      onClose={onClose}
    >
      <form
        className="studio-picker-search"
        onSubmit={(event) => {
          event.preventDefault();
          setItems([]);
          setPage(1);
          setActiveQuery(query.trim());
        }}
      >
        <input
          aria-label="搜索云端音频"
          onChange={(event) => setQuery(event.target.value)}
          placeholder="输入音频名称"
          value={query}
        />
        <Button type="submit" variant="outline">
          搜索
        </Button>
      </form>
      {status === "error" ? (
        <Empty
          title="音频素材读取失败"
          description="请检查网络后重试。"
          action={
            <Button
              variant="outline"
              onClick={() => setRetryRevision((value) => value + 1)}
            >
              重试
            </Button>
          }
        />
      ) : status === "loading" && items.length === 0 ? (
        <Empty title="正在读取音频" description="正在查询云端素材库。" />
      ) : items.length === 0 ? (
        <Empty
          title="没有可用音频"
          description={
            purpose === "oral_audio"
              ? "可继续查询下一页，或返回口播页上传完整 MP3。"
              : "可继续查询下一页，或返回声音页上传合规样本。"
          }
          action={
            hasMore ? (
              <Button
                variant="outline"
                onClick={() => setPage((value) => value + 1)}
              >
                加载更多音频
              </Button>
            ) : undefined
          }
        />
      ) : (
        <>
          <div className="studio-picker-grid">
            {items.map((asset) => (
              <article key={asset.id} className="studio-picker-audio">
                <strong>{asset.name}</strong>
                <small>
                  {asset.source} · {asset.duration ?? "时长未知"}
                </small>
                {asset.url ? (
                  <audio
                    controls
                    src={asset.url}
                    aria-label={`预听${asset.name}`}
                  >
                    <track kind="captions" label="口播音频" />
                  </audio>
                ) : (
                  <small>预听地址暂不可用</small>
                )}
                <Button variant="outline" onClick={() => onSelect(asset)}>
                  选择{asset.name}
                </Button>
              </article>
            ))}
          </div>
          {hasMore && (
            <Button
              disabled={status === "loading"}
              variant="outline"
              onClick={() => setPage((value) => value + 1)}
            >
              {status === "loading" ? "加载中…" : "加载更多音频"}
            </Button>
          )}
        </>
      )}
    </StudioDialog>
  );
}

function StudioPicker({
  kind,
  onClose,
}: {
  kind: PickerKind;
  onClose: () => void;
}) {
  const {
    state,
    data,
    patchDraft,
    updateData,
    navigate,
    notify,
    user,
    videoCapabilities,
  } = useStudio();
  const readOnly = user.role === "auditor";
  const [referenceMediaFilter, setReferenceMediaFilter] = useState<
    "all" | "image" | "video" | "audio"
  >("all");
  const [referenceFileQuery, setReferenceFileQuery] = useState("");
  const normalizedReferenceQuery = referenceFileQuery.trim().toLowerCase();
  const matchesReferenceFilter = useCallback(
    (asset: StudioAsset) =>
      kind !== "reference" ||
      ((referenceMediaFilter === "all" ||
        asset.kind === referenceMediaFilter) &&
        (!normalizedReferenceQuery ||
          asset.name.toLowerCase().includes(normalizedReferenceQuery))),
    [kind, normalizedReferenceQuery, referenceMediaFilter],
  );
  const person = data.people.find((item) => item.id === state.draft.ipId);
  const usesCloudImages =
    kind === "reference" || kind === "first-frame" || kind === "tail-frame";
  const cloudImageCandidates = useMemo(
    () =>
      usesCloudImages
        ? data.materials.filter(
            (material) =>
              (kind === "reference" || material.kind === "image") &&
              (kind !== "reference" || isReferenceAsset(material)) &&
              matchesReferenceFilter(material) &&
              !data.assets.some((asset) => asset.id === material.id) &&
              (kind !== "reference" ||
                !state.draft.referenceIds.includes(material.id)),
          )
        : [],
    [
      data.assets,
      data.materials,
      kind,
      state.draft.referenceIds,
      usesCloudImages,
      matchesReferenceFilter,
    ],
  );
  const cloudImagePageSize = 6;
  const [cloudImagePage, setCloudImagePage] = useState(1);
  const [cloudImageUrls, setCloudImageUrls] = useState<Record<string, string>>(
    {},
  );
  const cloudImageOperationRef = useRef(0);
  const cloudImagePages = Math.max(
    1,
    Math.ceil(cloudImageCandidates.length / cloudImagePageSize),
  );
  const visibleCloudImages = useMemo(
    () =>
      cloudImageCandidates.slice(
        (cloudImagePage - 1) * cloudImagePageSize,
        cloudImagePage * cloudImagePageSize,
      ),
    [cloudImageCandidates, cloudImagePage],
  );
  useEffect(() => {
    if (!usesCloudImages) return;
    const operation = ++cloudImageOperationRef.current;
    const visible = visibleCloudImages;
    void Promise.allSettled(
      visible.map((asset) =>
        asset.url
          ? Promise.resolve(asset.url)
          : asset.assetId
            ? getAssetDownloadUrl(asset.assetId).then((result) => result.url)
            : Promise.resolve(undefined),
      ),
    ).then((results) => {
      if (operation !== cloudImageOperationRef.current) return;
      const resolved = Object.fromEntries(
        visible.flatMap((asset, index) => {
          const result = results[index];
          return result?.status === "fulfilled" && result.value
            ? [[asset.id, result.value]]
            : [];
        }),
      );
      // REFERENCE-MATERIAL-PREVIEW：按 id 合并而不是整表替换——翻页后上一页已
      // 签发的地址必须保留，否则已选中的素材缩略图会随翻页变空。
      if (!Object.keys(resolved).length) return;
      setCloudImageUrls((previous) => ({ ...previous, ...resolved }));
    });
    return () => {
      cloudImageOperationRef.current += 1;
    };
  }, [usesCloudImages, visibleCloudImages]);
  const title: Record<PickerKind, string> = {
    person: "选择人物 IP",
    image: "选择人物形象照片",
    "original-frame": "选择原始画面",
    "first-frame": "选择起始帧",
    "tail-frame": "选择结束帧",
    reference: "选择参考素材",
    avatar: "选择口播分身",
    voice: "选择已确认声音",
    audio: "选择完整口播音频",
    "voice-audio": "选择声音克隆样本",
    "avatar-photo": "选择单张照片制作分身",
  };
  const select = (patch: Partial<StudioDraft>) => {
    if (readOnly) return;
    patchDraft(patch);
    onClose();
  };
  if (kind === "audio" || kind === "voice-audio") {
    return (
      <AudioMaterialPicker
        onClose={onClose}
        purpose={kind === "audio" ? "oral_audio" : "voice_clone"}
        onSelect={(asset) => {
          updateData((current) => ({
            ...current,
            assets: mergeStudioAssets(current.assets, [asset]),
          }));
          select({ audioId: asset.id, voiceId: undefined });
        }}
      />
    );
  }
  // 视频生成的帧/参考选择额外提供素材库图片（C9 通道，用户归属）。
  const materials = visibleCloudImages.map((material) => ({
    ...material,
    url: material.url ?? cloudImageUrls[material.id],
  }));
  const referenceValidation = validateReferences(
    state.draft.referenceIds,
    [...data.assets, ...data.materials],
    {
      maxReferenceImages:
        videoCapabilities?.max_reference_images ?? DEFAULT_MAX_REFERENCE_IMAGES,
      maxReferenceVideos:
        videoCapabilities?.max_reference_videos ?? DEFAULT_MAX_REFERENCE_VIDEOS,
      maxReferenceAudios:
        videoCapabilities?.max_reference_audios ?? DEFAULT_MAX_REFERENCE_AUDIOS,
    },
  );
  const assets = [...materials, ...data.assets].filter((asset) =>
    kind === "reference"
      ? isReferenceAsset(asset) &&
        matchesReferenceFilter(asset) &&
        !state.draft.referenceIds.includes(asset.id)
      : asset.kind === "image" &&
        !asset.composite &&
        (kind !== "avatar-photo" || asset.source === "人物库场景造型") &&
        ((kind !== "image" && kind !== "avatar-photo") ||
          !person ||
          asset.personId === person.id),
  );
  return (
    <StudioDialog title={title[kind]} onClose={onClose}>
      <p>只带入本次需要的素材，取消不会修改当前创作。</p>
      {kind === "reference" ? (
        <div className="studio-reference-picker-toolbar">
          <input
            aria-label="搜索素材文件名"
            placeholder="输入文件名搜索"
            type="search"
            value={referenceFileQuery}
            onChange={(event) => {
              setReferenceFileQuery(event.target.value);
              setCloudImagePage(1);
            }}
          />
          <fieldset
            className="studio-reference-picker-filters"
            aria-label="素材类型"
          >
            {[
              ["all", "全部"],
              ["image", "图片"],
              ["video", "视频"],
              ["audio", "声音"],
            ].map(([value, label]) => (
              <Button
                key={value}
                variant={referenceMediaFilter === value ? "primary" : "outline"}
                aria-pressed={referenceMediaFilter === value}
                onClick={() => {
                  setReferenceMediaFilter(
                    value as "all" | "image" | "video" | "audio",
                  );
                  setCloudImagePage(1);
                }}
              >
                {label}
              </Button>
            ))}
          </fieldset>
        </div>
      ) : null}
      <div
        className={
          kind === "reference"
            ? "studio-picker-grid studio-picker-grid--reference"
            : "studio-picker-grid"
        }
      >
        {kind === "person"
          ? data.people.map((item) => (
              <button
                type="button"
                key={item.id}
                onClick={() => select({ ipId: item.id })}
              >
                {item.portrait ? (
                  <img src={item.portrait} alt="" />
                ) : (
                  <Icon name="person" size={48} />
                )}
                <strong>{item.name}</strong>
                <small>{item.role}</small>
              </button>
            ))
          : kind === "voice"
            ? person?.voices
                .filter((voice) => voice.confirmed)
                .map((voice) => (
                  <button
                    type="button"
                    key={voice.id}
                    onClick={() => select({ voiceId: voice.id })}
                  >
                    <Icon name="audio" size={36} />
                    <strong>{voice.name}</strong>
                    <small>已确认</small>
                  </button>
                ))
            : kind === "avatar"
              ? person?.avatars
                  .filter(
                    (avatar) => avatar.ready && avatar.origin === "视频制作",
                  )
                  .map((avatar) => (
                    <button
                      type="button"
                      key={avatar.id}
                      onClick={() => select({ avatarId: avatar.id })}
                    >
                      <Media
                        asset={data.assets.find(
                          (asset) => asset.id === avatar.imageId,
                        )}
                        alt={avatar.name}
                      />
                      <strong>{avatar.name}</strong>
                      <small>{avatar.origin} · 可用于口播</small>
                    </button>
                  ))
              : assets.map((asset) => (
                  <button
                    type="button"
                    key={asset.id}
                    onClick={() => {
                      // REFERENCE-MATERIAL-PREVIEW：云素材选中即写回 data.assets，
                      // 不再要求「签名地址已就绪」——按页签发的地址是异步的，等它
                      // 就绪才回写会让用户在签发完成前选中的素材永远没有预览。
                      // 缺地址由参考页的批量解析补齐（mergeStudioAssets 保留已有 url）。
                      if (usesCloudImages) {
                        updateData((current) => ({
                          ...current,
                          assets: mergeStudioAssets(current.assets, [asset]),
                        }));
                      }
                      if (kind === "avatar-photo") {
                        select({ imageId: asset.id });
                        navigate("person-avatars", {
                          selectedPersonId: person?.id,
                          returnTo: state.page,
                        });
                        notify(
                          "已选择单张照片作为制作原料。照片尚不是口播分身，需完成制作后才能使用。",
                        );
                      } else if (kind === "reference") {
                        if (referenceValidation.issues.length > 0) {
                          notify("请先整理旧草稿中的无效参考素材。");
                          return;
                        }
                        if (
                          asset.kind !== "image" &&
                          asset.durationSeconds !== undefined &&
                          (asset.durationSeconds >
                            MAX_REFERENCE_MEDIA_SECONDS ||
                            asset.durationSeconds < MIN_REFERENCE_MEDIA_SECONDS)
                        ) {
                          notify(
                            asset.kind === "video"
                              ? `参考视频须为 ${MIN_REFERENCE_MEDIA_SECONDS}–${MAX_REFERENCE_MEDIA_SECONDS} 秒，请裁剪后再选取。`
                              : `参考音频须为 ${MIN_REFERENCE_MEDIA_SECONDS}–${MAX_REFERENCE_MEDIA_SECONDS} 秒，请裁剪后再选取。`,
                          );
                          return;
                        }
                        const atKindLimit =
                          asset.kind === "image"
                            ? referenceValidation.imageCount >=
                              referenceValidation.imageLimit
                            : asset.kind === "video"
                              ? referenceValidation.videoCount >=
                                referenceValidation.videoLimit
                              : referenceValidation.audioCount >=
                                referenceValidation.audioLimit;
                        if (atKindLimit) {
                          notify(
                            asset.kind === "image"
                              ? `当前最多选择 ${referenceValidation.imageLimit} 张参考图。`
                              : asset.kind === "video"
                                ? `当前最多选择 ${referenceValidation.videoLimit} 个参考视频。`
                                : `当前最多选择 ${referenceValidation.audioLimit} 个参考音频。`,
                          );
                          return;
                        }
                        const nextReferences = validateReferences(
                          [...referenceValidation.referenceIds, asset.id],
                          [...referenceValidation.assets, asset],
                        );
                        if (nextReferences.issues.length > 0) {
                          notify(nextReferences.issues[0]);
                          return;
                        }
                        select({
                          referenceIds: [
                            ...referenceValidation.referenceIds,
                            asset.id,
                          ],
                        });
                      } else
                        select(
                          kind === "image"
                            ? { imageId: asset.id }
                            : kind === "original-frame"
                              ? {
                                  originalImageId: asset.id,
                                  frameConfirmed: false,
                                }
                              : kind === "first-frame"
                                ? { firstFrameId: asset.id }
                                : kind === "tail-frame"
                                  ? { tailFrameId: asset.id }
                                  : { audioId: asset.id, voiceId: undefined },
                        );
                    }}
                  >
                    {asset.kind === "audio" ? (
                      <Icon name="audio" size={40} />
                    ) : (
                      <Media asset={asset} alt={asset.name} />
                    )}
                    <strong>{asset.name}</strong>
                    <small>{asset.source}</small>
                  </button>
                ))}
      </div>
      {kind === "reference" && !assets.length ? (
        <Empty
          title="没有符合条件的素材"
          description="请更换素材类型或文件名关键词。"
        />
      ) : null}
      {usesCloudImages && cloudImageCandidates.length > cloudImagePageSize ? (
        <nav className="content-pagination" aria-label="图片素材分页">
          <Button
            aria-label="上一页素材"
            disabled={cloudImagePage === 1}
            variant="outline"
            onClick={() => setCloudImagePage((page) => page - 1)}
          >
            ‹
          </Button>
          <span>
            {cloudImagePage} / {cloudImagePages}
          </span>
          <Button
            aria-label="下一页素材"
            disabled={cloudImagePage === cloudImagePages}
            variant="outline"
            onClick={() => setCloudImagePage((page) => page + 1)}
          >
            ›
          </Button>
        </nav>
      ) : null}
      {((kind === "voice" &&
        !person?.voices.some((voice) => voice.confirmed)) ||
        (kind === "avatar" &&
          !person?.avatars.some(
            (avatar) => avatar.ready && avatar.origin === "视频制作",
          )) ||
        (kind === "person" && !data.people.length)) && (
        <Empty
          title="没有可选的已就绪资产"
          description="请先在人物库中准备该人物的素材"
          action={
            <Button
              onClick={() => {
                onClose();
                navigate(
                  kind === "voice"
                    ? "person-voices"
                    : kind === "avatar"
                      ? "person-avatars"
                      : "people",
                  { selectedPersonId: person?.id, returnTo: state.page },
                );
              }}
            >
              前往人物库
            </Button>
          }
        />
      )}
    </StudioDialog>
  );
}
