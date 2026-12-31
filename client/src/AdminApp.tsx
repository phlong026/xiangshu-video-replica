import "./admin/admin-customer-management.css";
import {
  type FormEvent,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import { AdminAccountDiagnosisPage } from "./admin/AdminAccountDiagnosisPage";
import { AdminAlertsSection } from "./admin/AdminAlertsSection";
import { AnalyticsPage } from "./admin/AnalyticsPage";
import { AnnouncementsPage } from "./admin/AnnouncementsPage";
import { AuditEventsPage } from "./admin/AuditEventsPage";
import { ChangePasswordDialog } from "./admin/ChangePasswordDialog";
import { CustomerLifecyclePage } from "./admin/CustomerLifecyclePage";
import { CustomerList } from "./admin/CustomerList";
import { DeviceManagement } from "./admin/DeviceManagement";
import { ExternalCallsPage } from "./admin/ExternalCallsPage";
import { FundsPage } from "./admin/FundsPage";
import { GenerationRecordsPage } from "./admin/GenerationRecordsPage";
import { GlobalSearch } from "./admin/GlobalSearch";
import { OverviewPage } from "./admin/OverviewPage";
import { PublishStatsPage } from "./admin/PublishStatsPage";
import { ReplicaPipelinesPage } from "./admin/ReplicaPipelinesPage";
import { ReportsPage } from "./admin/ReportsPage";
import { SoftwareLicensesPage } from "./admin/SoftwareLicensesPage";
import { SupportTicketsPage } from "./admin/SupportTicketsPage";
import { SystemSettingsPage } from "./admin/SystemSettingsPage";
import { TeamManagementSection } from "./admin/TeamManagementSection";
import { TenantsPage } from "./admin/TenantsPage";
import { TrainingMaterialsPage } from "./admin/TrainingMaterialsPage";
import { shanghaiDate } from "./admin/ui/vocabulary";
import { ViralAcquirePage } from "./admin/ViralAcquirePage";
import { WorkerObservationsPage } from "./admin/WorkerObservationsPage";
import companyIcon from "./assets/icons/house.svg";
import "./admin/admin-account-diagnosis.css";
import "./admin/admin-login.css";
import "./admin/admin-training-materials.css";
import { PageBanner } from "./admin/ui/PageBanner";
import { AdminPermissionsProvider, canFromActor } from "./admin/ui/permissions";
import { roleLabel } from "./admin/ui/vocabulary";
import { SESSION_EXPIRED_EVENT } from "./api";
import {
  AdminActivationError,
  type AdminActorInfo,
  adminActivationErrorMessage,
  clearAdminActivationSession,
  deleteAdminSession,
  exchangeAdminSession,
  fetchAdminSession,
  loginAdminWithPassword,
  readPublishStatsEnabled,
  recoverAdminPassword,
} from "./api.admin";
import activityIcon from "./assets/icons/activity.svg";
import bellIcon from "./assets/icons/bell.svg";
import chartIcon from "./assets/icons/chart-no-axes-combined.svg";
import chartPieIcon from "./assets/icons/chart-pie.svg";
import clapperboardIcon from "./assets/icons/clapperboard.svg";
import fileSpreadsheetIcon from "./assets/icons/file-spreadsheet.svg";
import flameIcon from "./assets/icons/flame.svg";
import gaugeIcon from "./assets/icons/gauge.svg";
import trainingIcon from "./assets/icons/graduation-cap.svg";
import dashboardIcon from "./assets/icons/layout-dashboard.svg";
import listVideoIcon from "./assets/icons/list-video.svg";
import megaphoneIcon from "./assets/icons/megaphone.svg";
import ticketIcon from "./assets/icons/message-square-warning.svg";
import radarIcon from "./assets/icons/radar.svg";
import scrollIcon from "./assets/icons/scroll-text.svg";
import serverCogIcon from "./assets/icons/server-cog.svg";
import settingsIcon from "./assets/icons/settings.svg";
import shieldCheckIcon from "./assets/icons/shield-check.svg";
import shieldUserIcon from "./assets/icons/shield-user.svg";
import smartphoneIcon from "./assets/icons/smartphone.svg";
import alertIcon from "./assets/icons/triangle-alert.svg";
import userCogIcon from "./assets/icons/user-cog.svg";
import usersIcon from "./assets/icons/users-round.svg";
import walletIcon from "./assets/icons/wallet.svg";
import { BrandLogo } from "./BrandIdentity";
import { companyHint, forgetCompanyHint } from "./branding";

type AuthPhase =
  | "checking"
  | "anonymous"
  | "recovery"
  | "password-setup"
  | "ready";

type AuthPendingAction = "" | "login" | "exchange" | "recover";

// ADMIN-UI-AUDIT-20260911：登录门错误本地化。RATE_LIMITED 与
// ADMIN_SESSION_CONTEXT_CHANGED 是仅有的两个无中文映射的登录路径错误码，
// 未经映射时管理员会看到服务端英文原文；overrides 只作用于本组件，
// 不改 api.admin.ts 全局映射（其余页面文案已被既有测试钉住）。
// ADMIN-LOGIN-POLISH-20260912：会话绑定已按 B1·方案② 收窄为仅浏览器
// 环境（见 #53），文案同步去掉"网络"语义。
const loginErrorOverrides = {
  RATE_LIMITED: "登录尝试过于频繁，请稍后再试。",
  ADMIN_SESSION_CONTEXT_CHANGED: "检测到浏览器环境变化，请重新登录。",
};

export type AdminTab =
  | "overview"
  | "analytics"
  | "costReview"
  | "reports"
  | "funds"
  | "customersMgmt"
  | "tenants"
  | "softwareLicenses"
  | "customerLifecycle"
  | "announcements"
  | "trainingMaterials"
  | "publishStats"
  | "supportTickets"
  | "sessions"
  | "generationRecords"
  | "generationFailures"
  | "workerObservations"
  | "replicaPipelines"
  | "accountDiagnosis"
  | "externalCalls"
  | "viralAcquire"
  | "auditCenter"
  | "alerts"
  | "team"
  | "systemSettings";

const tabGroups: Array<{
  id: string;
  label: string;
  tabs: Array<{ id: AdminTab; label: string; helper: string }>;
}> = [
  // 每组至少两项（T27）：总览与资金中心并入「经营」，审计、团队、设置并入
  // 「系统」。资金中心按拍板 D3 保持单入口，内部分页签走 URL。
  {
    id: "business",
    label: "经营",
    tabs: [
      { id: "overview", label: "总览", helper: "核心指标与运营待办" },
      { id: "analytics", label: "经营看板", helper: "收入、成本与经营趋势" },
      {
        id: "costReview",
        label: "成本核对",
        helper: "待结算、成本待核对与业务全景",
      },
      { id: "funds", label: "资金中心", helper: "收款、积分、人工调整与对账" },
      {
        id: "reports",
        label: "报表中心",
        helper: "经营月报、资金月报与账务明细",
      },
    ],
  },
  {
    id: "customers",
    label: "客户",
    tabs: [
      {
        id: "tenants",
        label: "公司管理",
        helper: "公司开通、授权期限与账务核对",
      },
      {
        id: "customersMgmt",
        label: "客户列表",
        helper: "客户账户、权益与操作记录",
      },
      {
        id: "softwareLicenses",
        label: "软件授权",
        helper: "线下收款发码、激活期限和年度续费",
      },
      {
        id: "customerLifecycle",
        label: "客户运营",
        helper: "生命周期分层、健康分与批量赠送",
      },
      {
        id: "announcements",
        label: "公告与消息",
        helper: "对客公告发布与触达效果",
      },
      {
        id: "publishStats",
        label: "发布成效",
        helper: "客户发布内容的互动回流（需在系统设置开启）",
      },
      {
        id: "supportTickets",
        label: "工单反馈",
        helper: "客户问题登记、处理与结案",
      },
      {
        id: "sessions",
        label: "登录与设备",
        helper: "在线客户、设备历史与异常关注",
      },
    ],
  },
  {
    id: "generation",
    label: "生成运维",
    tabs: [
      {
        id: "generationRecords",
        label: "生成记录",
        helper: "生成任务、交付与费用追溯",
      },
      {
        id: "generationFailures",
        label: "失败诊断",
        helper: "失败原因、处理建议与责任人",
      },
      {
        id: "workerObservations",
        label: "队列观测",
        helper: "任务积压、高龄任务与隔离区",
      },
      {
        id: "replicaPipelines",
        label: "一键复刻任务",
        helper: "全站复刻任务进度与失败原因",
      },
      {
        id: "accountDiagnosis",
        label: "诊断监控",
        helper: "账号诊断报告状态与失败原因",
      },
      {
        id: "alerts",
        label: "告警总览",
        helper: "近 1 小时失败率与通知渠道",
      },
      {
        id: "externalCalls",
        label: "接口调用日志",
        helper: "调用检索与服务健康",
      },
    ],
  },
  {
    id: "content",
    label: "内容",
    tabs: [
      {
        id: "viralAcquire",
        label: "爆款视频获取",
        helper: "链接采集与上传，自动上架",
      },
      {
        id: "trainingMaterials",
        label: "培训素材库",
        helper: "后台统一上传，客户只读",
      },
    ],
  },
  {
    id: "system",
    label: "系统",
    tabs: [
      {
        id: "auditCenter",
        label: "管理操作日志",
        helper: "管理员操作、高敏事件与变更摘要",
      },
      {
        id: "team",
        label: "团队与权限",
        helper: "管理员账号、超管标记与密码重置",
      },
      {
        id: "systemSettings",
        label: "系统设置",
        helper: "价格、收款、功能开关与技术配置",
      },
    ],
  },
];
const tabPageTitles: Record<AdminTab, string> = {
  overview: "总览",
  analytics: "经营看板",
  costReview: "成本核对",
  reports: "报表中心",
  funds: "资金中心",
  customersMgmt: "客户列表",
  tenants: "公司管理",
  softwareLicenses: "软件授权",
  customerLifecycle: "客户运营",
  announcements: "公告与消息",
  trainingMaterials: "培训素材库",
  publishStats: "发布成效",
  supportTickets: "工单反馈",
  sessions: "登录与设备",
  generationRecords: "生成记录",
  generationFailures: "失败诊断",
  workerObservations: "队列观测",
  replicaPipelines: "一键复刻任务",
  accountDiagnosis: "诊断监控",
  externalCalls: "接口调用日志",
  viralAcquire: "爆款视频获取",
  auditCenter: "管理操作日志",
  alerts: "告警总览",
  team: "团队与权限",
  systemSettings: "系统设置",
};

// 菜单入口 → 读权限点（整改 T41）。总览人人可见；团队与技术入口另有超管判断。
const tabReadPoints: Partial<Record<AdminTab, string>> = {
  analytics: "business.read",
  costReview: "business.read",
  reports: "business.read",
  funds: "funds.read",
  customersMgmt: "customer.read",
  softwareLicenses: "customer.read",
  customerLifecycle: "customer.read",
  announcements: "customer.read",
  trainingMaterials: "content.read",
  publishStats: "customer.read",
  supportTickets: "customer.read",
  sessions: "customer.read",
  generationRecords: "generation.read",
  generationFailures: "generation.read",
  accountDiagnosis: "generation.read",
  workerObservations: "generation.read",
  replicaPipelines: "generation.read",
  alerts: "generation.read",
  externalCalls: "generation.read",
  viralAcquire: "content.read",
  auditCenter: "audit.read",
  systemSettings: "settings.read",
};

const compactNavigationBreakpoint = 1024;
// 每个入口一枚语义唯一的图标：此前 chart / clapperboard 各复用 5～6 次，
// 公告与工单还误用了人像图标，侧边栏靠图标定位时无从区分。
const navigationIcons: Record<AdminTab, string> = {
  overview: dashboardIcon,
  analytics: chartIcon,
  costReview: chartPieIcon,
  reports: fileSpreadsheetIcon,
  funds: walletIcon,
  customersMgmt: usersIcon,
  tenants: companyIcon,
  softwareLicenses: shieldCheckIcon,
  customerLifecycle: userCogIcon,
  announcements: megaphoneIcon,
  trainingMaterials: trainingIcon,
  publishStats: radarIcon,
  supportTickets: ticketIcon,
  sessions: smartphoneIcon,
  generationRecords: clapperboardIcon,
  generationFailures: alertIcon,
  workerObservations: activityIcon,
  replicaPipelines: listVideoIcon,
  accountDiagnosis: gaugeIcon,
  externalCalls: serverCogIcon,
  viralAcquire: flameIcon,
  auditCenter: scrollIcon,
  alerts: bellIcon,
  team: shieldUserIcon,
  systemSettings: settingsIcon,
};

const adminTabs = new Set<AdminTab>(Object.keys(tabPageTitles) as AdminTab[]);
const adminIntents = new Set([
  "costDetails",
  "customerAdjustments",
  "customerPackage",
  "customerRefund",
  "pendingOperations",
  "unknownCost",
  "unknownRevenue",
  "failedGenerationRecords",
  "analysisFailures",
  "rates",
  "recon",
  "order",
  "ledger",
]);

const costReviewIntents = new Set([
  "costDetails",
  "pendingOperations",
  "unknownCost",
  "unknownRevenue",
]);

export function adminRouteFromHash(hash: string): {
  tab: AdminTab;
  intent: string;
} {
  const [path, query = ""] = hash.replace(/^#/, "").split("?", 2);
  const requested = path.replace(/^admin\//, "") as AdminTab;
  const params = new URLSearchParams(query);
  const intent = params.get("intent") ?? "";
  // 告警、团队原是系统设置的页签（?sub=alerts|team），现为独立入口；
  // 旧书签与外部链接在此重定向，不丢落点。
  const legacySub = params.get("sub");
  const legacySettingsTab =
    requested === "systemSettings" &&
    (legacySub === "alerts" || legacySub === "team")
      ? legacySub
      : null;
  return {
    tab:
      legacySettingsTab ??
      (requested === "analytics" &&
      (params.get("analyticsTab") === "cost" || costReviewIntents.has(intent))
        ? "costReview"
        : adminTabs.has(requested)
          ? requested
          : "overview"),
    intent: adminIntents.has(intent) ? intent : "",
  };
}

// 「记住账号」只存用户名、绝不存密码：管理后台密码统一交给浏览器密码管理器，
// localStorage 里的明文密码在共用电脑或被扩展/XSS 读取时就是裸奔。
const ADMIN_REMEMBER_USERNAME_KEY = "admin.login.rememberedUsername";

function readRememberedAdminUsername(): string {
  try {
    return window.localStorage.getItem(ADMIN_REMEMBER_USERNAME_KEY) ?? "";
  } catch {
    return "";
  }
}

function persistRememberedAdminUsername(username: string) {
  try {
    if (username) {
      window.localStorage.setItem(ADMIN_REMEMBER_USERNAME_KEY, username);
    } else {
      window.localStorage.removeItem(ADMIN_REMEMBER_USERNAME_KEY);
    }
  } catch {
    // 隐私模式等场景 localStorage 不可用时静默放弃，不影响登录本身。
  }
}

// 密码可见性切换按钮：内嵌在输入框右侧的眼睛图标（同行登录页通用做法）。
// mousedown 阻止默认行为，点眼睛时输入框焦点不丢，可继续输入。
function AdminEyeToggle({
  label,
  onToggle,
  open,
}: {
  label: string;
  onToggle: () => void;
  open: boolean;
}) {
  return (
    <button
      aria-label={label}
      aria-pressed={open}
      className="admin-login__eye"
      title={label}
      type="button"
      onMouseDown={(event) => {
        event.preventDefault();
      }}
      onClick={onToggle}
    >
      <AdminEyeIcon open={open} />
    </button>
  );
}

// 密码可见性切换图标（同行登录页通用的内嵌眼睛，替代外挂「显示」按钮）。
function AdminEyeIcon({ open }: { open: boolean }) {
  return (
    <svg
      aria-hidden="true"
      fill="none"
      height="20"
      stroke="currentColor"
      strokeLinecap="round"
      strokeLinejoin="round"
      strokeWidth="1.6"
      viewBox="0 0 24 24"
      width="20"
    >
      {open ? (
        <>
          <path d="M1 1l22 22" />
          <path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24" />
        </>
      ) : (
        <>
          <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8Z" />
          <circle cx="12" cy="12" r="3" />
        </>
      )}
    </svg>
  );
}

// 路由切换后把滚动复位到顶部：上一页的滚动位置会让新页的页签行被
// sticky header 压住（2026-11-15 审计·成本核对页）。宽屏内容区自滚、
// 窄屏（<1024px，overflow:visible）由文档滚动，两个容器都复位。
// jsdom（单测环境）不实现 scrollTo，一律做能力探测。
function resetWorkspaceScroll() {
  const workspace = document.querySelector(".admin-workspace");
  if (workspace && typeof workspace.scrollTo === "function") {
    workspace.scrollTo({ top: 0 });
  }
  if (typeof window.scrollTo === "function") {
    window.scrollTo({ top: 0 });
  }
}

function LoginBrand() {
  return (
    <section className="admin-login__brand">
      <div className="admin-login__brand-mark">
        <BrandLogo />
      </div>
      <h1>运营管理后台</h1>
    </section>
  );
}

export function AdminApp() {
  const [authPhase, setAuthPhase] = useState<AuthPhase>("checking");
  const [actor, setActor] = useState<AdminActorInfo | null>(null);
  const [loginUsername, setLoginUsername] = useState(() =>
    readRememberedAdminUsername(),
  );
  const [rememberUsername, setRememberUsername] = useState(
    () => readRememberedAdminUsername() !== "",
  );
  const [loginPassword, setLoginPassword] = useState("");
  const [recoveryCredential, setRecoveryCredential] = useState("");
  const [recoveryTrimmed, setRecoveryTrimmed] = useState(false);
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [authPending, setAuthPending] = useState<AuthPendingAction>("");
  const [showPassword, setShowPassword] = useState(false);
  const [showRecoveryCredential, setShowRecoveryCredential] = useState(false);
  const [showNewPassword, setShowNewPassword] = useState(false);
  const [showConfirmPassword, setShowConfirmPassword] = useState(false);
  const loginUsernameRef = useRef<HTMLInputElement>(null);
  const recoveryCredentialRef = useRef<HTMLInputElement>(null);
  const newPasswordRef = useRef<HTMLInputElement>(null);
  const initialRoute = adminRouteFromHash(window.location.hash);
  const [activeTab, setActiveTab] = useState<AdminTab>(initialRoute.tab);
  const [navigationIntent, setNavigationIntent] = useState(initialRoute.intent);
  const [businessTarget, setBusinessTarget] = useState(
    () => new URLSearchParams(window.location.hash.split("?")[1] ?? ""),
  );
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [changePasswordOpen, setChangePasswordOpen] = useState(false);
  // 「发布成效」默认关：开关打开前不进菜单（T28）。读取失败按关闭处理。
  const [publishStatsEnabled, setPublishStatsEnabled] = useState(false);
  const [isCompactNavigation, setIsCompactNavigation] = useState(() =>
    typeof window !== "undefined"
      ? window.innerWidth < compactNavigationBreakpoint
      : false,
  );
  const [isNavigationOpen, setIsNavigationOpen] = useState(() =>
    typeof window !== "undefined"
      ? window.innerWidth >= compactNavigationBreakpoint
      : true,
  );

  const navigateAdmin = useCallback(
    (tab: AdminTab, intent = "", target: Record<string, string> = {}) => {
      setActiveTab(tab);
      setNavigationIntent(intent);
      const params = new URLSearchParams(target);
      if (intent) params.set("intent", intent);
      setBusinessTarget(params);
      window.history.pushState(
        null,
        "",
        `#admin/${tab}${params.size ? `?${params}` : ""}`,
      );
      resetWorkspaceScroll();
    },
    [],
  );

  function persistBusinessScope(scope: Record<string, string>) {
    const current = window.location.hash.split("?");
    const params = new URLSearchParams(current[1]);
    for (const [key, value] of Object.entries(scope)) params.set(key, value);
    window.history.replaceState(null, "", `${current[0]}?${params}`);
  }

  function persistAnalyticsScope(scope: Record<string, string>) {
    persistBusinessScope(scope);
    if (scope.analyticsTab) {
      const tab = scope.analyticsTab === "cost" ? "costReview" : "analytics";
      const params = new URLSearchParams(
        window.location.hash.split("?")[1] ?? "",
      );
      setActiveTab(tab);
      setBusinessTarget(params);
      window.history.replaceState(null, "", `#admin/${tab}?${params}`);
    }
  }

  useEffect(() => {
    const current = adminRouteFromHash(window.location.hash);
    const allowed = new URLSearchParams(
      window.location.hash.split("?")[1] ?? "",
    );
    for (const key of [...allowed.keys()])
      if (
        ![
          "intent",
          "userId",
          "orderNo",
          "taskId",
          "videoId",
          "platform",
          "batchId",
          "listQuery",
          "start",
          "end",
          "analyticsTab",
          "billingQuery",
          "month",
          "anomaly",
          // 页内子状态（useHashParam）：子页签、客户详情页签、二级分组。
          "sub",
          "detail",
          "section",
          // 带状态筛选的跳转（工单「未结案」、订单「待支付」等）。
          "status",
          // 队列观测「去处理」：生成记录按类型预筛选。
          "recordType",
        ].includes(key)
      )
        allowed.delete(key);
    // 重定向到独立入口后，旧的 sub 参数不再有意义。
    if (current.tab === "alerts" || current.tab === "team")
      allowed.delete("sub");
    if (current.intent) allowed.set("intent", current.intent);
    else allowed.delete("intent");
    const normalized = `#admin/${current.tab}${allowed.size ? `?${allowed}` : ""}`;
    if (window.location.hash !== normalized)
      window.history.replaceState(null, "", normalized);
    const restore = () => {
      const route = adminRouteFromHash(window.location.hash);
      resetWorkspaceScroll();
      setActiveTab(route.tab);
      setNavigationIntent(route.intent);
      setBusinessTarget(
        new URLSearchParams(window.location.hash.split("?")[1] ?? ""),
      );
    };
    window.addEventListener("hashchange", restore);
    window.addEventListener("popstate", restore);
    return () => {
      window.removeEventListener("hashchange", restore);
      window.removeEventListener("popstate", restore);
    };
  }, []);

  // 恢复 / 设密阶段不加载任何业务数据，只有进入工作台才读开关。
  const signedIn = actor !== null && authPhase === "ready";
  useEffect(() => {
    if (!signedIn) return;
    forgetCompanyHint();
    let active = true;
    void readPublishStatsEnabled()
      .then((result) => {
        if (active) setPublishStatsEnabled(result.enabled);
      })
      .catch(() => {
        if (active) setPublishStatsEnabled(false);
      });
    return () => {
      active = false;
    };
  }, [signedIn]);

  const handleSessionExpired = useCallback(
    (message = "会话已失效，请重新登录。") => {
      clearAdminActivationSession();
      setActor(null);
      setAuthPhase("anonymous");
      setLoginPassword("");
      setShowPassword(false);
      setAuthPending("");
      setRecoveryCredential("");
      setRecoveryTrimmed(false);
      setNewPassword("");
      setConfirmPassword("");
      setIsNavigationOpen(
        typeof window !== "undefined" &&
          window.innerWidth >= compactNavigationBreakpoint,
      );
      setNotice("");
      setError(message);
    },
    [],
  );

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const session = await fetchAdminSession();
        if (cancelled) {
          return;
        }
        if (!session.csrf_token) {
          clearAdminActivationSession();
          setAuthPhase("anonymous");
          return;
        }
        setActor(session.actor);
        setLoginUsername(session.actor.username);
        setAuthPhase(
          session.auth_method === "exchange" ? "password-setup" : "ready",
        );
      } catch (cause) {
        if (cancelled) {
          return;
        }
        clearAdminActivationSession();
        if (!(cause instanceof AdminActivationError && cause.status === 401)) {
          setError(adminActivationErrorMessage(cause, "读取管理会话失败"));
        }
        setAuthPhase("anonymous");
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    const onSessionExpired = () => {
      handleSessionExpired();
    };
    window.addEventListener(SESSION_EXPIRED_EVENT, onSessionExpired);
    return () => {
      window.removeEventListener(SESSION_EXPIRED_EVENT, onSessionExpired);
    };
  }, [handleSessionExpired]);

  // 登录门各阶段进入时聚焦首个输入框（biome 禁用 autoFocus 属性，改用 ref）。
  useEffect(() => {
    if (authPhase === "anonymous") {
      loginUsernameRef.current?.focus();
    } else if (authPhase === "recovery") {
      recoveryCredentialRef.current?.focus();
    } else if (authPhase === "password-setup") {
      newPasswordRef.current?.focus();
    }
  }, [authPhase]);

  useEffect(() => {
    const syncNavigationMode = () => {
      const nextCompact = window.innerWidth < compactNavigationBreakpoint;
      setIsCompactNavigation(nextCompact);
      setIsNavigationOpen((current) => (nextCompact ? current : true));
    };
    syncNavigationMode();
    window.addEventListener("resize", syncNavigationMode);
    return () => window.removeEventListener("resize", syncNavigationMode);
  }, []);

  async function signInWithPassword(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    // 后端按 IP+账号双维度对每次登录尝试计数：提交期间必须拦住重复提交，
    // 否则双击会白烧限流预算，可能把管理员自己锁在门外。
    if (authPending) {
      return;
    }
    setError("");
    setNotice("");
    const username = loginUsername.trim();
    if (!username || !loginPassword) {
      setError("请输入管理员账号和密码。");
      return;
    }
    setAuthPending("login");
    try {
      const result = await loginAdminWithPassword(username, loginPassword);
      setActor(result.actor);
      setLoginPassword("");
      setShowPassword(false);
      // 登录成功才落盘：此时 username 已通过校验，勾选状态即用户最终意图。
      persistRememberedAdminUsername(rememberUsername ? username : "");
      setAuthPhase("ready");
      const route = adminRouteFromHash(window.location.hash);
      setActiveTab(route.tab);
      setNavigationIntent(route.intent);
    } catch (cause) {
      setError(
        adminActivationErrorMessage(cause, "后台登录失败", loginErrorOverrides),
      );
    } finally {
      setAuthPending("");
    }
  }

  async function verifyRecoveryCredential(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (authPending) {
      return;
    }
    setError("");
    setNotice("");
    const credential = recoveryCredential.trim();
    if (!credential) {
      setError("请输入一次性恢复凭据。");
      return;
    }
    setAuthPending("exchange");
    try {
      const result = await exchangeAdminSession(credential);
      setActor(result.actor);
      setLoginUsername(result.actor.username);
      setRecoveryCredential("");
      setRecoveryTrimmed(false);
      setShowRecoveryCredential(false);
      setAuthPhase("password-setup");
    } catch (cause) {
      setError(
        adminActivationErrorMessage(
          cause,
          "恢复凭据验证失败",
          loginErrorOverrides,
        ),
      );
    } finally {
      setAuthPending("");
    }
  }

  async function saveRecoveredPassword(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (authPending) {
      return;
    }
    setError("");
    setNotice("");
    if (newPassword.length < 12 || newPassword.length > 128) {
      setError("新密码需为 12 至 128 个字符。");
      return;
    }
    if (newPassword !== confirmPassword) {
      setError("两次输入的新密码不一致。");
      return;
    }
    setAuthPending("recover");
    try {
      await recoverAdminPassword(newPassword);
      setActor(null);
      setNewPassword("");
      setConfirmPassword("");
      setShowNewPassword(false);
      setShowConfirmPassword(false);
      setAuthPhase("anonymous");
      setNotice("密码已设置，请使用管理员账号和新密码登录。");
    } catch (cause) {
      setError(
        adminActivationErrorMessage(
          cause,
          "设置管理员密码失败",
          loginErrorOverrides,
        ),
      );
    } finally {
      setAuthPending("");
    }
  }

  const signOut = useCallback(async () => {
    let serverReleased = true;
    try {
      await deleteAdminSession();
    } catch {
      serverReleased = false;
    } finally {
      handleSessionExpired("");
    }
    if (!serverReleased) {
      // 网络失败/5xx 时 HttpOnly 会话 cookie 在服务端仍然有效，共享机器上的
      // 下一位使用者可经 fetchAdminSession 静默恢复全套权限。本地照常回登录
      // 门，但必须把「未确认释放」说清楚（对齐客户泳道 CW-017 的诚实登出）。
      setNotice(
        "已回到登录页，但服务端未确认本次会话释放；在共用电脑上请关闭全部浏览器窗口，必要时联系管理员强制下线。",
      );
    }
  }, [handleSessionExpired]);

  if (authPhase !== "ready" || !actor) {
    return (
      <main className="admin-shell admin-shell--gate">
        <div className="admin-login">
          <LoginBrand />
          <section className="admin-login__card" aria-label="后台登录">
            {error ? <PageBanner tone="error">{error}</PageBanner> : null}
            {notice ? <PageBanner tone="notice">{notice}</PageBanner> : null}

            {authPhase === "checking" ? (
              <p className="admin-login__status">正在检查登录状态…</p>
            ) : null}

            {authPhase === "anonymous" ? (
              <form className="admin-login__form" onSubmit={signInWithPassword}>
                <h2>管理员登录</h2>
                <div className="admin-login__control">
                  <label htmlFor="admin-login-username">管理员账号</label>
                  <input
                    id="admin-login-username"
                    autoComplete="username"
                    ref={loginUsernameRef}
                    value={loginUsername}
                    onChange={(event) => setLoginUsername(event.target.value)}
                  />
                </div>
                <div className="admin-login__control">
                  <label htmlFor="admin-login-password">管理员密码</label>
                  <div className="admin-login__password-box">
                    <input
                      id="admin-login-password"
                      autoComplete="current-password"
                      type={showPassword ? "text" : "password"}
                      value={loginPassword}
                      onChange={(event) => setLoginPassword(event.target.value)}
                    />
                    <AdminEyeToggle
                      label={showPassword ? "隐藏密码" : "显示密码"}
                      onToggle={() => setShowPassword((current) => !current)}
                      open={showPassword}
                    />
                  </div>
                </div>
                <div className="admin-login__options">
                  <label className="admin-login__remember">
                    <input
                      checked={rememberUsername}
                      onChange={(event) => {
                        const next = event.target.checked;
                        setRememberUsername(next);
                        // 勾选即时记住当前输入的账号；取消勾选立即清除。
                        persistRememberedAdminUsername(
                          next ? loginUsername.trim() : "",
                        );
                      }}
                      type="checkbox"
                    />
                    <span>记住账号</span>
                  </label>
                  <button
                    className="admin-login__link"
                    type="button"
                    onClick={() => {
                      setError("");
                      setNotice("");
                      setAuthPhase("recovery");
                    }}
                  >
                    找回密码
                  </button>
                </div>
                <button
                  className="admin-login__submit"
                  disabled={authPending !== ""}
                  type="submit"
                >
                  {authPending === "login" ? "正在登录…" : "登录后台"}
                </button>
                <a
                  href={
                    companyHint()
                      ? `/admin/?companyAdmin=1&company=${companyHint()}`
                      : "/admin/?companyAdmin=1"
                  }
                  className="admin-login__link"
                >
                  公司管理员登录
                </a>
              </form>
            ) : null}

            {authPhase === "recovery" ? (
              <form
                aria-label="管理员密码恢复"
                className="admin-login__form"
                onSubmit={verifyRecoveryCredential}
              >
                <h2>首次设置或找回密码</h2>
                <p className="admin-login__hint">
                  一次性恢复凭据只用于验证身份和设置新密码，不能作为日常登录方式。
                </p>
                <div className="admin-login__control">
                  <label htmlFor="admin-login-recovery">一次性恢复凭据</label>
                  <div className="admin-login__password-box">
                    <input
                      id="admin-login-recovery"
                      autoComplete="off"
                      placeholder="ASX1.…"
                      ref={recoveryCredentialRef}
                      type={showRecoveryCredential ? "text" : "password"}
                      value={recoveryCredential}
                      onChange={(event) => {
                        setRecoveryCredential(event.target.value);
                        setRecoveryTrimmed(
                          event.target.value !== event.target.value.trim(),
                        );
                      }}
                    />
                    <AdminEyeToggle
                      label={showRecoveryCredential ? "隐藏凭据" : "显示凭据"}
                      onToggle={() =>
                        setShowRecoveryCredential((current) => !current)
                      }
                      open={showRecoveryCredential}
                    />
                  </div>
                  <small className="admin-login__hint">
                    凭据以 ASX1. 开头。
                  </small>
                  {recoveryTrimmed ? (
                    <small className="admin-login__hint">
                      已自动忽略首尾空白。
                    </small>
                  ) : null}
                </div>
                <button
                  className="admin-login__submit"
                  disabled={authPending !== ""}
                  type="submit"
                >
                  {authPending === "exchange" ? "正在验证…" : "验证恢复凭据"}
                </button>
                <button
                  className="admin-login__link"
                  type="button"
                  onClick={() => setAuthPhase("anonymous")}
                >
                  返回账号密码登录
                </button>
              </form>
            ) : null}

            {authPhase === "password-setup" ? (
              <form
                aria-label="设置管理员密码"
                className="admin-login__form"
                onSubmit={saveRecoveredPassword}
              >
                <h2>设置管理员密码</h2>
                <p className="admin-login__hint">
                  当前账号：{actor?.username}。保存后，所有旧会话都会失效。
                </p>
                <div className="admin-login__control">
                  <label htmlFor="admin-login-new-password">新管理员密码</label>
                  <div className="admin-login__password-box">
                    <input
                      id="admin-login-new-password"
                      autoComplete="new-password"
                      ref={newPasswordRef}
                      type={showNewPassword ? "text" : "password"}
                      value={newPassword}
                      onChange={(event) => setNewPassword(event.target.value)}
                    />
                    <AdminEyeToggle
                      label={showNewPassword ? "隐藏新密码" : "显示新密码"}
                      onToggle={() => setShowNewPassword((current) => !current)}
                      open={showNewPassword}
                    />
                  </div>
                </div>
                <div className="admin-login__control">
                  <label htmlFor="admin-login-confirm-password">
                    确认新管理员密码
                  </label>
                  <div className="admin-login__password-box">
                    <input
                      id="admin-login-confirm-password"
                      autoComplete="new-password"
                      type={showConfirmPassword ? "text" : "password"}
                      value={confirmPassword}
                      onChange={(event) =>
                        setConfirmPassword(event.target.value)
                      }
                    />
                    <AdminEyeToggle
                      label={
                        showConfirmPassword ? "隐藏确认密码" : "显示确认密码"
                      }
                      onToggle={() =>
                        setShowConfirmPassword((current) => !current)
                      }
                      open={showConfirmPassword}
                    />
                  </div>
                </div>
                <button
                  className="admin-login__submit"
                  disabled={authPending !== ""}
                  type="submit"
                >
                  {authPending === "recover" ? "正在保存…" : "保存新密码"}
                </button>
              </form>
            ) : null}
          </section>
        </div>
      </main>
    );
  }

  const activeTabMeta = tabGroups
    .flatMap((group) => group.tabs)
    .find((tab) => tab.id === activeTab);
  const activeGroupLabel =
    tabGroups.find((group) => group.tabs.some((tab) => tab.id === activeTab))
      ?.label ?? "运营后台";
  const activePageTitle = tabPageTitles[activeTab];
  const readOnly = actor.role === "auditor";
  const can = canFromActor(actor);
  // 页面按领域收敛只读：没有对应写点的模板看到的是只读页（按钮不出现），
  // 服务端同样按点拒绝，这里只是不把用不了的操作摆出来。
  const readOnlyFor = (point: string) => readOnly || !can(point);
  // 没有读权限的页面不渲染（地址栏手输进来也一样），显示说明而不是空白。
  const viewAllowed = (() => {
    if (activeTab === "tenants")
      return actor.role === "admin" && actor.is_super_admin === true;
    const point = tabReadPoints[activeTab];
    return point ? can(point) : true;
  })();
  const viewTab: AdminTab | null = viewAllowed ? activeTab : null;
  const tabVisible = (tab: AdminTab) => {
    if (tab === "tenants")
      return actor.role === "admin" && actor.is_super_admin === true;
    if (
      tab === "externalCalls" &&
      !(actor.role === "admin" && actor.is_super_admin)
    )
      return false;
    if (tab === "team") return actor.is_super_admin === true;
    if (tab === "publishStats" && !publishStatsEnabled && activeTab !== tab)
      return false;
    const point = tabReadPoints[tab];
    return point ? can(point) : true;
  };

  return (
    <AdminPermissionsProvider can={can}>
      <main className="admin-shell admin-shell--control">
        <header className="admin-header admin-header--workspace">
          <div className="admin-title-block">
            {isCompactNavigation ? (
              <button
                aria-controls="admin-navigation"
                aria-expanded={isNavigationOpen}
                aria-label={isNavigationOpen ? "关闭导航" : "展开导航"}
                className="admin-nav-toggle"
                type="button"
                onClick={() => setIsNavigationOpen((current) => !current)}
              >
                菜单
              </button>
            ) : null}
            <span className="admin-breadcrumb">
              {activeGroupLabel} / {activePageTitle}
            </span>
          </div>
          <div className="admin-session">
            <GlobalSearch
              onPick={(item) => {
                // 命中后一步到详情：客户 → 客户详情；订单 → 资金中心订单；任务 → 生成记录。
                if (item.type === "customer")
                  navigateAdmin("customersMgmt", "customer", {
                    userId: item.id,
                  });
                else if (item.type === "order")
                  navigateAdmin("funds", "order", { orderNo: item.id });
                else
                  navigateAdmin("generationRecords", "", { taskId: item.id });
                setError("");
                setNotice("");
              }}
            />
            <time dateTime={shanghaiDate()}>{shanghaiDate()}</time>
            <button type="button" onClick={() => setChangePasswordOpen(true)}>
              修改密码
            </button>
            <button type="button" onClick={() => void signOut()}>
              退出登录
            </button>
          </div>
        </header>

        <section className="admin-stage">
          {isCompactNavigation && isNavigationOpen ? (
            <button
              aria-label="关闭导航遮罩"
              className="admin-sidebar-backdrop"
              type="button"
              onClick={() => setIsNavigationOpen(false)}
            />
          ) : null}
          <aside
            aria-hidden={isCompactNavigation && !isNavigationOpen}
            className={
              isCompactNavigation && isNavigationOpen
                ? "admin-sidebar is-open"
                : "admin-sidebar"
            }
          >
            <div className="admin-sidebar__top">
              <div className="admin-brand">
                <BrandLogo />
                <span>AI 即创 · 运营管理后台</span>
              </div>
            </div>

            {isNavigationOpen ? (
              <nav
                aria-label="管理端导航"
                className="admin-nav-groups"
                id="admin-navigation"
              >
                {tabGroups
                  .filter((group) =>
                    group.tabs.some((tab) => tabVisible(tab.id)),
                  )
                  .map((group) => (
                    <section className="admin-nav-group" key={group.id}>
                      <h3>{group.label}</h3>
                      <div className="admin-nav-group__items">
                        {group.tabs
                          .filter((tab) => tabVisible(tab.id))
                          .map((tab) => (
                            // 真链接（整改 T09）：中键、Ctrl/⌘ 点击或右键「在新标签页
                            // 打开」交给浏览器；普通左键仍走站内导航，保留上下文。
                            <a
                              aria-current={
                                activeTab === tab.id ? "page" : undefined
                              }
                              aria-label={tab.label}
                              className={
                                activeTab === tab.id
                                  ? "admin-tab is-active"
                                  : "admin-tab"
                              }
                              key={tab.id}
                              href={`#admin/${tab.id}`}
                              onClick={(event) => {
                                if (
                                  event.button !== 0 ||
                                  event.metaKey ||
                                  event.ctrlKey ||
                                  event.shiftKey ||
                                  event.altKey
                                ) {
                                  return;
                                }
                                event.preventDefault();
                                const inBusiness =
                                  ["analytics", "costReview"].includes(
                                    activeTab,
                                  ) &&
                                  ["analytics", "costReview"].includes(tab.id);
                                const scope = inBusiness
                                  ? Object.fromEntries(
                                      new URLSearchParams(
                                        window.location.hash.split("?")[1] ??
                                          "",
                                      ),
                                    )
                                  : {};
                                if (inBusiness)
                                  scope.analyticsTab =
                                    tab.id === "costReview"
                                      ? "cost"
                                      : "dashboard";
                                navigateAdmin(tab.id, "", scope);
                                // C3：切标签清掉上一页残留的全局提示。
                                setError("");
                                setNotice("");
                                if (isCompactNavigation) {
                                  setIsNavigationOpen(false);
                                }
                              }}
                            >
                              <img
                                alt=""
                                aria-hidden="true"
                                className="admin-navigation-icon"
                                src={navigationIcons[tab.id]}
                              />
                              <span className="admin-navigation-copy">
                                <span>{tab.label}</span>
                                <small>{tab.helper}</small>
                              </span>
                            </a>
                          ))}
                      </div>
                    </section>
                  ))}
              </nav>
            ) : null}
            <div className="admin-sidebar__footer">
              <span className="admin-sidebar__avatar" aria-hidden="true">
                {actor.display_name.slice(0, 1)}
              </span>
              <div>
                <span>{actor.display_name}</span>
                <small>{actor.template_label || roleLabel(actor.role)}</small>
              </div>
            </div>
          </aside>

          <div className="admin-workspace">
            {error ? <PageBanner tone="error">{error}</PageBanner> : null}
            {notice ? <PageBanner tone="notice">{notice}</PageBanner> : null}
            <ChangePasswordDialog
              open={changePasswordOpen}
              onClose={() => setChangePasswordOpen(false)}
              onChanged={() => {
                setError("");
                setNotice("密码已修改；你在其它设备上的管理登录已退出。");
              }}
            />

            <header className="admin-page-heading">
              <span>{activeGroupLabel}</span>
              <h1>{activePageTitle}</h1>
              <p>{activeTabMeta?.helper ?? "运营核心视图"}</p>
            </header>

            {viewAllowed ? null : (
              <PageBanner tone="error">
                当前角色没有查看此页面的权限，请联系超级管理员调整角色。
              </PageBanner>
            )}

            {/* 与其它页面同一渲染顺序：此前它挂在标题之前，页面内容会把标题顶到下方。 */}
            {viewTab === "externalCalls" ? (
              actor.role === "admin" && actor.is_super_admin ? (
                <ExternalCallsPage />
              ) : (
                <PageBanner tone="error">此功能仅超级管理员可用。</PageBanner>
              )
            ) : null}

            {/* 一个层级只导航一次（整改 T08）：总览不再放与左侧菜单重复的快捷栏，
              经营分析、生成记录也不再渲染与菜单同名的页内页签。 */}
            {viewTab === "tenants" ? <TenantsPage /> : null}
            {viewTab === "overview" ? (
              <OverviewPage
                readOnly={readOnly}
                onNavigate={(destination, target = {}) => {
                  const routes: Record<string, AdminTab> = {
                    customerAdjustments: "customersMgmt",
                    customerPackage: "customersMgmt",
                    customerRefund: "customersMgmt",
                    costDetails: "costReview",
                    pendingOperations: "costReview",
                    unknownCost: "costReview",
                    unknownRevenue: "costReview",
                    failedGenerationRecords: "generationRecords",
                    analysisFailures: "generationRecords",
                    rates: "systemSettings",
                    recon: "funds",
                  };
                  // 全局待办（T11）落到带筛选的清单：条数与待办计数同口径。
                  const filtered: Record<
                    string,
                    { tab: AdminTab; target: Record<string, string> }
                  > = {
                    pendingOrders: {
                      tab: "funds",
                      target: { sub: "orders", status: "PENDING" },
                    },
                    frozenBillingReviews: {
                      tab: "funds",
                      target: { sub: "billingQueue", status: "ESCALATED" },
                    },
                    queueAttention: { tab: "workerObservations", target: {} },
                    openTickets: {
                      tab: "supportTickets",
                      target: { status: "unresolved" },
                    },
                    contentFailed: {
                      // 视频库随内容组精简移除：内容待办落到「爆款视频获取」
                      // （转存失败条目在卡片上带「转存失败」状态章，可重新提交
                      // 链接或下架）。
                      tab: "viralAcquire",
                      target: {},
                    },
                    activeAlerts: { tab: "alerts", target: {} },
                  };
                  const direct = filtered[destination];
                  if (direct) {
                    navigateAdmin(direct.tab, "", direct.target);
                    return;
                  }
                  navigateAdmin(
                    routes[destination] ?? (destination as AdminTab),
                    destination,
                    target,
                  );
                }}
              />
            ) : null}
            {viewTab === "analytics" || viewTab === "costReview" ? (
              <AnalyticsPage
                key={`${activeTab}:${navigationIntent}:${businessTarget.get("billingQuery") ?? ""}`}
                readOnly={readOnly}
                showViewTabs={false}
                onCustomer={(userId) =>
                  navigateAdmin("customersMgmt", "customer", { userId })
                }
                initialStart={businessTarget.get("start") ?? undefined}
                initialEnd={businessTarget.get("end") ?? undefined}
                initialCostQuery={businessTarget.get("billingQuery") ?? ""}
                onScopeChange={persistAnalyticsScope}
                initialTab={
                  viewTab === "costReview" ||
                  businessTarget.get("analyticsTab") === "cost"
                    ? "cost"
                    : "dashboard"
                }
                initialAttention={
                  navigationIntent === "pendingOperations"
                    ? "pending"
                    : navigationIntent === "unknownCost"
                      ? "unknown_cost"
                      : navigationIntent === "unknownRevenue"
                        ? "unknown_revenue"
                        : ""
                }
              />
            ) : null}
            {viewTab === "funds" ? (
              // 总览「对账不一致」待办带 recon 意图进来时直达对账异常页签
              // （方案 P0-5：待办点击后落到的清单与待办数一致）。
              <FundsPage
                onCustomer={(userId) =>
                  navigateAdmin("customersMgmt", "customer", { userId })
                }
                key={`funds:${businessTarget}:${navigationIntent}`}
                initialMonth={businessTarget.get("month") ?? undefined}
                initialOrderStatus={businessTarget.get("status") ?? ""}
                onMonthChange={(month) => persistBusinessScope({ month })}
                initialAnomaly={
                  (businessTarget.get(
                    "anomaly",
                  ) as import("./api").ReconciliationAnomaly) || undefined
                }
                userId={businessTarget.get("userId") ?? ""}
                orderNo={businessTarget.get("orderNo") ?? ""}
                initialTab={
                  navigationIntent === "recon"
                    ? "reconciliation"
                    : navigationIntent === "order"
                      ? "orders"
                      : navigationIntent === "ledger"
                        ? "transactions"
                        : undefined
                }
                readOnly={readOnlyFor("funds.write")}
              />
            ) : null}
            {viewTab === "customersMgmt" ? (
              /* 总览快捷入口（开通套餐 / 赠送积分 / 退款扣减）都落在本页：把
               intent 透传下去，客户管理页才能定位到对应表单，否则点完只是
               换了个页签、没有下文。 */
              <CustomerList
                embedded
                key={`customers:${navigationIntent}:${businessTarget}`}
                initialCustomerId={businessTarget.get("userId") ?? ""}
                initialIntent={navigationIntent}
                operatorId={actor.user_id}
                readOnly={readOnly}
                initialListQuery={businessTarget.get("listQuery") ?? ""}
                onScopeChange={persistBusinessScope}
                onCustomer={(userId) =>
                  navigateAdmin("customersMgmt", "customer", {
                    userId,
                    listQuery:
                      new URLSearchParams(
                        window.location.hash.split("?")[1] ?? "",
                      ).get("listQuery") ?? "",
                  })
                }
                onReturnToList={() =>
                  navigateAdmin("customersMgmt", "", {
                    listQuery:
                      new URLSearchParams(
                        window.location.hash.split("?")[1] ?? "",
                      ).get("listQuery") ?? "",
                  })
                }
              />
            ) : null}
            {/* 任务书 C：恢复在线会话挂载。多设备并存下按设备强制下线是管理刚需，
              readOnly 由会话页自身收敛（auditor 不渲染强制下线与调账入口）。 */}
            {viewTab === "softwareLicenses" ? (
              <SoftwareLicensesPage readOnly={readOnlyFor("customer.write")} />
            ) : null}
            {viewTab === "customerLifecycle" ? (
              <CustomerLifecyclePage readOnly={readOnlyFor("customer.write")} />
            ) : null}
            {viewTab === "trainingMaterials" ? (
              <TrainingMaterialsPage readOnly={readOnlyFor("content.write")} />
            ) : null}
            {viewTab === "announcements" ? (
              <AnnouncementsPage readOnly={readOnlyFor("customer.write")} />
            ) : null}
            {viewTab === "reports" ? <ReportsPage readOnly={readOnly} /> : null}
            {viewTab === "publishStats" ? (
              <PublishStatsPage readOnly={readOnlyFor("customer.write")} />
            ) : null}
            {viewTab === "supportTickets" ? (
              <SupportTicketsPage
                key={`tickets:${businessTarget}`}
                initialStatus={businessTarget.get("status") ?? ""}
                readOnly={readOnlyFor("customer.write")}
                onCustomer={(userId) =>
                  navigateAdmin("customersMgmt", "customer", {
                    userId,
                    listQuery:
                      new URLSearchParams(
                        window.location.hash.split("?")[1] ?? "",
                      ).get("listQuery") ?? "",
                  })
                }
              />
            ) : null}
            {viewTab === "workerObservations" ? (
              <WorkerObservationsPage readOnly={readOnly} />
            ) : null}
            {viewTab === "replicaPipelines" ? (
              <ReplicaPipelinesPage readOnly={readOnly} />
            ) : null}
            {viewTab === "accountDiagnosis" ? (
              <AdminAccountDiagnosisPage readOnly={readOnly} />
            ) : null}
            {viewTab === "sessions" ? (
              <DeviceManagement
                global
                key="all"
                readOnly={readOnlyFor("customer.write")}
              />
            ) : null}
            {viewTab === "generationRecords" ||
            viewTab === "generationFailures" ? (
              <GenerationRecordsPage
                key={`${activeTab}:${navigationIntent}:${businessTarget}`}
                initialTaskRef={businessTarget.get("taskId") ?? ""}
                initialUserId={businessTarget.get("userId") ?? ""}
                initialStatus={
                  viewTab === "generationFailures" ||
                  navigationIntent === "failedGenerationRecords" ||
                  navigationIntent === "analysisFailures"
                    ? "FAILED"
                    : (businessTarget.get("status") ?? undefined)
                }
                initialRecordType={
                  navigationIntent === "analysisFailures"
                    ? "ANALYSIS"
                    : (businessTarget.get("recordType") ?? undefined)
                }
                initialView={
                  viewTab === "generationFailures" ? "diagnostics" : "records"
                }
                onViewChange={(view, taskId) =>
                  navigateAdmin(
                    view === "diagnostics"
                      ? "generationFailures"
                      : "generationRecords",
                    "",
                    taskId ? { taskId } : {},
                  )
                }
                readOnly={readOnly}
              />
            ) : null}
            {viewTab === "auditCenter" ? (
              <AuditEventsPage readOnly={readOnly} />
            ) : null}
            {viewTab === "viralAcquire" ? (
              <ViralAcquirePage readOnly={readOnlyFor("content.write")} />
            ) : null}
            {viewTab === "alerts" ? (
              <AdminAlertsSection readOnly={readOnlyFor("settings.write")} />
            ) : null}
            {viewTab === "team" ? (
              actor.is_super_admin === true ? (
                <TeamManagementSection currentUserId={actor.user_id} />
              ) : (
                <PageBanner tone="notice">
                  仅超级管理员可管理团队与权限。
                </PageBanner>
              )
            ) : null}
            {viewTab === "systemSettings" ? (
              <SystemSettingsPage
                isSuperAdmin={actor.is_super_admin === true}
                readOnly={readOnlyFor("settings.write")}
                initialTab={navigationIntent === "rates" ? "rates" : undefined}
                onPublishStatsChanged={setPublishStatsEnabled}
              />
            ) : null}
          </div>
        </section>
      </main>
    </AdminPermissionsProvider>
  );
}
