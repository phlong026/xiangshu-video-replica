import {
  useCallback,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import {
  createIndependentVideoTask,
  createOralTask,
  createPromptOptimization,
  customerGetWallet,
  customerVisibleErrorMessage,
  defaultBatchProvider,
  type GenerationBatch,
  type GenerationPriceQuote,
  type GenerationRatio,
  getGenerationBatch,
  getGenerationPriceQuote,
  getIndependentCapabilities,
  getOralPrice,
  getPromptOptimization,
  getWallet,
  type IndependentCapabilities,
  listMaterials,
  type OralPrice,
  type Project,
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
import { createCopyExtractionProgress } from "./copyExtractionProgress";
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
  loadStudioEntities,
  loadViralVideos,
  mergeTaskPoll,
  persistCloudDraft,
  persistSavedScript,
  previewStudioAssets,
  publishScriptVersion,
  refreshStaleTasks,
  reloadStats,
  reloadTasks,
  type ScriptExtractionResult,
  selectTasks,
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
  blankScript,
  buildOralInput,
  createState,
  createStudioWorkspaceState,
  draftCopyAnchor,
  frameAsset,
  hasCopyResult,
  isReferenceAsset,
  mergeStudioAssets,
  navigateStudioState,
  normalizeOralDraft,
  normalizeStudioPage,
  patchStudioDraft,
  referenceAssetsById,
  referenceSelectionIssue,
  replaceAssets,
  studioHashForState,
  studioRouteFromHash,
  validateReferences,
  videoIntent,
  withImportedProject,
  withPersonScenes,
} from "./state";
import { taskIsActive } from "./taskResults";
import type {
  LivePanel,
  PickerKind,
  StudioAsset,
  StudioContextValue,
  StudioData,
  StudioDraft,
  StudioPage,
  StudioState,
  StudioStore,
  StudioTask,
} from "./types";
import { Button, Empty, Hint, Icon, Media, StudioDialog } from "./ui";
import { draftReferences, useDraftReferences } from "./useDraftReferences";
import { WorkspaceSearch } from "./WorkspaceSearch";
import "./studio.css";

type Props = WorkspaceShellProps & {
  reviewData?: StudioData;
  initialState?: StudioState;
};

type StudioQuote =
  | { status: "idle" | "loading" }
  | { status: "error"; message: string }
  | { status: "oral"; value: OralPrice }
  | { status: "video"; value: GenerationPriceQuote };

const idleQuote: StudioQuote = { status: "idle" };
const loadingQuote: StudioQuote = { status: "loading" };
const quoteError = (message: string): StudioQuote => ({
  status: "error",
  message,
});

type GenerationQuoteInput = {
  resolution: "768P" | "2K";
  duration_seconds: number;
  quantity: number;
};

type GenerationKind = "数字人口播" | "视频生成";
type Submission = {
  attempt?: symbol;
  request?: { fingerprint: string; key: string };
};

// 报价不参与幂等指纹。仅业务内容变化或确认受理后才换键。
function submissionKey(submission: Submission, input: object) {
  const fingerprint = JSON.stringify(input);
  if (submission.request?.fingerprint !== fingerprint)
    submission.request = { fingerprint, key: crypto.randomUUID() };
  return submission.request.key;
}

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
  capabilities?: IndependentCapabilities,
): GenerationQuoteInput {
  const resolution = draft.resolution === "2K" ? "2K" : "768P";
  return {
    resolution,
    duration_seconds: normalizeCustomerDuration(
      draft.duration,
      customerDurationMax(capabilities, resolution),
    ),
    quantity: draft.count === 2 || draft.count === 4 ? draft.count : 1,
  };
}

const emptyData: StudioStore = {
  people: [],
  assets: [],
  materials: [],
  videos: [],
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

function extractionPatch(
  draft: StudioDraft,
  result: ScriptExtractionResult,
  restoring: boolean,
  copySource: StudioDraft["copyExtractionSource"],
): Partial<StudioDraft> {
  const sameSource =
    draft.projectId === result.projectId &&
    (draft.sourceAssetId ?? draft.sourceId) === result.sourceAssetId;
  const script = sameSource ? draft.script : blankScript();
  const edited = hasCopyResult(script);
  const receipt = draft.copyExtractionReceipt;
  return {
    projectId: result.projectId,
    sourceId: result.sourceAssetId,
    sourceAssetId: result.sourceAssetId,
    copyExtractionSource: copySource,
    copyExtractionReceipt:
      restoring && receipt?.taskId === result.taskId && !receipt.pending
        ? receipt
        : {
            taskId: result.taskId,
            chargedCredits: result.chargedCredits,
            reused: result.reused,
          },
    copyExtractionError: undefined,
    scriptEdited: true,
    script: {
      ...script,
      original: result.text,
      text: edited ? script.text : "",
      resultKind: edited ? "manual" : "extracted",
      confirmed: false,
    },
  };
}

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
  const [workspace, setWorkspace] = useState(() => {
    const initial = (): StudioState => {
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
    };
    return createStudioWorkspaceState(currentUser.id, initial());
  });
  const state = useSyncExternalStore(
    workspace.subscribe,
    workspace.getSnapshot,
  );
  const { update: setState, readDraft } = workspace;
  const activeWorkspace = useRef(workspace);
  useLayoutEffect(() => {
    activeWorkspace.current = workspace;
  }, [workspace]);
  const isCurrentWorkspace = useCallback(
    () => mountedRef.current && activeWorkspace.current === workspace,
    [workspace],
  );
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
  const fixture = review ? reviewData : undefined;
  const initialStore = () => {
    if (!fixture) return emptyData;
    const { tasks: _tasks, generationBatches: _batches, ...initial } = fixture;
    return initial;
  };
  const [store, setData] = useState<StudioStore>(initialStore);
  const tasks = useMemo(
    () => selectTasks(store.taskFacts, fixture?.tasks),
    [store.taskFacts, fixture?.tasks],
  );
  const data = useMemo<StudioData>(
    () => ({ ...store, tasks, generationBatches: store.taskFacts?.batches }),
    [store, tasks],
  );
  const activeCount = useMemo(() => tasks.filter(taskIsActive).length, [tasks]);
  if (workspace.accountId !== currentUser.id) {
    const next = createState(state.page);
    // 换号后清空内容，但正在手动写稿的用户可以继续在同一输入框编辑。
    if (state.page === "copy" && hasCopyResult(state.draft.script))
      next.draft.script.resultKind = "manual";
    setWorkspace(createStudioWorkspaceState(currentUser.id, next));
    setData(initialStore());
  }
  // 任务轮询在定时器闭包里读取最新任务清单（含「加载更多」出来的历史任务）。
  const dataRef = useRef(data);
  dataRef.current = data;
  const [revision, setRevision] = useState<{
    preserveTasksFor?: typeof workspace;
  }>({});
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
  const confirmation = useRef<ShowConfirmation | null>(null);
  const generationRef = useRef<StudioTask["type"] | undefined>(undefined);
  const generationDialogRevisionRef = useRef(0);
  const mountedRef = useRef(true);
  const [menuOpen, setMenuOpen] = useState(false);
  const menuButtonRef = useRef<HTMLButtonElement>(null);
  const menuCloseRef = useRef<HTMLButtonElement>(null);
  const accountButtonRef = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => {
    if (!menuOpen) return;
    menuCloseRef.current?.focus();
    const mobile = window.matchMedia?.("(max-width: 800px)");
    const closeOnDesktop = () => {
      if (!mobile?.matches) setMenuOpen(false);
    };
    mobile?.addEventListener("change", closeOnDesktop);
    return () => mobile?.removeEventListener("change", closeOnDesktop);
  }, [menuOpen]);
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
  const [oralSubmitting, setOralSubmitting] = useState(false);
  // ---- 视频生成（C2 独立创作）----
  const [capability, setCapability] = useState<
    "loading" | "error" | IndependentCapabilities | undefined
  >(review ? undefined : "loading");
  const videoCapabilitiesStatus =
    typeof capability === "string" ? capability : "ready";
  const videoCapabilities =
    typeof capability === "object" ? capability : undefined;
  const [videoCapabilitiesRevision, setVideoCapabilitiesRevision] = useState(0);
  const [referenceAssetsStatus, setReferenceAssetsStatus] = useState<
    "loading" | "error" | "idle"
  >("idle");
  const referenceAssetsPending = referenceAssetsStatus === "loading";
  const referenceAssetsError = referenceAssetsStatus === "error";
  const [videoSubmitting, setVideoSubmitting] = useState(false);
  const [videoSubmitError, setVideoSubmitError] = useState("");
  const [videoSubmitRejected, setVideoSubmitRejected] = useState(false);
  const operationRef = useRef(0);
  const loadedPeopleRef = useRef(new Set<string>());
  const restoredAssetsRef = useRef<StudioAsset[]>([]);
  const submissions = useRef<Record<GenerationKind, Submission>>({
    数字人口播: {},
    视频生成: {},
  });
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
  const replaceDraft = useCallback(
    (draft: StudioDraft, updateRoute = false) => {
      const next = setState((previous) => ({ ...previous, draft }));
      if (updateRoute)
        window.history.replaceState(null, "", studioHashForState(next));
    },
    [setState],
  );
  const closeGenerationDialog = useCallback(() => {
    generationDialogRevisionRef.current += 1;
    generationRef.current = undefined;
    confirmation.current?.();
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
  const [progress] = useState(createCopyExtractionProgress);
  useLayoutEffect(() => progress.reset, [progress]);
  const saveAccountRef = useRef(currentUser.id);
  const draftAccountGenerationRef = useRef(0);
  const savePermissionGenerationRef = useRef(permissionGenerationRef.current);
  // 外部传入的草稿可原地修改，每轮渲染重算一次完整快照。
  const renderedSaveScope = savedDraftScope(currentUser.id, state.draft);
  const saveScopeRef = useRef(renderedSaveScope);
  const renderedPermissionGeneration = permissionGenerationRef.current;
  useLayoutEffect(() => {
    const accountChanged = saveAccountRef.current !== currentUser.id;
    const accessChanged =
      accountChanged ||
      savePermissionGenerationRef.current !== renderedPermissionGeneration;
    if (!accessChanged && saveScopeRef.current === renderedSaveScope) return;
    if (accessChanged) progress.reset();
    if (accountChanged) {
      // 单独记录换号，既挡住 A→B→A 的旧回执，也不把普通编辑当成换号。
      draftAccountGenerationRef.current += 1;
      operationRef.current += 1;
      referenceAssetsRequestRef.current += 1;
      referenceAssetsDraftIdRef.current = undefined;
      restoredAssetsRef.current = [];
      setReferenceAssetsStatus("idle");
      closeGenerationDialog();
      setLivePanel(undefined);
      setHandoffBatch(null);
      setPicker(undefined);
      lastDraftRevisionRef.current = undefined;
      setDiscardBusy(false);
    }
    if (accountChanged || currentUserRoleRef.current === "auditor") {
      draftTouchedRef.current = false;
    }
    window.clearTimeout(draftSaveTimerRef.current);
    draftSaveTimerRef.current = undefined;
    saveAccountRef.current = currentUser.id;
    saveScopeRef.current = renderedSaveScope;
    savePermissionGenerationRef.current = renderedPermissionGeneration;
    saveOperationRef.current += 1;
  }, [
    currentUser.id,
    renderedPermissionGeneration,
    renderedSaveScope,
    closeGenerationDialog,
    progress,
  ]);
  const referenceAssetsRequestRef = useRef(0);
  const referenceAssetsDraftIdRef = useRef<string | undefined>(undefined);
  useEffect(() => {
    return () => {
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
  // 入队、实际写入、处理回执都要检查同一版本。跨账号或角色往返后旧保存不可复活。
  const currentSaveGuard = useCallback((accountId: string, scope: string) => {
    const operation = saveOperationRef.current;
    const permission = permissionGenerationRef.current;
    return () =>
      mountedRef.current &&
      currentUserRoleRef.current !== "auditor" &&
      permissionGenerationRef.current === permission &&
      saveOperationRef.current === operation &&
      saveAccountRef.current === accountId &&
      saveScopeRef.current === scope;
  }, []);
  const scheduleDraftSave = useCallback(
    (draft: StudioDraft) => {
      if (review || currentUserRoleRef.current === "auditor") return;
      const accountId = currentUser.id;
      const scope = saveScopeRef.current;
      const isCurrent = currentSaveGuard(accountId, scope);
      window.clearTimeout(draftSaveTimerRef.current);
      draftSaveTimerRef.current = window.setTimeout(() => {
        if (!isCurrent()) return;
        void cloudDraftQueue
          .persist(scope, draft, accountId, isCurrent)
          .catch((cause: unknown) => {
            if (!isCurrent()) return;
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
          });
      }, DRAFT_AUTOSAVE_DELAY_MS);
    },
    [review, currentUser.id, notify, currentSaveGuard, cloudDraftQueue],
  );

  useEffect(() => {
    if (currentUser.role !== "auditor") return;
    window.clearTimeout(draftSaveTimerRef.current);
    draftSaveTimerRef.current = undefined;
    closeGenerationDialog();
    submissions.current = { 数字人口播: {}, 视频生成: {} };
    setPicker(undefined);
    setOralSubmitting(false);
    setVideoSubmitting(false);
  }, [currentUser.role, closeGenerationDialog]);

  const restoreDraftAssets = useCallback(
    async (draft: StudioDraft) => {
      const request = ++referenceAssetsRequestRef.current;
      referenceAssetsDraftIdRef.current = draft.id;
      setReferenceAssetsStatus("loading");
      try {
        const restored = await loadDraftMaterials(draft);
        if (
          request !== referenceAssetsRequestRef.current ||
          readDraft().id !== draft.id
        )
          return;
        setReferenceAssetsStatus("idle");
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
          readDraft().id !== draft.id
        )
          return;
        setReferenceAssetsStatus("error");
      }
    },
    [notify, readDraft],
  );

  const retryReferenceAssets = useCallback(() => {
    const draft = readDraft();
    if (referenceAssetsDraftIdRef.current !== draft.id) return;
    void restoreDraftAssets(draft);
  }, [restoreDraftAssets, readDraft]);

  // Draft recovery is opt-in. A transient read failure is not an empty draft.
  useEffect(() => {
    void draftReadRevision;
    if (review) return;
    const role = currentUser.role;
    let active = true;
    const permission = permissionGenerationRef.current;
    const current = () =>
      active &&
      isCurrentWorkspace() &&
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
          replaceDraft(draft);
          void restoreDraftAssets(draft);
        } else if (shouldPromptRestore(restore)) {
          setPendingRestore({ ...restore, accountId: currentUser.id });
        }
      })
      .catch(() => {
        if (current()) setDraftReadErrorAccount(currentUser.id);
      });
    const initialScripts = workspace.getSnapshot().savedScripts;
    void loadSavedScriptList()
      .then((saved) => {
        if (current() && saved.length)
          setState((previous) =>
            previous.savedScripts === initialScripts
              ? { ...previous, savedScripts: saved }
              : previous,
          );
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
    workspace,
    isCurrentWorkspace,
    replaceDraft,
    setState,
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
    if (!isCurrentWorkspace()) return;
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
    replaceDraft(draft, true);
    notify("已恢复上次云端草稿，请核对内容并确认终稿。");
    void restoreDraftAssets(draft);
  };

  const captureAccount = () => isCurrentWorkspace;
  // 放弃只删「上次存下的那份」，不动用户这次已经敲进去的内容——
  // 提示还挂着时用户完全可能已经开始写新的了。
  const discardPendingRestore = () => {
    if (currentUserRoleRef.current === "auditor" || discardBusy) return;
    const isCurrentAccount = captureAccount();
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
    const restoringDraftId = referenceAssetsDraftIdRef.current;
    if (restoringDraftId && restoringDraftId !== state.draft.id) {
      referenceAssetsRequestRef.current += 1;
      referenceAssetsDraftIdRef.current = undefined;
      setReferenceAssetsStatus("idle");
    }
    if (draftTouchedRef.current) scheduleDraftSave(state.draft);
  }, [state.draft, scheduleDraftSave]);
  // 视频生成能力探测（扩展模式是否开放、单批上限）；审核模式不探测。
  // biome-ignore lint/correctness/useExhaustiveDependencies: 修订号专门用于用户点击后重新发起能力请求。
  useEffect(() => {
    if (review) return;
    let active = true;
    setCapability("loading");
    void getIndependentCapabilities()
      .then((capabilities) => {
        if (active) setCapability(capabilities);
      })
      .catch(() => {
        if (active) setCapability("error");
      });
    return () => {
      active = false;
    };
  }, [review, videoCapabilitiesRevision]);

  const retryVideoCapabilities = useCallback(
    () => setVideoCapabilitiesRevision((value) => value + 1),
    [],
  );

  // 同一时刻只有一个确认弹窗，重取报价只依赖当前模式的计价参数。

  // 权限失效要静默丢弃响应。仅编辑上下文变化时仍要提示已经受理的任务。
  const submissionContext = (kind: GenerationKind, draft: StudioDraft) => {
    const dialogRevision = generationDialogRevisionRef.current;
    const permissionGeneration = permissionGenerationRef.current;
    const draftFingerprint = JSON.stringify(draft);
    const page = workspace.getSnapshot().page;
    const stillAuthorized = () =>
      isCurrentWorkspace() &&
      currentUserRoleRef.current !== "auditor" &&
      permissionGenerationRef.current === permissionGeneration;
    const isCurrent = () =>
      stillAuthorized() &&
      generationDialogRevisionRef.current === dialogRevision &&
      generationRef.current === kind &&
      workspace.getSnapshot().page === page &&
      JSON.stringify(readDraft()) === draftFingerprint;
    return { page, stillAuthorized, isCurrent };
  };

  const refresh = useCallback(() => {
    setRevision({});
    setWalletRevision((value) => value + 1);
  }, []);

  // 一句话需求 → 标准六段式：复用服务端提示词优化（按次计费），提交被结构
  // 门禁拦下时由 submitGeneration 自动调用一次。
  const autoOptimizeReferencePrompt = async (
    draft: StudioDraft,
  ): Promise<string | null> => {
    const { resolution, duration_seconds } = videoQuoteInput(
      draft,
      videoCapabilities,
    );
    let result = await createPromptOptimization({
      route: "reference",
      duration_seconds,
      ratio: draft.ratio as GenerationRatio,
      resolution,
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
    const validation = draftReferences(
      draft.referenceIds,
      data,
      videoCapabilities,
    );
    if (validation.issues[0]) return validation.issues[0];
    if (validation.referenceIds.length === 0) return "请至少选择一个参考素材";
    return undefined;
  };

  const sendOral = (
    draft: StudioDraft,
    submission: Submission,
    price: OralPrice,
  ) => {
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
    return createOralTask({
      ...request,
      idempotencyKey: submissionKey(submission, request),
      quoteToken: price.quote_token,
      maxCredits: price.max_credits,
    });
  };
  const sendVideo = (
    draft: StudioDraft,
    submission: Submission,
    price: GenerationPriceQuote,
    quoteInput: GenerationQuoteInput,
  ) => {
    const { mode, prompt, ratio } = videoIntent(state.page, draft);
    if (mode === "l2v")
      throw new Error("仅尾帧生成尚待验证，可先编辑或优化提示词。");
    if (mode === "r2v") {
      const error = referenceDraftError(draft);
      if (error) throw new Error(error);
    }
    const request = {
      display_name: draft.videoName?.trim() || "未命名视频",
      mode,
      prompt_text:
        mode === "r2v" ? constrainReferenceVideoPrompt(prompt) : prompt,
      first_frame_asset_id:
        mode === "i2v" ? (draft.firstFrameId ?? null) : null,
      last_frame_asset_id:
        mode === "i2v" && videoCapabilities?.last_frame_enabled !== false
          ? (draft.tailFrameId ?? null)
          : null,
      reference_asset_ids: mode === "r2v" ? draft.referenceIds : [],
      output_duration_seconds: quoteInput.duration_seconds,
      resolution: quoteInput.resolution,
      ratio,
      quantity: quoteInput.quantity,
      provider: defaultBatchProvider(),
    };
    return createIndependentVideoTask({
      ...request,
      idempotency_key: submissionKey(submission, request),
      quote_token: price.quote_token,
      max_credits: price.max_credits,
    });
  };

  const submitGeneration = async (
    kind: GenerationKind,
    quote: StudioQuote,
    rejectQuote: (message: string) => void,
    autoOptimizeRetried = false,
  ) => {
    const oralQuote = quote.status === "oral" ? quote.value : null;
    const videoQuote = quote.status === "video" ? quote.value : null;
    if (currentUserRoleRef.current === "auditor") {
      notify("当前账号为只读权限，不能提交生成。");
      return;
    }
    const submission = submissions.current[kind];
    if (submission.attempt) return;
    const draft = readDraft();
    const oral = kind === "数字人口播";
    let send: () => Promise<Pick<GenerationBatch, "id" | "status">>;
    if (oral) {
      if (
        generationRef.current !== kind ||
        oralQuote?.unit_price_fen == null ||
        !isCurrentQuote(oralQuote)
      ) {
        rejectQuote("请重新获取并确认口播报价后再提交。");
        notify("请先取得有效口播报价后再提交。");
        return;
      }
      send = () => sendOral(draft, submission, oralQuote);
    } else {
      if (generationRef.current !== kind) return;
      if (draft.replicaPreparationPending) {
        notify("请先完成复刻准备并交接新提示词与采用首帧。");
        return;
      }
      if (draft.promptBindingsStale) {
        notify("请先核对当前提示词与参考素材的绑定。");
        return;
      }
      const input = videoQuoteInput(draft, videoCapabilities);
      if (!quoteMatchesInput(videoQuote, input)) {
        rejectQuote("请重新获取并确认当前参数的视频报价后再提交。");
        notify("请先取得与当前参数一致的视频报价后再提交。");
        return;
      }
      send = () => sendVideo(draft, submission, videoQuote, input);
      setVideoSubmitError("");
      setVideoSubmitRejected(false);
    }
    const { page, stillAuthorized, isCurrent } = submissionContext(kind, draft);
    const setBusy = oral ? setOralSubmitting : setVideoSubmitting;
    const attempt = Symbol();
    submission.attempt = attempt;
    setBusy(true);
    const release = () => {
      if (
        submission.attempt !== attempt ||
        submissions.current[kind] !== submission
      )
        return;
      submission.attempt = undefined;
      setBusy(false);
    };
    try {
      const result = await send();
      if (!stillAuthorized()) return;
      const current = isCurrent();
      const failed = oral && result.status === "FAILED";
      if (current) {
        submission.request = undefined;
        closeGenerationDialog();
        if (failed) {
          notify("口播任务提交未成功，请核对素材后重试。");
          return;
        }
        if (!oral) patchDraft({ videoBatchId: result.id });
      } else if (failed) return;
      // 编辑或重开弹窗不影响已受理的预扣，保留旧键供同内容重放。
      notify(
        oral
          ? "口播任务已提交，可在任务中心查看进度。"
          : current
            ? "视频生成任务已提交，可在预览区查看进度。"
            : "视频生成任务已提交，可在任务中心查看进度。",
      );
      if (oral && current) navigate("tasks");
      refresh();
    } catch (cause: unknown) {
      if (!isCurrent()) return;
      if (isQuoteRejection(cause))
        rejectQuote("报价已改变或过期，请重新获取并确认后再提交。");
      if (oral) {
        notify(
          customerVisibleErrorMessage(cause, "口播任务提交失败，请稍后重试。"),
        );
        if (isInsufficientCredits(cause)) openLive("wallet");
        return;
      }
      // 参考生视频「一句话需求直接生成」：结构门禁（422）拦下后自动按参考
      // 素材生成标准六段式提示词（含 1 次优化计费，已 notify），然后重提一次；
      // 仍不成立才交回常规错误处理，避免用户手动来回点。
      const errorCode = (cause as { code?: string }).code;
      const errorStatus = (cause as { status?: number }).status;
      if (
        !autoOptimizeRetried &&
        page === "reference" &&
        errorStatus === 422 &&
        (errorCode === "H3_STRUCTURE_INVALID" ||
          errorCode === "SHOT_SEQUENCE_INVALID")
      ) {
        notify(
          "提示词还不是标准六段式：正在按参考素材自动生成标准提示词（含 1 次提示词优化计费），完成后自动提交。",
        );
        try {
          const optimized = await autoOptimizeReferencePrompt(draft);
          if (!isCurrent()) return;
          if (optimized) {
            patchDraft({ referencePrompt: optimized });
            // 优化按次计费，等待期间保持锁定，只在自动重提前交出提交权。
            release();
            void submitGeneration(kind, quote, rejectQuote, true);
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

      setVideoSubmitError(
        customerVisibleErrorMessage(
          cause,
          "视频生成任务提交失败，请稍后重试。",
        ),
      );
      setVideoSubmitRejected(
        isQuoteRejection(cause) ||
          (cause instanceof Error && "status" in cause && cause.status === 422),
      );
    } finally {
      release();
    }
  };

  // 仅合并同一工作台、同一账号在本轮启动时的同步读取。重新入页、聚焦和到期补查都重新请求。
  const opening = useRef<{
    accountId: string;
    request: ReturnType<typeof loadViralVideos>;
  } | null>(null);
  const readHomepage = useCallback(() => {
    if (opening.current?.accountId !== currentUser.id) {
      opening.current = {
        accountId: currentUser.id,
        request: loadViralVideos(),
      };
      queueMicrotask(() => {
        opening.current = null;
      });
    }
    return opening.current.request;
  }, [currentUser.id]);

  // biome-ignore lint/correctness/useExhaustiveDependencies: revision explicitly requests a full reload.
  useEffect(() => {
    if (review) return;
    // Every core reload replaces the asset slice, including a same-account
    // profile refresh. Its person cache must be invalidated at the same time.
    loadedPeopleRef.current.clear();
    let active = true;
    const options = { includeViral: true, readHomepage };
    const entitiesOnly = revision.preserveTasksFor === workspace;
    const start = dataRef.current.taskFacts;
    setData((previous) => ({ ...previous, loading: true }));
    const coreLoad: Promise<StudioStore> = entitiesOnly
      ? loadStudioEntities(options)
      : loadStudioData(workspaceUser, options);
    void coreLoad
      .then((result) => {
        if (active)
          setData((previous) => {
            // 刷新期间发生翻页或批次操作时，列表、投影和分页一起保留。
            const detailFirst =
              !entitiesOnly &&
              !start &&
              previous.taskFacts &&
              !previous.taskFacts.batches &&
              result.taskFacts;
            const preserveTasks =
              entitiesOnly || (previous.taskFacts !== start && !detailFirst);
            return {
              ...emptyData,
              ...result,
              videos: previous.videos,
              assets: mergeStudioAssets(
                result.assets,
                restoredAssetsRef.current,
              ),
              ...(detailFirst && {
                taskFacts: {
                  ...mergeTaskPoll(
                    { ...previous, taskFacts: start },
                    previous,
                    {
                      taskFacts: detailFirst,
                      pagination: result.pagination,
                    },
                  ).taskFacts,
                  order: undefined,
                },
              }),
              ...(preserveTasks && {
                taskFacts: previous.taskFacts,
                pagination: {
                  ...result.pagination,
                  generationTasks: previous.pagination?.generationTasks,
                  replicaTasks: previous.pagination?.replicaTasks,
                  oralTasks: previous.pagination?.oralTasks,
                },
              }),
            };
          });
      })
      .catch((cause: unknown) => {
        if (active)
          setData((previous) => ({
            ...(entitiesOnly || previous.taskFacts !== start
              ? previous
              : emptyData),
            loading: false,
            errors: [
              customerVisibleErrorMessage(cause, "工作区暂不可用，请重试。"),
            ],
          }));
      });
    return () => {
      active = false;
    };
    // MATERIAL-PERF-C（P0-5）：bootstrap 只随 user.id 重跑——profile 异步到达
    // 只改 display_name/username，若随整个 workspaceUser 依赖会把首屏全量
    // 加载整体重跑一遍（double bootstrap，第一遍全部作废）。
  }, [review, workspaceUser.id, revision, readHomepage]);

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
      const start = dataRef.current;
      const tasks = reloadTasks(currentUser).then(async (page) => {
        if (!current()) return;
        const stale = await refreshStaleTasks(
          dataRef.current.tasks,
          selectTasks(page.taskFacts),
          page.taskFacts.replicaUnavailable,
        );
        if (!current()) return;
        setData((previous) =>
          current() ? mergeTaskPoll(start, previous, page, stale) : previous,
        );
      });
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
        setData((previous) =>
          withPersonScenes(previous, personToLoad, result, "open"),
        );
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
  }, [livePanel, refresh, setState]);

  const navigate = useCallback<StudioContextValue["navigate"]>(
    (page, patch = {}) => {
      if (!isCurrentWorkspace()) return;
      operationRef.current += 1;
      const next = setState((previous) =>
        navigateStudioState(previous, page, patch),
      );
      window.history.pushState(null, "", studioHashForState(next));
      if (menuOpen) setMenuOpen(false);
      if (showSearch) setShowSearch(false);
      if (livePanel) {
        refresh();
        setLivePanel(undefined);
      }
      window.scrollTo?.({ top: 0 });
    },
    [isCurrentWorkspace, setState, menuOpen, showSearch, livePanel, refresh],
  );
  const patchDraft = (
    patch: Partial<StudioDraft>,
    options?: { persistNow?: boolean },
  ) => {
    if (!isCurrentWorkspace() || currentUserRoleRef.current === "auditor")
      return;
    const current = readDraft();
    if (Object.hasOwn(patch, "ipId") && patch.ipId !== current.ipId)
      notify(
        "人物已更换，请重新选择该人物的分身和声音，并核对文案中的自我介绍。",
      );
    draftTouchedRef.current = true;
    const next = patchStudioDraft(current, patch, data.people);
    replaceDraft(next);
    // persistNow：跳转类调用（复刻页「去 AI 视频创作」）要求立即落库——
    // 用户下一屏就可能刷新或退出，这份草稿不能停在 2 秒防抖窗口里。
    // 与自动保存共用同一条云草稿队列；先清掉排队中的旧防抖保存，避免它
    // 携带更旧的快照稍后回写。保存失败保留 touched 标记，后续编辑仍会兜底。
    if (options?.persistNow && !review) {
      const accountId = currentUser.id;
      const permissionGeneration = permissionGenerationRef.current;
      const operation = saveOperationRef.current;
      window.clearTimeout(draftSaveTimerRef.current);
      draftSaveTimerRef.current = undefined;
      void persistCloudDraftForScope(next, accountId, () =>
        Boolean(
          mountedRef.current &&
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
    return next;
  };
  const patchDraftRef = useRef(patchDraft);
  patchDraftRef.current = patchDraft;
  const deliveredExtractionTasksRef = useRef(new Set<string>());
  const {
    id: extractionDraftId,
    projectId: extractionProjectId,
    sourceAssetId: extractionAssetId,
  } = state.draft;
  const restoringTaskId = state.draft.copyExtractionReceipt?.pending
    ? state.draft.copyExtractionReceipt.taskId
    : undefined;
  useEffect(() => {
    const initial = progress.getSnapshot();
    if (
      review ||
      currentUserRoleRef.current === "auditor" ||
      !extractionProjectId ||
      !extractionAssetId ||
      initial.active
    ) {
      return;
    }
    let active = true;
    let request: ReturnType<typeof progress.begin> | undefined;
    // 查询期间若启动过手动提取，即使已经结束，也不能用旧查询覆盖新稿。
    const restorationStillCurrent = () =>
      (request ? request.isCurrent() : progress.getSnapshot() === initial) &&
      active &&
      mountedRef.current &&
      saveAccountRef.current === currentUser.id &&
      permissionGenerationRef.current === renderedPermissionGeneration &&
      currentUserRoleRef.current !== "auditor" &&
      readDraft().id === extractionDraftId &&
      readDraft().projectId === extractionProjectId &&
      readDraft().sourceAssetId === extractionAssetId;
    let timer: number | undefined;
    // 与主动提取一致，最多轮询 5 分钟，超时释放提交锁。
    const maxRestoreAttempts = 150;
    let restoreAttempts = 0;
    const restore = async () => {
      try {
        const task = await loadLatestScriptFromUpload(
          extractionProjectId,
          extractionAssetId,
          restoringTaskId,
        );
        if (!restorationStillCurrent()) return;
        if (!task || task.sourceAssetId !== extractionAssetId) {
          request?.finish();
          return;
        }
        const current = readDraft();
        if (task.status === "PENDING" || task.status === "RUNNING") {
          if (!request) {
            request = progress.begin("正在恢复上次文案提取任务…");
            notify("已恢复上次文案提取任务，正在后台继续处理…");
          }
          restoreAttempts += 1;
          if (restoreAttempts >= maxRestoreAttempts) {
            request.finish();
            notify(
              "上次文案提取任务长时间未完成，已停止自动等待，可稍后点击「提取文案」重试。",
            );
            return;
          }
          timer = window.setTimeout(() => void restore(), 2_000);
          return;
        }
        request?.finish();
        if (task.status === "SUCCEEDED") {
          const deliveryKey = JSON.stringify([saveAccountRef.current, task.id]);
          if (deliveredExtractionTasksRef.current.has(deliveryKey)) return;
          // 正文随本人任务直出（2026-11-11 共享文案缓存退役）：任务成功即含
          // 转写结果，无需再回「获取文案」补一次交付。
          const text = task.result?.text ?? "";
          if (text.trim()) {
            patchDraftRef.current(
              extractionPatch(
                current,
                {
                  text,
                  taskId: task.id,
                  chargedCredits: task.chargedCredits,
                  projectId: extractionProjectId,
                  sourceAssetId: extractionAssetId,
                },
                true,
                current.copyExtractionSource,
              ),
            );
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
          notify(task.errorMessage || "上次文案提取失败，可点击提取文案重试。");
        }
      } catch (cause: unknown) {
        if (restorationStillCurrent()) {
          request?.finish();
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
      request?.finish();
    };
  }, [
    review,
    currentUser.id,
    renderedPermissionGeneration,
    progress,
    extractionDraftId,
    extractionProjectId,
    extractionAssetId,
    restoringTaskId,
    readDraft,
    notify,
  ]);
  const openLive: StudioContextValue["openLive"] = (panel, character) => {
    if (!isCurrentWorkspace()) return;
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
    if (!isCurrentWorkspace()) return;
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
    if (!isCurrentWorkspace()) return;
    if (kind === "视频生成" && readDraft().replicaPreparationPending) {
      notify("请先完成复刻准备并交接新提示词与采用首帧。");
      return;
    }
    if (currentUserRoleRef.current === "auditor") {
      notify("当前账号为只读权限，不能提交生成。");
      return;
    }
    try {
      if (kind === "数字人口播") buildOralInput(state.draft, data.people);
      if (kind === "视频生成") {
        const { mode, prompt: promptText } = videoIntent(
          state.page,
          state.draft,
        );
        if (!promptText.trim()) {
          throw new Error("请先填写提示词");
        }
        if (!state.draft.videoName?.trim()) {
          throw new Error("请先填写视频名称");
        }
        if (mode === "i2v") {
          const frame = frameAsset(data, state.draft.firstFrameId);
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
      generationDialogRevisionRef.current += 1;
      generationRef.current = kind;
      setVideoSubmitError("");
      setVideoSubmitRejected(false);
      confirmation.current?.(kind);
    } catch (cause) {
      notify(cause instanceof Error ? cause.message : "请检查生成原材料");
    }
  };
  const saveDraft = () => {
    if (!isCurrentWorkspace()) return;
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
    cancelPendingDraftSave();
    const isCurrentSave = currentSaveGuard(accountId, expectedScope);
    if (state.page === "video" || state.page === "reference") {
      if (review) {
        notify("已保留在本次工作区，可继续切换页面。");
        return;
      }
      void cloudDraftQueue
        .persist(expectedScope, draft, accountId, isCurrentSave)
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
    if (!isCurrentWorkspace()) return;
    if (currentUserRoleRef.current === "auditor") {
      notify("当前账号为只读权限，不能保存或确认创作内容。");
      return;
    }
    const script = { ...state.draft.script, confirmed: true };
    const accountId = currentUser.id;
    const previousScope = savedDraftScope(accountId, state.draft);
    // 同批次已切换时仍确认用户看到的原稿，不能把原稿正文写入新项目。
    const draft =
      readDraft() === state.draft
        ? patchDraft({ script })
        : patchStudioDraft(state.draft, { script });
    if (!draft || review) return;
    const confirmedScope = savedDraftScope(accountId, draft);
    // 立即持久化终稿（不等防抖），并软发布到项目脚本版本。
    const permissionGeneration = permissionGenerationRef.current;
    void cloudDraftQueue
      .persist(confirmedScope, draft, accountId, () =>
        Boolean(
          mountedRef.current &&
            currentUserRoleRef.current !== "auditor" &&
            permissionGenerationRef.current === permissionGeneration &&
            saveAccountRef.current === accountId &&
            (saveScopeRef.current === previousScope ||
              saveScopeRef.current === confirmedScope),
        ),
      )
      .catch(() => {});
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
  const extractScriptFromUpload = (
    importedProjectId?: string,
    importedAssetId?: string,
    preparedTaskId?: string,
    options?: Parameters<StudioContextValue["extractScriptFromUpload"]>[3],
  ) => {
    if (!isCurrentWorkspace()) return;
    if (review) {
      notify("审核示例不调用真实接口。");
      return;
    }
    if (currentUserRoleRef.current === "auditor") {
      notify("当前账号为只读权限，不能提交生成。");
      return;
    }
    if (progress.getSnapshot().active) {
      const draft = readDraft();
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
    const currentDraft = readDraft();
    const explicitSource =
      importedProjectId !== undefined || importedAssetId !== undefined;
    // sourceId 存的是展示用来源（资产 ID 或爆款视频 ID），不能当项目 ID 用：
    // 早先 `projectId ?? sourceId` 会拿爆款 ID 去请求 /api/projects/{id}，必然 404。
    const projectId = explicitSource
      ? importedProjectId
      : currentDraft.projectId;
    const assetId = explicitSource
      ? importedAssetId
      : (currentDraft.sourceAssetId ??
        projectSourceAssetId(
          data.projects.find((project) => project.id === projectId),
        ));
    if (
      !explicitSource &&
      currentDraft.sourceId &&
      assetId &&
      currentDraft.sourceId !== assetId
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
    const sourceKey = (draft: StudioDraft) =>
      JSON.stringify([
        draft.id,
        draft.projectId,
        draft.sourceId,
        draft.sourceAssetId,
      ]);
    let extractionScope = sourceKey(currentDraft);
    const extractionAccount = currentUser.id;
    const extractionDraftId = currentDraft.id;
    const scopeStillCurrent = () => {
      const draft = readDraft();
      return (
        mountedRef.current &&
        saveAccountRef.current === extractionAccount &&
        permissionGenerationRef.current === permissionGeneration &&
        currentUserRoleRef.current !== "auditor" &&
        (sourceKey(draft) === extractionScope ||
          (explicitSource &&
            draft.id === extractionDraftId &&
            draft.projectId === projectId &&
            (draft.sourceAssetId ?? draft.sourceId) === assetId))
      );
    };
    const permissionGeneration = permissionGenerationRef.current;
    const copySource = currentDraft.copyExtractionSource;
    patchDraft({ copyExtractionError: undefined });
    const request = progress.begin(
      options?.task ? "正在读取提取任务…" : "正在提交转写任务…",
    );
    navigate("copy", {
      returnTo: copySource?.viral ? "viral-detail" : "workbench",
      copyAnchor: draftCopyAnchor(readDraft()),
    });
    const rememberAccepted: NonNullable<
      Parameters<typeof extractScriptFromUploadLive>[3]
    > = (task) => {
      if (!request.isCurrent() || !scopeStillCurrent()) return;
      const acceptedProject = task.project_id;
      const acceptedAsset = task.source_asset_id;
      const nextDraft = readDraft();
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
      extractionScope = sourceKey(readDraft());
      const nextAnchor = draftCopyAnchor(readDraft());
      const current = workspace.getSnapshot();
      if (current.page !== "copy" || current.copyAnchor === nextAnchor) return;
      const next = setState((previous) => ({
        ...previous,
        copyAnchor: nextAnchor,
      }));
      window.history.replaceState(null, "", studioHashForState(next));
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
        ? awaitScriptFromAudioTask(
            options.task.id,
            options.task,
            request.update,
          )
        : preparedTaskId
          ? awaitScriptFromAudioTask(preparedTaskId, undefined, request.update)
          : extractScriptFromUploadLive(
              projectId,
              assetId,
              Boolean(options?.restart),
              rememberAccepted,
              request.update,
            )
    )
      .then((result) => {
        if (!request.finish() || !scopeStillCurrent()) {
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
        if (!result.text.trim()) {
          // 正文为空说明这次转写没有产出有效文本（如视频无语音），不能把空文案
          // 写进草稿假装交付完成。
          const message = "未识别到有效口播，请确认视频包含清晰的人声后再试。";
          patchDraft({ copyExtractionError: message });
          notify(message);
          return;
        }
        deliveredExtractionTasksRef.current.add(
          JSON.stringify([extractionAccount, result.taskId]),
        );
        patchDraft(
          extractionPatch(
            readDraft(),
            {
              ...result,
              projectId: result.projectId ?? projectId,
              sourceAssetId: result.sourceAssetId ?? assetId,
            },
            false,
            copySource,
          ),
          { persistNow: true },
        );
        setWalletRevision((value) => value + 1);
        notify("文案已提取，请核对原文并选择二创方式。");
      })
      .catch((cause: unknown) => {
        if (!request.finish() || !scopeStillCurrent()) {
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
    (patch) => {
      if (!isCurrentWorkspace()) return;
      setState((previous) => ({
        ...previous,
        ...patch,
        draft: normalizeOralDraft(patch.draft ?? previous.draft),
      }));
    },
    [isCurrentWorkspace, setState],
  );
  const updateData = useCallback<StudioContextValue["updateData"]>(
    (change) => {
      if (isCurrentWorkspace()) setData(change);
    },
    [isCurrentWorkspace],
  );
  const context: StudioContextValue = {
    captureAccount,
    readDraft,
    extractionProgress: progress,
    readHomepage,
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
    updateData,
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
  const consumeHandoff = () => {
    setHandoffBatch(null);
    setWalletRevision((value) => value + 1);
    // 交接只更新其它实体。已读取的批次及其翻页游标由工作台保留。
    if (!data.loading) setRevision({ preserveTasksFor: workspace });
  };
  const closeLive = () => {
    operationRef.current += 1;
    setLivePanel(undefined);
    refresh();
  };
  const navigation = useMemo(() => {
    const visibleNavGroups =
      currentUser.role === "admin"
        ? [
            ...navGroups,
            {
              label: "系统",
              pages: [
                {
                  id: "settings" as const,
                  title: "系统设置",
                  icon: "settings",
                },
              ],
            },
          ]
        : navGroups;
    return (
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
    );
  }, [currentUser.role, activeNav, activeCount, sidebarCollapsed, navigate]);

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
        <aside
          className="studio-sidebar"
          id="studio-sidebar"
          onKeyDown={(event) => {
            const first = menuCloseRef.current;
            const last = accountButtonRef.current;
            // 宽屏侧栏常驻，不限制键盘离开导航。
            if (!first?.offsetWidth || !last) return;
            if (event.key === "Escape") {
              closeMenu();
              return;
            }
            if (event.key !== "Tab") return;
            if (event.target === (event.shiftKey ? first : last)) {
              event.preventDefault();
              (event.shiftKey ? last : first).focus();
            }
          }}
        >
          {menuOpen && (
            <button
              type="button"
              ref={menuCloseRef}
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
          {navigation}
          <button
            type="button"
            ref={accountButtonRef}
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
              <Icon name="menu" />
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
                onHandoffConsumed={consumeHandoff}
                onProjectSelected={(project) => {
                  void importProject(project);
                }}
                onRefresh={refresh}
              />
            ) : (
              <StudioPageContent
                key={currentUser.id}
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
        <GenerationConfirmation
          ref={confirmation}
          closeGenerationDialog={closeGenerationDialog}
          onSubmit={submitGeneration}
          oralSubmitting={oralSubmitting}
          videoSubmitting={videoSubmitting}
          videoSubmitError={videoSubmitError}
          videoSubmitRejected={videoSubmitRejected}
        />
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

type ShowConfirmation = (kind?: StudioTask["type"]) => void;

// 弹窗只在确认时交出报价，打开、重试、过期和关闭都无需刷新创作页。
function GenerationConfirmation({
  ref,
  closeGenerationDialog,
  onSubmit,
  oralSubmitting,
  videoSubmitting,
  videoSubmitError,
  videoSubmitRejected,
}: {
  ref: React.Ref<ShowConfirmation>;
  closeGenerationDialog: () => void;
  onSubmit: (
    kind: GenerationKind,
    quote: StudioQuote,
    reject: (message: string) => void,
  ) => Promise<void>;
  oralSubmitting: boolean;
  videoSubmitting: boolean;
  videoSubmitError: string;
  videoSubmitRejected: boolean;
}) {
  const { state, videoCapabilities, review, patchDraft, navigate } =
    useStudio();
  const [generation, setGeneration] = useState<StudioTask["type"]>();
  const [quote, setQuote] = useState<StudioQuote>(idleQuote);
  const [quoteRevision, setQuoteRevision] = useState(0);
  useImperativeHandle(
    ref,
    () => (kind) => {
      setQuote(
        kind === "数字人口播" || kind === "视频生成" ? loadingQuote : idleQuote,
      );
      setGeneration(kind);
    },
    [],
  );
  const { resolution, duration_seconds, quantity } = videoQuoteInput(
    state.draft,
    videoCapabilities,
  );
  const videoInput = useMemo(
    () =>
      generation === "视频生成"
        ? { resolution, duration_seconds, quantity }
        : undefined,
    [generation, resolution, duration_seconds, quantity],
  );
  const oralScript =
    generation === "数字人口播" ? state.draft.script.text : undefined;
  const oralQuote = quote.status === "oral" ? quote.value : null;
  const videoQuote = quote.status === "video" ? quote.value : null;
  const videoQuoteReady =
    videoInput && quoteMatchesInput(videoQuote, videoInput);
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
    void quoteRevision;
    if (!videoInput && oralScript === undefined) return;
    if (review) {
      setQuote(idleQuote);
      return;
    }
    let active = true;
    setQuote(loadingQuote);
    async function load() {
      try {
        if (videoInput) {
          const price = await getGenerationPriceQuote(videoInput);
          if (active)
            setQuote(
              quoteMatchesInput(price, videoInput)
                ? { status: "video", value: price }
                : quoteError("视频报价参数与当前生成参数不一致，请重新获取。"),
            );
        } else if (oralScript !== undefined) {
          const price = await getOralPrice({ script_text: oralScript });
          if (active)
            setQuote(
              isCurrentQuote(price)
                ? { status: "oral", value: price }
                : quoteError("口播报价已失效，请重新获取并确认。"),
            );
        }
      } catch (cause) {
        if (active)
          setQuote(
            quoteError(
              customerVisibleErrorMessage(
                cause,
                videoInput
                  ? "视频报价读取失败，请重试。"
                  : "口播报价读取失败，请重试。",
              ),
            ),
          );
      }
    }
    void load();
    return () => {
      active = false;
    };
  }, [review, videoInput, oralScript, quoteRevision]);

  useEffect(() => {
    if (quote.status !== "oral" && quote.status !== "video") return;
    const label = quote.status === "oral" ? "口播" : "视频";
    return watchQuoteExpiry(quote.value, () => {
      setQuote(quoteError(`${label}报价已过期，请重新获取并确认后再提交。`));
    });
  }, [quote]);
  if (!generation) return null;
  const ready =
    generation === "视频生成"
      ? videoQuoteReady && state.draft.videoName?.trim()
      : generation === "数字人口播" && oralQuote?.unit_price_fen != null;
  const submitting =
    !review &&
    (generation === "视频生成"
      ? videoSubmitting
      : generation === "数字人口播" && oralSubmitting);
  return (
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
            value={state.draft.videoName ?? ""}
            onChange={(event) => patchDraft({ videoName: event.target.value })}
            placeholder="请输入视频名称"
          />
        </label>
      ) : null}
      <dl className="studio-details">
        <div>
          <dt>作品</dt>
          <dd>
            {generation === "视频生成" ? (
              state.draft.videoName?.trim() || "未命名视频"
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
            {generation === "数字人口播" && oralQuote?.unit_price_fen != null
              ? oralQuote.unit_credits != null
                ? `${oralQuote.unit_credits} 积分/秒${oralQuote.budget_seconds !== undefined && oralQuote.estimated_credits !== undefined ? `，预计 ${oralQuote.budget_seconds} 秒，预留 ${oralQuote.estimated_credits} 积分` : ""}（按成功时长结算，多余退回，最高不超过本次预留）`
                : `${(oralQuote.unit_price_fen / 100).toFixed(2)} 元/秒`
              : generation === "视频生成" && videoQuoteReady
                ? videoQuote.estimated_credits !== undefined
                  ? `${videoQuote.estimated_credits} 积分（${videoQuote.unit_credits} 积分/秒 × ${videoQuote.estimated_seconds} 秒）${videoQuoteDiscountNote ? ` · ${videoQuoteDiscountNote}` : ""}${videoQuoteTierNote ? ` · ${videoQuoteTierNote}` : ""}`
                  : `${(videoQuote.estimated_price_fen / 100).toFixed(2)} 元（${videoQuote.unit_price_fen_per_second} 分/秒 × ${videoQuote.estimated_seconds} 秒）${videoQuoteDiscountNote ? ` · ${videoQuoteDiscountNote}` : ""}${videoQuoteTierNote ? ` · ${videoQuoteTierNote}` : ""}`
                : quote.status === "loading"
                  ? "正在读取服务端报价…"
                  : "待服务端报价"}
          </dd>
        </div>
        <div>
          <dt>提交状态</dt>
          <dd>
            {generation === "视频生成" && videoSubmitError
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
      {quote.status === "error" &&
      (generation === "数字人口播" || generation === "视频生成") ? (
        <div className="settings-error" role="alert">
          <p>{quote.message}</p>
          <Button
            onClick={() => setQuoteRevision((value) => value + 1)}
            variant="outline"
          >
            {generation === "数字人口播"
              ? "重新获取口播报价"
              : "重新获取视频报价"}
          </Button>
        </div>
      ) : null}
      <Button
        variant="primary"
        disabled={review || !ready || submitting}
        onClick={() => {
          if (
            !review &&
            (generation === "视频生成" || generation === "数字人口播")
          ) {
            void onSubmit(generation, quote, (message) =>
              setQuote(quoteError(message)),
            );
          }
        }}
      >
        {submitting ? "提交中…" : "确认费用并提交"}
      </Button>
      {!review && generation !== "数字人口播" && generation !== "视频生成" && (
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
        const { assets } = await previewStudioAssets(
          usable.map(studioAssetFromMaterial),
          "picker",
        );
        if (operation !== operationRef.current) return;
        setItems((current) =>
          page === 1 ? assets : mergeStudioAssets(current, assets),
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
  const { state, data, patchDraft, updateData, navigate, notify, user } =
    useStudio();
  const readOnly = user.role === "auditor";
  const referenceValidation = useDraftReferences();
  const [referenceMediaFilter, setReferenceMediaFilter] = useState<
    "all" | "image" | "video" | "audio"
  >("all");
  const [referenceFileQuery, setReferenceFileQuery] = useState("");
  const normalizedReferenceQuery = referenceFileQuery.trim().toLowerCase();
  const person = data.people.find((item) => item.id === state.draft.ipId);
  const usesCloudImages =
    kind === "reference" || kind === "first-frame" || kind === "tail-frame";
  const { cloudImageCandidates, loadedAssets } = useMemo(() => {
    if (!usesCloudImages)
      return { cloudImageCandidates: [], loadedAssets: data.assets };
    const loaded = new Set(data.assets.map((asset) => asset.id));
    if (kind !== "reference")
      return {
        cloudImageCandidates: data.materials.filter(
          (asset) => asset.kind === "image" && !loaded.has(asset.id),
        ),
        loadedAssets: data.assets,
      };
    const catalog = referenceAssetsById(data.assets, data.materials);
    const selected = new Set(state.draft.referenceIds);
    const cloudImageCandidates: StudioAsset[] = [];
    for (const asset of catalog.values()) {
      if (
        !isReferenceAsset(asset) ||
        selected.has(asset.id) ||
        (referenceMediaFilter !== "all" &&
          asset.kind !== referenceMediaFilter) ||
        (normalizedReferenceQuery &&
          !asset.name.toLowerCase().includes(normalizedReferenceQuery))
      ) {
        catalog.delete(asset.id);
      } else if (!loaded.has(asset.id)) cloudImageCandidates.push(asset);
    }
    // 已加载项保留原顺序，仅同一物理资产可复用已签地址。
    const loadedAssets = data.assets.flatMap((asset) => {
      const latest = catalog.get(asset.id);
      if (!latest) return [];
      return !latest.url &&
        asset.url &&
        asset.assetId &&
        latest.assetId === asset.assetId
        ? [{ ...latest, url: asset.url }]
        : [latest];
    });
    return { cloudImageCandidates, loadedAssets };
  }, [
    data.assets,
    data.materials,
    kind,
    state.draft.referenceIds,
    usesCloudImages,
    referenceMediaFilter,
    normalizedReferenceQuery,
  ]);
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
    const visible = visibleCloudImages.filter(
      (asset) => !asset.url && asset.assetId,
    );
    void previewStudioAssets(visible, "picker").then(({ assets }) => {
      if (operation !== cloudImageOperationRef.current) return;
      const resolved = Object.fromEntries(
        assets.flatMap((asset) =>
          asset.assetId && asset.url ? [[asset.assetId, asset.url]] : [],
        ),
      );
      // REFERENCE-MATERIAL-PREVIEW：按资产 ID 合并而不是整表替换——翻页后上一页已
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
    url:
      material.url ??
      (material.assetId ? cloudImageUrls[material.assetId] : undefined),
  }));
  const candidates = [...materials, ...loadedAssets];
  const assets =
    kind === "reference"
      ? candidates
      : candidates.filter(
          (asset) =>
            asset.kind === "image" &&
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
                      // 帧素材保留已签发地址，参考素材则在校验通过后写入最新资产。
                      if (usesCloudImages && kind !== "reference") {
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
                        const issue = referenceSelectionIssue(
                          referenceValidation,
                          asset,
                        );
                        if (issue) {
                          notify(issue);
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
                        updateData((current) => ({
                          ...current,
                          assets: replaceAssets(current.assets, [asset]),
                        }));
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
