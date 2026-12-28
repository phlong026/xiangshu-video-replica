import { readFileSync } from "node:fs";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { Profiler, StrictMode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { GenerationPriceQuote, ViralVideoItem } from "../api";
import { measureStudio } from "../test/measureStudio";
import {
  batchFixture,
  replicaFixture,
  taskFactsFixture,
} from "../test/studioTaskFacts";
import { createReviewData, createReviewState, reviewUser } from "./fixtures";
import {
  constrainReferenceVideoPrompt,
  REFERENCE_VIDEO_DIALOGUE_RULE,
  REFERENCE_VIDEO_VISUAL_ONLY_RULE,
} from "./referencePrompt";
import { StudioWorkspace } from "./StudioWorkspace";
import * as studioState from "./state";
import { createState } from "./state";
import type {
  StudioContextValue,
  StudioData,
  StudioState,
  TaskFacts,
} from "./types";
import * as ui from "./ui";

// 恢复爆款列表后会挂载滚动分页观察器，jsdom 需要提供浏览器边界替身。
vi.stubGlobal(
  "IntersectionObserver",
  class {
    observe() {}
    disconnect() {}
    unobserve() {}
  },
);

const extractionProbe = vi.hoisted(() => ({
  current: null as StudioContextValue | null,
  desktop: false,
}));
vi.mock("./context", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./context")>();
  return {
    ...actual,
    useStudio: () => {
      const value = actual.useStudio();
      extractionProbe.current = value;
      return value;
    },
  };
});
vi.mock("./viralCache", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  cacheAvailable: () => extractionProbe.desktop,
}));

function currentExtractionContext() {
  if (!extractionProbe.current) throw new Error("工作区上下文尚未挂载");
  return extractionProbe.current;
}

async function findEnabledButton(name: string, container?: HTMLElement) {
  const queries = container ? within(container) : screen;
  const button = await queries.findByRole("button", { name });
  await waitFor(() => expect(button).toBeEnabled());
  return button;
}

// LEFTOVER-ON-OPEN：云端草稿不再自动回填，回填入口是首屏这条提示上的按钮。
const RESTORE = "恢复上次内容";
const DISCARD = "放弃";

/** 落在提示窗口内的草稿时间（TTL 见 StudioWorkspace 的 DRAFT_PROMPT_MAX_AGE_MS）。 */
function freshUpdatedAt() {
  return new Date(Date.now() - 60_000).toISOString();
}

async function acceptRestorePrompt() {
  fireEvent.click(await screen.findByRole("button", { name: RESTORE }));
}

const REF2VA_PROMPT = [
  "subject_definitions: <Subject 1> 主讲人；<Picture 1> 外立面参考。",
  "summary: 一句话概述。",
  "retention_analysis: 保留镜头推进。",
  "detailed_description: [Shot 1] At 00:00.000 开场。",
  "overall_soundscape: 自然环境音。",
  "non_diegetic_music: 无。",
].join("\n");

const live = vi.hoisted(() => ({
  CREATION_KIND_LABELS: {
    replica: "视频复刻",
    independent: "独立创作",
    replacement: "人物置换",
  },
  loadStudioData: vi.fn(),
  loadStudioTaskDetail: vi.fn(),
  loadMoreReplicaTasks: vi.fn(),
  readAudioDuration: vi.fn(async (): Promise<number> => 42),
  studioAssetFromMaterial: vi.fn((item: Record<string, unknown>) => ({
    id: item.asset_id,
    assetId: item.asset_id,
    materialId: item.id,
    name: item.title,
    kind: item.media_type,
    duration: "00:42",
    group: item.group,
    source: "我的上传",
    saved: item.saved,
    allowedUses: item.allowed_uses,
  })),
  loadViralVideos: vi.fn(async () => ({
    videos: [] as ReturnType<typeof createReviewData>["videos"],
    errors: [] as string[],
  })),
  loadPersonAssets: vi.fn(),
  loadProjectDraft: vi.fn(),
  reloadTasks: vi.fn(
    async (): Promise<{ taskFacts: TaskFacts }> => ({ taskFacts: {} }),
  ),
  reloadStats: vi.fn(async (): Promise<unknown> => null),
  // C7 云端草稿：默认无草稿/空列表，具体用例再覆盖。
  loadCloudDraft: vi.fn(async (): Promise<unknown> => undefined),
  discardCloudDraft: vi.fn(async (): Promise<number> => 1),
  loadDraftMaterials: vi.fn(async () => ({
    assets: [] as unknown[],
    unavailableIds: [] as string[],
  })),
  loadSavedScriptList: vi.fn(async (): Promise<unknown[]> => []),
  loadLatestScriptFromUpload: vi.fn(async (): Promise<unknown> => null),
  // T35：保存回执带服务端 revision，写包装据此推进本地围栏版本号。
  persistCloudDraft: vi.fn(
    async (
      _draft: unknown,
      _expectedRevision?: number,
    ): Promise<{ revision: number }> => ({
      revision: 1,
    }),
  ),
  persistSavedScript: vi.fn(
    async (_script: unknown, _sourceProjectId?: string): Promise<void> => {},
  ),
  publishScriptVersion: vi.fn(
    async (_projectId: string, _text: string): Promise<boolean> => true,
  ),
  extractScriptFromUpload: vi.fn(
    async (
      _projectId: string,
      _assetId: string,
      _restart: boolean,
      _onAccepted: unknown,
      _onProgress: (detail: string) => void,
    ): Promise<{ text: string }> => ({
      text: "",
    }),
  ),
  awaitScriptFromAudioTask: vi.fn(),
}));
vi.mock("./live", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  ...live,
}));

type QuoteRequest = Parameters<
  typeof import("../api").getGenerationPriceQuote
>[0];

function videoQuote(
  input: QuoteRequest,
  unitPrice = 120,
  quoteToken?: string,
): GenerationPriceQuote {
  const seconds = input.duration_seconds * input.quantity;
  const total = seconds * unitPrice;
  return {
    ...input,
    unit_price_fen_per_second: unitPrice,
    estimated_seconds: seconds,
    estimated_price_fen: total,
    unit_credits: unitPrice,
    estimated_credits: total,
    quote_token: quoteToken ?? `qv${total}`,
    quote_expires_at: Math.floor(Date.now() / 1000) + 300,
    max_credits: total,
  };
}

// 仅替换这些 API，其余保持原模块行为。
const api = vi.hoisted(() => ({
  createViralImportTask: vi.fn(),
  completeMaterialUpload: vi.fn(),
  createMaterialUploadIntent: vi.fn(),
  customerGetWallet: vi.fn(),
  getWallet: vi.fn(),
  getIndependentCapabilities: vi.fn(
    async (): Promise<{
      extended_modes_enabled: boolean;
      t2v_enabled: boolean;
      i2v_enabled: boolean;
      r2v_enabled: boolean;
      last_frame_enabled: boolean;
      max_reference_images: number;
      max_reference_videos: number;
      max_reference_audios: number;
      max_quantity: number;
    }> => ({
      extended_modes_enabled: true,
      t2v_enabled: true,
      i2v_enabled: true,
      r2v_enabled: true,
      last_frame_enabled: true,
      max_reference_images: 4,
      max_reference_videos: 3,
      max_reference_audios: 3,
      max_quantity: 4,
    }),
  ),
  createPromptOptimization: vi.fn(),
  getPromptOptimization: vi.fn(),
  getGenerationPriceQuote: vi.fn(async (input: QuoteRequest) =>
    videoQuote(input),
  ),
  getSettings: vi.fn(async () => ({
    providers: {
      hifly: { provider: "hifly", configured: false, config: {} },
    },
    runtime: {
      max_generation_count_per_batch: 5,
      max_concurrent_h3_tasks: 2,
      active_storage_provider: "local",
    },
    billing: {
      internal_base_unit_price_fen: 1000,
      charged_unit_price_fen: 1000,
      oral_unit_price_fen: 1800,
      min_recharge_fen: 10000,
      recharge_step_fen: 1000,
    },
  })),
  uploadMaterial: vi.fn(),
  // 爆款列表：恢复/路由用例路过 ViralPage 时必须拿到数组，不能是 undefined。
  listViralVideos: vi.fn(async () => ({
    items: [] as ViralVideoItem[],
    total: 0,
    hasMore: false,
    nextCursor: null as string | null,
  })),
  getOralPrice: vi.fn(async () => ({
    unit_price_fen: 500,
    estimated_credits: 500,
    quote_token: "qo500",
    quote_expires_at: Math.floor(Date.now() / 1000) + 300,
    max_credits: 500,
  })),
  createOralTask: vi.fn(),
  createIndependentVideoTask: vi.fn(),
  listUserSavedPrompts: vi.fn(async (): Promise<unknown[]> => []),
  listMaterials: vi.fn(
    async (): Promise<{
      items: unknown[];
      page?: number;
      page_size?: number;
      total: number;
      hasMore?: boolean;
      nextCursor?: string | null;
    }> => ({ items: [], total: 0 }),
  ),
  getAssetDownloadUrl: vi.fn(),
  getLatestScriptRewriteTask: vi.fn(async (): Promise<unknown> => null),
  getLatestProjectShotCards: vi.fn(async () => null),
  getLatestProjectAnalysis: vi.fn(async () => null),
  getLatestGenerationPrompt: vi.fn(async () => ({
    version: null,
    stale: false,
  })),
  getLatestScriptVersion: vi.fn(async () => ({ version: null, stale: false })),
}));
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  listProjects: async () => [],
  listGenerationBatches: async () => ({ items: [], total: 0 }),
  listReplicaPipelines: async () => ({ items: [], total: 0 }),
  listSimpleCharacterLibraryPage: async () => ({ items: [], total: 0 }),
  listOralTasksPage: async () => ({ items: [], total: 0 }),
  getStudioStats: async () => null,
  ...api,
}));

const livePanel = vi.hoisted(() => ({
  props: vi.fn(),
  project: {
    id: "project-1",
    owner_user_id: "review-user",
    name: "张工预算项目",
    status: "ACTIVE",
    reference_asset_id: "asset-1",
    reference_upload_status: "READY",
    analysis_status: "READY",
  },
}));
vi.mock("./LiveWorkspacePanel", () => ({
  LiveWorkspacePanel: (props: {
    handoffBatch?: { id: string } | null;
    onClose: () => void;
    onHandoffConsumed?: () => void;
    onProjectSelected: (project: typeof livePanel.project) => void;
    characterIdentityId?: string;
    panel?: string;
  }) => {
    livePanel.props(props);
    return (
      <section aria-label="模拟已有功能工作区">
        <button
          type="button"
          onClick={() => props.onProjectSelected(livePanel.project)}
        >
          生成测试项目
        </button>
        <button
          type="button"
          onClick={() => props.onProjectSelected(livePanel.project)}
        >
          查看测试项目
        </button>
        {props.handoffBatch ? (
          <span>存在交接批次</span>
        ) : (
          <span>没有交接批次</span>
        )}
        {props.onHandoffConsumed ? (
          <button type="button" onClick={props.onHandoffConsumed}>
            消费交接批次
          </button>
        ) : null}
        <button type="button" onClick={props.onClose}>
          返回新工作台
        </button>
      </section>
    );
  },
}));

describe("V1.4 workspace integration", () => {
  // 假 token 放命名常量，避免密钥扫描把 token: 后跟引号字面量误判为真实凭据
  // （与 RootApp.test.tsx 的既定惯例一致）。
  const olderSessionTokenText = "older-token";
  const newerSessionTokenText = "newer-token";
  const customerStore = (token: string | null) => ({
    loadDeviceCredentialToken: vi.fn().mockResolvedValue(null),
    loadSessionToken: vi.fn().mockResolvedValue(token),
    saveActivation: vi.fn().mockResolvedValue(undefined),
    saveSessionToken: vi.fn().mockResolvedValue(undefined),
    clearSessionToken: vi.fn().mockResolvedValue(undefined),
    clearAllCredentials: vi.fn().mockResolvedValue(undefined),
    deviceInstanceId: vi.fn().mockResolvedValue("device-1"),
    devicePlatform: () => "windows",
    // CW-062：身份缓存不参与这些用例的断言，给出满足接口的最小桩。
    loadIdentity: async () => null,
    // 「记住密码」在这些用例里不参与断言，给出满足接口的最小桩。
    loadRememberedLogin: async () => null,
    saveRememberedLogin: async () => {},
    clearRememberedLogin: async () => {},
  });

  const customerAccount = (store: ReturnType<typeof customerStore>) => ({
    devices: null,
    deviceError: "",
    onApprovePairing: vi.fn(),
    onDismissPairing: vi.fn(),
    onProfileUpdated: vi.fn(),
    onRefreshProfile: vi.fn().mockResolvedValue(undefined),
    onLogout: vi.fn().mockResolvedValue(undefined),
    onRefreshDevices: vi.fn().mockResolvedValue(undefined),
    onUnbind: vi.fn(),
    onUpdateProfile: vi.fn(),
    profile: {
      user_id: "customer-a",
      username: "customer-a",
      display_name: "客户甲",
      joined_at: "2026-09-01T08:00:00Z",
      activation_code_masked: null,
      activation_status: "ACTIVE",
      activated_at: "2026-09-01T08:00:00Z",
      device_slots_used: 1,
      device_slots_total: 2,
      // CW-062：母账号身份（无 parent）。
      account_type: "MASTER",
      parent_user_id: null,
      parent_display_name: null,
    },
    profileLoadError: "",
    store,
    onSessionExpired: vi.fn(),
  });

  it("账户页读取真实钱包，并把零余额明确显示为 0 积分", async () => {
    api.customerGetWallet.mockResolvedValue({
      available_credits: 0,
      reserved_credits: 0,
      internal_unit_price_fen: 100,
      min_recharge_fen: 100,
      recharge_step_fen: 100,
    });
    const account = customerAccount(customerStore("session-token"));
    render(
      <StudioWorkspace
        currentUser={{
          id: "customer-a",
          username: "customer-a",
          display_name: "客户甲",
          role: "customer",
        }}
        customerWallet={account}
        initialState={createState("profile")}
      />,
    );

    expect(await screen.findByText("0 积分")).toBeInTheDocument();
    expect(screen.getByText("0 积分")).toBeInTheDocument();
    const accountButton = screen.getByRole("button", {
      name: "用户档案，customer-a",
    });
    expect(accountButton).toHaveTextContent("customer-a");
    expect(accountButton).not.toHaveTextContent("积分");
  });

  it("内部账户页沿用已有钱包接口显示积分", async () => {
    api.getWallet.mockResolvedValue({
      available_credits: 21,
      reserved_credits: 0,
      internal_unit_price_fen: 100,
      min_recharge_fen: 100,
      recharge_step_fen: 100,
    });
    render(
      <StudioWorkspace
        currentUser={{
          id: "employee-a",
          username: "employee-a",
          display_name: "员工甲",
          role: "employee",
        }}
        initialState={createState("profile")}
      />,
    );

    expect(await screen.findByText("21 积分")).toBeInTheDocument();
    expect(api.getWallet).toHaveBeenCalledOnce();
  });

  it("任务轮询同步钱包，后台结算后账户页不需要重新登录", async () => {
    const intervals = vi.spyOn(window, "setInterval");
    api.getWallet.mockResolvedValue({
      available_credits: 21,
      reserved_credits: 0,
    });
    render(
      <StudioWorkspace
        currentUser={{ ...reviewUser, role: "employee" }}
        initialState={createState("profile")}
      />,
    );
    await screen.findByText("21 积分");
    api.getWallet.mockResolvedValue({
      available_credits: 16,
      reserved_credits: 0,
    });
    const callback = intervals.mock.calls.find(
      ([, delay]) => delay === 20_000,
    )?.[0];
    if (typeof callback !== "function")
      throw new Error("task polling was not scheduled");
    await act(async () => {
      callback();
    });
    expect(await screen.findByText("16 积分")).toBeVisible();
  });

  it("切换账号后忽略旧钱包的迟到响应", async () => {
    let resolveOlder!: (value: unknown) => void;
    const olderWallet = new Promise((resolve) => {
      resolveOlder = resolve;
    });
    api.customerGetWallet
      .mockReturnValueOnce(olderWallet)
      .mockResolvedValueOnce({
        available_credits: 8,
        reserved_credits: 0,
        internal_unit_price_fen: 100,
        min_recharge_fen: 100,
        recharge_step_fen: 100,
      });
    const olderAccount = customerAccount(customerStore(olderSessionTokenText));
    const newerAccount = customerAccount(customerStore(newerSessionTokenText));
    newerAccount.profile = { ...newerAccount.profile, user_id: "customer-b" };
    const view = render(
      <StudioWorkspace
        currentUser={{
          id: "customer-a",
          username: "customer-a",
          display_name: "客户甲",
          role: "customer",
        }}
        customerWallet={olderAccount}
        initialState={createState("profile")}
      />,
    );
    await waitFor(() =>
      expect(api.customerGetWallet).toHaveBeenCalledWith({
        kind: "session",
        token: olderSessionTokenText,
      }),
    );
    view.rerender(
      <StudioWorkspace
        currentUser={{
          id: "customer-b",
          username: "customer-b",
          display_name: "客户乙",
          role: "customer",
        }}
        customerWallet={newerAccount}
        initialState={createState("profile")}
      />,
    );

    expect(await screen.findByText("8 积分")).toBeInTheDocument();
    resolveOlder({
      available_credits: 99,
      reserved_credits: 0,
      internal_unit_price_fen: 100,
      min_recharge_fen: 100,
      recharge_step_fen: 100,
    });
    await act(async () => Promise.resolve());
    expect(await screen.findByText("8 积分")).toBeInTheDocument();
  });

  it("账户页钱包读取失败与未知余额明确区分", async () => {
    api.customerGetWallet
      .mockRejectedValueOnce(new Error("wallet offline"))
      .mockResolvedValueOnce({
        available_credits: 12,
        reserved_credits: 0,
        internal_unit_price_fen: 100,
        min_recharge_fen: 100,
        recharge_step_fen: 100,
      });
    const account = customerAccount(customerStore("session-token"));
    render(
      <StudioWorkspace
        currentUser={{
          id: "customer-a",
          username: "customer-a",
          display_name: "客户甲",
          role: "customer",
        }}
        customerWallet={account}
        initialState={createState("profile")}
      />,
    );

    await waitFor(() => expect(api.customerGetWallet).toHaveBeenCalledOnce());
    expect(await screen.findByText("读取失败")).toBeInTheDocument();
    expect(screen.getByText("读取失败")).toBeInTheDocument();
  });

  it("账户资料失败入口透传既有资料刷新操作", async () => {
    api.customerGetWallet.mockResolvedValue({
      available_credits: 5,
      reserved_credits: 0,
      internal_unit_price_fen: 100,
      min_recharge_fen: 100,
      recharge_step_fen: 100,
    });
    const account = customerAccount(customerStore("session-token"));
    account.profileLoadError = "账号资料加载失败，请稍后重试。";
    render(
      <StudioWorkspace
        currentUser={{
          id: "customer-a",
          username: "customer-a",
          display_name: "客户甲",
          role: "customer",
        }}
        customerAccount={account}
        initialState={createState("profile")}
      />,
    );

    fireEvent.click(
      await screen.findByRole("button", { name: "重试加载账号" }),
    );
    expect(account.onRefreshProfile).toHaveBeenCalledOnce();
  });

  it("退出后的空会话不读取钱包，并转交既有会话失效处理", async () => {
    const account = customerAccount(customerStore(null));
    render(
      <StudioWorkspace
        currentUser={{
          id: "customer-a",
          username: "customer-a",
          display_name: "客户甲",
          role: "customer",
        }}
        customerAccount={account}
        initialState={createState("workbench")}
      />,
    );

    await waitFor(() =>
      expect(account.onSessionExpired).toHaveBeenCalledOnce(),
    );
    expect(api.customerGetWallet).not.toHaveBeenCalled();
    expect(
      screen.getByRole("button", { name: "用户档案，customer-a" }),
    ).toBeInTheDocument();
  });
  it("展开导航后可直接关闭并恢复入口焦点，无需切换当前业务", () => {
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        reviewData={createReviewData()}
        initialState={createReviewState("workbench")}
      />,
    );
    const toggle = screen.getByRole("button", { name: "展开导航" });
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    fireEvent.click(screen.getByRole("button", { name: "关闭导航" }));
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveFocus();
    expect(screen.getByRole("heading", { name: /工作台/ })).toBeInTheDocument();
  });

  it("桌面端默认展开侧边栏，可通过顶栏按钮收起并写入记忆", () => {
    const { container } = render(
      <StudioWorkspace
        currentUser={reviewUser}
        reviewData={createReviewData()}
        initialState={createReviewState("workbench")}
      />,
    );
    const shell = container.querySelector(".studio-shell");
    expect(shell?.className).not.toContain("studio-shell--sidebar-collapsed");
    const toggle = screen.getByRole("button", { name: "收起侧边栏" });
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    fireEvent.click(toggle);
    expect(shell?.className).toContain("studio-shell--sidebar-collapsed");
    expect(screen.getByRole("button", { name: "展开侧边栏" })).toBe(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(window.localStorage.getItem("studio.sidebar.collapsed")).toBe("1");
  });

  it("收起状态跨会话记忆，可再次展开并清除记忆", () => {
    window.localStorage.setItem("studio.sidebar.collapsed", "1");
    const { container } = render(
      <StudioWorkspace
        currentUser={reviewUser}
        reviewData={createReviewData()}
        initialState={createReviewState("workbench")}
      />,
    );
    const shell = container.querySelector(".studio-shell");
    expect(shell?.className).toContain("studio-shell--sidebar-collapsed");
    const toggle = screen.getByRole("button", { name: "展开侧边栏" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(toggle);
    expect(shell?.className).not.toContain("studio-shell--sidebar-collapsed");
    expect(screen.getByRole("button", { name: "收起侧边栏" })).toBe(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(window.localStorage.getItem("studio.sidebar.collapsed")).toBe("0");
  });

  it("保持共享壳层尺寸稳定，避免路由切换时 Logo 和标题跳动", () => {
    const { container } = render(
      <StudioWorkspace
        currentUser={reviewUser}
        reviewData={createReviewData()}
        initialState={createReviewState("workbench")}
      />,
    );
    const shell = container.querySelector(".studio-shell");
    const main = container.querySelector(".studio-main");
    const sidebar = container.querySelector(".studio-sidebar");

    expect(shell?.className).not.toContain("studio-route-");
    expect(main).toHaveClass("studio-route-workbench");
    expect(sidebar?.closest("[class*='studio-route-']")).toBeNull();

    fireEvent.click(
      within(screen.getByRole("navigation", { name: "主要导航" })).getByRole(
        "button",
        { name: /任务列表/ },
      ),
    );

    expect(shell?.className).not.toContain("studio-route-");
    expect(main).toHaveClass("studio-route-tasks");
    expect(sidebar?.closest("[class*='studio-route-']")).toBeNull();
  });

  it("所有工作区共用可切换的侧边栏：默认展开、收起态为 88px 图标栏", () => {
    const studioStyles = readFileSync("src/studio/studio.css", "utf8");

    // 默认展开：基础变量保持 224px，不再按屏宽强制收窄
    expect(studioStyles).toMatch(
      /\.studio-shell\s*\{\s*[^}]*--studio-sidebar:\s*224px;/,
    );
    // 收起态由 class 驱动（顶栏开关 + localStorage 记忆），仅桌面端生效
    expect(studioStyles).toMatch(
      /@media \(min-width: 801px\)[\s\S]*?\.studio-shell--sidebar-collapsed\s*\{\s*--studio-sidebar:\s*88px;/,
    );
    expect(studioStyles).toContain(
      ".studio-shell--sidebar-collapsed .studio-sidebar",
    );
    expect(studioStyles).not.toContain(
      ".studio-shell--creation .studio-sidebar",
    );
  });

  it("视频创作页仅在侧边栏显示一次品牌，页头保留通用操作", () => {
    const { container } = render(
      <StudioWorkspace
        currentUser={reviewUser}
        reviewData={createReviewData()}
        initialState={createReviewState("replica")}
      />,
    );

    const topbar = container.querySelector(".studio-topbar");
    expect(topbar).not.toBeNull();
    expect(within(topbar as HTMLElement).queryByAltText("众墅之家")).toBeNull();
    expect(screen.getAllByAltText("众墅之家")).toHaveLength(1);
    expect(
      within(topbar as HTMLElement).getByRole("textbox", {
        name: "搜索工作区",
      }),
    ).toBeInTheDocument();
    expect(
      within(topbar as HTMLElement).getByRole("button", {
        name: "用户档案",
      }),
    ).toBeInTheDocument();
  });

  it("左下角与右上角使用同一个账号头像", () => {
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        reviewData={createReviewData()}
        initialState={createReviewState("workbench")}
      />,
    );

    const accountAvatar = screen
      .getByRole("button", { name: "用户档案，review" })
      .querySelector("img");
    const topAvatar = screen
      .getByRole("button", { name: "用户档案" })
      .querySelector("img");

    expect(accountAvatar).not.toBeNull();
    expect(accountAvatar?.getAttribute("src")).toBe(
      topAvatar?.getAttribute("src"),
    );
  });

  it("publishing accounts stay in account settings, not the publishing editor", () => {
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        reviewData={createReviewData()}
        initialState={createReviewState("profile")}
      />,
    );
    fireEvent.click(screen.getByRole("tab", { name: "发布账号" }));
    expect(
      screen.getByRole("heading", { name: "发布账号管理" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "用户档案" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("heading", { name: "发布管理" }),
    ).not.toBeInTheDocument();
  });
  beforeEach(() => {
    // F-06 本地草稿会跨用例残留（防抖写入 localStorage），逐用例隔离
    window.localStorage.clear();
    vi.clearAllMocks();
    extractionProbe.desktop = false;
    live.awaitScriptFromAudioTask.mockReset();
    live.loadLatestScriptFromUpload.mockResolvedValue(null);
    live.loadProjectDraft.mockReset();
    api.createViralImportTask.mockReset();
    api.listViralVideos.mockReset().mockResolvedValue({
      items: [],
      total: 0,
      hasMore: false,
      nextCursor: null,
    });
    live.loadViralVideos.mockResolvedValue({ videos: [], errors: [] });
    api.customerGetWallet.mockReset();
    api.getWallet.mockReset();
    api.getWallet.mockRejectedValue(new Error("internal wallet unavailable"));
    live.loadStudioData.mockResolvedValue({
      people: [],
      assets: [],
      materials: [],
      videos: [],
      tasks: [],
      projects: [],
      errors: [],
      loading: false,
      stats: null,
    });
    live.loadPersonAssets.mockResolvedValue({ assets: [], errors: [] });
    api.listMaterials.mockResolvedValue({
      items: [],
      page: 1,
      page_size: 12,
      total: 0,
    });
    api.getAssetDownloadUrl.mockImplementation(async (assetId: string) => ({
      url: `https://signed.example/${assetId}.mp3`,
    }));
    window.history.replaceState(null, "", "/#studio/workbench");
  });

  it("深链详情先于首屏返回时保留列表和三路分页", async () => {
    const first = createReviewData().tasks[0];
    const row = { ...batchFixture({ ...first, id: "detail" }), stale: false };
    const pagination = {
      generationTasks: { nextCursor: "g", total: 21 },
      replicaTasks: { nextCursor: "r", total: 21 },
      oralTasks: { loaded: 1, total: 21 },
    };
    let finish!: () => void;
    live.loadStudioData.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = () =>
          resolve({
            people: [],
            assets: [],
            materials: [],
            videos: [],
            projects: [],
            errors: [],
            loading: false,
            stats: null,
            taskFacts: { batches: [batchFixture({ ...first, id: "list" })] },
            pagination,
          });
      }),
    );
    live.loadStudioTaskDetail.mockResolvedValueOnce({
      kind: "generation_batch",
      row,
    });
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={{
          ...createState("task-detail"),
          selectedTaskId: row.id,
          selectedTaskBackendId: row.id,
          selectedTaskKind: "generation_batch",
        }}
      />,
    );
    await waitFor(() =>
      expect(
        currentExtractionContext().data.tasks.map((task) => task.id),
      ).toEqual(["detail"]),
    );
    await act(async () => finish());
    expect(
      currentExtractionContext().data.tasks.map((task) => task.id),
    ).toEqual(["list", "detail"]);
    expect(currentExtractionContext().data.pagination).toEqual(pagination);
  });

  it.each([
    ["A→B", "成功"],
    ["A→B", "失败"],
    ["A→B→A", "成功"],
    ["A→B→A", "失败"],
    ["同账号", "成功"],
    ["同账号", "失败"],
    ["同账号离开任务页", "成功"],
  ])("任务翻页延迟回执 %s %s", async (transition, outcome) => {
    const accountA = { ...reviewUser, id: "account-a" };
    const accountB = { ...reviewUser, id: "account-b" };
    const page = {
      items: [
        replicaFixture({
          ...createReviewData().tasks[0],
          id: "late",
          title: "迟到的任务",
        }),
      ],
      nextCursor: null,
      total: 21,
    };
    let finish!: () => void;
    live.loadMoreReplicaTasks.mockReturnValueOnce(
      new Promise<typeof page>((resolve, reject) => {
        finish = () =>
          outcome === "成功"
            ? resolve(page)
            : reject(new Error("迟到的翻页错误"));
      }),
    );
    live.loadStudioData.mockImplementation(async (user: typeof accountA) => ({
      ...createReviewData(),
      tasks: [],
      pagination: { replicaTasks: { nextCursor: user.id, total: 21 } },
    }));
    const workspace = (currentUser: typeof accountA) => (
      <StudioWorkspace
        currentUser={currentUser}
        initialState={createState("tasks")}
      />
    );
    const view = render(workspace(accountA));
    const button = "加载更多复刻任务";
    fireEvent.click(await findEnabledButton(button));
    expect(live.loadMoreReplicaTasks).toHaveBeenCalledWith(accountA.id);
    const current = transition.startsWith("同账号");
    if (transition === "同账号离开任务页") {
      const nav = within(screen.getByRole("navigation", { name: "主要导航" }));
      fireEvent.click(nav.getByRole("button", { name: "工作台" }));
      expect(screen.queryByRole("button", { name: button })).toBeNull();
      fireEvent.click(nav.getByRole("button", { name: /任务列表/ }));
      await findEnabledButton(button);
    }
    if (!current) {
      view.rerender(workspace(accountB));
      await act(async () => {});
    }
    if (transition === "A→B→A") {
      view.rerender(workspace(accountA));
      await act(async () => {});
    }
    let finishCurrent!: () => void;
    if (!current) {
      live.loadMoreReplicaTasks.mockReturnValueOnce(
        new Promise<typeof page>((resolve) => {
          finishCurrent = () =>
            resolve({
              ...page,
              items: [{ ...page.items[0], title: "当前任务" }],
            });
        }),
      );
      fireEvent.click(await findEnabledButton(button));
    }
    await act(async () => finish());
    const accepted = current && outcome === "成功";
    expect(!!screen.queryByText("迟到的任务")).toBe(accepted);
    expect(!!screen.queryByText("迟到的翻页错误")).toBe(current && !accepted);
    expect(
      currentExtractionContext().data.pagination?.replicaTasks?.nextCursor,
    ).toBe(accepted ? null : transition === "A→B" ? accountB.id : accountA.id);
    if (!current) {
      expect(
        screen.getByRole("button", { name: "加载复刻任务中…" }),
      ).toBeDisabled();
      await act(async () => finishCurrent());
      expect(screen.getByText("当前任务")).toBeInTheDocument();
    } else if (!accepted) {
      expect(screen.getByRole("button", { name: button })).toBeEnabled();
    }
  });

  it("重新进入形象照片页读取新场景，不能永久复用首次空列表", async () => {
    const data = createReviewData();
    live.loadStudioData.mockResolvedValue({
      ...data,
      assets: data.assets.filter((asset) => asset.composite),
    });
    live.loadPersonAssets
      .mockResolvedValueOnce({ assets: [], errors: [], loaded: 0, total: 0 })
      .mockResolvedValue({
        assets: [
          {
            id: "new-scene",
            personId: "zhang",
            name: "新完成办公室场景",
            kind: "image",
            source: "人物库场景造型",
            group: "场景形象照",
            saved: true,
          },
        ],
        errors: [],
        loaded: 1,
        total: 1,
      });
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createReviewState("person-photos")}
      />,
    );
    await waitFor(() => expect(live.loadPersonAssets).toHaveBeenCalledTimes(1));
    fireEvent.click(await screen.findByRole("tab", { name: "IP 定位" }));
    fireEvent.click(await screen.findByRole("tab", { name: "形象照片" }));
    expect(
      await screen.findByText("新完成办公室场景", { selector: "strong" }),
    ).toBeInTheDocument();
    expect(live.loadPersonAssets).toHaveBeenCalledTimes(2);
  });
  it("同账号资料刷新不重置已载入场景与媒体预览", async () => {
    const data = createReviewData();
    live.loadStudioData.mockResolvedValue({
      ...data,
      assets: data.assets.filter((asset) => asset.composite),
    });
    live.loadPersonAssets.mockResolvedValue({
      assets: [
        {
          id: "scene-after-refresh",
          personId: "zhang",
          name: "联调场景",
          kind: "image",
          source: "人物库场景造型",
          group: "场景形象照",
          saved: true,
        },
      ],
      errors: [],
      loaded: 1,
      total: 1,
    });
    const state = createReviewState("person-photos");
    state.draft.imageId = "scene-after-refresh";
    const view = render(
      <StudioWorkspace currentUser={reviewUser} initialState={state} />,
    );
    expect(
      await screen.findByText("联调场景", { selector: "strong" }),
    ).toBeVisible();
    view.rerender(
      <StudioWorkspace currentUser={{ ...reviewUser }} initialState={state} />,
    );
    expect(live.loadStudioData).toHaveBeenCalledTimes(1);
    expect(live.loadPersonAssets).toHaveBeenCalledTimes(1);
    expect(
      await screen.findByText("联调场景", { selector: "strong" }),
    ).toBeVisible();
  });
  it("renders the approved navigation order and keeps review data isolated", () => {
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        reviewData={createReviewData()}
        initialState={createReviewState("workbench")}
      />,
    );
    const nav = within(screen.getByRole("navigation", { name: "主要导航" }));
    const creationGroup = nav.getByText("创作").parentElement;
    if (!creationGroup) throw new Error("未找到创作导航分组");
    expect(
      within(creationGroup)
        .getAllByRole("button")
        .map((node) => node.textContent),
    ).toEqual(["爆款视频", "账号诊断", "文案工坊", "视频创作"]);
    // 长视频拆解不再是一级入口：导航里不应出现，改由「视频创作」页内页签承载。
    expect(nav.queryByRole("button", { name: "长视频复刻" })).toBeNull();
    expect(nav.queryByRole("button", { name: "长视频拆解" })).toBeNull();
    expect(
      screen.getByRole("heading", { name: "粘贴爆款链接，开始视频复刻" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "开始复刻" })).toBeEnabled();
    expect(
      screen.getByRole("button", { name: "用户档案，review" }),
    ).toBeInTheDocument();
    expect(live.loadStudioData).not.toHaveBeenCalled();
    expect(nav.queryByRole("button", { name: "系统设置" })).toBeNull();
    fireEvent.click(nav.getByRole("button", { name: "文案工坊" }));
    fireEvent.click(screen.getByRole("button", { name: "用于数字人口播" }));
    expect(screen.getByText("张工本人音色 V1")).toBeInTheDocument();
    expect(screen.getByText(/去文案工坊修改/)).toBeInTheDocument();
  });

  it.each(["viral", "viral-detail"] as const)(
    "旧书签的 %s 深链恢复对应爆款页面",
    (page) => {
      const reviewData = { ...createReviewData() };
      window.history.replaceState(
        null,
        "",
        `/#studio/${page}?video=${encodeURIComponent(reviewData.videos[0].id)}`,
      );
      render(
        <StudioWorkspace currentUser={reviewUser} reviewData={reviewData} />,
      );

      expect(
        screen.getByRole("heading", {
          name: page === "viral" ? "爆款视频" : reviewData.videos[0].title,
        }),
      ).toBeInTheDocument();
      if (page === "viral-detail") {
        expect(
          screen.getByRole("heading", { name: reviewData.videos[0].title }),
        ).toBeInTheDocument();
      }
      expect(screen.queryByText("爆款数据功能已下线")).toBeNull();
      expect(live.loadStudioData).not.toHaveBeenCalled();
      expect(api.listViralVideos).not.toHaveBeenCalled();
    },
  );

  it("阶段三精选：工作台启动和首页使用真实聚合路径，重新聚焦必须重新读取", async () => {
    const loaders = await vi.importActual<typeof import("./live")>("./live");
    await measureStudio(
      "homepage-start",
      async () => {
        live.loadStudioData.mockImplementationOnce(loaders.loadStudioData);
        live.loadViralVideos.mockImplementationOnce(loaders.loadViralVideos);
        const view = render(
          <StudioWorkspace
            currentUser={reviewUser}
            initialState={createState("workbench")}
          />,
        );
        await act(async () => {});
        expect(currentExtractionContext().data.loading).toBe(false);
        expect(currentExtractionContext().data.errors).toEqual([]);
        expect(screen.getByText("暂无推荐视频")).toBeInTheDocument();
        view.unmount();
      },
      () => ({
        platformRequests: api.listViralVideos.mock.calls.length,
        coreLoads: live.loadStudioData.mock.calls.length,
      }),
    );
    live.loadStudioData.mockImplementationOnce(loaders.loadStudioData);
    live.loadViralVideos.mockImplementationOnce(loaders.loadViralVideos);
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createState("workbench")}
      />,
    );
    await act(async () => {});
    const before = api.listViralVideos.mock.calls.length;
    expect(before).toBe(3 * live.loadStudioData.mock.calls.length);
    for (const platform of ["douyin", "wechat_channels", "xiaohongshu"]) {
      expect(api.listViralVideos).toHaveBeenCalledWith(platform, "hot", {
        featuredOnly: true,
      });
    }
    live.loadViralVideos.mockImplementationOnce(loaders.loadViralVideos);
    await act(async () => window.dispatchEvent(new Event("focus")));
    expect(api.listViralVideos).toHaveBeenCalledTimes(before + 3);
  });

  it("侧栏爆款入口恢复列表，正式工作区启用独立首页精选加载", async () => {
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createState("workbench")}
      />,
    );
    await waitFor(() =>
      expect(live.loadStudioData).toHaveBeenCalledWith(reviewUser, {
        includeViral: true,
        readHomepage: expect.any(Function),
      }),
    );
    const nav = within(screen.getByRole("navigation", { name: "主要导航" }));
    fireEvent.click(nav.getByRole("button", { name: "爆款视频" }));

    expect(window.location.hash).toBe("#studio/viral");
    expect(
      screen.getByRole("heading", { name: "爆款视频" }),
    ).toBeInTheDocument();
    expect(nav.getByRole("button", { name: "爆款视频" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    await waitFor(() =>
      expect(api.listViralVideos).toHaveBeenCalledWith("douyin", "hot", {
        limit: 12,
      }),
    );
  });

  it("爆款首屏先于启动数据返回时保留完整目录并从同一游标接续", async () => {
    const item = (index: number): ViralVideoItem => ({
      platform: "douyin",
      videoId: `published-${index}`,
      title: `完整目录 ${index}`,
      author: "管理员发布",
      category: "乡墅",
      authorAvatar: null,
      verified: false,
      coverUrl: null,
      durationMs: 20_000,
      likes: index,
      comments: null,
      shares: null,
      collects: null,
      publishedAt: null,
      publishedDisplay: null,
      likeDisplay: null,
      tags: [],
      hasPlayableAudio: true,
      playUrl: null,
      homepageFeatured: false,
      pushedAt: "2026-11-16T12:00:00Z",
      availability: "available",
    });
    const firstPage = Array.from({ length: 12 }, (_, index) => item(index + 1));
    let resolveBootstrap!: (value: StudioData) => void;
    live.loadStudioData.mockReturnValueOnce(
      new Promise<StudioData>((resolve) => {
        resolveBootstrap = resolve;
      }),
    );
    api.listViralVideos
      .mockResolvedValueOnce({
        items: firstPage,
        total: 13,
        hasMore: true,
        nextCursor: "catalog-after-12",
      })
      .mockResolvedValueOnce({
        items: [item(13)],
        total: 13,
        hasMore: false,
        nextCursor: null,
      });
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createState("viral")}
      />,
    );
    await screen.findByText("完整目录 1");
    expect(currentExtractionContext().data.videos).toHaveLength(12);

    const featured = { ...createReviewData().videos[0], title: "独立首页种子" };
    await act(async () => {
      resolveBootstrap({
        people: [],
        assets: [],
        materials: [],
        videos: [],
        homepageVideos: [featured],
        tasks: [],
        projects: [],
        errors: [],
        loading: false,
        stats: null,
      });
    });
    expect(currentExtractionContext().data.homepageVideos).toEqual([featured]);
    expect(currentExtractionContext().data.videos).toHaveLength(12);
    expect(screen.getByText("完整目录 1")).toBeInTheDocument();
    expect(screen.queryByText("独立首页种子")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "加载更多视频" }));
    await screen.findByText("完整目录 13");
    expect(api.listViralVideos).toHaveBeenNthCalledWith(2, "douyin", "hot", {
      limit: 12,
      cursor: "catalog-after-12",
    });
    expect(currentExtractionContext().data.videos).toHaveLength(13);
    for (let index = 1; index <= 13; index += 1)
      expect(screen.getByText(`完整目录 ${index}`)).toBeInTheDocument();
  });

  it("工作区搜索提供爆款列表入口且排除详情页和源站视频搜索", () => {
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        reviewData={createReviewData()}
        initialState={createReviewState("workbench")}
      />,
    );
    fireEvent.change(screen.getByRole("textbox", { name: "搜索工作区" }), {
      target: { value: "爆款" },
    });
    fireEvent.click(screen.getByRole("button", { name: "搜索" }));
    const dialog = within(screen.getByRole("dialog", { name: "搜索工作区" }));

    expect(
      dialog.getByRole("button", { name: "爆款视频" }),
    ).toBeInTheDocument();
    expect(dialog.queryByRole("button", { name: "爆款视频详情" })).toBeNull();
    expect(dialog.queryByRole("button", { name: "视频" })).toBeNull();
    fireEvent.click(dialog.getByRole("button", { name: "爆款视频" }));
    expect(screen.queryByRole("dialog", { name: "搜索工作区" })).toBeNull();
    expect(
      screen.getByRole("heading", { name: "爆款视频" }),
    ).toBeInTheDocument();
  });

  it.each(["#analytics", "#studio/analytics"])(
    "客户看板旧书签 %s 直接回到工作台并改写地址",
    (hash) => {
      window.history.replaceState(null, "", `/${hash}`);
      render(
        <StudioWorkspace
          currentUser={reviewUser}
          reviewData={createReviewData()}
        />,
      );

      expect(
        screen.getByRole("heading", { name: "工作台" }),
      ).toBeInTheDocument();
      expect(window.location.hash).toBe("#studio/workbench");
      expect(screen.queryByRole("heading", { name: "数据看板" })).toBeNull();
      expect(screen.queryByRole("button", { name: "数据看板" })).toBeNull();
    },
  );

  it("旧恢复状态中的看板页面和返回位置都改为工作台", () => {
    const legacyState = {
      ...createReviewState("workbench"),
      page: "analytics",
      returnTo: "analytics",
    } as unknown as StudioState;
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        reviewData={createReviewData()}
        initialState={legacyState}
      />,
    );

    expect(screen.getByRole("heading", { name: "工作台" })).toBeInTheDocument();
    expect(currentExtractionContext().state).toMatchObject({
      page: "workbench",
      returnTo: "workbench",
    });
  });

  it("历史返回位置在浏览器前进后退时回到工作台", async () => {
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        reviewData={createReviewData()}
        initialState={createReviewState("tasks")}
      />,
    );
    act(() => {
      window.history.pushState(null, "", "#studio/analytics");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    expect(
      await screen.findByRole("heading", { name: "工作台" }),
    ).toBeInTheDocument();
    expect(window.location.hash).toBe("#studio/workbench");

    act(() => {
      window.history.pushState(
        null,
        "",
        "#studio/task-detail/generation_batch/task-completed?returnTo=analytics",
      );
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    await waitFor(() =>
      expect(window.location.hash).toBe(
        "#studio/task-detail/generation_batch/task-completed?returnTo=workbench",
      ),
    );
    expect(currentExtractionContext().state.returnTo).toBe("workbench");
  });

  it("侧边栏恢复任务列表，显示进行中数量并直接进入任务页面", () => {
    const reviewData = { ...createReviewData() };
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        reviewData={reviewData}
        initialState={createReviewState("workbench")}
      />,
    );
    const nav = within(screen.getByRole("navigation", { name: "主要导航" }));
    const tasks = nav.getByRole("button", { name: /任务列表/ });
    const activeCount = reviewData.tasks.filter((task) =>
      ["running", "queued"].includes(task.status),
    ).length;
    expect(tasks.querySelector("small")).toHaveTextContent(String(activeCount));
    expect(nav.queryByRole("button", { name: "数据看板" })).toBeNull();
    expect(
      screen.queryByRole("button", { name: "快捷入口：数据看板" }),
    ).toBeNull();

    fireEvent.click(tasks);
    expect(window.location.hash).toBe("#studio/tasks");
    expect(
      screen.getByRole("heading", { name: "任务列表" }),
    ).toBeInTheDocument();
    expect(tasks).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("tab", { name: "全部" })).toBeInTheDocument();

    fireEvent.click(nav.getByRole("button", { name: "工作台" }));
    expect(window.location.hash).toBe("#studio/workbench");
    fireEvent.click(
      within(screen.getByRole("region", { name: "我的成片" })).getByRole(
        "button",
        { name: "查看全部成片" },
      ),
    );
    expect(window.location.hash).toBe("#studio/works");
    expect(
      screen.getByRole("heading", { name: "全部成片" }),
    ).toBeInTheDocument();
    expect(tasks).toHaveAttribute("aria-current", "page");
  });
  it("任务详情与人物子页把对象和返回位置写入可恢复 URL", async () => {
    const reviewData = { ...createReviewData() };
    reviewData.tasks = [
      {
        ...reviewData.tasks[0],
        id: "batch-deep",
        backendKind: "generation_batch",
        backendId: "batch-deep",
        batchId: "batch-deep",
        status: "completed",
      },
    ];
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        reviewData={reviewData}
        initialState={createReviewState("tasks")}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /查看详情|查看结果/ }));
    expect(window.location.hash).toBe(
      "#studio/task-detail/generation_batch/batch-deep?returnTo=tasks",
    );
    expect(
      within(screen.getByRole("navigation", { name: "主要导航" })).getByRole(
        "button",
        { name: /任务列表/ },
      ),
    ).toHaveAttribute("aria-current", "page");

    window.history.pushState(
      null,
      "",
      "#studio/person-voices?person=zhang&returnTo=oral",
    );
    window.dispatchEvent(new PopStateEvent("popstate"));
    expect(
      await screen.findByRole("heading", { name: "张工" }),
    ).toBeInTheDocument();
    expect(screen.getByText("← 返回创作")).toBeInTheDocument();
  });
  it("素材选择器已加载的尾帧预览在选中后保留到创作页面", async () => {
    const material = {
      id: "tail-cloud",
      assetId: "tail-cloud",
      name: "云端尾帧",
      kind: "image" as const,
      source: "我的上传",
      group: "尾帧素材",
      saved: true,
    };
    live.loadStudioData.mockResolvedValue({
      ...createReviewData(),
      assets: [],
      materials: [material],
    });
    api.getAssetDownloadUrl.mockResolvedValue({
      url: "https://signed.example/tail.png",
    });
    const state = createState("video");
    render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);
    await waitFor(() => expect(live.loadStudioData).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "添加尾帧" }));
    fireEvent.click(screen.getByRole("button", { name: "从素材库选择" }));
    expect(
      await screen.findByRole("img", { name: "云端尾帧" }),
    ).toHaveAttribute("src", "https://signed.example/tail.png");
    fireEvent.click(screen.getByRole("button", { name: /云端尾帧.*我的上传/ }));
    expect(await screen.findByRole("img", { name: "尾帧" })).toHaveAttribute(
      "src",
      "https://signed.example/tail.png",
    );
  });

  it("管理员可以从新版工作区进入服务设置", async () => {
    live.loadStudioData.mockResolvedValue({
      ...createReviewData(),
      loading: false,
    });
    render(
      <StudioWorkspace
        currentUser={{ ...reviewUser, role: "admin" }}
        initialState={createReviewState("workbench")}
      />,
    );

    const nav = within(screen.getByRole("navigation", { name: "主要导航" }));
    fireEvent.click(nav.getByRole("button", { name: "系统设置" }));

    expect(
      await screen.findByRole("region", { name: "服务设置" }),
    ).toBeInTheDocument();
    expect(api.getSettings).toHaveBeenCalledTimes(1);
    expect(window.location.hash).toBe("#studio/settings");
  });
  it.each([
    { entry: "选择发布成片", hasSelection: false, inTools: true },
    { entry: "更换发布成片", hasSelection: true, inTools: true },
    { entry: "选择成片", hasSelection: false, inTools: false },
    { entry: "更换成片", hasSelection: true, inTools: false },
  ])(
    "发布页 $entry 通过任务详情交接新成片并更新发布预览",
    ({ entry, hasSelection, inTools }) => {
      const reviewData = { ...createReviewData() };
      reviewData.assets = [
        {
          id: "publish-old-result",
          name: "原发布成片.mp4",
          kind: "video",
          poster: "/studio/old-result.png",
          group: "成片",
          source: "任务中心",
          saved: true,
        },
        {
          id: "publish-new-result",
          name: "新选择成片.mp4",
          kind: "video",
          poster: "/studio/new-result.png",
          group: "成片",
          source: "任务中心",
          saved: true,
        },
      ];
      reviewData.tasks = [
        {
          id: "publish-batch-old",
          backendKind: "generation_batch",
          backendId: "publish-batch-old",
          title: "原发布成片",
          type: "视频生成",
          status: "completed",
          submitted: "今天 09:25",
          resultId: "publish-old-result",
        },
        {
          id: "publish-batch-new",
          backendKind: "generation_batch",
          backendId: "publish-batch-new",
          title: "新选择成片",
          type: "视频生成",
          status: "completed",
          submitted: "今天 09:26",
          resultId: "publish-new-result",
        },
      ];
      const initialState = createState("publishing");
      initialState.selectedAssetId = hasSelection
        ? "publish-old-result"
        : undefined;
      render(
        <StudioWorkspace
          currentUser={reviewUser}
          reviewData={reviewData}
          initialState={initialState}
        />,
      );
      if (inTools) {
        fireEvent.click(screen.getByRole("button", { name: "发布工具" }));
        const manual = within(
          screen.getByRole("region", { name: "快手手动发布" }),
        );
        expect(
          manual.getByText(
            hasSelection ? "已选择：原发布成片.mp4" : "尚未选择成片",
          ),
        ).toBeInTheDocument();
      }

      fireEvent.click(screen.getByRole("button", { name: entry }));
      expect(window.location.hash).toBe("#studio/tasks");
      expect(
        screen.getByRole("heading", { name: "任务列表" }),
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("region", { name: "模拟已有功能工作区" }),
      ).toBeNull();
      const selectedTask = within(
        screen.getByRole("row", { name: /新选择成片/ }),
      );
      fireEvent.click(selectedTask.getByRole("button", { name: "查看结果" }));
      expect(window.location.hash).toBe(
        "#studio/task-detail/generation_batch/publish-batch-new?returnTo=tasks",
      );
      const handoff = screen.getByRole("button", { name: "去发布管理" });
      expect(handoff).toBeEnabled();
      fireEvent.click(handoff);

      expect(window.location.hash).toBe("#studio/publishing");
      expect(currentExtractionContext().state.selectedAssetId).toBe(
        "publish-new-result",
      );
      expect(
        screen.getByAltText("新选择成片.mp4 视频预览"),
      ).toBeInTheDocument();
      expect(screen.queryByAltText("原发布成片.mp4 视频预览")).toBeNull();
      expect(screen.getByLabelText("发布标题")).toHaveValue("新选择成片.mp4");
    },
  );

  it("普通导航清除旧详情返回位置且每个详情入口写入当前来源", () => {
    const reviewData = { ...createReviewData() };
    reviewData.tasks = [
      {
        ...reviewData.tasks[0],
        id: "batch-review-1",
        title: "工作台成片",
        backendKind: "generation_batch",
        backendId: "batch-review-1",
        batchId: "batch-review-1",
        status: "completed",
      },
      {
        ...reviewData.tasks[0],
        id: "batch-review-2",
        backendKind: "generation_batch",
        backendId: "batch-review-2",
        batchId: "batch-review-2",
        status: "completed",
      },
    ];
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        reviewData={reviewData}
        initialState={createReviewState("workbench")}
      />,
    );

    fireEvent.click(
      screen.getByRole("button", { name: "查看成片：工作台成片" }),
    );
    expect(window.location.hash).toBe(
      "#studio/task-detail/generation_batch/batch-review-1?returnTo=workbench",
    );
    fireEvent.click(
      within(screen.getByRole("navigation", { name: "主要导航" })).getByRole(
        "button",
        { name: /任务列表/ },
      ),
    );
    expect(window.location.hash).toBe("#studio/tasks");
    fireEvent.click(screen.getAllByRole("button", { name: "查看结果" })[1]);
    expect(window.location.hash).toBe(
      "#studio/task-detail/generation_batch/batch-review-2?returnTo=tasks",
    );
  });
  it("changing IP invalidates the previous person's voice and avatar", () => {
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        reviewData={createReviewData()}
        initialState={createReviewState("oral")}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "更换 IP" }));
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: /李总/ }),
    );
    expect(screen.queryByText("张工本人音色 V1")).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "确认终稿" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "生成口播视频" })).toBeDisabled();
  });
  it("cancelling a picker leaves the original draft intact", () => {
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        reviewData={createReviewData()}
        initialState={createReviewState("oral")}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "更换 IP" }));
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: "关闭" }),
    );
    expect(screen.getByText("张工本人音色 V1")).toBeInTheDocument();
  });

  it("loads real data without falling back to review examples", async () => {
    live.loadStudioData.mockResolvedValue({
      people: [],
      assets: [],
      videos: [],
      tasks: [],
      projects: [],
      errors: ["人物库暂不可用"],
      loading: false,
      stats: null,
    });
    render(<StudioWorkspace currentUser={reviewUser} />);
    await waitFor(() => expect(live.loadStudioData).toHaveBeenCalled());
    expect(screen.getByText(/人物库暂不可用/)).toBeInTheDocument();
    expect(screen.queryByText("张工")).not.toBeInTheDocument();
    expect(screen.queryByText(/示例审核/)).not.toBeInTheDocument();
  });

  it.each(["生成测试项目", "查看测试项目"])(
    "%s 导入后进入同一个复刻页并展开项目流程",
    async (entry) => {
      const imported = createReviewState("workbench").draft;
      imported.projectId = livePanel.project.id;
      live.loadStudioData.mockResolvedValue({
        ...createReviewData(),
        projects: [livePanel.project],
        loading: false,
      });
      live.loadProjectDraft.mockResolvedValue({ draft: imported, errors: [] });
      render(<StudioWorkspace currentUser={reviewUser} />);

      fireEvent.click(screen.getByRole("button", { name: "开始复刻" }));
      fireEvent.click(screen.getByRole("button", { name: entry }));

      // 拆解控制头部右侧显示当前项目名（复刻页曾整个丢掉项目名）。
      expect(await screen.findByText("拆解控制")).toBeInTheDocument();
      expect(screen.getByText("张工预算项目")).toBeInTheDocument();
      expect(screen.queryByText("先导入参考视频")).not.toBeInTheDocument();
      expect(
        screen.queryByLabelText("模拟已有功能工作区"),
      ).not.toBeInTheDocument();
      expect(window.location.hash).toBe("#studio/replica");
    },
  );

  it("项目导入失败时留在列表、保留草稿并可重试", async () => {
    const initialState = createState("workbench");
    initialState.draft.script.text = "不要覆盖的草稿";
    live.loadStudioData.mockResolvedValue({
      ...createReviewData(),
      projects: [livePanel.project],
      loading: false,
    });
    const importedAfterRetry = createReviewState("replica").draft;
    importedAfterRetry.projectId = livePanel.project.id;
    live.loadProjectDraft
      .mockRejectedValueOnce(new Error("暂时失败"))
      .mockResolvedValueOnce({
        draft: importedAfterRetry,
        errors: [],
      });
    render(
      <StudioWorkspace currentUser={reviewUser} initialState={initialState} />,
    );

    fireEvent.click(screen.getByRole("button", { name: "开始复刻" }));
    fireEvent.click(screen.getByRole("button", { name: "生成测试项目" }));

    expect(await screen.findByText("暂时失败")).toBeInTheDocument();
    expect(screen.getByLabelText("模拟已有功能工作区")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "返回新工作台" }));
    fireEvent.click(screen.getByRole("button", { name: "文案工坊" }));
    expect(screen.getByDisplayValue("不要覆盖的草稿")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "工作台" }));
    fireEvent.click(screen.getByRole("button", { name: "开始复刻" }));
    fireEvent.click(screen.getByRole("button", { name: "生成测试项目" }));
    await waitFor(() => expect(live.loadProjectDraft).toHaveBeenCalledTimes(2));
    // 重试成功后同样以「拆解控制」作为复刻页已按项目展开的标记。
    expect(await screen.findByText("拆解控制")).toBeInTheDocument();
  });

  it("关闭项目列表后忽略迟到的导入结果且不覆盖草稿", async () => {
    const imported = createReviewState("workbench").draft;
    imported.projectId = livePanel.project.id;
    imported.script.text = "迟到结果";
    let resolveImport:
      | ((value: { draft: typeof imported; errors: string[] }) => void)
      | undefined;
    live.loadStudioData.mockResolvedValue({
      ...createReviewData(),
      loading: false,
    });
    live.loadProjectDraft.mockReturnValue(
      new Promise((resolve) => {
        resolveImport = resolve;
      }),
    );
    const initialState = createState("workbench");
    initialState.draft.script.text = "当前草稿";
    render(
      <StudioWorkspace currentUser={reviewUser} initialState={initialState} />,
    );

    fireEvent.click(screen.getByRole("button", { name: "开始复刻" }));
    fireEvent.click(screen.getByRole("button", { name: "生成测试项目" }));
    await waitFor(() => expect(live.loadProjectDraft).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole("button", { name: "返回新工作台" }));
    await act(async () => {
      resolveImport?.({ draft: imported, errors: [] });
    });

    expect(
      screen.queryByText("来源视频 · 张工预算项目"),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "文案工坊" }));
    expect(screen.getByDisplayValue("当前草稿")).toBeInTheDocument();
  });

  it("工作台用已加载的进行中任务显示进度条，点击后进入任务列表", async () => {
    const { tasks, ...fixture } = createReviewData();
    live.loadStudioData.mockResolvedValue({
      ...fixture,
      taskFacts: taskFactsFixture(tasks),
    });
    render(<StudioWorkspace currentUser={reviewUser} />);

    const works = screen.getByRole("region", { name: "我的成片" });
    const progress = await within(works).findByRole("button", {
      name: /生成中 1 · 排队 1/,
    });
    expect(progress).toHaveTextContent("张工 · 建房预算");
    expect(progress).toHaveTextContent("三层新中式乡墅");
    fireEvent.click(progress);
    expect(window.location.hash).toBe("#studio/tasks");
  });

  it("polls generation task progress silently while the workspace is open", async () => {
    vi.useFakeTimers();
    const runningTask = {
      id: "batch-9",
      batchId: "batch-9",
      title: "乡墅批次一",
      type: "视频生成" as const,
      status: "running" as const,
      progress: 45,
      submitted: "2026-09-06T09:00:00Z",
    };
    live.loadStudioData.mockResolvedValue({
      people: [],
      assets: [],
      videos: [],
      projects: [],
      errors: [],
      loading: false,
      stats: null,
      taskFacts: { batches: [batchFixture(runningTask)] },
    });
    live.reloadTasks.mockResolvedValue({
      taskFacts: {
        batches: [
          batchFixture({ ...runningTask, status: "completed", progress: 100 }),
        ],
      },
    });

    render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createState("tasks")}
      />,
    );
    await vi.waitFor(() =>
      expect(screen.getByText("生成中 45%")).toBeInTheDocument(),
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(20_000);
    });

    expect(live.reloadTasks).toHaveBeenCalledWith(reviewUser);
    // "已完成" appears as both the filter tab and the refreshed row status.
    expect(screen.getAllByText("已完成")).toHaveLength(2);
    expect(screen.queryByText("生成中 45%")).not.toBeInTheDocument();
  });

  it("同一批次 ID 换号后，旧账号迟到的轮询不能覆盖新账号的进度或名称", async () => {
    vi.useRealTimers();
    vi.useFakeTimers();
    const page = (title: string, progress: number) => ({
      taskFacts: {
        batches: [
          batchFixture({
            id: "shared-batch",
            title,
            type: "视频生成",
            status: "running",
            progress,
            submitted: "2026-09-06T09:00:00Z",
          }),
        ],
      },
    });
    let resolvePoll: (result: ReturnType<typeof page>) => void;
    live.reloadTasks.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolvePoll = resolve;
        }),
    );
    const empty = {
      people: [],
      assets: [],
      videos: [],
      projects: [],
      errors: [],
      loading: false,
      stats: null,
    };
    live.loadStudioData
      .mockResolvedValueOnce({ ...empty, ...page("甲的批次", 10) })
      .mockResolvedValueOnce({ ...empty, ...page("乙的批次", 20) });
    try {
      const view = render(
        <StudioWorkspace
          currentUser={reviewUser}
          initialState={createState("tasks")}
        />,
      );
      await act(async () => {});
      expect(screen.getByText("生成中 10%")).toBeInTheDocument();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(20_000);
      });
      expect(live.reloadTasks).toHaveBeenCalledWith(reviewUser);
      view.rerender(
        <StudioWorkspace currentUser={{ ...reviewUser, id: "account-b" }} />,
      );
      await act(async () => {});
      expect(screen.getByText("生成中 20%")).toBeInTheDocument();
      await act(async () => {
        resolvePoll(page("旧回执", 90));
      });
      expect(screen.getByText("生成中 20%")).toBeInTheDocument();
      expect(screen.queryByText("旧回执")).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  describe("C7 云端草稿", () => {
    // 前面的轮询用例开启了 fake timers 且不恢复；本组用例的 waitFor 依赖
    // 真实 setTimeout，先显式切回，防止用例间定时器状态泄漏。
    beforeEach(() => {
      vi.useRealTimers();
      window.localStorage.clear();
    });

    const emptyStudioData = {
      people: [],
      assets: [],
      videos: [],
      projects: [],
      tasks: [],
      errors: [],
      loading: false,
      stats: null,
    };

    function restoredDraft() {
      const draft = createState("copy").draft;
      draft.script.title = "云端恢复的标题";
      draft.script.text = "云端恢复的文案内容";
      draft.script.confirmed = true;
      return draft;
    }

    async function openCopyPage() {
      fireEvent.click(screen.getByRole("button", { name: "文案工坊" }));
      await act(async () => {
        await Promise.resolve();
      });
      const manual = screen.queryByRole("button", { name: "手动写稿" });
      if (manual && !(manual as HTMLButtonElement).disabled)
        fireEvent.click(manual);
      await waitFor(() =>
        expect(screen.getByLabelText("二创文案")).toBeInTheDocument(),
      );
    }

    it.each([true, false])(
      "刷新文案提取页时恢复来源和账单（任务进行中：%s）",
      async (pending) => {
        live.loadStudioData.mockResolvedValue(emptyStudioData);
        const draft = restoredDraft();
        draft.projectId = "copy-project";
        draft.sourceAssetId = "copy-source";
        draft.sourceId = "copy-source";
        draft.copyExtractionSource = {
          title: "截图中的视频",
          viral: {
            platform: "douyin",
            label: "抖音",
            videoId: "copy-video-1",
            studioId: "douyin-copy-video-1",
            returnTo: "viral",
          },
        };
        draft.script.original = pending ? "" : "原文已经保存";
        draft.copyExtractionReceipt = {
          taskId: "paid-copy-task",
          chargedCredits: pending ? undefined : 18,
          pending,
        };
        if (pending) {
          live.loadLatestScriptFromUpload.mockResolvedValue({
            id: "paid-copy-task",
            status: "SUCCEEDED",
            sourceAssetId: "copy-source",
            chargedCredits: 18,
            result: { text: "原文已经保存" },
          });
        }
        live.loadCloudDraft.mockResolvedValue({
          draft,
          updatedAt: freshUpdatedAt(),
          revision: 1,
        });
        window.history.replaceState(
          null,
          "",
          "/#studio/copy?returnTo=viral-detail&copySource=viral%3Adouyin%3Acopy-video-1",
        );
        render(<StudioWorkspace currentUser={reviewUser} />);
        expect(
          await screen.findByText(/抖音 · 截图中的视频/),
        ).toBeInTheDocument();
        expect(
          await screen.findByText("本次转写实扣 18 积分"),
        ).toBeInTheDocument();
        if (pending)
          expect(live.loadLatestScriptFromUpload).toHaveBeenCalledWith(
            "copy-project",
            "copy-source",
            "paid-copy-task",
          );
        expect(screen.getByLabelText("来源原文")).toHaveValue("原文已经保存");
        expect(live.extractScriptFromUpload).not.toHaveBeenCalled();
        fireEvent.click(screen.getByRole("button", { name: "返回原视频" }));
        expect(window.location.hash).toContain(
          "studio/viral-detail?video=douyin-copy-video-1",
        );
        expect(
          new URLSearchParams(window.location.search).get("viralVideoId"),
        ).toBe("copy-video-1");
      },
    );

    it("云草稿读取失败后显示可重试状态；重试只提供恢复提示", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft
        .mockRejectedValueOnce(new Error("temporary offline"))
        .mockResolvedValue({
          draft: restoredDraft(),
          updatedAt: freshUpdatedAt(),
          revision: 1,
        });
      render(<StudioWorkspace currentUser={reviewUser} />);
      fireEvent.click(
        await screen.findByRole("button", { name: "重试读取草稿" }),
      );
      expect(
        await screen.findByRole("button", { name: RESTORE }),
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "重试读取草稿" }),
      ).not.toBeInTheDocument();
      expect(live.persistCloudDraft).not.toHaveBeenCalled();
    });

    it.each(["刷新", "清空"])(
      "我的文案%s后，壳层旧预拉不能覆盖页签列表",
      async (action) => {
        live.loadStudioData.mockResolvedValue(emptyStudioData);
        live.loadCloudDraft.mockResolvedValue(undefined);
        const script = {
          id: "saved-1",
          title: "当前稿",
          original: "",
          text: "当前正文",
          version: 2,
          confirmed: false,
        };
        let finish!: (scripts: unknown[]) => void;
        const latest = action === "刷新" ? [script] : [];
        live.loadSavedScriptList
          .mockReturnValueOnce(
            new Promise((resolve) => {
              finish = resolve;
            }),
          )
          .mockResolvedValueOnce(latest);
        render(<StudioWorkspace currentUser={reviewUser} />);
        await openCopyPage();
        fireEvent.click(screen.getByRole("tab", { name: "我的文案" }));
        await waitFor(() =>
          expect(live.loadSavedScriptList).toHaveBeenCalledTimes(2),
        );
        await waitFor(() =>
          expect(currentExtractionContext().state.savedScripts).toBe(latest),
        );
        await act(async () => finish([{ ...script, title: "旧稿" }]));
        expect(currentExtractionContext().state.savedScripts).toBe(latest);
      },
    );

    it("文案页同页换号后，旧账号迟到的已保存文案不能写入新账号", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      let finish!: (scripts: unknown[]) => void;
      live.loadSavedScriptList.mockResolvedValueOnce([]).mockReturnValueOnce(
        new Promise((resolve) => {
          finish = resolve;
        }),
      );
      const view = render(<StudioWorkspace currentUser={reviewUser} />);
      await openCopyPage();
      fireEvent.click(screen.getByRole("tab", { name: "我的文案" }));
      await waitFor(() =>
        expect(live.loadSavedScriptList).toHaveBeenCalledTimes(2),
      );
      view.rerender(
        <StudioWorkspace currentUser={{ ...reviewUser, id: "new-account" }} />,
      );
      await act(async () =>
        finish([
          {
            id: "saved-private",
            title: "账号A的私有稿",
            original: "",
            text: "账号A的私有正文",
            version: 2,
            confirmed: false,
          },
        ]),
      );
      expect(screen.queryByText("账号A的私有稿")).toBeNull();
    });

    it("点「恢复上次内容」后才回填云端草稿，我的文案列表照常加载", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue({
        draft: restoredDraft(),
        updatedAt: freshUpdatedAt(),
      });
      live.loadSavedScriptList.mockResolvedValue([
        {
          id: "saved-1",
          title: "已保存文案",
          original: "",
          text: "已保存的文本",
          version: 2,
          confirmed: false,
        },
      ]);
      render(<StudioWorkspace currentUser={reviewUser} />);

      fireEvent.click(await screen.findByRole("button", { name: RESTORE }));
      await openCopyPage();
      // 恢复是异步 setState：等值到位，而不是等 textarea 出现。
      await waitFor(() =>
        expect(
          (screen.getByLabelText("二创文案") as HTMLTextAreaElement).value,
        ).toBe("云端恢复的文案内容"),
      );
      expect(screen.getByText("终稿 V1")).toBeInTheDocument();
      fireEvent.click(screen.getByRole("tab", { name: "我的文案" }));
      expect(screen.getByText("已保存文案")).toBeInTheDocument();
      // 未做任何编辑时不触发自动保存。
      expect(live.persistCloudDraft).not.toHaveBeenCalled();
      expect(live.loadDraftMaterials).toHaveBeenCalledWith(
        expect.objectContaining({
          script: expect.objectContaining({ text: "云端恢复的文案内容" }),
        }),
      );
      // 恢复后横幅收起，不再挡着工作区。
      expect(
        screen.queryByRole("button", { name: RESTORE }),
      ).not.toBeInTheDocument();
    });

    describe("LEFTOVER-ON-OPEN 恢复闸门", () => {
      it("有云端草稿时首屏保持空白，只给出恢复提示", async () => {
        live.loadStudioData.mockResolvedValue(emptyStudioData);
        live.loadCloudDraft.mockResolvedValue({
          draft: restoredDraft(),
          updatedAt: freshUpdatedAt(),
        });
        render(<StudioWorkspace currentUser={reviewUser} />);

        await screen.findByRole("button", { name: RESTORE });
        await openCopyPage();
        expect(screen.getByLabelText("二创文案")).toHaveValue("");
        // 没恢复就不该去解析旧草稿引用的素材。
        expect(live.loadDraftMaterials).not.toHaveBeenCalled();
      });

      it("点「放弃」删除云端草稿并清掉本地未保存文本", async () => {
        window.localStorage.setItem(
          `generation.localDraft/script/${encodeURIComponent(reviewUser.id)}/proj-a`,
          JSON.stringify({ text: "上次的口播稿" }),
        );
        live.loadStudioData.mockResolvedValue(emptyStudioData);
        live.loadCloudDraft.mockResolvedValue({
          draft: restoredDraft(),
          updatedAt: freshUpdatedAt(),
        });
        live.discardCloudDraft.mockResolvedValue(1);
        render(<StudioWorkspace currentUser={reviewUser} />);

        fireEvent.click(await screen.findByRole("button", { name: DISCARD }));

        await waitFor(() =>
          expect(live.discardCloudDraft).toHaveBeenCalledTimes(1),
        );
        expect(
          window.localStorage.getItem(
            `generation.localDraft/script/${encodeURIComponent(reviewUser.id)}/proj-a`,
          ),
        ).toBeNull();
        await waitFor(() =>
          expect(
            screen.queryByRole("button", { name: DISCARD }),
          ).not.toBeInTheDocument(),
        );
        await openCopyPage();
        expect(screen.getByLabelText("二创文案")).toHaveValue("");
      });

      it("放弃失败时保留提示并说明未清除，避免静默失败", async () => {
        live.loadStudioData.mockResolvedValue(emptyStudioData);
        live.loadCloudDraft.mockResolvedValue({
          draft: restoredDraft(),
          updatedAt: freshUpdatedAt(),
        });
        live.discardCloudDraft.mockRejectedValue(new Error("boom"));
        render(<StudioWorkspace currentUser={reviewUser} />);

        fireEvent.click(await screen.findByRole("button", { name: DISCARD }));

        await screen.findByText(/未能清除上次内容/);
        expect(
          screen.getByRole("button", { name: DISCARD }),
        ).toBeInTheDocument();
      });

      it("超过 7 天的旧草稿不再打扰，也不擅自删除用户内容", async () => {
        live.loadStudioData.mockResolvedValue(emptyStudioData);
        live.loadCloudDraft.mockResolvedValue({
          draft: restoredDraft(),
          updatedAt: new Date(
            Date.now() - 8 * 24 * 60 * 60 * 1000,
          ).toISOString(),
        });
        render(<StudioWorkspace currentUser={reviewUser} />);

        await openCopyPage();
        expect(
          screen.queryByRole("button", { name: RESTORE }),
        ).not.toBeInTheDocument();
        expect(live.discardCloudDraft).not.toHaveBeenCalled();
      });

      it("审计员可恢复查看但不能放弃（服务端同样拒写）", async () => {
        live.loadStudioData.mockResolvedValue(emptyStudioData);
        live.loadCloudDraft.mockResolvedValue({
          draft: restoredDraft(),
          updatedAt: freshUpdatedAt(),
        });
        render(
          <StudioWorkspace
            currentUser={{ ...reviewUser, role: "auditor" as const }}
          />,
        );

        expect(
          await screen.findByRole("button", { name: RESTORE }),
        ).toBeEnabled();
        expect(screen.getByRole("button", { name: DISCARD })).toBeDisabled();
      });

      it("「空白创作」同时清掉云端草稿，下次打开不再回来", async () => {
        live.loadStudioData.mockResolvedValue(emptyStudioData);
        live.loadCloudDraft.mockResolvedValue(undefined);
        live.discardCloudDraft.mockResolvedValue(1);
        render(<StudioWorkspace currentUser={reviewUser} />);

        // 2026-10-31 信息架构精简：入口从侧边栏弹窗迁到工作台创作条。
        fireEvent.click(await findEnabledButton("空白创作"));

        await waitFor(() =>
          expect(live.discardCloudDraft).toHaveBeenCalledTimes(1),
        );
      });

      it("原地换账号时收掉上一个账号的提示，改读新账号的草稿", async () => {
        live.loadStudioData.mockResolvedValue(emptyStudioData);
        const firstDraft = restoredDraft();
        firstDraft.script.text = "甲的上次内容";
        live.loadCloudDraft.mockResolvedValue({
          draft: firstDraft,
          updatedAt: freshUpdatedAt(),
        });
        const view = render(<StudioWorkspace currentUser={reviewUser} />);
        await screen.findByRole("button", { name: RESTORE });

        live.loadCloudDraft.mockResolvedValue(undefined);
        view.rerender(
          <StudioWorkspace currentUser={{ ...reviewUser, id: "user-2" }} />,
        );

        await waitFor(() =>
          expect(
            screen.queryByRole("button", { name: RESTORE }),
          ).not.toBeInTheDocument(),
        );
        expect(live.loadCloudDraft).toHaveBeenCalledTimes(2);
      });

      it("恢复提醒按账号隔离，换号时旧待恢复草稿不能提前消耗新账号提醒", async () => {
        live.loadStudioData.mockResolvedValue(emptyStudioData);
        live.loadSavedScriptList.mockResolvedValue([]);
        const firstDraft = restoredDraft();
        firstDraft.script.text = "甲账号尚未恢复的内容";
        const secondDraft = restoredDraft();
        secondDraft.script.text = "乙账号尚未恢复的内容";
        let resolveSecond: ((value: unknown) => void) | undefined;
        const secondRestore = new Promise<unknown>((resolve) => {
          resolveSecond = resolve;
        });
        live.loadCloudDraft
          .mockResolvedValue(undefined)
          .mockResolvedValueOnce({
            draft: firstDraft,
            updatedAt: freshUpdatedAt(),
          })
          .mockReturnValueOnce(secondRestore);
        const view = render(
          <StudioWorkspace
            currentUser={{ ...reviewUser, id: "restore-account-a" }}
          />,
        );
        await screen.findByText(/上次还有没做完的创作/);

        // 保留甲的 pending 草稿直接换号；乙的请求稍后才完成，暴露 effect 顺序竞态。
        view.rerender(
          <StudioWorkspace
            currentUser={{ ...reviewUser, id: "restore-account-b" }}
          />,
        );
        expect(
          screen.queryByRole("button", { name: RESTORE }),
        ).not.toBeInTheDocument();
        await act(async () => {
          resolveSecond?.({
            draft: secondDraft,
            updatedAt: freshUpdatedAt(),
          });
        });

        expect(
          await screen.findByText(/上次还有没做完的创作/, undefined, {
            timeout: 1_000,
          }),
        ).toBeVisible();
        fireEvent.click(screen.getByRole("button", { name: RESTORE }));
        await openCopyPage();
        await waitFor(() =>
          expect(screen.getByLabelText("二创文案")).toHaveValue(
            "乙账号尚未恢复的内容",
          ),
        );
      });

      it("恢复提醒自动收起后仍能手动恢复尚未处理的草稿", async () => {
        live.loadStudioData.mockResolvedValue(emptyStudioData);
        live.loadSavedScriptList.mockResolvedValue([]);
        let resolveRestore: ((value: unknown) => void) | undefined;
        live.loadCloudDraft.mockReturnValueOnce(
          new Promise<unknown>((resolve) => {
            resolveRestore = resolve;
          }),
        );
        render(<StudioWorkspace currentUser={reviewUser} />);
        await waitFor(() =>
          expect(live.loadCloudDraft).toHaveBeenCalledTimes(1),
        );

        // 草稿返回前接管定时器，避免让组件的五秒提示依赖真实等待。
        vi.useFakeTimers();
        try {
          await act(async () => {
            resolveRestore?.({
              draft: restoredDraft(),
              updatedAt: freshUpdatedAt(),
            });
          });
          expect(screen.getByText(/上次还有没做完的创作/)).toBeVisible();
          expect(screen.getByRole("button", { name: RESTORE })).toBeEnabled();
          await act(async () => {
            await vi.advanceTimersByTimeAsync(5_001);
          });
          expect(
            screen.queryByText(/上次还有没做完的创作/),
          ).not.toBeInTheDocument();
          fireEvent.click(
            screen.getByRole("button", { name: /恢复.*(上次|草稿)/ }),
          );
        } finally {
          vi.useRealTimers();
        }

        await openCopyPage();
        await waitFor(() =>
          expect(screen.getByLabelText("二创文案")).toHaveValue(
            "云端恢复的文案内容",
          ),
        );
      });

      it("同一账号当天再次进入只保留手动恢复入口", async () => {
        live.loadStudioData.mockResolvedValue(emptyStudioData);
        live.loadSavedScriptList.mockResolvedValue([]);
        live.loadCloudDraft.mockResolvedValue({
          draft: restoredDraft(),
          updatedAt: freshUpdatedAt(),
        });
        const first = render(<StudioWorkspace currentUser={reviewUser} />);
        await screen.findByText(/上次还有没做完的创作/);
        first.unmount();

        render(<StudioWorkspace currentUser={reviewUser} />);
        const restore = await screen.findByRole("button", { name: RESTORE });
        expect(
          screen.queryByText(/上次还有没做完的创作/),
        ).not.toBeInTheDocument();
        expect(live.loadDraftMaterials).not.toHaveBeenCalled();
        fireEvent.click(restore);
        await openCopyPage();
        await waitFor(() =>
          expect(screen.getByLabelText("二创文案")).toHaveValue(
            "云端恢复的文案内容",
          ),
        );
      });

      it.each([
        [false, false],
        [false, true],
        [true, false],
        [true, true],
      ])(
        "旧账号放弃回执不影响当前恢复候选或版本（失败=%s，往返切号=%s）",
        async (discardFails, roundTrip) => {
          live.loadStudioData.mockResolvedValue(emptyStudioData);
          live.loadSavedScriptList.mockResolvedValue([]);
          const accountA = { ...reviewUser, id: "discard-account-a" };
          const accountB = { ...reviewUser, id: "discard-account-b" };
          const secondDraft = restoredDraft();
          secondDraft.script.text = "乙账号待恢复内容";
          const returnedDraft = restoredDraft();
          returnedDraft.script.text = "甲账号重新进入后的内容";
          live.loadCloudDraft
            .mockResolvedValue(undefined)
            .mockResolvedValueOnce({
              draft: restoredDraft(),
              updatedAt: freshUpdatedAt(),
              revision: 10,
            })
            .mockResolvedValueOnce({
              draft: secondDraft,
              updatedAt: freshUpdatedAt(),
              revision: 20,
            });
          if (roundTrip) {
            live.loadCloudDraft.mockResolvedValueOnce({
              draft: returnedDraft,
              updatedAt: freshUpdatedAt(),
              revision: 30,
            });
          }
          let resolveDiscard!: (revision: number) => void;
          let rejectDiscard!: (cause: Error) => void;
          live.discardCloudDraft.mockReturnValueOnce(
            new Promise<number>((resolve, reject) => {
              resolveDiscard = resolve;
              rejectDiscard = reject;
            }),
          );
          const residueA = `generation.localDraft/script/${accountA.id}/project-a`;
          const residueB = `generation.localDraft/script/${accountB.id}/project-b`;
          window.localStorage.setItem(residueA, "甲本地残留");
          window.localStorage.setItem(residueB, "乙本地残留");
          const view = render(<StudioWorkspace currentUser={accountA} />);
          fireEvent.click(await screen.findByRole("button", { name: DISCARD }));
          view.rerender(<StudioWorkspace currentUser={accountB} />);
          await screen.findByRole("button", { name: RESTORE });
          if (roundTrip) {
            view.rerender(<StudioWorkspace currentUser={accountA} />);
            await screen.findByRole("button", { name: RESTORE });
          }
          const controlsAvailable = !(
            screen.getByRole("button", {
              name: /^(放弃|清除中…)$/,
            }) as HTMLButtonElement
          ).disabled;
          await act(async () => {
            if (discardFails) rejectDiscard(new Error("旧账号删除失败"));
            else resolveDiscard(11);
          });

          expect(screen.getByRole("button", { name: RESTORE })).toBeEnabled();
          expect(
            screen.queryByText(/未能清除上次内容/),
          ).not.toBeInTheDocument();
          expect(controlsAvailable).toBe(true);
          expect(window.localStorage.getItem(residueA)).toBe(
            discardFails ? "甲本地残留" : null,
          );
          expect(window.localStorage.getItem(residueB)).toBe("乙本地残留");

          // 尚未恢复当前候选时先保存，避免 acceptPendingRestore 重设 revision 掩盖污染。
          await openCopyPage();
          fireEvent.change(screen.getByLabelText("二创文案"), {
            target: { value: "当前账号新编辑的内容" },
          });
          fireEvent.click(screen.getByRole("button", { name: "保存版本" }));
          await waitFor(() =>
            expect(live.persistCloudDraft).toHaveBeenCalledWith(
              expect.objectContaining({
                script: expect.objectContaining({
                  text: "当前账号新编辑的内容",
                }),
              }),
              roundTrip ? 30 : 20,
            ),
          );
          fireEvent.click(screen.getByRole("button", { name: RESTORE }));
          await waitFor(() =>
            expect(screen.getByLabelText("二创文案")).toHaveValue(
              roundTrip ? returnedDraft.script.text : secondDraft.script.text,
            ),
          );
        },
      );

      it("同账号编辑期间放弃失败仍释放操作并允许重试，不清掉新正文", async () => {
        live.loadStudioData.mockResolvedValue(emptyStudioData);
        live.loadSavedScriptList.mockResolvedValue([]);
        live.loadCloudDraft.mockResolvedValue({
          draft: restoredDraft(),
          updatedAt: freshUpdatedAt(),
          revision: 10,
        });
        let rejectDiscard!: (cause: Error) => void;
        live.discardCloudDraft
          .mockReturnValueOnce(
            new Promise<number>((_resolve, reject) => {
              rejectDiscard = reject;
            }),
          )
          .mockResolvedValueOnce(11);
        render(<StudioWorkspace currentUser={reviewUser} />);
        fireEvent.click(await screen.findByRole("button", { name: DISCARD }));
        await openCopyPage();
        fireEvent.change(screen.getByLabelText("二创文案"), {
          target: { value: "这次新写的正文" },
        });
        await act(async () => rejectDiscard(new Error("同账号删除失败")));
        expect(screen.getByText(/未能清除上次内容/)).toBeInTheDocument();
        expect(screen.getByRole("button", { name: DISCARD })).toBeEnabled();
        expect(screen.getByLabelText("二创文案")).toHaveValue("这次新写的正文");
        fireEvent.click(screen.getByRole("button", { name: DISCARD }));
        await waitFor(() =>
          expect(
            screen.queryByRole("button", { name: DISCARD }),
          ).not.toBeInTheDocument(),
        );
        expect(screen.getByLabelText("二创文案")).toHaveValue("这次新写的正文");
      });
    });

    it("编辑二创文案后防抖自动保存到云端", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      render(<StudioWorkspace currentUser={reviewUser} />);

      // 用真实定时器完成渲染与导航（waitFor 依赖真实 setTimeout）。
      await openCopyPage();
      vi.useFakeTimers();
      try {
        fireEvent.change(screen.getByLabelText("二创文案"), {
          target: { value: "新的二创内容" },
        });
        expect(live.persistCloudDraft).not.toHaveBeenCalled();

        await act(async () => {
          await vi.advanceTimersByTimeAsync(2_000);
        });
        expect(live.persistCloudDraft).toHaveBeenCalledTimes(1);
        const savedDraft = live.persistCloudDraft.mock.calls[0][0] as {
          script: { text: string; confirmed: boolean };
        };
        expect(savedDraft.script.text).toBe("新的二创内容");
        expect(savedDraft.script.confirmed).toBe(false);
      } finally {
        vi.useRealTimers();
      }
    });

    it("自动保存已在途时显式保存排队补写终态草稿", async () => {
      let resolveAutosave: ((record: { revision: number }) => void) | undefined;
      live.persistCloudDraft.mockReturnValueOnce(
        new Promise<{ revision: number }>((resolve) => {
          resolveAutosave = resolve;
        }),
      );
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      render(<StudioWorkspace currentUser={reviewUser} />);
      await openCopyPage();
      vi.useFakeTimers();
      try {
        fireEvent.change(screen.getByLabelText("二创文案"), {
          target: { value: "自动保存与显式保存共用正文" },
        });
        await act(async () => {
          await vi.advanceTimersByTimeAsync(2_000);
        });
        expect(live.persistCloudDraft).toHaveBeenCalledTimes(1);

        fireEvent.click(screen.getByRole("button", { name: "保存版本" }));
        await act(async () => Promise.resolve());
        expect(live.persistSavedScript).toHaveBeenCalledTimes(1);
        expect(live.persistCloudDraft).toHaveBeenCalledTimes(1);
        await act(async () => resolveAutosave?.({ revision: 1 }));
        expect(live.persistCloudDraft).toHaveBeenCalledTimes(2);
        expect(screen.getAllByText(/已保存到我的文案/)).toHaveLength(1);
      } finally {
        vi.useRealTimers();
      }
    });

    it("自动保存进行中连续两次显式保存仍发送最新终态草稿", async () => {
      let resolveAutosave: ((record: { revision: number }) => void) | undefined;
      let resolveFinalDraft:
        | ((record: { revision: number }) => void)
        | undefined;
      live.persistCloudDraft
        .mockReturnValueOnce(
          new Promise<{ revision: number }>((resolve) => {
            resolveAutosave = resolve;
          }),
        )
        .mockReturnValueOnce(
          new Promise<{ revision: number }>((resolve) => {
            resolveFinalDraft = resolve;
          }),
        );
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      const state = createState("copy");
      state.draft.projectId = "project-double-save";
      state.draft.sourceId = "source-double-save";
      state.draft.sourceAssetId = "asset-double-save";
      state.draft.ipId = "identity-double-save";
      render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);
      await openCopyPage();

      fireEvent.change(screen.getByLabelText("二创文案"), {
        target: { value: "连续保存的终态正文" },
      });
      await waitFor(
        () => expect(live.persistCloudDraft).toHaveBeenCalledTimes(1),
        { timeout: 3_000 },
      );
      const autosaveDraft = live.persistCloudDraft.mock.calls[0]?.[0] as
        | ReturnType<typeof restoredDraft>
        | undefined;

      fireEvent.click(screen.getByRole("button", { name: "保存版本" }));
      fireEvent.click(screen.getByRole("button", { name: "保存版本" }));
      await waitFor(() =>
        expect(live.persistSavedScript).toHaveBeenCalledTimes(2),
      );
      expect(live.persistCloudDraft).toHaveBeenCalledTimes(1);

      await act(async () => resolveAutosave?.({ revision: 1 }));
      await waitFor(() =>
        expect(live.persistCloudDraft).toHaveBeenCalledTimes(2),
      );
      expect(live.persistCloudDraft.mock.calls[1]?.[0]).toMatchObject({
        projectId: "project-double-save",
        sourceId: "source-double-save",
        sourceAssetId: "asset-double-save",
        quoteRevision: autosaveDraft?.quoteRevision,
        scriptEdited: false,
        script: {
          ipId: "identity-double-save",
          sourceProjectId: "project-double-save",
          sourceKind: "project",
        },
      });

      await act(async () => resolveFinalDraft?.({ revision: 1 }));
      expect(await screen.findAllByText(/换设备登录也能找回/)).toHaveLength(1);
    });

    it("同范围自动保存已成功时显式保存补写终态草稿", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      render(<StudioWorkspace currentUser={reviewUser} />);
      await openCopyPage();
      vi.useFakeTimers();
      try {
        fireEvent.change(screen.getByLabelText("二创文案"), {
          target: { value: "已经自动保存的正文" },
        });
        await act(async () => {
          await vi.advanceTimersByTimeAsync(2_000);
        });
        expect(live.persistCloudDraft).toHaveBeenCalledTimes(1);

        fireEvent.click(screen.getByRole("button", { name: "保存版本" }));
        await act(async () => Promise.resolve());
        expect(live.persistSavedScript).toHaveBeenCalledTimes(1);
        expect(live.persistCloudDraft).toHaveBeenCalledTimes(2);
        expect(screen.getAllByText(/已保存到我的文案/)).toHaveLength(1);
      } finally {
        vi.useRealTimers();
      }
    });

    it("自动保存后显式保存补齐终态来源且重挂载无需再次保存", async () => {
      let storedDraft: ReturnType<typeof restoredDraft> | undefined;
      live.persistCloudDraft.mockImplementation(async (draft) => {
        storedDraft = structuredClone(
          draft as ReturnType<typeof restoredDraft>,
        );
        return { revision: 1 };
      });
      live.loadCloudDraft.mockImplementation(async () =>
        storedDraft
          ? {
              draft: structuredClone(storedDraft),
              updatedAt: freshUpdatedAt(),
            }
          : undefined,
      );
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      const state = createState("copy");
      state.draft.projectId = "project-source";
      state.draft.sourceId = "source-video";
      state.draft.sourceAssetId = "source-asset";
      state.draft.ipId = "identity-source";
      const view = render(
        <StudioWorkspace currentUser={reviewUser} initialState={state} />,
      );
      await openCopyPage();
      vi.useFakeTimers();
      try {
        fireEvent.change(screen.getByLabelText("二创文案"), {
          target: { value: "需要补齐来源的正文" },
        });
        await act(async () => {
          await vi.advanceTimersByTimeAsync(2_000);
        });
        fireEvent.click(screen.getByRole("button", { name: "保存版本" }));
        await act(async () => Promise.resolve());

        expect(live.persistCloudDraft).toHaveBeenCalledTimes(2);
        expect(storedDraft).toMatchObject({
          projectId: "project-source",
          sourceId: "source-video",
          sourceAssetId: "source-asset",
          scriptEdited: false,
          script: {
            ipId: "identity-source",
            sourceProjectId: "project-source",
            sourceKind: "project",
          },
        });

        vi.useRealTimers();
        view.unmount();
        render(<StudioWorkspace currentUser={reviewUser} />);
        await acceptRestorePrompt();
        await openCopyPage();
        await waitFor(() =>
          expect(
            (screen.getByLabelText("二创文案") as HTMLTextAreaElement).value,
          ).toBe("需要补齐来源的正文"),
        );
        expect(live.loadDraftMaterials).toHaveBeenLastCalledWith(
          expect.objectContaining({
            projectId: "project-source",
            sourceId: "source-video",
            sourceAssetId: "source-asset",
            scriptEdited: false,
          }),
        );
        expect(live.persistCloudDraft).toHaveBeenCalledTimes(2);
      } finally {
        vi.useRealTimers();
      }
    });

    it("账号切换期间串行写入并只保留尚未开始的最新草稿", async () => {
      let resolveFirst: ((record: { revision: number }) => void) | undefined;
      let resolveSecond: ((record: { revision: number }) => void) | undefined;
      live.persistCloudDraft
        .mockReturnValueOnce(
          new Promise<{ revision: number }>((resolve) => {
            resolveFirst = resolve;
          }),
        )
        .mockReturnValueOnce(
          new Promise<{ revision: number }>((resolve) => {
            resolveSecond = resolve;
          }),
        );
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      const accountA = { ...reviewUser, id: "account-a" };
      const accountB = { ...reviewUser, id: "account-b" };
      const view = render(<StudioWorkspace currentUser={accountA} />);
      await openCopyPage();
      vi.useFakeTimers();
      try {
        fireEvent.change(screen.getByLabelText("二创文案"), {
          target: { value: "账号A第一版" },
        });
        await act(async () => {
          await vi.advanceTimersByTimeAsync(2_000);
        });
        expect(live.persistCloudDraft).toHaveBeenCalledTimes(1);

        view.rerender(<StudioWorkspace currentUser={accountB} />);
        fireEvent.change(screen.getByLabelText("二创文案"), {
          target: { value: "账号B待写版本" },
        });
        await act(async () => {
          await vi.advanceTimersByTimeAsync(2_000);
        });
        expect(live.persistCloudDraft).toHaveBeenCalledTimes(1);

        view.rerender(<StudioWorkspace currentUser={accountA} />);
        fireEvent.change(screen.getByLabelText("二创文案"), {
          target: { value: "账号A最终版本" },
        });
        await act(async () => {
          await vi.advanceTimersByTimeAsync(2_000);
          resolveFirst?.({ revision: 1 });
          await Promise.resolve();
        });
        expect(live.persistCloudDraft).toHaveBeenCalledTimes(2);
        expect(live.persistCloudDraft.mock.calls[1]?.[0]).toMatchObject({
          script: { text: "账号A最终版本" },
        });
        expect(
          live.persistCloudDraft.mock.calls.some(
            ([draft]) =>
              (draft as ReturnType<typeof restoredDraft>).script.text ===
              "账号B待写版本",
          ),
        ).toBe(false);
        await act(async () => resolveSecond?.({ revision: 1 }));
      } finally {
        vi.useRealTimers();
      }
    });

    it("旧账号写入失败后仍发送当前账号排队的草稿", async () => {
      let rejectA: ((cause: Error) => void) | undefined;
      live.persistCloudDraft
        .mockReturnValueOnce(
          new Promise<{ revision: number }>((_resolve, reject) => {
            rejectA = reject;
          }),
        )
        .mockResolvedValueOnce({ revision: 1 });
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      const accountA = { ...reviewUser, id: "failed-account-a" };
      const accountB = { ...reviewUser, id: "current-account-b" };
      const view = render(<StudioWorkspace currentUser={accountA} />);
      await openCopyPage();
      vi.useFakeTimers();
      try {
        fireEvent.change(screen.getByLabelText("二创文案"), {
          target: { value: "账号A失败版本" },
        });
        await act(async () => {
          await vi.advanceTimersByTimeAsync(2_000);
        });
        view.rerender(<StudioWorkspace currentUser={accountB} />);
        fireEvent.change(screen.getByLabelText("二创文案"), {
          target: { value: "账号B当前版本" },
        });
        await act(async () => {
          await vi.advanceTimersByTimeAsync(2_000);
          rejectA?.(new Error("account A offline"));
          await Promise.resolve();
        });

        expect(live.persistCloudDraft).toHaveBeenCalledTimes(2);
        expect(live.persistCloudDraft.mock.calls[1]?.[0]).toMatchObject({
          script: { text: "账号B当前版本" },
        });
      } finally {
        vi.useRealTimers();
      }
    });

    it("旧自动保存失败后仍发送排队的确认终稿", async () => {
      let rejectAutosave: ((cause: Error) => void) | undefined;
      live.persistCloudDraft
        .mockReturnValueOnce(
          new Promise<{ revision: number }>((_resolve, reject) => {
            rejectAutosave = reject;
          }),
        )
        .mockResolvedValueOnce({ revision: 1 });
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      render(<StudioWorkspace currentUser={reviewUser} />);
      await openCopyPage();
      vi.useFakeTimers();
      try {
        fireEvent.change(screen.getByLabelText("二创文案"), {
          target: { value: "等待确认的终稿" },
        });
        await act(async () => {
          await vi.advanceTimersByTimeAsync(2_000);
        });
        fireEvent.click(screen.getByRole("button", { name: "确认终稿" }));
        await act(async () => {
          rejectAutosave?.(new Error("autosave offline"));
          await Promise.resolve();
        });

        expect(live.persistCloudDraft).toHaveBeenCalledTimes(2);
        expect(live.persistCloudDraft.mock.calls[1]?.[0]).toMatchObject({
          script: { text: "等待确认的终稿", confirmed: true },
        });
      } finally {
        vi.useRealTimers();
      }
    });

    it("复用的自动保存失败时提示草稿待同步并允许显式重试", async () => {
      let rejectAutosave: ((cause: Error) => void) | undefined;
      live.persistCloudDraft
        .mockReturnValueOnce(
          new Promise<{ revision: number }>((_resolve, reject) => {
            rejectAutosave = reject;
          }),
        )
        .mockRejectedValueOnce(new Error("final draft offline"))
        .mockResolvedValueOnce({ revision: 1 });
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      const state = createState("copy");
      state.draft.projectId = "project-retry";
      state.draft.sourceId = "source-retry";
      state.draft.sourceAssetId = "asset-retry";
      state.draft.ipId = "identity-retry";
      render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);
      await openCopyPage();
      vi.useFakeTimers();
      try {
        fireEvent.change(screen.getByLabelText("二创文案"), {
          target: { value: "首次同步失败后重试" },
        });
        await act(async () => {
          await vi.advanceTimersByTimeAsync(2_000);
        });
        fireEvent.click(screen.getByRole("button", { name: "保存版本" }));
        await act(async () => rejectAutosave?.(new Error("offline")));

        expect(live.persistCloudDraft).toHaveBeenCalledTimes(2);
        expect(
          screen.getByText(/版本已保存，但云端草稿同步失败/),
        ).toBeInTheDocument();
        expect(
          screen.queryByText(/换设备登录也能找回/),
        ).not.toBeInTheDocument();
        expect(
          screen.getByRole("button", { name: "生成二创文案" }),
        ).toBeDisabled();

        fireEvent.click(screen.getByRole("button", { name: "保存版本" }));
        await act(async () => {
          await vi.advanceTimersByTimeAsync(0);
        });
        expect(live.persistCloudDraft).toHaveBeenCalledTimes(3);
        expect(live.persistCloudDraft.mock.calls[2]?.[0]).toMatchObject({
          projectId: "project-retry",
          sourceId: "source-retry",
          sourceAssetId: "asset-retry",
          scriptEdited: false,
          script: {
            ipId: "identity-retry",
            sourceProjectId: "project-retry",
            sourceKind: "project",
          },
        });
        expect(screen.getAllByText(/换设备登录也能找回/)).toHaveLength(1);
      } finally {
        vi.useRealTimers();
      }
    });

    it("自动保存定时器等待期间账号A到B再回A时不使用迟到认证写入", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      const accountA = { ...reviewUser, id: "account-a" };
      const accountB = { ...reviewUser, id: "account-b" };
      const view = render(<StudioWorkspace currentUser={accountA} />);
      await openCopyPage();
      vi.useFakeTimers();
      try {
        fireEvent.change(screen.getByLabelText("二创文案"), {
          target: { value: "账号A的待保存内容" },
        });
        view.rerender(<StudioWorkspace currentUser={accountB} />);
        view.rerender(<StudioWorkspace currentUser={accountA} />);

        await act(async () => {
          await vi.advanceTimersByTimeAsync(2_000);
        });
        expect(live.persistCloudDraft).not.toHaveBeenCalled();
      } finally {
        vi.useRealTimers();
      }
    });

    it("切换为审计员会取消已排程自动保存且旧回调仍二次拒绝", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      const auditor = {
        id: reviewUser.id,
        username: reviewUser.username,
        display_name: "审计员",
        role: "auditor" as const,
      };
      const view = render(<StudioWorkspace currentUser={reviewUser} />);

      await openCopyPage();
      const timeoutSpy = vi.spyOn(window, "setTimeout");
      const clearTimeoutSpy = vi.spyOn(window, "clearTimeout");
      try {
        fireEvent.change(screen.getByLabelText("二创文案"), {
          target: { value: "切换角色前的待保存内容" },
        });
        const scheduledSave = timeoutSpy.mock.calls.find(
          ([, delay]) => delay === 2_000,
        )?.[0] as (() => void) | undefined;
        expect(scheduledSave).toBeTypeOf("function");

        view.rerender(<StudioWorkspace currentUser={auditor} />);
        expect(clearTimeoutSpy).toHaveBeenCalled();
        scheduledSave?.();
        await Promise.resolve();

        expect(live.persistCloudDraft).not.toHaveBeenCalled();
      } finally {
        timeoutSpy.mockRestore();
        clearTimeoutSpy.mockRestore();
      }
    });

    it("保存版本写入云端我的文案", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      const state = createState("copy");
      state.draft.projectId = "project-1";
      state.draft.sourceId = "asset-1";
      state.draft.ipId = "identity-1";
      state.draft.script.text = "要保存的文案";
      state.draft.scriptEdited = true;
      render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);

      await openCopyPage();
      fireEvent.click(screen.getByRole("button", { name: "保存版本" }));
      await waitFor(() => expect(live.persistSavedScript).toHaveBeenCalled());
      const [script] = live.persistSavedScript.mock.calls[0] as unknown as [
        { text: string },
      ];
      expect(script.text).toBe("要保存的文案");
      expect(live.persistSavedScript).toHaveBeenCalledWith(
        expect.objectContaining({
          ipId: "identity-1",
          sourceProjectId: "project-1",
        }),
        "project-1",
        "identity-1",
      );
      expect(await screen.findByText(/已保存到我的文案/)).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "生成二创文案" }),
      ).toBeEnabled();
      expect(live.persistCloudDraft).toHaveBeenCalledWith(
        expect.objectContaining({
          projectId: "project-1",
          ipId: "identity-1",
          scriptEdited: false,
        }),
        undefined,
      );
    });

    it("StrictMode下慢云写成功后仅写一次草稿并通知一次", async () => {
      let resolveCloud: ((record: { revision: number }) => void) | undefined;
      live.persistCloudDraft.mockReturnValueOnce(
        new Promise<{ revision: number }>((resolve) => {
          resolveCloud = resolve;
        }),
      );
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      const state = createState("copy");
      state.draft.projectId = "project-1";
      state.draft.sourceId = "asset-1";
      state.draft.ipId = "identity-1";
      state.draft.script.text = "只保存一次的文案";
      state.draft.scriptEdited = true;
      render(
        <StrictMode>
          <StudioWorkspace currentUser={reviewUser} initialState={state} />
        </StrictMode>,
      );

      await openCopyPage();
      vi.useFakeTimers();
      try {
        fireEvent.click(screen.getByRole("button", { name: "保存版本" }));
        await act(async () => Promise.resolve());
        expect(live.persistCloudDraft).toHaveBeenCalledTimes(1);
        await act(async () => {
          await vi.advanceTimersByTimeAsync(2_000);
          resolveCloud?.({ revision: 1 });
          await Promise.resolve();
          await vi.advanceTimersByTimeAsync(2_000);
        });
        expect(live.persistCloudDraft).toHaveBeenCalledTimes(1);
        expect(screen.getAllByText(/已保存到我的文案/)).toHaveLength(1);
      } finally {
        vi.useRealTimers();
      }
    });

    it("显式草稿云写等待期间卸载后保持静默且不追加写入", async () => {
      let resolveCloud: ((record: { revision: number }) => void) | undefined;
      live.persistCloudDraft.mockReturnValueOnce(
        new Promise<{ revision: number }>((resolve) => {
          resolveCloud = resolve;
        }),
      );
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      const state = createState("copy");
      state.draft.projectId = "project-1";
      state.draft.sourceId = "asset-1";
      state.draft.script.text = "卸载前的显式保存";
      state.draft.scriptEdited = true;
      const view = render(
        <StudioWorkspace currentUser={reviewUser} initialState={state} />,
      );
      await openCopyPage();
      fireEvent.click(screen.getByRole("button", { name: "保存版本" }));
      await waitFor(() =>
        expect(live.persistCloudDraft).toHaveBeenCalledTimes(1),
      );
      view.unmount();
      await act(async () => resolveCloud?.({ revision: 1 }));
      expect(live.persistCloudDraft).toHaveBeenCalledTimes(1);
    });

    it.each(["video", "reference"] as const)(
      "%s 视频草稿直接保存云端而不创建空文案",
      async (page) => {
        live.loadStudioData.mockResolvedValue({
          ...emptyStudioData,
          materials: [],
        });
        live.loadCloudDraft.mockResolvedValue(undefined);
        const state = createState(page);
        state.draft.prompt = "按参考人物生成工地讲解视频";
        state.draft.script.text = "";
        render(
          <StudioWorkspace currentUser={reviewUser} initialState={state} />,
        );
        await screen.findByRole("button", { name: "保存草稿" });
        fireEvent.click(screen.getByRole("button", { name: "保存草稿" }));
        expect(
          await screen.findByText(
            "视频草稿已保存到云端，可继续编辑或换设备恢复。",
          ),
        ).toBeInTheDocument();
        expect(live.persistSavedScript).not.toHaveBeenCalled();
        expect(live.persistCloudDraft.mock.calls[0]?.[0]).toEqual(
          expect.objectContaining({ prompt: state.draft.prompt }),
        );
      },
    );

    it("版本保存失败时仍保持未保存门禁", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      live.persistSavedScript.mockRejectedValueOnce(new Error("save failed"));
      const state = createState("copy");
      state.draft.projectId = "project-1";
      state.draft.sourceId = "asset-1";
      state.draft.ipId = "identity-1";
      state.draft.script.text = "仍未保存的文案";
      state.draft.scriptEdited = true;
      render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);

      await openCopyPage();
      fireEvent.click(screen.getByRole("button", { name: "保存版本" }));

      await waitFor(() =>
        expect(screen.getByText(/云端保存失败/)).toBeInTheDocument(),
      );
      expect(
        screen.getByRole("button", { name: "生成二创文案" }),
      ).toBeEnabled();
      expect(screen.queryByText(/先保存当前编辑/)).not.toBeInTheDocument();
    });

    it("保存等待期间账号A到B再回A时不写草稿、不更新列表且保持静默", async () => {
      let resolveSave: (() => void) | undefined;
      live.persistSavedScript.mockReturnValueOnce(
        new Promise<void>((resolve) => {
          resolveSave = resolve;
        }),
      );
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      const state = createState("copy");
      state.draft.projectId = "project-1";
      state.draft.sourceId = "source-1";
      state.draft.sourceAssetId = "source-1";
      state.draft.ipId = "identity-1";
      state.draft.script.text = "账号隔离正文";
      state.draft.scriptEdited = true;
      const accountA = { ...reviewUser, id: "account-a" };
      const accountB = { ...reviewUser, id: "account-b" };
      const view = render(
        <StudioWorkspace currentUser={accountA} initialState={state} />,
      );
      await openCopyPage();
      fireEvent.click(screen.getByRole("button", { name: "保存版本" }));

      view.rerender(
        <StudioWorkspace currentUser={accountB} initialState={state} />,
      );
      view.rerender(
        <StudioWorkspace currentUser={accountA} initialState={state} />,
      );
      await act(async () => resolveSave?.());

      expect(live.persistCloudDraft).not.toHaveBeenCalled();
      expect(screen.queryByText(/已保存到我的文案/)).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("tab", { name: "我的文案" }));
      expect(screen.queryByText("账号隔离正文")).not.toBeInTheDocument();
    });

    it("保存等待期间正文A到B再回A或卸载时不发后续cloud写入", async () => {
      let resolveSave: (() => void) | undefined;
      live.persistSavedScript.mockReturnValueOnce(
        new Promise<void>((resolve) => {
          resolveSave = resolve;
        }),
      );
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      const state = createState("copy");
      state.draft.projectId = "project-1";
      state.draft.sourceId = "source-1";
      state.draft.sourceAssetId = "source-1";
      state.draft.ipId = "identity-1";
      state.draft.script.text = "正文A";
      state.draft.scriptEdited = true;
      const view = render(
        <StudioWorkspace currentUser={reviewUser} initialState={state} />,
      );
      await openCopyPage();
      fireEvent.click(screen.getByRole("button", { name: "保存版本" }));
      fireEvent.change(screen.getByLabelText("二创文案"), {
        target: { value: "正文B" },
      });
      fireEvent.change(screen.getByLabelText("二创文案"), {
        target: { value: "正文A" },
      });
      view.unmount();
      await act(async () => resolveSave?.());

      expect(live.persistCloudDraft).not.toHaveBeenCalled();
    });

    it("保存等待期间完整草稿被替换时即使脚本字段相同也不回填", async () => {
      let resolveSave: (() => void) | undefined;
      live.persistSavedScript.mockReturnValueOnce(
        new Promise<void>((resolve) => {
          resolveSave = resolve;
        }),
      );
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      const state = createState("copy");
      state.draft.projectId = "project-1";
      state.draft.sourceId = "source-1";
      state.draft.ipId = "identity-1";
      state.draft.script.text = "局部字段保持不变";
      state.draft.scriptEdited = true;
      state.draft.prompt = "旧提示词";
      const view = render(
        <StudioWorkspace currentUser={reviewUser} initialState={state} />,
      );
      await openCopyPage();
      fireEvent.click(screen.getByRole("button", { name: "保存版本" }));

      state.draft.prompt = "替换后的另一份完整草稿";
      view.rerender(
        <StudioWorkspace
          currentUser={{ ...reviewUser }}
          initialState={state}
        />,
      );
      await act(async () => resolveSave?.());

      expect(live.persistCloudDraft).not.toHaveBeenCalled();
      expect(screen.queryByText(/已保存到我的文案/)).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("tab", { name: "我的文案" }));
      expect(screen.queryByText("局部字段保持不变")).not.toBeInTheDocument();
    });

    it("审计员可读取文案但保存和确认均不发写请求", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue({
        draft: restoredDraft(),
        updatedAt: freshUpdatedAt(),
      });
      const auditor = {
        id: "auditor-1",
        username: "auditor-1",
        display_name: "审计员",
        role: "auditor" as const,
      };
      render(<StudioWorkspace currentUser={auditor} />);

      fireEvent.click(await screen.findByRole("button", { name: RESTORE }));
      await openCopyPage();
      await waitFor(() =>
        expect(screen.getByLabelText("二创文案")).toHaveValue(
          "云端恢复的文案内容",
        ),
      );
      expect(screen.getByLabelText("二创文案")).toBeDisabled();
      expect(screen.getByRole("button", { name: "保存版本" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "确认终稿" })).toBeDisabled();
      vi.useFakeTimers();
      try {
        await act(async () => {
          await vi.advanceTimersByTimeAsync(2_000);
        });
      } finally {
        vi.useRealTimers();
      }
      expect(live.persistSavedScript).not.toHaveBeenCalled();
      expect(live.persistCloudDraft).not.toHaveBeenCalled();
      expect(live.publishScriptVersion).not.toHaveBeenCalled();
    });

    it("切换为审计员会关闭已打开的人物选择器", async () => {
      live.loadStudioData.mockResolvedValue({
        ...emptyStudioData,
        materials: [],
      });
      live.loadCloudDraft.mockResolvedValue(undefined);
      const auditor = {
        ...reviewUser,
        display_name: "审计员",
        role: "auditor" as const,
      };
      const view = render(<StudioWorkspace currentUser={reviewUser} />);

      await openCopyPage();
      fireEvent.click(screen.getByRole("button", { name: "更换人物" }));
      expect(
        await screen.findByRole("dialog", { name: "选择人物 IP" }),
      ).toBeInTheDocument();

      view.rerender(<StudioWorkspace currentUser={auditor} />);

      await waitFor(() =>
        expect(
          screen.queryByRole("dialog", { name: "选择人物 IP" }),
        ).not.toBeInTheDocument(),
      );
    });

    it("确认终稿立即持久化并带 projectId 时发布到项目脚本版本", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      const state = createState("copy");
      state.draft.projectId = "project-1";
      state.draft.script.text = "终稿内容";
      render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);

      await openCopyPage();
      fireEvent.click(screen.getByRole("button", { name: "确认终稿" }));
      await waitFor(() =>
        expect(live.publishScriptVersion).toHaveBeenCalledWith(
          "project-1",
          "终稿内容",
        ),
      );
      expect(live.persistCloudDraft).toHaveBeenCalled();
      const savedDraft = live.persistCloudDraft.mock.calls[0][0] as unknown as {
        script: { confirmed: boolean };
      };
      expect(savedDraft.script.confirmed).toBe(true);
    });

    it.each(["navigate", "patchState"] as const)(
      "工作台草稿交接 %s 后立即编辑，只更新新稿",
      async (method) => {
        live.loadStudioData.mockResolvedValue(emptyStudioData);
        live.loadCloudDraft.mockResolvedValue(undefined);
        const initial = createState("copy");
        initial.draft.projectId = "project-a";
        initial.draft.script.text = "甲的正文";
        let renders = 0;
        render(
          <Profiler
            id="handoff"
            onRender={() => {
              renders++;
            }}
          >
            <StudioWorkspace currentUser={reviewUser} initialState={initial} />
          </Profiler>,
        );
        await act(async () => {});
        const patches = vi.spyOn(studioState, "patchStudioDraft");
        await measureStudio(
          method,
          async (index) => {
            const context = currentExtractionContext();
            const draft = restoredDraft();
            draft.projectId = "project-b";
            draft.sourceId = "asset-b";
            draft.sourceAssetId = "asset-b";
            const prompt = `编辑${index}`;
            let visible: typeof draft | undefined;
            await act(async () => {
              if (method === "navigate") context.navigate("copy", { draft });
              else context.patchState({ draft });
              visible = context.readDraft?.();
              context.patchDraft({ prompt });
            });
            expect(visible).toBe(draft);
            expect(currentExtractionContext().state.draft).toMatchObject({
              id: draft.id,
              projectId: draft.projectId,
              sourceAssetId: draft.sourceAssetId,
              script: draft.script,
              prompt,
            });
          },
          () => ({
            renders,
            patches: patches.mock.calls.length,
            writes: live.persistCloudDraft.mock.calls.length,
            submissions: live.extractScriptFromUpload.mock.calls.length,
            lookups: live.loadLatestScriptFromUpload.mock.calls.length,
          }),
        );
        expect(live.persistCloudDraft).not.toHaveBeenCalled();
        expect(live.extractScriptFromUpload).not.toHaveBeenCalled();
      },
    );

    it("工作台基准：进入项目再编辑新稿，保留正文和来源", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      let renders = 0;
      render(
        <Profiler
          id="project"
          onRender={() => {
            renders++;
          }}
        >
          <StudioWorkspace
            currentUser={reviewUser}
            initialState={createState("copy")}
          />
        </Profiler>,
      );
      await act(async () => {});
      const patches = vi.spyOn(studioState, "patchStudioDraft");
      try {
        await measureStudio(
          "project",
          async (index) => {
            const draft = restoredDraft();
            draft.projectId = `project-${index}`;
            draft.sourceId = `asset-${index}`;
            draft.sourceAssetId = draft.sourceId;
            const prompt = `编辑${index}`;
            await act(async () =>
              currentExtractionContext().navigate("copy", { draft }),
            );
            await act(async () => {
              currentExtractionContext().patchDraft({ prompt });
            });
            expect(currentExtractionContext().state.draft).toMatchObject({
              projectId: draft.projectId,
              sourceAssetId: draft.sourceAssetId,
              script: draft.script,
              prompt,
            });
          },
          () => ({
            renders,
            patches: patches.mock.calls.length,
            writes: live.persistCloudDraft.mock.calls.length,
            submissions: live.extractScriptFromUpload.mock.calls.length,
            lookups: live.loadLatestScriptFromUpload.mock.calls.length,
          }),
        );
      } finally {
        patches.mockRestore();
      }
    });

    it("工作台草稿交接换号后旧入口不能覆盖当前稿", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      const initial = createState("copy");
      initial.draft.script.text = "甲的正文";
      const view = render(
        <StudioWorkspace currentUser={reviewUser} initialState={initial} />,
      );
      await act(async () => {});
      const previous = currentExtractionContext();
      view.rerender(
        <StudioWorkspace currentUser={{ ...reviewUser, id: "account-b" }} />,
      );
      expect(currentExtractionContext().state.draft.script.text).toBe("");
      view.rerender(<StudioWorkspace currentUser={reviewUser} />);
      await act(async () => {
        currentExtractionContext().patchDraft({ prompt: "新稿" });
        previous.patchDraft({ prompt: "旧稿" }, { persistNow: true });
        previous.navigate("copy", { draft: initial.draft });
        previous.patchState({ draft: initial.draft });
      });
      expect(currentExtractionContext().state.draft.prompt).toBe("新稿");
      expect(live.persistCloudDraft).not.toHaveBeenCalled();
    });

    it("同批切换项目并确认时，保存和发布都使用确认时可见的项目和正文", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      const state = createState("workbench");
      state.draft.projectId = "project-a";
      state.draft.script.text = "原稿";
      render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);
      await openCopyPage();
      const context = currentExtractionContext();
      await act(async () => {
        context.patchDraft({
          projectId: "project-b",
          script: { ...context.state.draft.script, text: "新稿" },
        });
        context.confirmFinalDraft();
      });
      expect(currentExtractionContext().state.draft).toMatchObject({
        projectId: "project-b",
        script: { text: "新稿", confirmed: false },
      });
      expect(live.persistCloudDraft.mock.calls[0]?.[0]).toMatchObject({
        projectId: "project-a",
        script: { text: "原稿", confirmed: true },
      });
      expect(live.publishScriptVersion.mock.calls[0]).toEqual([
        "project-a",
        "原稿",
      ]);
    });

    it("工作台基准：跨页确认终稿，云端和工作区使用同一版草稿", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      const state = createState("workbench");
      state.draft.projectId = "project-1";
      state.draft.script.text = "项目终稿".repeat(1000);
      render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);
      await openCopyPage();
      const patches = vi.spyOn(studioState, "patchStudioDraft");
      try {
        await measureStudio(
          "confirm",
          async () => {
            const before = currentExtractionContext().state.draft;
            await act(async () =>
              currentExtractionContext().confirmFinalDraft(),
            );
            const draft = currentExtractionContext().state.draft;
            expect(draft.quoteRevision).toBe(before.quoteRevision + 1);
            expect(draft.script.confirmed).toBe(true);
            expect(live.persistCloudDraft.mock.lastCall?.[0]).toEqual(draft);
            expect(live.publishScriptVersion.mock.lastCall).toEqual([
              draft.projectId,
              draft.script.text,
            ]);
          },
          () => ({
            patches: patches.mock.calls.length,
            writes: live.persistCloudDraft.mock.calls.length,
            publishes: live.publishScriptVersion.mock.calls.length,
          }),
        );
      } finally {
        patches.mockRestore();
      }
      fireEvent.click(screen.getByRole("button", { name: "工作台" }));
      expect(currentExtractionContext().state.draft.script.confirmed).toBe(
        true,
      );
    });

    it("确认终稿无项目来源时不发布脚本版本", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      const state = createState("copy");
      state.draft.script.text = "无项目终稿";
      render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);

      await openCopyPage();
      fireEvent.click(screen.getByRole("button", { name: "确认终稿" }));
      await waitFor(() => expect(live.persistCloudDraft).toHaveBeenCalled());
      expect(live.publishScriptVersion).not.toHaveBeenCalled();
    });

    // 爆款数据功能已下线（2026-11-16 定价决策）：
    // 「首页爆款提取使用刚导入的项目素材」「工作台导入受理失败」「工作台爆款提取」
    // 三个流程测试随功能下线删除（恢复功能时 revert 本段上方历史可找回）。

    it("阶段三提取：跨页保留进度，单次提交并回填原文", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      let finish!: (result: { text: string }) => void;
      live.extractScriptFromUpload.mockReturnValueOnce(
        new Promise((resolve) => {
          finish = resolve;
        }),
      );
      const state = createState("workbench");
      state.draft.projectId = "project-1";
      state.draft.sourceAssetId = "asset-1";
      let renders = 0;
      render(
        <Profiler
          id="extraction"
          onRender={() => {
            renders++;
          }}
        >
          <StudioWorkspace currentUser={reviewUser} initialState={state} />
        </Profiler>,
      );
      fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
      expect(await screen.findByText("正在提交转写任务…")).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "工作台" }));
      expect(screen.queryByText("正在提交转写任务…")).toBeNull();
      const update = live.extractScriptFromUpload.mock.calls[0][4];
      act(() => update("转写任务排队中…"));
      fireEvent.click(screen.getByRole("button", { name: "文案工坊" }));
      expect(screen.getByText("转写任务排队中…")).toBeInTheDocument();
      await measureStudio(
        "extraction",
        (i) => {
          const detail = i % 2 ? "转写任务排队中…" : "正在转写音频为文案…";
          act(() => update(detail));
          expect(screen.getByText(detail)).toBeInTheDocument();
        },
        () => ({
          renders,
          submissions: live.extractScriptFromUpload.mock.calls.length,
          writes: live.persistCloudDraft.mock.calls.length,
        }),
      );
      await act(async () => finish({ text: "跨页转写原文" }));
      expect(screen.queryByText(/已等待/)).toBeNull();
      expect(screen.getByLabelText("来源原文")).toHaveValue("跨页转写原文");
      expect(live.extractScriptFromUpload).toHaveBeenCalledTimes(1);
      expect(live.persistCloudDraft).toHaveBeenCalledTimes(1);
    });

    it("阶段三提取：换号后旧任务结束不影响新账号进度和回填", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      let completeA!: (value: { text: string }) => void;
      let completeB!: (value: { text: string }) => void;
      live.extractScriptFromUpload
        .mockReturnValueOnce(
          new Promise((resolve) => {
            completeA = resolve;
          }),
        )
        .mockReturnValueOnce(
          new Promise((resolve) => {
            completeB = resolve;
          }),
        );
      const view = render(
        <StudioWorkspace
          currentUser={reviewUser}
          initialState={createState("workbench")}
        />,
      );
      act(() =>
        currentExtractionContext().extractScriptFromUpload("a", "asset-a"),
      );
      expect(await screen.findByText("正在提交转写任务…")).toBeInTheDocument();
      view.rerender(
        <StudioWorkspace currentUser={{ ...reviewUser, id: "account-b" }} />,
      );
      expect(screen.queryByText("正在提交转写任务…")).toBeNull();
      act(() =>
        currentExtractionContext().extractScriptFromUpload("b", "asset-b"),
      );
      expect(live.extractScriptFromUpload).toHaveBeenCalledTimes(2);
      act(() => live.extractScriptFromUpload.mock.calls[0][4]("旧任务转写中"));
      expect(screen.queryByText("旧任务转写中")).toBeNull();
      await act(async () => completeA({ text: "旧账号原文" }));
      expect(screen.getByText("正在提交转写任务…")).toBeInTheDocument();
      expect(
        screen.getByText(/请登录原账号后回到原视频或原项目查看结果/),
      ).toBeInTheDocument();
      act(() =>
        currentExtractionContext().extractScriptFromUpload("b", "asset-b"),
      );
      expect(live.extractScriptFromUpload).toHaveBeenCalledTimes(2);
      expect(live.persistCloudDraft).not.toHaveBeenCalled();
      await act(async () => completeB({ text: "新账号原文" }));
      expect(screen.getByLabelText("来源原文")).toHaveValue("新账号原文");
      expect(live.persistCloudDraft).toHaveBeenCalledTimes(1);
    });

    it("阶段三提取：迟到的恢复查询不能覆盖手动提取的新稿", async () => {
      live.loadCloudDraft.mockResolvedValue(undefined);
      let restore!: (task: unknown) => void;
      live.loadLatestScriptFromUpload.mockReturnValueOnce(
        new Promise((resolve) => {
          restore = resolve;
        }),
      );
      live.extractScriptFromUpload.mockResolvedValueOnce({ text: "当前转写" });
      const state = createState("workbench");
      state.draft.projectId = "project-1";
      state.draft.sourceAssetId = "asset-1";
      render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);
      fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
      expect(await screen.findByLabelText("来源原文")).toHaveValue("当前转写");
      await act(async () =>
        restore({
          id: "older-task",
          sourceAssetId: "asset-1",
          status: "SUCCEEDED",
          result: { text: "旧转写" },
        }),
      );
      expect(screen.getByLabelText("来源原文")).toHaveValue("当前转写");
      expect(live.persistCloudDraft).toHaveBeenCalledTimes(1);
    });

    it("提取文案后往返视频复刻不会被空项目版本覆盖", async () => {
      live.loadStudioData.mockResolvedValue({
        ...emptyStudioData,
        projects: [livePanel.project],
      });
      live.loadCloudDraft.mockResolvedValue(undefined);
      live.extractScriptFromUpload.mockResolvedValue({
        text: "需要保留的未保存转写原文",
      });
      const state = createState("workbench");
      state.draft.projectId = "project-1";
      state.draft.sourceAssetId = "asset-1";
      render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);
      fireEvent.click(screen.getByRole("button", { name: /^提取文案$/ }));
      expect(await screen.findByLabelText("来源原文")).toHaveValue(
        "需要保留的未保存转写原文",
      );
      // 创作入口已合并进「常用工具」模块：视频创作卡片等价于原「开始创作」行按钮。
      fireEvent.click(screen.getByRole("button", { name: /^视频创作$/ }));
      await waitFor(() =>
        expect(api.getLatestScriptVersion).toHaveBeenCalledWith("project-1"),
      );
      await act(async () => {});
      fireEvent.click(screen.getByRole("button", { name: /^文案工坊$/ }));
      expect(await screen.findByLabelText("来源原文")).toHaveValue(
        "需要保留的未保存转写原文",
      );
      expect(screen.queryByText("尚未提取文案")).not.toBeInTheDocument();
      expect(live.extractScriptFromUpload).toHaveBeenCalledTimes(1);
    });

    it("提取文案成功后回填草稿并跳转文案工坊", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      live.extractScriptFromUpload.mockResolvedValue({
        text: "提取出的乡墅口播原文",
      });
      const state = createState("workbench");
      state.draft.projectId = "project-1";
      state.draft.sourceAssetId = "asset-1";
      render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);

      fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
      await waitFor(() =>
        expect(live.extractScriptFromUpload).toHaveBeenCalledWith(
          "project-1",
          "asset-1",
          false,
          expect.any(Function),
          expect.any(Function),
        ),
      );
      await waitFor(() =>
        expect(screen.getByLabelText("来源原文")).toBeInTheDocument(),
      );
      expect(screen.getByText(/文案已提取/)).toBeInTheDocument();
      fireEvent.click(screen.getByRole("tab", { name: "文案改写" }));
      expect(
        (screen.getByLabelText("来源原文") as HTMLTextAreaElement).value,
      ).toBe("提取出的乡墅口播原文");
    });

    it("来源是爆款视频而草稿残留旧项目时不去转写旧项目的视频（FIX-06）", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      const state = createState("workbench");
      state.draft.projectId = "old-project";
      state.draft.sourceAssetId = "old-asset";
      state.draft.sourceId = "douyin-viral-1";
      render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);

      fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
      expect(
        await screen.findByText(/当前文案来源是爆款视频/),
      ).toBeInTheDocument();
      expect(live.extractScriptFromUpload).not.toHaveBeenCalled();
    });

    it("草稿只有来源 ID 没有项目时不把来源 ID 当项目 ID 请求（FIX-06）", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      const state = createState("workbench");
      state.draft.sourceId = "asset-only";
      state.draft.sourceAssetId = "asset-only";
      render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);

      fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
      expect(
        await screen.findByText("请先上传视频来源，再提取文案。"),
      ).toBeInTheDocument();
      expect(live.extractScriptFromUpload).not.toHaveBeenCalled();
    });

    it.each(["success", "failure"])(
      "文案提取 %s 后刷新结算或退款余额",
      async (outcome) => {
        live.loadStudioData.mockResolvedValue(emptyStudioData);
        live.loadCloudDraft.mockResolvedValue(undefined);
        api.customerGetWallet.mockResolvedValue({ available_credits: 351 });
        let finish!: () => void;
        live.extractScriptFromUpload.mockReturnValue(
          new Promise((resolve, reject) => {
            finish = () =>
              outcome === "success"
                ? resolve({ text: "已完成转写" })
                : reject(new Error("转写失败"));
          }),
        );
        const state = createState("workbench");
        state.draft.projectId = "project-1";
        state.draft.sourceAssetId = "asset-1";
        render(
          <StudioWorkspace
            currentUser={{ ...reviewUser, id: "customer-a" }}
            customerWallet={customerAccount(customerStore("session-token"))}
            initialState={state}
          />,
        );
        await waitFor(() => expect(api.customerGetWallet).toHaveBeenCalled());
        fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
        api.customerGetWallet.mockResolvedValue({
          available_credits: outcome === "success" ? 353 : 377,
        });
        await act(async () => finish());
        fireEvent.click(
          screen.getByRole("button", { name: "用户档案，review" }),
        );
        expect(
          await screen.findByText(`${outcome === "success" ? 353 : 377} 积分`),
        ).toBeInTheDocument();
      },
    );

    it("同一账号提取期间切换为审计员会丢弃迟到成功回调", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      let resolveExtraction!: (value: { text: string }) => void;
      live.extractScriptFromUpload.mockReturnValue(
        new Promise((resolve) => {
          resolveExtraction = resolve;
        }),
      );
      const state = createState("workbench");
      state.draft.projectId = "project-1";
      state.draft.sourceAssetId = "asset-1";
      const view = render(
        <StudioWorkspace currentUser={reviewUser} initialState={state} />,
      );

      fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
      await waitFor(() =>
        expect(live.extractScriptFromUpload).toHaveBeenCalledWith(
          "project-1",
          "asset-1",
          false,
          expect.any(Function),
          expect.any(Function),
        ),
      );
      view.rerender(
        <StudioWorkspace
          currentUser={{
            id: reviewUser.id,
            username: reviewUser.username,
            display_name: "审计员",
            role: "auditor",
          }}
          initialState={state}
        />,
      );
      await act(async () => {
        resolveExtraction({ text: "不应写入的迟到转写" });
        await Promise.resolve();
      });

      expect(screen.queryByLabelText("二创文案")).toBeNull();
      expect(live.persistCloudDraft).not.toHaveBeenCalled();
    });

    it("同一账号提取期间切换为审计员会静默丢弃迟到失败", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      let rejectExtraction!: (cause: Error) => void;
      live.extractScriptFromUpload.mockReturnValue(
        new Promise((_resolve, reject) => {
          rejectExtraction = reject;
        }),
      );
      const state = createState("workbench");
      state.draft.projectId = "project-1";
      state.draft.sourceAssetId = "asset-1";
      const view = render(
        <StudioWorkspace currentUser={reviewUser} initialState={state} />,
      );

      fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
      await waitFor(() =>
        expect(live.extractScriptFromUpload).toHaveBeenCalledWith(
          "project-1",
          "asset-1",
          false,
          expect.any(Function),
          expect.any(Function),
        ),
      );
      view.rerender(
        <StudioWorkspace
          currentUser={{
            ...reviewUser,
            display_name: "审计员",
            role: "auditor",
          }}
          initialState={state}
        />,
      );
      await act(async () => {
        rejectExtraction(new Error("不应显示的迟到错误"));
        await Promise.resolve();
      });

      expect(screen.queryByText("不应显示的迟到错误")).toBeNull();
      expect(screen.queryByText(/文案提取失败/)).toBeNull();
      expect(live.persistCloudDraft).not.toHaveBeenCalled();
    });

    it("重新进入工作区时恢复同一来源资产已完成的提取任务", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      live.loadLatestScriptFromUpload.mockResolvedValueOnce({
        id: "asr-restored",
        status: "SUCCEEDED",
        result: { text: "后台已经完成的转写文案" },
        sourceAssetId: "asset-1",
      });
      const state = createState("workbench");
      state.draft.projectId = "project-1";
      state.draft.sourceAssetId = "asset-1";
      render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);

      expect(
        await screen.findByText(/文案提取已完成.*恢复到当前草稿/),
      ).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "文案工坊" }));
      expect(screen.getByLabelText("来源原文")).toHaveValue(
        "后台已经完成的转写文案",
      );
    });

    it("任务直出正文一次交付，恢复链路不重复回填", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      live.awaitScriptFromAudioTask.mockResolvedValue({
        text: "任务直出的正文",
        taskId: "owned",
      });
      live.loadLatestScriptFromUpload.mockResolvedValue({
        id: "owned",
        status: "SUCCEEDED",
        sourceAssetId: "asset-new",
        result: { text: "任务直出的正文" },
      });
      render(
        <StudioWorkspace
          currentUser={reviewUser}
          initialState={createState("workbench")}
        />,
      );
      act(() => {
        currentExtractionContext().patchDraft({
          sourceId: "viral-new",
          projectId: "project-new",
          sourceAssetId: "asset-new",
        });
        // preparedTaskId 通道：任务回执来自服务端导入转写，入口与上传链路同通道。
        currentExtractionContext().extractScriptFromUpload(
          "project-new",
          "asset-new",
          "owned",
        );
      });
      expect(await screen.findByLabelText("来源原文")).toHaveValue(
        "任务直出的正文",
      );
      expect(live.extractScriptFromUpload).not.toHaveBeenCalled();
      // 主链已交付：恢复链路读到同一任务时按交付幂等键跳过，不再重复回填。
      expect(screen.queryByText(/文案提取已完成，已恢复到当前草稿/)).toBeNull();
    });

    it("旧任务晚完成不污染新来源，并提示回原视频取回（FIX-11）", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      let complete!: (value: unknown) => void;
      live.awaitScriptFromAudioTask.mockImplementation(
        () =>
          new Promise((resolve) => {
            complete = resolve;
          }),
      );
      render(
        <StudioWorkspace
          currentUser={reviewUser}
          initialState={createState("workbench")}
        />,
      );
      act(() => {
        currentExtractionContext().patchDraft({
          projectId: "a",
          sourceId: "a-asset",
          sourceAssetId: "a-asset",
        });
        currentExtractionContext().extractScriptFromUpload(
          "a",
          "a-asset",
          "a-task",
        );
      });
      act(() =>
        currentExtractionContext().patchDraft({
          sourceId: "b",
          sourceAssetId: "b",
          projectId: "b",
        }),
      );
      await act(async () => complete({ text: "私有A原文", taskId: "a-task" }));
      expect(currentExtractionContext().state.draft.sourceId).toBe("b");
      expect(currentExtractionContext().state.draft.script.original).not.toBe(
        "私有A原文",
      );
      // 正文随本人任务直出：切走不丢结果，提示用户回原视频重新提取取回。
      expect(
        await screen.findByText(/请回到原视频或原项目查看结果/),
      ).toBeInTheDocument();
    });

    it("转写完成时已切换账号：费已花不能静默，提示回原账号取回（M3）", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      const accountA = { ...reviewUser, id: "extract-account-a" };
      const accountB = { ...reviewUser, id: "switch-account-b" };
      let complete!: (value: unknown) => void;
      live.awaitScriptFromAudioTask.mockImplementation(
        () =>
          new Promise((resolve) => {
            complete = resolve;
          }),
      );
      const view = render(
        <StudioWorkspace
          currentUser={accountA}
          initialState={createState("workbench")}
        />,
      );
      act(() => {
        currentExtractionContext().patchDraft({
          projectId: "a",
          sourceId: "a-asset",
          sourceAssetId: "a-asset",
        });
        currentExtractionContext().extractScriptFromUpload(
          "a",
          "a-asset",
          "a-task",
        );
      });
      // 提交后切到账号 B（登出/切换账号场景）：转写费已产生在账号 A。
      act(() => view.rerender(<StudioWorkspace currentUser={accountB} />));
      await act(async () =>
        complete({ text: "账号A的原文", taskId: "a-task" }),
      );
      // 正文不写入账号 B 的草稿（归属账号 A），且必须给出可执行的取回提示。
      expect(currentExtractionContext().state.draft.script.original).not.toBe(
        "账号A的原文",
      );
      expect(
        await screen.findByText(/请登录原账号后回到原视频或原项目查看结果/),
      ).toBeInTheDocument();
    });

    it("恢复任务正文为空时不回填草稿也不误报交付", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      // 转写结果为空（如视频无有效语音）：不能把空文案当交付写进草稿。
      live.loadLatestScriptFromUpload.mockResolvedValueOnce({
        id: "asr-empty",
        status: "SUCCEEDED",
        result: { text: "" },
        sourceAssetId: "asset-1",
      });
      const state = createState("workbench");
      state.draft.projectId = "project-1";
      state.draft.sourceAssetId = "asset-1";
      render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);

      await waitFor(() =>
        expect(live.loadLatestScriptFromUpload).toHaveBeenCalled(),
      );
      // 空正文不算交付：不出现「已恢复」提示，也不写进草稿。
      expect(screen.queryByText(/文案提取已完成，已恢复到当前草稿/)).toBeNull();
      expect(live.persistCloudDraft).not.toHaveBeenCalled();
    });

    it("恢复任务长时间停在 RUNNING 时停止轮询并放行手动提取", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      live.loadLatestScriptFromUpload.mockResolvedValue({
        id: "asr-stuck",
        status: "RUNNING",
        sourceAssetId: "asset-1",
      });
      const state = createState("workbench");
      state.draft.projectId = "project-1";
      state.draft.sourceAssetId = "asset-1";
      // 挂载前就切假定时器：恢复链路的 2s 重试定时器必须是假定时器，
      // 否则 advanceTimersByTimeAsync 推不动真实队列里的旧定时器。
      vi.useFakeTimers();
      try {
        render(
          <StudioWorkspace currentUser={reviewUser} initialState={state} />,
        );
        await act(async () => {
          await vi.advanceTimersByTimeAsync(0);
        });
        expect(screen.getByText(/已恢复上次文案提取任务/)).toBeInTheDocument();

        // 上限 2s × 150 = 5 分钟：跨过后轮询必须停（不再打接口）、
        // 提取状态必须复位、用户得到明确提示而不是静默锁死。
        await act(async () => {
          await vi.advanceTimersByTimeAsync(2_000 * 150);
        });
        expect(
          screen.getByText(/长时间未完成，已停止自动等待/),
        ).toBeInTheDocument();
        const callsWhenGaveUp =
          live.loadLatestScriptFromUpload.mock.calls.length;
        expect(callsWhenGaveUp).toBe(150);
        await act(async () => {
          await vi.advanceTimersByTimeAsync(10_000);
        });
        expect(live.loadLatestScriptFromUpload.mock.calls.length).toBe(
          callsWhenGaveUp,
        );
      } finally {
        vi.useRealTimers();
      }

      // 提取状态已复位：手动提取恢复可用，不再被静默吞掉。
      fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
      await waitFor(() =>
        expect(live.extractScriptFromUpload).toHaveBeenCalledWith(
          "project-1",
          "asset-1",
          false,
          expect.any(Function),
          expect.any(Function),
        ),
      );
    });

    it("提取进行中再次点击提取文案给出提示而非静默吞掉", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      live.extractScriptFromUpload.mockReturnValue(
        new Promise(() => {
          // 永不落定，模拟提取在途。
        }),
      );
      const state = createState("workbench");
      state.draft.projectId = "project-1";
      state.draft.sourceAssetId = "asset-1";
      render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);

      fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
      await waitFor(() =>
        expect(live.extractScriptFromUpload).toHaveBeenCalled(),
      );
      // 提交后已自动进入文案工坊：回到工作台再次点击，验证占用提示仍然给出。
      fireEvent.click(screen.getByRole("button", { name: "工作台" }));
      fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
      expect(
        screen.getByText(/文案提取任务进行中，请等待当前任务完成/),
      ).toBeInTheDocument();
      expect(live.extractScriptFromUpload).toHaveBeenCalledTimes(1);
    });

    it("提取文案失败时保留工作区并提示服务端错误", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      live.extractScriptFromUpload.mockRejectedValue(
        new Error("语音转写服务返回错误（HTTP 500）"),
      );
      const state = createState("workbench");
      state.draft.projectId = "project-1";
      state.draft.sourceAssetId = "asset-1";
      render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);

      fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
      await waitFor(() =>
        expect(screen.getByText(/语音转写服务返回错误/)).toBeInTheDocument(),
      );
      expect(screen.queryByLabelText("二创文案")).not.toBeInTheDocument();
    });

    it("有项目来源但资产缺失时提取文案提示先上传", async () => {
      live.loadStudioData.mockResolvedValue(emptyStudioData);
      live.loadCloudDraft.mockResolvedValue(undefined);
      const state = createState("workbench");
      state.draft.sourceId = "proj-9";
      state.draft.projectId = "proj-9";
      render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);

      fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
      expect(screen.getByText(/请先上传视频来源/)).toBeInTheDocument();
      expect(live.extractScriptFromUpload).not.toHaveBeenCalled();
    });

    it("审核示例模式不触发任何云端草稿接口", async () => {
      render(
        <StudioWorkspace
          currentUser={reviewUser}
          reviewData={createReviewData()}
          initialState={createReviewState("copy")}
        />,
      );
      await openCopyPage();
      fireEvent.change(screen.getByLabelText("二创文案"), {
        target: { value: "审核模式编辑" },
      });
      await waitFor(() =>
        expect(
          screen.getByLabelText("二创文案") as HTMLTextAreaElement,
        ).toHaveValue("审核模式编辑"),
      );
      expect(live.loadCloudDraft).not.toHaveBeenCalled();
      expect(live.persistCloudDraft).not.toHaveBeenCalled();
      expect(live.loadSavedScriptList).not.toHaveBeenCalled();
    });
  });
});

describe("数字人口播提交", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    // 恢复提醒每天只展示一次（localStorage 记当天日期），逐用例清掉
    // 让每个用例都从「今天未提醒」开始。
    window.localStorage.clear();
    window.history.replaceState(null, "", "/#studio/workbench");
    live.loadStudioData.mockResolvedValue({
      ...createReviewData(),
      loading: false,
    });
    live.loadPersonAssets.mockResolvedValue({ assets: [], errors: [] });
    live.loadCloudDraft.mockResolvedValue(undefined);
    live.loadDraftMaterials.mockResolvedValue({
      assets: [],
      unavailableIds: [],
    });
    live.loadSavedScriptList.mockResolvedValue([]);
    api.createOralTask.mockReset();
    api.createMaterialUploadIntent.mockReset();
    api.uploadMaterial.mockReset();
    api.completeMaterialUpload.mockReset();
  });

  it("字幕参数进入请求，并发点击单飞且网络重试复用幂等键", async () => {
    const state = createReviewState("oral");
    // 复刻准备只约束 AI 视频，不能阻止独立的数字人口播提交。
    state.draft.replicaPreparationPending = true;
    state.draft.style = "standard";
    state.draft.subtitles = true;
    live.loadStudioData.mockResolvedValue({
      ...createReviewData(),
      loading: false,
    });
    let rejectFirst!: (reason: Error) => void;
    api.createOralTask.mockReturnValueOnce(
      new Promise((_resolve, reject) => {
        rejectFirst = reject;
      }),
    );

    render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "生成口播视频" }),
      ).toBeEnabled(),
    );
    fireEvent.click(screen.getByRole("button", { name: "生成口播视频" }));
    const submit = await findEnabledButton("确认费用并提交");
    fireEvent.click(submit);
    fireEvent.click(submit);

    await waitFor(() => expect(api.createOralTask).toHaveBeenCalledTimes(1));
    const firstRequest = api.createOralTask.mock.calls[0][0];
    expect(firstRequest.subtitle).toEqual(
      expect.objectContaining({ st_show: true }),
    );

    await act(async () => rejectFirst(new Error("network timeout")));
    api.createOralTask.mockResolvedValueOnce({
      id: "oral-task-1",
      status: "FAILED",
      estimated_cost_fen: 100,
      replayed: true,
    });
    fireEvent.click(submit);

    await waitFor(() => expect(api.createOralTask).toHaveBeenCalledTimes(2));
    expect(api.createOralTask.mock.calls[1][0].idempotencyKey).toBe(
      firstRequest.idempotencyKey,
    );
    await screen.findByText("口播任务提交未成功，请核对素材后重试。");

    api.createOralTask.mockResolvedValueOnce({
      id: "oral-task-2",
      status: "QUEUED",
      estimated_cost_fen: 100,
      replayed: false,
    });
    fireEvent.click(screen.getByRole("button", { name: "生成口播视频" }));
    fireEvent.click(await findEnabledButton("确认费用并提交"));

    await waitFor(() => expect(api.createOralTask).toHaveBeenCalledTimes(3));
    expect(api.createOralTask.mock.calls[2][0].idempotencyKey).not.toBe(
      firstRequest.idempotencyKey,
    );
  });

  it("积分不足时打开钱包侧栏，不让用户自己找充值入口", async () => {
    const state = createReviewState("oral");
    state.draft.style = "standard";
    live.loadStudioData.mockResolvedValue({
      ...createReviewData(),
      loading: false,
    });
    livePanel.props.mockClear();
    api.createOralTask.mockRejectedValueOnce(
      Object.assign(new Error("积分不足，本次需要 14 积分。"), {
        code: "INSUFFICIENT_CREDITS",
      }),
    );

    render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "生成口播视频" }),
      ).toBeEnabled(),
    );
    fireEvent.click(screen.getByRole("button", { name: "生成口播视频" }));
    fireEvent.click(await findEnabledButton("确认费用并提交"));

    // 服务端文案原样透传，用户看得到还差多少。
    await screen.findByText("积分不足，本次需要 14 积分。");
    await waitFor(() =>
      expect(livePanel.props).toHaveBeenCalledWith(
        expect.objectContaining({ panel: "wallet" }),
      ),
    );
  });

  it("其他提交失败不打开钱包侧栏", async () => {
    const state = createReviewState("oral");
    state.draft.style = "standard";
    live.loadStudioData.mockResolvedValue({
      ...createReviewData(),
      loading: false,
    });
    livePanel.props.mockClear();
    api.createOralTask.mockRejectedValueOnce(new Error("网络连接中断"));

    render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "生成口播视频" }),
      ).toBeEnabled(),
    );
    fireEvent.click(screen.getByRole("button", { name: "生成口播视频" }));
    fireEvent.click(await findEnabledButton("确认费用并提交"));

    await screen.findByText("网络连接中断");
    expect(livePanel.props).not.toHaveBeenCalledWith(
      expect.objectContaining({ panel: "wallet" }),
    );
  });
});

describe("视频生成（C2 独立创作）", () => {
  it("参考选择器排除供应商直链条目并保留已归档资产", async () => {
    api.getAssetDownloadUrl.mockResolvedValueOnce({
      url: "https://storage.test/stored",
    });
    live.loadStudioData.mockResolvedValue({
      ...emptyStudioData,
      materials: [
        {
          id: "generation:task-direct",
          name: "尚未归档的视频",
          kind: "video",
          group: "任务结果",
          source: "生成结果",
          saved: false,
          delivery: "direct",
          allowedUses: [],
        },
        {
          id: "stored-video",
          assetId: "stored-video",
          name: "已经保存的视频",
          kind: "video",
          group: "任务结果",
          source: "生成结果",
          saved: true,
          allowedUses: ["reference"],
        },
      ],
    });
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createState("reference")}
      />,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: /从素材库选择/ }),
    );
    expect(
      await screen.findByRole("button", { name: /已经保存的视频/ }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /尚未归档的视频/ }),
    ).not.toBeInTheDocument();
  });

  it("视频提交失败在确认弹窗内显示，不误报未扣费", async () => {
    live.loadStudioData.mockResolvedValue(emptyStudioData);
    api.createIndependentVideoTask.mockRejectedValueOnce(
      new Error("素材已失效，请重新选择"),
    );
    render(<StudioWorkspace currentUser={reviewUser} />);
    await openVideoPage();
    fireEvent.change(screen.getByLabelText("提示词"), {
      target: { value: "乡墅庭院" },
    });
    fireEvent.click(screen.getByRole("button", { name: "生成视频" }));
    const dialog = await screen.findByRole("dialog", {
      name: "生成确认 · 视频生成",
    });
    await screen.findByText(/1800 积分/);
    fireEvent.click(
      within(dialog).getByRole("button", { name: "确认费用并提交" }),
    );
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "素材已失效，请重新选择",
    );
    expect(
      within(dialog).queryByText("尚未提交 · 未扣费"),
    ).not.toBeInTheDocument();
    expect(api.createIndependentVideoTask).toHaveBeenCalledOnce();
  });

  it("提交期间改了草稿，任务已受理的结果也不静默丢弃（FIX-11）", async () => {
    live.loadStudioData.mockResolvedValue(emptyStudioData);
    let accept: (value: { id: string }) => void = () => {};
    api.createIndependentVideoTask.mockReturnValueOnce(
      new Promise((resolve) => {
        accept = resolve as (value: { id: string }) => void;
      }),
    );
    render(<StudioWorkspace currentUser={reviewUser} />);
    await openVideoPage();
    fireEvent.change(screen.getByLabelText("提示词"), {
      target: { value: "乡墅庭院" },
    });
    fireEvent.click(screen.getByRole("button", { name: "生成视频" }));
    const dialog = await screen.findByRole("dialog", {
      name: "生成确认 · 视频生成",
    });
    await screen.findByText(/1800 积分/);
    fireEvent.click(
      within(dialog).getByRole("button", { name: "确认费用并提交" }),
    );
    await waitFor(() =>
      expect(api.createIndependentVideoTask).toHaveBeenCalledOnce(),
    );
    // 请求在途时用户改了提示词：草稿指纹变化，isCurrent() 为假。
    fireEvent.change(screen.getByLabelText("提示词"), {
      target: { value: "改过的提示词" },
    });
    accept({ id: "batch-accepted" });
    // 任务已受理 → 仍然给出提示，用户知道去任务中心看。
    expect(
      await screen.findByText(/视频生成任务已提交，可在任务中心查看进度/),
    ).toBeInTheDocument();
  });

  it.each([25, 30])(
    "同一组合规参考素材生成 %i 秒时，报价与提交保留准确时长和长档费用",
    async (seconds) => {
      const references = [
        {
          id: "long-ref-image",
          name: "乡墅外立面.jpg",
          kind: "image" as const,
          group: "参考素材",
          source: "素材库",
          saved: true,
        },
        {
          id: "long-ref-video",
          name: "庭院运镜.mp4",
          kind: "video" as const,
          durationSeconds: 4,
          group: "参考素材",
          source: "素材库",
          saved: true,
        },
        {
          id: "long-ref-audio",
          name: "庭院环境声.wav",
          kind: "audio" as const,
          durationSeconds: 4,
          group: "参考素材",
          source: "素材库",
          saved: true,
        },
      ];
      const capabilities = {
        extended_modes_enabled: true,
        t2v_enabled: true,
        i2v_enabled: true,
        r2v_enabled: true,
        last_frame_enabled: true,
        max_reference_images: 8,
        max_reference_videos: 3,
        max_reference_audios: 3,
        max_quantity: 4,
        max_output_duration_seconds: 30,
      };
      api.getIndependentCapabilities.mockResolvedValue(capabilities);
      live.loadStudioData.mockResolvedValue({
        ...emptyStudioData,
        assets: references,
      });
      const quote = {
        resolution: "768P",
        duration_seconds: seconds,
        quantity: 1,
        price_tier: "16-30s",
        unit_price_fen_per_second: 20,
        estimated_seconds: seconds,
        estimated_price_fen: seconds * 20,
        unit_credits: 2,
        estimated_credits: seconds * 2,
        quote_token: `r2v-long-quote-${seconds}`,
        quote_expires_at: Math.floor(Date.now() / 1000) + 300,
        max_credits: seconds * 2,
      } satisfies GenerationPriceQuote;
      api.getGenerationPriceQuote.mockResolvedValue(quote);
      api.createIndependentVideoTask.mockResolvedValue({
        id: `r2v-long-${seconds}`,
      });
      const state = createState("reference");
      state.draft.referenceIds = references.map((item) => item.id);
      state.draft.referencePrompt = REF2VA_PROMPT;
      render(<StudioWorkspace currentUser={reviewUser} initialState={state} />);

      await findEnabledButton("生成视频");
      fireEvent.change(screen.getByRole("combobox", { name: "时长" }), {
        target: { value: String(seconds) },
      });
      expect(screen.getByRole("combobox", { name: "时长" })).toHaveValue(
        String(seconds),
      );
      fireEvent.click(screen.getByRole("button", { name: "生成视频" }));
      const dialog = await screen.findByRole("dialog", {
        name: "生成确认 · 视频生成",
      });
      const submit = await findEnabledButton("确认费用并提交", dialog);
      expect(dialog).toHaveTextContent(`${seconds * 2} 积分`);
      expect(dialog).toHaveTextContent("按输出秒数和生成数量计费");
      expect(dialog).not.toHaveTextContent(/2\s*倍/);
      fireEvent.click(submit);

      await waitFor(() =>
        expect(api.createIndependentVideoTask).toHaveBeenCalledOnce(),
      );
      expect(api.getGenerationPriceQuote).toHaveBeenCalledWith({
        resolution: "768P",
        duration_seconds: seconds,
        quantity: 1,
      });
      expect(api.createIndependentVideoTask).toHaveBeenCalledWith(
        expect.objectContaining({
          mode: "r2v",
          reference_asset_ids: references.map((item) => item.id),
          first_frame_asset_id: null,
          last_frame_asset_id: null,
          output_duration_seconds: seconds,
          resolution: "768P",
          quantity: 1,
          quote_token: `r2v-long-quote-${seconds}`,
          max_credits: seconds * 2,
          idempotency_key: expect.any(String),
        }),
      );
    },
  );

  it("非法草稿时长钳位到 15 秒提交，不再静默回落 8 秒（preflight P1-4）", async () => {
    // 上线前检查 P1-4：云草稿恢复链不校验 duration，旧客户端写入的超界值
    // 到达独立创作页后，提交/报价必须按 4–15 钳位（20 → 15），与复刻路径
    // normalizeCustomerDuration 同口径；旧行为「非法 → 悄悄换 8」会让
    // 时长下拉显示值与实际生成时长不一致。
    live.loadStudioData.mockResolvedValue(emptyStudioData);
    api.getGenerationPriceQuote.mockReset();
    api.getGenerationPriceQuote.mockResolvedValue({
      resolution: "768P",
      duration_seconds: 15,
      quantity: 1,
      unit_price_fen_per_second: 120,
      estimated_seconds: 15,
      estimated_price_fen: 1800,
      unit_credits: 225,
      estimated_credits: 1800,
      quote_token: "qv1800",
      quote_expires_at: Math.floor(Date.now() / 1000) + 300,
      max_credits: 1800,
    });
    const base = createState();
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={{
          ...createState("reference"),
          draft: { ...base.draft, duration: 20 },
        }}
      />,
    );
    await openVideoPage();
    fireEvent.change(screen.getByLabelText("提示词"), {
      target: { value: "乡墅庭院" },
    });
    fireEvent.click(screen.getByRole("button", { name: "生成视频" }));
    const dialog = await screen.findByRole("dialog", {
      name: "生成确认 · 视频生成",
    });
    await screen.findByText(/1800 积分/);
    fireEvent.click(
      within(dialog).getByRole("button", { name: "确认费用并提交" }),
    );
    await waitFor(() =>
      expect(api.createIndependentVideoTask).toHaveBeenCalledOnce(),
    );
    const call = api.createIndependentVideoTask.mock.calls[0]?.[0] as
      | {
          output_duration_seconds?: number;
        }
      | undefined;
    expect(call?.output_duration_seconds).toBe(15);
    expect(api.getGenerationPriceQuote).toHaveBeenCalledWith({
      resolution: "768P",
      duration_seconds: 15,
      quantity: 1,
    });
  });
  beforeEach(() => {
    vi.clearAllMocks();
    vi.useRealTimers();
    // 恢复提醒每天只展示一次（localStorage 记当天日期），逐用例清掉，
    // 避免前面 describe 的提醒标记压住本组云端草稿恢复横幅。
    window.localStorage.clear();
    api.getWallet.mockReset();
    api.getWallet.mockRejectedValue(new Error("internal wallet unavailable"));
    api.getIndependentCapabilities.mockResolvedValue({
      extended_modes_enabled: true,
      t2v_enabled: true,
      i2v_enabled: true,
      r2v_enabled: true,
      last_frame_enabled: true,
      max_reference_images: 4,
      max_reference_videos: 3,
      max_reference_audios: 3,
      max_quantity: 4,
    });
    api.getGenerationPriceQuote.mockReset();
    api.getGenerationPriceQuote.mockImplementation(async (input) =>
      videoQuote(input),
    );
    // vi.clearAllMocks() only clears call records; leftover mock*ValueOnce
    // queues from earlier tests would leak into the next one, so reset the
    // oral mocks before reinstalling their permanent defaults.
    api.getOralPrice.mockReset();
    api.getOralPrice.mockResolvedValue({
      unit_price_fen: 500,
      estimated_credits: 500,
      quote_token: "qo500",
      quote_expires_at: Math.floor(Date.now() / 1000) + 300,
      max_credits: 500,
    });
    api.createOralTask.mockReset();
    live.loadCloudDraft.mockResolvedValue(undefined);
    live.loadPersonAssets.mockResolvedValue({ assets: [], errors: [] });
    live.loadDraftMaterials.mockResolvedValue({
      assets: [],
      unavailableIds: [],
    });
  });

  const emptyStudioData = {
    people: [],
    assets: [],
    materials: [],
    videos: [],
    projects: [],
    tasks: [],
    errors: [],
    loading: false,
    stats: null,
  };

  async function openVideoPage() {
    // 侧边栏「视频创作」进入复刻页签组，再切到「视频生成」。
    // 收窄到导航容器：工作台创作条也有同名入口，全局查询会有歧义。
    const nav = within(screen.getByRole("navigation", { name: "主要导航" }));
    fireEvent.click(nav.getByRole("button", { name: "视频创作" }));
    fireEvent.click(screen.getByRole("tab", { name: "AI 视频" }));
    await waitFor(() =>
      expect(screen.getByLabelText("提示词")).toBeInTheDocument(),
    );
  }

  it("T2V 未开放时提前禁用提交并提示可选用图生视频", async () => {
    api.getIndependentCapabilities.mockResolvedValue({
      extended_modes_enabled: false,
      t2v_enabled: false,
      i2v_enabled: true,
      r2v_enabled: false,
      last_frame_enabled: false,
      max_reference_images: 4,
      max_reference_videos: 3,
      max_reference_audios: 3,
      max_quantity: 4,
    });
    live.loadStudioData.mockResolvedValue(emptyStudioData);
    render(<StudioWorkspace currentUser={reviewUser} />);
    await openVideoPage();

    fireEvent.change(screen.getByLabelText("提示词"), {
      target: { value: "山间别墅延时" },
    });
    fireEvent.click(screen.getByRole("button", { name: "生成视频" }));

    expect(
      await screen.findByText("文生视频当前未开放，可添加首帧使用图生视频。"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "生成视频" })).toBeDisabled();
    expect(screen.queryByText("生成确认 · 视频生成")).toBeNull();
    expect(api.createIndependentVideoTask).not.toHaveBeenCalled();
  });

  it("参考素材选择器与草稿校验按同 ID 的最新素材授权处理", async () => {
    const asset = {
      id: "same-image",
      name: "授权变化.jpg",
      kind: "image" as const,
      source: "素材库",
      group: "参考素材",
      saved: true,
    };
    const initial = createState("reference");
    initial.draft.referencePrompt = "参考素材";
    live.loadStudioData.mockResolvedValue({
      ...emptyStudioData,
      assets: [{ ...asset, allowedUses: [] }],
      materials: [{ ...asset, allowedUses: [] }],
    });
    render(<StudioWorkspace currentUser={reviewUser} initialState={initial} />);
    const select = await screen.findByRole("button", { name: /从素材库选择/ });
    await waitFor(() => expect(select).toBeEnabled());
    fireEvent.click(select);
    const picker = screen.getByRole("dialog", { name: "选择参考素材" });
    expect(
      within(picker).queryByRole("button", { name: /授权变化/ }),
    ).toBeNull();
    act(() =>
      currentExtractionContext().updateData((data) => ({
        ...data,
        materials: [{ ...asset, allowedUses: ["reference"] }],
      })),
    );
    const restored = within(picker).getByRole("button", { name: /授权变化/ });
    fireEvent.click(restored);
    expect(currentExtractionContext().state.draft.referenceIds).toEqual([
      asset.id,
    ]);
  });

  it("参考素材选择器按同 ID 当前时长拦截，预览和回写只使用当前资产地址", async () => {
    const old = {
      id: "same-video",
      assetId: "old-video",
      name: "运镜.mp4",
      kind: "video" as const,
      source: "素材库",
      group: "参考素材",
      saved: true,
      url: "https://storage.test/old",
    };
    const latest = {
      ...old,
      assetId: "new-video",
      url: "https://storage.test/new",
      durationSeconds: 20,
      allowedUses: ["reference"],
    };
    live.loadStudioData.mockResolvedValue({
      ...emptyStudioData,
      assets: [old],
      materials: [latest],
    });
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createState("reference")}
      />,
    );
    const select = await screen.findByRole("button", { name: /从素材库选择/ });
    await waitFor(() => expect(select).toBeEnabled());
    fireEvent.click(select);
    const picker = screen.getByRole("dialog", { name: "选择参考素材" });
    const item = within(picker).getByRole("button", { name: /运镜/ });
    fireEvent.click(item);
    expect(currentExtractionContext().state.draft.referenceIds).toEqual([]);
    expect(
      screen.getByText("参考视频须为 2–15 秒，请裁剪后再选取。"),
    ).toBeVisible();
    act(() =>
      currentExtractionContext().updateData((data) => ({
        ...data,
        materials: [{ ...latest, name: "新版运镜.mp4", durationSeconds: 8 }],
      })),
    );
    fireEvent.click(within(picker).getByRole("button", { name: /新版运镜/ }));
    expect(currentExtractionContext().state.draft.referenceIds).toEqual([
      old.id,
    ]);
    expect(
      currentExtractionContext().data.assets.find(
        (asset) => asset.id === old.id,
      ),
    ).toMatchObject({
      assetId: "new-video",
      durationSeconds: 8,
      url: latest.url,
    });
  });

  it("音频选择器只签可用且用途匹配的素材，单个签名失败仍允许选取", async () => {
    const audio = {
      media_type: "audio",
      status: "ready",
      allowed_uses: ["oral_audio"],
    };
    api.listMaterials.mockResolvedValueOnce({
      items: [
        { ...audio, asset_id: "first", title: "首条.mp3" },
        { ...audio, asset_id: "second", title: "次条.mp3" },
        { ...audio, asset_id: "other", allowed_uses: ["voice_clone"] },
        { ...audio, asset_id: "pending", status: "pending" },
      ],
      page: 1,
      page_size: 12,
      total: 4,
    });
    api.getAssetDownloadUrl
      .mockReset()
      .mockRejectedValueOnce(new Error("签名失败"))
      .mockResolvedValueOnce({ url: "https://signed.example/second.mp3" });
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createState("oral")}
      />,
    );
    await waitFor(() =>
      expect(currentExtractionContext().data.loading).toBe(false),
    );
    act(() => currentExtractionContext().openPicker("audio"));
    const select = await screen.findByRole("button", { name: "选择首条.mp3" });
    expect(api.getAssetDownloadUrl.mock.calls).toEqual([["first"], ["second"]]);
    expect(screen.getByText("预听地址暂不可用")).toBeVisible();
    expect(screen.getByLabelText("预听次条.mp3")).toHaveAttribute(
      "src",
      "https://signed.example/second.mp3",
    );
    fireEvent.click(select);
    expect(currentExtractionContext().state.draft.audioId).toBe("first");
  });

  it("参考素材选择器撤销同 ID 授权后隐藏旧项，物理资产替换时不复用旧签名", async () => {
    const asset = {
      id: "same-image",
      assetId: "old-image",
      name: "旧素材.jpg",
      kind: "image" as const,
      source: "素材库",
      group: "参考素材",
      saved: true,
      allowedUses: ["reference"],
    };
    live.loadStudioData.mockResolvedValue({
      ...emptyStudioData,
      assets: [{ ...asset, url: "https://storage.test/old" }],
      materials: [{ ...asset, allowedUses: [] }],
    });
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createState("reference")}
      />,
    );
    const select = await screen.findByRole("button", { name: /从素材库选择/ });
    await waitFor(() => expect(select).toBeEnabled());
    fireEvent.click(select);
    const picker = screen.getByRole("dialog", { name: "选择参考素材" });
    expect(within(picker).queryByRole("button", { name: /旧素材/ })).toBeNull();
    act(() =>
      currentExtractionContext().updateData((data) => ({
        ...data,
        materials: [{ ...asset, assetId: "new-image", name: "新素材.jpg" }],
      })),
    );
    const item = within(picker).getByRole("button", { name: /新素材/ });
    expect(item.querySelector("img")?.getAttribute("src")).not.toBe(
      "https://storage.test/old",
    );
    fireEvent.click(item);
    expect(
      currentExtractionContext().data.assets.find((row) => row.id === asset.id)
        ?.url,
    ).not.toBe("https://storage.test/old");
  });

  it("参考素材选择器展示图片/视频/音频并按每类上限分别阻止", async () => {
    api.getIndependentCapabilities.mockResolvedValue({
      extended_modes_enabled: true,
      t2v_enabled: true,
      i2v_enabled: true,
      r2v_enabled: true,
      last_frame_enabled: true,
      max_reference_images: 2,
      max_reference_videos: 3,
      max_reference_audios: 3,
      max_quantity: 4,
    });
    const imageA = {
      id: "image-a",
      name: "外立面 A.jpg",
      kind: "image" as const,
      group: "参考素材",
      source: "素材库",
      saved: true,
    };
    const imageB = { ...imageA, id: "image-b", name: "外立面 B.jpg" };
    const imageC = { ...imageA, id: "image-c", name: "外立面 C.jpg" };
    live.loadStudioData.mockResolvedValue({
      ...emptyStudioData,
      assets: [
        imageA,
        imageB,
        imageC,
        { ...imageA, id: "video-a", name: "运镜.mp4", kind: "video" },
        { ...imageA, id: "audio-a", name: "环境声.wav", kind: "audio" },
      ],
    });
    const initial = createState("reference");
    initial.draft.referencePrompt = "参考外立面生成";
    initial.draft.referenceIds = ["image-a", "image-b"];
    render(<StudioWorkspace currentUser={reviewUser} initialState={initial} />);

    const pickerButton = await screen.findByRole("button", {
      name: /从素材库选择/,
    });
    fireEvent.click(pickerButton);
    const picker = screen.getByRole("dialog", { name: "选择参考素材" });
    // 已选的两张图片不再出现，未选图片与视频/音频都可选
    expect(
      within(picker).queryByRole("button", { name: /外立面 A/ }),
    ).toBeNull();
    expect(
      within(picker).queryByRole("button", { name: /外立面 B/ }),
    ).toBeNull();
    expect(
      within(picker).getByRole("button", { name: /外立面 C/ }),
    ).toBeInTheDocument();
    expect(
      within(picker).getByRole("button", { name: /运镜/ }),
    ).toBeInTheDocument();
    expect(
      within(picker).getByRole("button", { name: /环境声/ }),
    ).toBeInTheDocument();
    expect(
      picker.querySelector(".studio-picker-grid--reference"),
    ).not.toBeNull();

    fireEvent.click(within(picker).getByRole("button", { name: "声音" }));
    expect(
      within(picker).getByRole("button", { name: /环境声/ }),
    ).toBeInTheDocument();
    expect(within(picker).queryByRole("button", { name: /运镜/ })).toBeNull();
    fireEvent.change(within(picker).getByLabelText("搜索素材文件名"), {
      target: { value: "不存在" },
    });
    expect(within(picker).getByText("没有符合条件的素材")).toBeInTheDocument();
    fireEvent.change(within(picker).getByLabelText("搜索素材文件名"), {
      target: { value: "" },
    });
    fireEvent.click(within(picker).getByRole("button", { name: "全部" }));

    // 图片已达每类上限（2/2），再选图片被拒并提示
    fireEvent.click(within(picker).getByRole("button", { name: /外立面 C/ }));
    expect(
      await screen.findByText("当前最多选择 2 张参考图。"),
    ).toBeInTheDocument();

    // 视频仍有额度，选择后按类更新计数
    fireEvent.click(within(picker).getByRole("button", { name: /运镜/ }));
    expect(
      await screen.findByText("参考图 2/2 · 视频 1/3 · 音频 0/3"),
    ).toBeInTheDocument();
  });

  it("参考素材选择器拦截时长越界（超 15 秒或不足 2 秒）的视频与音频", async () => {
    api.getIndependentCapabilities.mockResolvedValue({
      extended_modes_enabled: true,
      t2v_enabled: true,
      i2v_enabled: true,
      r2v_enabled: true,
      last_frame_enabled: true,
      max_reference_images: 8,
      max_reference_videos: 3,
      max_reference_audios: 3,
      max_quantity: 4,
    });
    const base = {
      id: "image-a",
      name: "外立面 A.jpg",
      kind: "image" as const,
      group: "参考素材",
      source: "素材库",
      saved: true,
    };
    live.loadStudioData.mockResolvedValue({
      ...emptyStudioData,
      assets: [
        {
          ...base,
          id: "video-long",
          name: "长运镜.mp4",
          kind: "video",
          durationSeconds: 20,
        },
        {
          ...base,
          id: "audio-long",
          name: "长环境声.mp3",
          kind: "audio",
          durationSeconds: 30,
        },
        {
          ...base,
          id: "audio-short",
          name: "过短环境声.mp3",
          kind: "audio",
          durationSeconds: 1.2,
        },
        {
          ...base,
          id: "video-ok",
          name: "短运镜.mp4",
          kind: "video",
          durationSeconds: 10,
        },
      ],
    });
    const initial = createState("reference");
    initial.draft.referencePrompt = "参考外立面生成";
    initial.draft.referenceIds = [];
    render(<StudioWorkspace currentUser={reviewUser} initialState={initial} />);

    fireEvent.click(
      await screen.findByRole("button", { name: /从素材库选择/ }),
    );
    const picker = screen.getByRole("dialog", { name: "选择参考素材" });

    // 超过 15 秒的视频被拦截、不加入参考
    fireEvent.click(within(picker).getByRole("button", { name: /长运镜/ }));
    expect(
      await screen.findByText("参考视频须为 2–15 秒，请裁剪后再选取。"),
    ).toBeInTheDocument();

    // 超过 15 秒的音频被拦截
    fireEvent.click(within(picker).getByRole("button", { name: /长环境声/ }));
    expect(
      await screen.findByText("参考音频须为 2–15 秒，请裁剪后再选取。"),
    ).toBeInTheDocument();

    // 不足 2 秒的音频同样被拦截，避免拖到提交时才被生成端拒绝
    fireEvent.click(within(picker).getByRole("button", { name: /过短环境声/ }));
    expect(
      await screen.findByText("参考音频须为 2–15 秒，请裁剪后再选取。"),
    ).toBeInTheDocument();

    // 合规视频（10 秒）可正常选取
    fireEvent.click(within(picker).getByRole("button", { name: /短运镜/ }));
    expect(
      await screen.findByText("参考图 0/8 · 视频 1/3 · 音频 0/3"),
    ).toBeInTheDocument();
  });

  it("图片素材选择器只签当前六条且下一页只增加一条", async () => {
    const materials = Array.from({ length: 7 }, (_, index) => ({
      id: `material-${index + 1}`,
      assetId: `material-${index + 1}`,
      name: `云端素材 ${index + 1}.jpg`,
      kind: "image" as const,
      group: "素材库",
      source: "素材库",
      saved: true,
    }));
    live.loadStudioData.mockResolvedValue({
      ...emptyStudioData,
      materials,
    });
    api.getAssetDownloadUrl.mockImplementation((assetId: string) =>
      Promise.resolve({ url: `https://storage.test/${assetId}` }),
    );
    const initial = createState("reference");
    render(<StudioWorkspace currentUser={reviewUser} initialState={initial} />);

    fireEvent.click(
      await screen.findByRole("button", { name: /从素材库选择/ }),
    );
    const picker = screen.getByRole("dialog", { name: "选择参考素材" });
    await waitFor(() =>
      expect(api.getAssetDownloadUrl).toHaveBeenCalledTimes(6),
    );
    expect(within(picker).getByAltText("云端素材 1.jpg")).toHaveAttribute(
      "src",
      "https://storage.test/material-1",
    );
    expect(within(picker).queryByText("云端素材 7.jpg")).toBeNull();

    fireEvent.click(within(picker).getByRole("button", { name: "下一页素材" }));
    await waitFor(() =>
      expect(api.getAssetDownloadUrl).toHaveBeenCalledTimes(7),
    );
    expect(within(picker).getByAltText("云端素材 7.jpg")).toHaveAttribute(
      "src",
      "https://storage.test/material-7",
    );
    expect(within(picker).queryByText("云端素材 1.jpg")).toBeNull();
    fireEvent.click(within(picker).getByRole("button", { name: /云端素材 7/ }));
    expect(currentExtractionContext().state.draft.referenceIds).toEqual([
      "material-7",
    ]);
    fireEvent.click(screen.getByRole("button", { name: /从素材库选择/ }));
    const reopened = screen.getByRole("dialog", { name: "选择参考素材" });
    expect(
      within(reopened).queryByRole("button", { name: /云端素材 7/ }),
    ).toBeNull();
    expect(
      within(reopened).queryByRole("button", { name: "下一页素材" }),
    ).toBeNull();
    fireEvent.click(
      within(reopened).getByRole("button", { name: /云端素材 1/ }),
    );
    expect(currentExtractionContext().state.draft.referenceIds).toEqual([
      "material-7",
      "material-1",
    ]);
  });

  it("参考生视频能力关闭时禁止进入提交确认", async () => {
    api.getIndependentCapabilities.mockResolvedValue({
      extended_modes_enabled: false,
      t2v_enabled: false,
      i2v_enabled: true,
      r2v_enabled: false,
      last_frame_enabled: false,
      max_reference_images: 4,
      max_reference_videos: 3,
      max_reference_audios: 3,
      max_quantity: 4,
    });
    const image = (id: string) => ({
      id,
      name: `${id}.jpg`,
      kind: "image" as const,
      group: "参考素材",
      source: "素材库",
      saved: true,
    });
    live.loadStudioData.mockResolvedValue({
      ...emptyStudioData,
      assets: [image("image-a")],
    });
    const initial = createState("reference");
    initial.draft.referencePrompt = "旧草稿";
    initial.draft.referenceIds = ["image-a"];
    render(<StudioWorkspace currentUser={reviewUser} initialState={initial} />);

    expect(
      await screen.findByText("参考生视频当前未开放，请等待能力开启后再提交。"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "生成视频" })).toBeDisabled();
    expect(screen.queryByText("生成确认 · 视频生成")).toBeNull();
    expect(api.createIndependentVideoTask).not.toHaveBeenCalled();
  });

  it("旧草稿参考图超出能力上限时要求整理并禁止提交", async () => {
    api.getIndependentCapabilities.mockResolvedValue({
      extended_modes_enabled: true,
      t2v_enabled: true,
      i2v_enabled: true,
      r2v_enabled: true,
      last_frame_enabled: true,
      max_reference_images: 2,
      max_reference_videos: 3,
      max_reference_audios: 3,
      max_quantity: 4,
    });
    const image = (id: string) => ({
      id,
      name: `${id}.jpg`,
      kind: "image" as const,
      group: "参考素材",
      source: "素材库",
      saved: true,
    });
    live.loadStudioData.mockResolvedValue({
      ...emptyStudioData,
      assets: [image("image-a"), image("image-b"), image("image-c")],
    });
    const initial = createState("reference");
    initial.draft.referencePrompt = "旧草稿";
    initial.draft.referenceIds = ["image-a", "image-b", "image-c"];
    render(<StudioWorkspace currentUser={reviewUser} initialState={initial} />);

    expect(
      await screen.findByText("当前最多选择 2 张参考图，旧草稿已超出 1 张。"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "生成视频" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "整理参考素材" })).toBeEnabled();
    expect(api.createIndependentVideoTask).not.toHaveBeenCalled();
  });

  it("云端草稿参考图解析完成前禁止误整理合法引用", async () => {
    api.getIndependentCapabilities.mockResolvedValue({
      extended_modes_enabled: true,
      t2v_enabled: true,
      i2v_enabled: true,
      r2v_enabled: true,
      last_frame_enabled: true,
      max_reference_images: 4,
      max_reference_videos: 3,
      max_reference_audios: 3,
      max_quantity: 4,
    });
    const restored = createState("reference").draft;
    restored.referencePrompt = "恢复草稿";
    restored.referenceIds = ["image-restored"];
    live.loadCloudDraft.mockResolvedValue({
      draft: restored,
      updatedAt: freshUpdatedAt(),
    });
    live.loadStudioData.mockResolvedValue(emptyStudioData);
    let resolveMaterials:
      | ((value: { assets: unknown[]; unavailableIds: string[] }) => void)
      | undefined;
    live.loadDraftMaterials.mockImplementation(
      () =>
        new Promise<{ assets: unknown[]; unavailableIds: string[] }>(
          (resolve) => {
            resolveMaterials = resolve;
          },
        ),
    );
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createState("reference")}
      />,
    );
    await acceptRestorePrompt();

    expect(
      await screen.findByText("正在恢复草稿参考图，请稍候。"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "整理参考素材" })).toBeNull();
    resolveMaterials?.({
      assets: [
        {
          id: "image-restored",
          name: "恢复参考图.jpg",
          kind: "image",
          group: "参考素材",
          source: "云端草稿",
          saved: true,
        },
      ],
      unavailableIds: [],
    });

    expect(await screen.findByText("恢复参考图.jpg")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "整理参考素材" })).toBeNull();
  });

  it("工作台基准：云端草稿参考图解析失败时保留引用并可重试恢复", async () => {
    api.getIndependentCapabilities.mockResolvedValue({
      extended_modes_enabled: true,
      t2v_enabled: true,
      i2v_enabled: true,
      r2v_enabled: true,
      last_frame_enabled: true,
      max_reference_images: 4,
      max_reference_videos: 3,
      max_reference_audios: 3,
      max_quantity: 4,
    });
    const restored = createState("reference").draft;
    restored.referencePrompt = "恢复草稿";
    restored.referenceIds = ["image-restored"];
    live.loadCloudDraft.mockResolvedValue({
      draft: restored,
      updatedAt: freshUpdatedAt(),
    });
    live.loadStudioData.mockResolvedValue(emptyStudioData);
    live.loadDraftMaterials.mockRejectedValueOnce(new Error("解析接口失败"));
    let renders = 0;
    render(
      <Profiler
        id="恢复参考图"
        onRender={() => {
          renders++;
        }}
      >
        <StudioWorkspace
          currentUser={reviewUser}
          initialState={createState("reference")}
        />
      </Profiler>,
    );
    await acceptRestorePrompt();
    expect(
      await screen.findByText("草稿参考图读取失败，请重试。"),
    ).toBeInTheDocument();
    const retry = () =>
      fireEvent.click(
        screen.getByRole("button", { name: "重试读取草稿参考图" }),
      );
    if (process.env.STUDIO_BENCH_DIR) {
      // 恢复提示定时消失产生一次渲染，不能算作重试成本。
      const notice = "已恢复上次云端草稿，请核对内容并确认终稿。";
      await waitFor(() => expect(screen.queryByText(notice)).toBeNull(), {
        timeout: 5_000,
      });
    }
    await measureStudio(
      "reference-retry",
      async () => {
        live.loadDraftMaterials.mockRejectedValueOnce(
          new Error("解析接口失败"),
        );
        retry();
        expect(currentExtractionContext().referenceAssetsPending).toBe(true);
        expect(currentExtractionContext().referenceAssetsError).toBe(false);
        await act(async () => {});
        expect(currentExtractionContext().referenceAssetsPending).toBe(false);
        expect(currentExtractionContext().referenceAssetsError).toBe(true);
        expect(currentExtractionContext().state.draft.referenceIds).toEqual([
          "image-restored",
        ]);
        expect(screen.getByRole("button", { name: "生成视频" })).toBeDisabled();
      },
      () => ({
        renders,
        reads: live.loadDraftMaterials.mock.calls.length,
        writes: live.persistCloudDraft.mock.calls.length,
      }),
    );
    const reads = live.loadDraftMaterials.mock.calls.length;
    live.loadDraftMaterials.mockResolvedValueOnce({
      assets: [
        {
          id: "image-restored",
          name: "恢复参考图.jpg",
          kind: "image",
          group: "参考素材",
          source: "云端草稿",
          saved: true,
        },
      ],
      unavailableIds: [],
    });
    expect(screen.queryByRole("button", { name: "整理参考素材" })).toBeNull();
    expect(live.persistCloudDraft).not.toHaveBeenCalled();
    retry();

    expect(await screen.findByText("恢复参考图.jpg")).toBeInTheDocument();
    expect(live.loadDraftMaterials).toHaveBeenCalledTimes(reads + 1);
    expect(screen.queryByRole("button", { name: "整理参考素材" })).toBeNull();
    expect(live.persistCloudDraft).not.toHaveBeenCalled();
  });

  it("切换草稿后忽略旧草稿参考图重试的迟到结果", async () => {
    api.getIndependentCapabilities.mockResolvedValue({
      extended_modes_enabled: true,
      t2v_enabled: true,
      i2v_enabled: true,
      r2v_enabled: true,
      last_frame_enabled: true,
      max_reference_images: 4,
      max_reference_videos: 3,
      max_reference_audios: 3,
      max_quantity: 4,
    });
    const restored = createState("reference").draft;
    restored.referenceIds = ["image-restored"];
    live.loadCloudDraft.mockResolvedValue({
      draft: restored,
      updatedAt: freshUpdatedAt(),
    });
    live.loadStudioData.mockResolvedValue(emptyStudioData);
    let resolveRetry:
      | ((value: { assets: unknown[]; unavailableIds: string[] }) => void)
      | undefined;
    live.loadDraftMaterials
      .mockRejectedValueOnce(new Error("解析接口失败"))
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveRetry = resolve;
          }),
      );
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createState("reference")}
      />,
    );
    await acceptRestorePrompt();
    fireEvent.click(
      await screen.findByRole("button", { name: "重试读取草稿参考图" }),
    );
    // 切换草稿的载体：2026-10-31 起走工作台创作条的「空白创作」。
    fireEvent.click(await screen.findByRole("button", { name: "工作台" }));
    fireEvent.click(await screen.findByRole("button", { name: "空白创作" }));
    resolveRetry?.({
      assets: [
        {
          id: "image-restored",
          name: "不应回填.jpg",
          kind: "image",
          group: "参考素材",
          source: "云端草稿",
          saved: true,
        },
      ],
      unavailableIds: [],
    });
    await Promise.resolve();

    expect(screen.queryByText("不应回填.jpg")).toBeNull();
    expect(screen.queryByText("草稿参考图读取失败，请重试。")).toBeNull();
  });

  it("视频能力读取失败后可重试并恢复参考图操作", async () => {
    api.getIndependentCapabilities
      .mockRejectedValueOnce(new Error("能力接口失败"))
      .mockResolvedValueOnce({
        extended_modes_enabled: true,
        t2v_enabled: true,
        i2v_enabled: true,
        r2v_enabled: true,
        last_frame_enabled: true,
        max_reference_images: 4,
        max_reference_videos: 3,
        max_reference_audios: 3,
        max_quantity: 4,
      });
    live.loadStudioData.mockResolvedValue({
      ...emptyStudioData,
      assets: [
        {
          id: "image-a",
          name: "外立面 A.jpg",
          kind: "image",
          group: "参考素材",
          source: "素材库",
          saved: true,
        },
      ],
    });
    const initial = createState("reference");
    initial.draft.referencePrompt = "参考外立面生成";
    initial.draft.referenceIds = ["image-a"];
    render(<StudioWorkspace currentUser={reviewUser} initialState={initial} />);

    expect(
      await screen.findByText("视频生成能力读取失败，请重试。"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "生成视频" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "重试读取视频能力" }));

    await waitFor(() =>
      expect(api.getIndependentCapabilities).toHaveBeenCalledTimes(2),
    );
    expect(screen.getByRole("button", { name: "生成视频" })).toBeEnabled();
  });

  it("参考生视频被结构门禁拦下后禁止重复付费优化并自动重提一次", async () => {
    api.getIndependentCapabilities.mockResolvedValue({
      extended_modes_enabled: true,
      t2v_enabled: true,
      i2v_enabled: true,
      r2v_enabled: true,
      last_frame_enabled: true,
      max_reference_images: 4,
      max_reference_videos: 3,
      max_reference_audios: 3,
      max_quantity: 4,
    });
    api.getGenerationPriceQuote.mockImplementation(async (input) =>
      videoQuote(input, 120, "qa-1"),
    );
    api.createIndependentVideoTask
      .mockRejectedValueOnce(
        Object.assign(new Error("提示词缺少当前模式的必要段落。"), {
          status: 422,
          code: "H3_STRUCTURE_INVALID",
        }),
      )
      .mockResolvedValueOnce({
        id: "batch-video-auto",
        project_id: null,
        creation_kind: "independent",
        stale: false,
        progress: { total_count: 1, terminal_count: 0, progress_percent: 0 },
        tasks: [],
      });
    api.createPromptOptimization.mockResolvedValue({
      task_id: "opt-auto-1",
      status: "RUNNING",
      mode: "Ref2VA",
      editor_revision: 1,
      context_hash: "hash",
      formatter_version: "v1",
      error_message: null,
      result: null,
    });
    api.getPromptOptimization.mockResolvedValue({
      task_id: "opt-auto-1",
      status: "SUCCEEDED",
      mode: "Ref2VA",
      editor_revision: 1,
      context_hash: "hash",
      formatter_version: "v1",
      error_message: null,
      result: {
        prompt_text: [
          "subject_definitions: <Subject 1> 目标人物。",
          "summary: reference generation。",
          "retention_analysis: fully_preserved。",
          "detailed_description: [Shot 1] 00:00-00:08 替换人物。",
          "overall_soundscape: 自然环境音。",
          "non_diegetic_music: 无。",
        ].join("\n"),
        warnings: [],
        validation_status: "ok",
      },
    });
    live.loadStudioData.mockResolvedValue({
      ...emptyStudioData,
      assets: [
        {
          id: "image-a",
          name: "外立面 A.jpg",
          kind: "image",
          group: "参考素材",
          source: "素材库",
          saved: true,
        },
        {
          id: "video-a",
          name: "运镜 B.mp4",
          kind: "video",
          group: "参考素材",
          source: "素材库",
          saved: true,
        },
      ],
    });
    const initial = createState("reference");
    initial.draft.referencePrompt =
      "将视频1中的人物更换成图2中的人物，保持其他内容不变";
    initial.draft.referenceIds = ["video-a", "image-a"];
    initial.draft.videoName = "人物替换自动优化";
    render(<StudioWorkspace currentUser={reviewUser} initialState={initial} />);

    fireEvent.click(await screen.findByRole("button", { name: "生成视频" }));
    const confirm = await findEnabledButton("确认费用并提交");
    fireEvent.click(confirm);

    await waitFor(() =>
      expect(api.createPromptOptimization).toHaveBeenCalledOnce(),
    );
    fireEvent.click(confirm);
    expect(api.createIndependentVideoTask).toHaveBeenCalledOnce();
    expect(confirm).toBeDisabled();
    expect(api.createPromptOptimization.mock.calls[0][0]).toMatchObject({
      route: "reference",
      prompt_text: "将视频1中的人物更换成图2中的人物，保持其他内容不变",
    });
    await waitFor(
      () => expect(api.createIndependentVideoTask).toHaveBeenCalledTimes(2),
      { timeout: 8000 },
    );
    const retryInput = api.createIndependentVideoTask.mock.calls[1][0] as {
      prompt_text: string;
      quote_token: string;
    };
    expect(retryInput.prompt_text).toContain("subject_definitions:");
    expect(retryInput.quote_token).toBe("qa-1");
    expect(api.createPromptOptimization).toHaveBeenCalledOnce();
  });

  it.each([30, 5000])(
    "工作台基准：%i 个素材时编辑文案，授权变化立即重新校验",
    async (size) => {
      let reads = 0;
      const materials = Array.from({ length: size }, (_, index) => ({
        get id() {
          reads++;
          return `ref-${index}`;
        },
        name: `参考图${index}`,
        kind: "image" as const,
        source: "素材库",
        group: "参考素材",
        saved: true,
      }));
      const initial = createState("reference");
      initial.draft.referenceIds = ["ref-0"];
      initial.draft.referencePrompt = "外立面";
      live.loadStudioData.mockResolvedValue({ ...emptyStudioData, materials });
      render(
        <StudioWorkspace currentUser={reviewUser} initialState={initial} />,
      );
      const submit = await findEnabledButton("生成视频");
      await measureStudio(
        `edit-${size}`,
        (i) => {
          act(() =>
            currentExtractionContext().patchDraft({
              referencePrompt: `外立面${i}`,
            }),
          );
        },
        () => ({ reads }),
      );
      expect(submit).toBeEnabled();
      const update = currentExtractionContext().updateData;
      act(() =>
        update((data) => ({
          ...data,
          materials: [{ ...materials[0], allowedUses: [] }],
        })),
      );
      expect(submit).toBeDisabled();
      act(() => update((data) => ({ ...data, materials })));
      expect(submit).toBeEnabled();
    },
  );

  it("报价弹窗开关不刷新工作区和导航，折叠和切换页面仍能更新导航", async () => {
    live.loadStudioData.mockResolvedValue(emptyStudioData);
    render(<StudioWorkspace currentUser={reviewUser} />);
    await openVideoPage();
    act(() => currentExtractionContext().patchDraft({ prompt: "庭院" }));
    const workspace = currentExtractionContext();
    const icons = vi.spyOn(ui, "Icon");
    await act(async () =>
      currentExtractionContext().requestGeneration("视频生成"),
    );
    fireEvent.click(within(screen.getByRole("dialog")).getByLabelText("关闭"));
    const homeIcons = icons.mock.calls.filter(
      ([props]) => props.name === "home",
    );
    icons.mockRestore();
    expect(homeIcons).toHaveLength(0);
    expect(currentExtractionContext() === workspace).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "收起侧边栏" }));
    const navigation = within(
      screen.getByRole("navigation", { name: "主要导航" }),
    );
    const tasks = navigation.getByRole("button", { name: "任务列表" });
    expect(tasks).toHaveAttribute("title", "任务列表");
    fireEvent.click(tasks);
    expect(tasks).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("heading", { name: "任务列表" })).toBeVisible();
  });

  it("工作台基准：重复打开视频报价不提交，修改时长后仅接受当前报价", async () => {
    live.loadStudioData.mockResolvedValue(emptyStudioData);
    let renders = 0;
    render(
      <Profiler
        id="quote"
        onRender={() => {
          renders++;
        }}
      >
        <StudioWorkspace currentUser={reviewUser} />
      </Profiler>,
    );
    await openVideoPage();
    act(() => currentExtractionContext().patchDraft({ prompt: "庭院" }));
    const open = () =>
      act(async () => currentExtractionContext().requestGeneration("视频生成"));
    const close = () => {
      const button = document.querySelector<HTMLButtonElement>(
        'dialog [aria-label="关闭"]',
      );
      if (!button) throw new Error("未打开报价弹窗");
      fireEvent.click(button);
    };
    await measureStudio(
      "quote",
      async () => {
        await open();
        close();
      },
      () => ({
        quotes: api.getGenerationPriceQuote.mock.calls.length,
        renders,
      }),
    );
    let finish!: () => void;
    api.getGenerationPriceQuote.mockImplementationOnce(
      (input) =>
        new Promise((resolve) => {
          finish = () => resolve(videoQuote(input, 900));
        }),
    );
    await open();
    expect(
      screen.getByRole("button", { name: "确认费用并提交" }),
    ).toBeDisabled();
    await act(async () =>
      currentExtractionContext().patchDraft({ duration: 8 }),
    );
    await act(async () => finish());
    expect(screen.getByText(/960 积分/)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "确认费用并提交" }),
    ).toBeEnabled();
    expect(api.createIndependentVideoTask).not.toHaveBeenCalled();
  });

  it("工作台基准：长草稿视频重试时双击只发一次，相同内容沿用幂等键", async () => {
    const initial = createState("video");
    const text = "庭院".repeat(10000);
    let reads = 0;
    initial.draft.prompt = "航拍庭院";
    initial.draft.script = {
      ...initial.draft.script,
      get original() {
        reads++;
        return text;
      },
    };
    live.loadStudioData.mockResolvedValue(emptyStudioData);
    api.createIndependentVideoTask.mockRejectedValue(
      new Error("结果未知，请重试"),
    );
    render(<StudioWorkspace currentUser={reviewUser} initialState={initial} />);
    fireEvent.click(await findEnabledButton("生成视频"));
    const submit = await findEnabledButton("确认费用并提交");
    let attempts = 0;
    await measureStudio(
      "submit",
      async () => {
        attempts++;
        await act(async () => {
          submit.click();
          submit.click();
        });
      },
      () => ({
        reads,
        requests: api.createIndependentVideoTask.mock.calls.length,
      }),
    );
    const calls = api.createIndependentVideoTask.mock.calls;
    expect(calls).toHaveLength(attempts);
    expect(new Set(calls.map(([input]) => input.idempotency_key)).size).toBe(1);
    expect(screen.getByText("结果未知，请重试")).toBeVisible();
    expect(submit).toBeEnabled();
    api.createIndependentVideoTask.mockReset();
  });

  it("确认弹窗打开后参考图失效也不能绕过最终提交校验", async () => {
    api.getIndependentCapabilities.mockResolvedValue({
      extended_modes_enabled: true,
      t2v_enabled: true,
      i2v_enabled: true,
      r2v_enabled: true,
      last_frame_enabled: true,
      max_reference_images: 4,
      max_reference_videos: 3,
      max_reference_audios: 3,
      max_quantity: 4,
    });
    live.loadStudioData.mockResolvedValue({
      ...emptyStudioData,
      assets: [
        {
          id: "image-a",
          name: "外立面 A.jpg",
          kind: "image",
          group: "参考素材",
          source: "素材库",
          saved: true,
        },
      ],
    });
    const initial = createState("reference");
    initial.draft.referencePrompt = "参考外立面生成";
    initial.draft.referenceIds = ["image-a"];
    render(<StudioWorkspace currentUser={reviewUser} initialState={initial} />);

    fireEvent.click(await findEnabledButton("生成视频"));
    expect(await screen.findByText("生成确认 · 视频生成")).toBeInTheDocument();
    const confirm = await findEnabledButton("确认费用并提交");
    fireEvent.click(screen.getByRole("button", { name: "移除 外立面 A.jpg" }));
    fireEvent.click(confirm);

    expect(
      await screen.findByText("请至少选择一个参考素材"),
    ).toBeInTheDocument();
    expect(api.createIndependentVideoTask).not.toHaveBeenCalled();
  });

  it("报价改变后必须重新确认，并提交新合同和总积分上限", async () => {
    api.getGenerationPriceQuote
      .mockImplementationOnce(async (input) => videoQuote(input, 120, "qold"))
      .mockImplementation(async (input) => videoQuote(input, 150, "qnew"));
    api.createIndependentVideoTask.mockReset();
    api.createIndependentVideoTask
      .mockRejectedValueOnce(
        Object.assign(new Error("价格已改变"), {
          code: "QUOTE_CHANGED",
          status: 409,
        }),
      )
      .mockResolvedValueOnce({ id: "batch-confirmed", tasks: [] });
    live.loadStudioData.mockResolvedValue(emptyStudioData);
    render(<StudioWorkspace currentUser={reviewUser} />);
    await openVideoPage();
    fireEvent.change(screen.getByLabelText("提示词"), {
      target: { value: "航拍乡墅庭院" },
    });
    fireEvent.click(screen.getByRole("button", { name: "生成视频" }));
    fireEvent.click(await findEnabledButton("确认费用并提交"));
    const refreshQuote = await screen.findByRole("button", {
      name: "重新获取视频报价",
    });
    expect(
      screen.getByRole("button", { name: "确认费用并提交" }),
    ).toBeDisabled();
    const original = api.createIndependentVideoTask.mock.calls[0]?.[0];
    expect(original).toMatchObject({
      quote_token: "qold",
      max_credits: 1800,
    });
    fireEvent.click(refreshQuote);
    expect(await screen.findByText(/2250 积分/)).toBeInTheDocument();
    expect(api.createIndependentVideoTask).toHaveBeenCalledTimes(1);
    fireEvent.click(await findEnabledButton("确认费用并提交"));
    await waitFor(() =>
      expect(api.createIndependentVideoTask).toHaveBeenCalledTimes(2),
    );
    expect(api.createIndependentVideoTask.mock.calls[1]?.[0]).toMatchObject({
      quote_token: "qnew",
      max_credits: 2250,
      idempotency_key: original.idempotency_key,
    });
  });

  it("视频报价失败时确认按钮不可用并可重新获取报价", async () => {
    api.getGenerationPriceQuote.mockRejectedValueOnce(
      new Error("视频报价暂不可用"),
    );
    live.loadStudioData.mockResolvedValue(emptyStudioData);
    render(<StudioWorkspace currentUser={reviewUser} />);
    await openVideoPage();
    fireEvent.change(screen.getByLabelText("提示词"), {
      target: { value: "航拍乡墅庭院" },
    });
    fireEvent.click(screen.getByRole("button", { name: "生成视频" }));

    expect(await screen.findByText("视频报价暂不可用")).toBeInTheDocument();
    const submit = screen.getByRole("button", { name: "确认费用并提交" });
    expect(submit).toBeDisabled();
    expect(api.createIndependentVideoTask).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "重新获取视频报价" }));
    expect(await screen.findByText(/1800 积分/)).toBeInTheDocument();
    expect(submit).toBeEnabled();
  });

  it("口播确认弹窗可改作品名并随任务提交", async () => {
    api.createOralTask.mockResolvedValue({ id: "oral-1", status: "QUEUED" });
    const { tasks, ...fixture } = createReviewData();
    live.loadStudioData.mockResolvedValue({
      ...fixture,
      taskFacts: taskFactsFixture(tasks),
    });
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createReviewState("oral")}
      />,
    );

    fireEvent.click(await findEnabledButton("生成口播视频"));
    expect(await screen.findByText("5.00 元/秒")).toBeInTheDocument();
    const titleInput = screen.getByRole("textbox", { name: "作品名称" });
    expect(titleInput).toHaveValue("张工 · 建房预算");
    fireEvent.change(titleInput, { target: { value: "乡墅口播 · 预算篇" } });
    fireEvent.click(await findEnabledButton("确认费用并提交"));

    await waitFor(() => expect(api.createOralTask).toHaveBeenCalledTimes(1));
    expect(api.createOralTask.mock.calls[0]?.[0]).toEqual(
      expect.objectContaining({ title: "乡墅口播 · 预算篇" }),
    );
  });

  it("口播报价失败时禁止提交并支持重试", async () => {
    api.getOralPrice
      .mockRejectedValueOnce(new Error("口播报价暂不可用"))
      .mockResolvedValueOnce({
        unit_price_fen: 500,
        estimated_credits: 500,
        quote_token: "qo500",
        quote_expires_at: Math.floor(Date.now() / 1000) + 300,
        max_credits: 500,
      });
    const { tasks, ...fixture } = createReviewData();
    live.loadStudioData.mockResolvedValue({
      ...fixture,
      taskFacts: taskFactsFixture(tasks),
    });
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createReviewState("oral")}
      />,
    );
    fireEvent.click(await findEnabledButton("生成口播视频"));

    expect(await screen.findByText("口播报价暂不可用")).toBeInTheDocument();
    const submit = screen.getByRole("button", { name: "确认费用并提交" });
    expect(submit).toBeDisabled();
    expect(api.createOralTask).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "重新获取口播报价" }));
    expect(await screen.findByText("5.00 元/秒")).toBeInTheDocument();
    expect(submit).toBeEnabled();
  });

  it("文案口播关闭字幕时不提交供应商字幕配置", async () => {
    api.createOralTask.mockResolvedValue({ id: "oral-1", status: "QUEUED" });
    const { tasks, ...fixture } = createReviewData();
    live.loadStudioData.mockResolvedValue({
      ...fixture,
      taskFacts: taskFactsFixture(tasks),
    });
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createReviewState("oral")}
      />,
    );

    fireEvent.click(await findEnabledButton("生成口播视频"));
    expect(await screen.findByText("5.00 元/秒")).toBeInTheDocument();
    fireEvent.click(await findEnabledButton("确认费用并提交"));

    await waitFor(() => expect(api.createOralTask).toHaveBeenCalledTimes(1));
    expect(api.createOralTask.mock.calls[0]?.[0]).not.toHaveProperty(
      "subtitle",
    );
  });

  it("文案口播开启字幕时提交供应商原生字幕配置", async () => {
    api.createOralTask.mockResolvedValue({ id: "oral-1", status: "QUEUED" });
    const { tasks, ...fixture } = createReviewData();
    live.loadStudioData.mockResolvedValue({
      ...fixture,
      taskFacts: taskFactsFixture(tasks),
    });
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createReviewState("oral")}
      />,
    );

    fireEvent.click(await screen.findByRole("button", { name: "添加" }));
    fireEvent.click(await findEnabledButton("生成口播视频"));
    expect(await screen.findByText("5.00 元/秒")).toBeInTheDocument();
    fireEvent.click(await findEnabledButton("确认费用并提交"));

    await waitFor(() => expect(api.createOralTask).toHaveBeenCalledTimes(1));
    expect(api.createOralTask.mock.calls[0]?.[0]).toEqual(
      expect.objectContaining({
        mode: "TTS",
        subtitle: {
          st_show: true,
          st_font_size: 30,
          st_primary_color: "#FFFFFF",
          st_outline_color: "#000000",
        },
      }),
    );
  });

  it("旧音频深链和云端草稿恢复均回到文案口播，不能以音频绕过终稿校验", async () => {
    window.history.replaceState(null, "", "#studio/oral-audio");
    const restored = createReviewState("oral").draft;
    restored.driverMode = "audio";
    restored.voiceId = undefined;
    restored.script.text = "";
    restored.script.confirmed = false;
    live.loadCloudDraft.mockResolvedValue({
      draft: restored,
      updatedAt: freshUpdatedAt(),
      revision: 1,
    });
    const { tasks, ...fixture } = createReviewData();
    live.loadStudioData.mockResolvedValue({
      ...fixture,
      taskFacts: taskFactsFixture(tasks),
    });
    render(<StudioWorkspace currentUser={reviewUser} />);

    fireEvent.click(await screen.findByRole("button", { name: RESTORE }));
    expect(
      await screen.findByRole("heading", { name: "口播文案" }),
    ).toBeInTheDocument();
    expect(window.location.hash).toBe("#studio/oral");
    expect(currentExtractionContext().state.draft.driverMode).toBe("text");
    expect(screen.getByRole("button", { name: "生成口播视频" })).toBeDisabled();
    act(() => currentExtractionContext().requestGeneration("数字人口播"));
    expect(screen.getByText("请先在文案工坊确认终稿")).toBeInTheDocument();

    await act(async () => {
      window.history.pushState(null, "", "#studio/materials");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    await act(async () => {
      window.history.pushState(null, "", "#studio/oral-audio");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    expect(currentExtractionContext().state.page).toBe("oral");
    expect(currentExtractionContext().state.draft.driverMode).toBe("text");
    expect(screen.getByRole("button", { name: "生成口播视频" })).toBeDisabled();
    expect(api.getOralPrice).not.toHaveBeenCalled();
    expect(api.createOralTask).not.toHaveBeenCalled();
  });

  it("旧本地音频快照按文案报价，确认费用后仅提交 TTS", async () => {
    api.createOralTask.mockResolvedValue({ id: "oral-1", status: "QUEUED" });
    const { tasks, ...fixture } = createReviewData();
    live.loadStudioData.mockResolvedValue({
      ...fixture,
      taskFacts: taskFactsFixture(tasks),
    });
    const initial = createReviewState("oral");
    // 模拟旧版本持久化快照：活动页面类型已不再允许该入口。
    initial.page = "oral-audio" as typeof initial.page;
    initial.draft.driverMode = "audio";
    initial.draft.subtitles = true;
    render(<StudioWorkspace currentUser={reviewUser} initialState={initial} />);

    fireEvent.click(await findEnabledButton("生成口播视频"));
    expect(currentExtractionContext().state).toMatchObject({
      page: "oral",
      draft: { driverMode: "text" },
    });
    expect(screen.queryByRole("button", { name: "已有音频" })).toBeNull();
    expect(await screen.findByText("5.00 元/秒")).toBeInTheDocument();
    expect(api.getOralPrice).toHaveBeenCalledWith({
      script_text: initial.draft.script.text,
    });
    expect(api.createOralTask).not.toHaveBeenCalled();
    fireEvent.click(await findEnabledButton("确认费用并提交"));

    await waitFor(() => expect(api.createOralTask).toHaveBeenCalledTimes(1));
    expect(api.createOralTask.mock.calls[0]?.[0]).toEqual(
      expect.objectContaining({
        mode: "TTS",
        voiceId: initial.draft.voiceId,
        scriptText: initial.draft.script.text,
        subtitle: expect.any(Object),
        quoteToken: "qo500",
        maxCredits: 500,
      }),
    );
    expect(api.createOralTask.mock.calls[0]?.[0]).not.toHaveProperty(
      "audioAssetId",
    );
  });

  it("旧口播响应不会关闭后来重新打开的生成弹窗", async () => {
    let resolveTask:
      | ((value: { id: string; status: string }) => void)
      | undefined;
    api.createOralTask.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveTask = resolve;
        }),
    );
    const { tasks, ...fixture } = createReviewData();
    live.loadStudioData.mockResolvedValue({
      ...fixture,
      taskFacts: taskFactsFixture(tasks),
    });
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createReviewState("oral")}
      />,
    );

    fireEvent.click(await screen.findByRole("button", { name: "添加" }));
    fireEvent.click(await findEnabledButton("生成口播视频"));
    const firstDialog = await screen.findByRole("dialog", {
      name: "生成确认 · 数字人口播",
    });
    expect(await screen.findByText("5.00 元/秒")).toBeInTheDocument();
    fireEvent.click(await findEnabledButton("确认费用并提交", firstDialog));
    fireEvent.click(within(firstDialog).getByRole("button", { name: "关闭" }));
    fireEvent.click(await findEnabledButton("生成口播视频"));
    expect(
      await screen.findByRole("dialog", { name: "生成确认 · 数字人口播" }),
    ).toBeInTheDocument();

    await act(async () => {
      resolveTask?.({ id: "oral-old-tts", status: "QUEUED" });
      await Promise.resolve();
    });

    expect(
      screen.getByRole("dialog", { name: "生成确认 · 数字人口播" }),
    ).toBeInTheDocument();
    expect(api.createOralTask.mock.calls[0]?.[0]).toEqual(
      expect.objectContaining({ mode: "TTS", subtitle: expect.any(Object) }),
    );
  });

  it("口播确认连续点击只创建一个任务", async () => {
    let resolveTask:
      | ((value: { id: string; status: string }) => void)
      | undefined;
    api.createOralTask.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveTask = resolve;
        }),
    );
    const { tasks, ...fixture } = createReviewData();
    live.loadStudioData.mockResolvedValue({
      ...fixture,
      taskFacts: taskFactsFixture(tasks),
    });
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createReviewState("oral")}
      />,
    );
    fireEvent.click(await findEnabledButton("生成口播视频"));
    expect(await screen.findByText("5.00 元/秒")).toBeInTheDocument();
    const submit = await findEnabledButton("确认费用并提交");

    fireEvent.click(submit);
    fireEvent.click(submit);

    expect(api.createOralTask).toHaveBeenCalledTimes(1);
    resolveTask?.({ id: "oral-1", status: "QUEUED" });
  });

  it("口播结果未知后重新报价仍重放原请求和幂等键", async () => {
    api.getOralPrice
      .mockResolvedValueOnce({
        unit_price_fen: 500,
        estimated_credits: 500,
        quote_token: "qo500",
        quote_expires_at: Math.floor(Date.now() / 1000) + 300,
        max_credits: 500,
      })
      .mockResolvedValueOnce({
        unit_price_fen: 600,
        estimated_credits: 600,
        quote_token: "qo600",
        quote_expires_at: Math.floor(Date.now() / 1000) + 300,
        max_credits: 600,
      });
    api.createOralTask
      .mockRejectedValueOnce(new Error("提交结果未知，请安全重试。"))
      .mockRejectedValueOnce(new Error("提交结果仍未知，请继续安全重试。"));
    const { tasks, ...fixture } = createReviewData();
    live.loadStudioData.mockResolvedValue({
      ...fixture,
      taskFacts: taskFactsFixture(tasks),
    });
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createReviewState("oral")}
      />,
    );
    const open = await findEnabledButton("生成口播视频");
    fireEvent.click(open);
    expect(await screen.findByText("5.00 元/秒")).toBeInTheDocument();
    fireEvent.click(await findEnabledButton("确认费用并提交"));
    expect(
      await screen.findByText("提交结果未知，请安全重试。"),
    ).toBeInTheDocument();
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "关闭",
      }),
    );

    fireEvent.click(open);
    expect(await screen.findByText("6.00 元/秒")).toBeInTheDocument();
    fireEvent.click(await findEnabledButton("确认费用并提交"));
    expect(
      await screen.findByText("提交结果仍未知，请继续安全重试。"),
    ).toBeInTheDocument();

    expect(api.createOralTask).toHaveBeenCalledTimes(2);
    expect(api.createOralTask.mock.calls[1]?.[0]).toEqual({
      ...api.createOralTask.mock.calls[0]?.[0],
      quoteToken: "qo600",
      maxCredits: 600,
    });
  });

  it("旧口播提交响应不会关闭后来重新打开的确认弹窗", async () => {
    let resolveTask:
      | ((value: { id: string; status: string }) => void)
      | undefined;
    api.createOralTask.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveTask = resolve;
        }),
    );
    const { tasks, ...fixture } = createReviewData();
    live.loadStudioData.mockResolvedValue({
      ...fixture,
      taskFacts: taskFactsFixture(tasks),
    });
    render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createReviewState("oral")}
      />,
    );
    const open = await findEnabledButton("生成口播视频");
    fireEvent.click(open);
    const firstDialog = await screen.findByRole("dialog", {
      name: "生成确认 · 数字人口播",
    });
    fireEvent.click(await findEnabledButton("确认费用并提交", firstDialog));
    fireEvent.click(within(firstDialog).getByRole("button", { name: "关闭" }));

    fireEvent.click(open);
    expect(
      await screen.findByRole("dialog", { name: "生成确认 · 数字人口播" }),
    ).toBeInTheDocument();

    await act(async () => {
      resolveTask?.({ id: "oral-old", status: "QUEUED" });
      await Promise.resolve();
    });

    expect(
      screen.getByRole("dialog", { name: "生成确认 · 数字人口播" }),
    ).toBeInTheDocument();
    fireEvent.click(await findEnabledButton("确认费用并提交"));
    expect(api.createOralTask).toHaveBeenCalledTimes(2);
    expect(api.createOralTask.mock.calls[1]).toEqual(
      api.createOralTask.mock.calls[0],
    );
  });

  it("同一账号提交口播后切换为审计员会静默丢弃迟到响应", async () => {
    let resolveTask:
      | ((value: { id: string; status: string }) => void)
      | undefined;
    api.createOralTask.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveTask = resolve;
        }),
    );
    const { tasks, ...fixture } = createReviewData();
    live.loadStudioData.mockResolvedValue({
      ...fixture,
      taskFacts: taskFactsFixture(tasks),
    });
    const view = render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createReviewState("oral")}
      />,
    );
    fireEvent.click(await findEnabledButton("生成口播视频"));
    const dialog = await screen.findByRole("dialog", {
      name: "生成确认 · 数字人口播",
    });
    fireEvent.click(await findEnabledButton("确认费用并提交", dialog));
    await waitFor(() => expect(api.createOralTask).toHaveBeenCalledOnce());
    const previousHash = window.location.hash;

    view.rerender(
      <StudioWorkspace
        currentUser={{
          ...reviewUser,
          display_name: "审计员",
          role: "auditor",
        }}
        initialState={createReviewState("oral")}
      />,
    );
    await act(async () => {
      resolveTask?.({ id: "oral-after-role-change", status: "QUEUED" });
      await Promise.resolve();
    });

    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByText(/口播任务已提交/)).toBeNull();
    expect(window.location.hash).toBe(previousHash);
  });

  it("旧口播请求的 finally 不会解锁角色往返后的新提交", async () => {
    const resolveTasks: Array<(value: { id: string; status: string }) => void> =
      [];
    api.createOralTask.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveTasks.push(resolve);
        }),
    );
    const { tasks, ...fixture } = createReviewData();
    live.loadStudioData.mockResolvedValue({
      ...fixture,
      taskFacts: taskFactsFixture(tasks),
    });
    const state = createReviewState("oral");
    const view = render(
      <StudioWorkspace currentUser={reviewUser} initialState={state} />,
    );
    fireEvent.click(await findEnabledButton("生成口播视频"));
    fireEvent.click(await findEnabledButton("确认费用并提交"));
    await waitFor(() => expect(api.createOralTask).toHaveBeenCalledOnce());

    view.rerender(
      <StudioWorkspace
        currentUser={{ ...reviewUser, role: "auditor" }}
        initialState={state}
      />,
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    view.rerender(
      <StudioWorkspace currentUser={reviewUser} initialState={state} />,
    );
    fireEvent.click(await findEnabledButton("生成口播视频"));
    fireEvent.click(await findEnabledButton("确认费用并提交"));
    await waitFor(() => expect(api.createOralTask).toHaveBeenCalledTimes(2));
    expect(screen.getByRole("button", { name: "提交中…" })).toBeDisabled();

    await act(async () => {
      resolveTasks[0]?.({ id: "oral-a", status: "QUEUED" });
      await Promise.resolve();
    });

    expect(screen.getByRole("button", { name: "提交中…" })).toBeDisabled();
    await act(async () => {
      resolveTasks[1]?.({ id: "oral-b", status: "QUEUED" });
      await Promise.resolve();
    });
  });

  it("工作区卸载后旧口播响应不会再跳转页面", async () => {
    live.loadPersonAssets.mockResolvedValue({ assets: [], errors: [] });
    let resolveTask:
      | ((value: { id: string; status: string }) => void)
      | undefined;
    api.createOralTask.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveTask = resolve;
        }),
    );
    const { tasks, ...fixture } = createReviewData();
    live.loadStudioData.mockResolvedValue({
      ...fixture,
      taskFacts: taskFactsFixture(tasks),
    });
    const view = render(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createReviewState("oral")}
      />,
    );
    fireEvent.click(await findEnabledButton("生成口播视频"));
    const dialog = await screen.findByRole("dialog", {
      name: "生成确认 · 数字人口播",
    });
    fireEvent.click(await findEnabledButton("确认费用并提交", dialog));
    await waitFor(() => expect(api.createOralTask).toHaveBeenCalledOnce());
    const previousHash = window.location.hash;
    view.unmount();

    await act(async () => {
      resolveTask?.({ id: "oral-after-unmount", status: "QUEUED" });
      await Promise.resolve();
    });

    expect(window.location.hash).toBe(previousHash);
  });

  it("确认弹窗展示按秒报价并可提交任务、预览区进入进度视图", async () => {
    api.getIndependentCapabilities.mockResolvedValue({
      extended_modes_enabled: true,
      t2v_enabled: true,
      i2v_enabled: true,
      r2v_enabled: true,
      last_frame_enabled: true,
      max_reference_images: 4,
      max_reference_videos: 3,
      max_reference_audios: 3,
      max_quantity: 4,
    });
    const submittedBatch = {
      id: "batch-video-1",
      project_id: null,
      creation_kind: "independent",
      stale: false,
      progress: { total_count: 1, terminal_count: 0, progress_percent: 0 },
      tasks: [],
    };
    api.createIndependentVideoTask.mockResolvedValue(submittedBatch);
    const runningTask = {
      id: "batch-video-1",
      type: "视频生成",
      title: "视频生成",
      status: "running",
      progress: 40,
      submitted: "2026-09-06 12:00:00",
    } as const;
    live.loadStudioData
      .mockResolvedValueOnce(emptyStudioData)
      .mockResolvedValue({
        ...emptyStudioData,
        taskFacts: { batches: [batchFixture(runningTask)] },
      });
    render(<StudioWorkspace currentUser={reviewUser} />);
    await openVideoPage();

    fireEvent.change(screen.getByLabelText("提示词"), {
      target: { value: "航拍乡墅庭院" },
    });
    fireEvent.click(screen.getByRole("button", { name: "生成视频" }));

    // 新草稿默认 15 秒，按每秒 120 积分报价。
    expect(await screen.findByText(/1800 积分/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "确认费用并提交" }));
    await waitFor(() =>
      expect(api.createIndependentVideoTask).toHaveBeenCalledTimes(1),
    );
    const input = api.createIndependentVideoTask.mock.calls[0][0] as {
      display_name: string;
      mode: string;
      prompt_text: string;
      output_duration_seconds: number;
      idempotency_key: string;
    };
    expect(input.mode).toBe("t2v");
    expect(input.output_duration_seconds).toBe(15);
    expect(input.display_name).toBe("未命名视频");
    expect(input.prompt_text).toBe("航拍乡墅庭院");
    expect(input.idempotency_key).toBeTruthy();

    // 提交后留在本页：预览区出现阶段进度（数据来自任务轮询）。
    expect(await screen.findByText("生成中")).toBeInTheDocument();
    expect(
      screen.getByRole("progressbar", { name: "生成进度" }),
    ).toBeInTheDocument();
  });

  it("参考生视频提交六段式正文与排除规则，不取文图那栏的稿子", async () => {
    const imageA = {
      id: "image-a",
      name: "外立面 A.jpg",
      kind: "image" as const,
      group: "参考素材",
      source: "素材库",
      saved: true,
    };
    live.loadStudioData.mockResolvedValue({
      ...emptyStudioData,
      assets: [imageA],
    });
    api.createIndependentVideoTask.mockResolvedValue({
      id: "batch-video-r2v",
      project_id: null,
      creation_kind: "independent",
      stale: false,
      progress: { total_count: 1, terminal_count: 0, progress_percent: 0 },
      tasks: [],
    });
    const initial = createState("reference");
    initial.draft.prompt = "文图模式的集成描述";
    initial.draft.referencePrompt = REF2VA_PROMPT;
    initial.draft.referenceIds = ["image-a"];
    render(<StudioWorkspace currentUser={reviewUser} initialState={initial} />);

    fireEvent.click(await findEnabledButton("生成视频"));
    fireEvent.click(await findEnabledButton("确认费用并提交"));
    await waitFor(() =>
      expect(api.createIndependentVideoTask).toHaveBeenCalledOnce(),
    );
    const input = api.createIndependentVideoTask.mock.calls[0][0] as {
      mode: string;
      prompt_text: string;
      reference_asset_ids: string[];
    };
    expect(input.mode).toBe("r2v");
    expect(input.reference_asset_ids).toEqual(["image-a"]);
    // 两条排除规则由客户端在提交时补进六段式正文：服务端只校验结构，
    // 少了它们源片的台词与字幕会被当成可复刻内容。
    expect(input.prompt_text).toBe(
      constrainReferenceVideoPrompt(REF2VA_PROMPT),
    );
    expect(input.prompt_text).toContain(REFERENCE_VIDEO_VISUAL_ONLY_RULE);
    expect(input.prompt_text).toContain(REFERENCE_VIDEO_DIALOGUE_RULE);
    expect(input.prompt_text).not.toContain("文图模式的集成描述");
  });

  it("旧视频提交响应不会覆盖新打开的确认上下文", async () => {
    api.getIndependentCapabilities.mockResolvedValue({
      extended_modes_enabled: true,
      t2v_enabled: true,
      i2v_enabled: true,
      r2v_enabled: true,
      last_frame_enabled: true,
      max_reference_images: 4,
      max_reference_videos: 3,
      max_reference_audios: 3,
      max_quantity: 4,
    });
    let resolveBatch:
      | ((value: { id: string; status: string; tasks: unknown[] }) => void)
      | undefined;
    api.createIndependentVideoTask.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveBatch = resolve;
        }),
    );
    live.loadStudioData.mockResolvedValue(emptyStudioData);
    render(<StudioWorkspace currentUser={reviewUser} />);
    await openVideoPage();
    fireEvent.change(screen.getByLabelText("提示词"), {
      target: { value: "航拍乡墅庭院" },
    });
    const open = screen.getByRole("button", { name: "生成视频" });
    fireEvent.click(open);
    const firstDialog = await screen.findByRole("dialog", {
      name: "生成确认 · 视频生成",
    });
    await screen.findByText(/1800 积分/);
    fireEvent.click(
      within(firstDialog).getByRole("button", { name: "确认费用并提交" }),
    );
    fireEvent.click(within(firstDialog).getByRole("button", { name: "关闭" }));

    fireEvent.click(open);
    expect(
      await screen.findByRole("dialog", { name: "生成确认 · 视频生成" }),
    ).toBeInTheDocument();

    await act(async () => {
      resolveBatch?.({ id: "batch-old", status: "QUEUED", tasks: [] });
      await Promise.resolve();
    });

    expect(
      screen.getByRole("dialog", { name: "生成确认 · 视频生成" }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "确认费用并提交" }));
    expect(api.createIndependentVideoTask).toHaveBeenCalledTimes(2);
    expect(api.createIndependentVideoTask.mock.calls[1]).toEqual(
      api.createIndependentVideoTask.mock.calls[0],
    );
  });

  it("旧视频请求的 finally 不会解锁角色往返后的新提交", async () => {
    api.getIndependentCapabilities.mockResolvedValue({
      extended_modes_enabled: true,
      t2v_enabled: true,
      i2v_enabled: true,
      r2v_enabled: true,
      last_frame_enabled: true,
      max_reference_images: 4,
      max_reference_videos: 3,
      max_reference_audios: 3,
      max_quantity: 4,
    });
    const resolveBatches: Array<
      (value: { id: string; status: string; tasks: unknown[] }) => void
    > = [];
    api.createIndependentVideoTask.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveBatches.push(resolve);
        }),
    );
    live.loadStudioData.mockResolvedValue(emptyStudioData);
    const view = render(<StudioWorkspace currentUser={reviewUser} />);
    await openVideoPage();
    fireEvent.change(screen.getByLabelText("提示词"), {
      target: { value: "航拍乡墅庭院" },
    });
    fireEvent.click(screen.getByRole("button", { name: "生成视频" }));
    fireEvent.click(
      await screen.findByRole("button", { name: "确认费用并提交" }),
    );
    await waitFor(() =>
      expect(api.createIndependentVideoTask).toHaveBeenCalledOnce(),
    );

    view.rerender(
      <StudioWorkspace currentUser={{ ...reviewUser, role: "auditor" }} />,
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    view.rerender(<StudioWorkspace currentUser={reviewUser} />);
    fireEvent.click(screen.getByRole("button", { name: "生成视频" }));
    fireEvent.click(
      await screen.findByRole("button", { name: "确认费用并提交" }),
    );
    await waitFor(() =>
      expect(api.createIndependentVideoTask).toHaveBeenCalledTimes(2),
    );
    expect(screen.getByRole("button", { name: "提交中…" })).toBeDisabled();

    await act(async () => {
      resolveBatches[0]?.({ id: "batch-a", status: "QUEUED", tasks: [] });
      await Promise.resolve();
    });

    expect(screen.getByRole("button", { name: "提交中…" })).toBeDisabled();
    await act(async () => {
      resolveBatches[1]?.({ id: "batch-b", status: "QUEUED", tasks: [] });
      await Promise.resolve();
    });
  });

  it("视频结果未知后价格变化不换键，业务参数变化才换键", async () => {
    api.getGenerationPriceQuote
      .mockImplementationOnce(async (input) => videoQuote(input))
      .mockImplementation(async (input) => videoQuote(input, 150));
    api.createIndependentVideoTask
      .mockRejectedValueOnce(new Error("提交结果未知，请安全重试。"))
      .mockRejectedValueOnce(new Error("提交结果仍未知，请继续安全重试。"))
      .mockResolvedValueOnce({ id: "batch-new-input", tasks: [] });
    live.loadStudioData.mockResolvedValue(emptyStudioData);
    render(<StudioWorkspace currentUser={reviewUser} />);
    await openVideoPage();
    const prompt = screen.getByLabelText("提示词");
    const open = screen.getByRole("button", { name: "生成视频" });
    fireEvent.change(prompt, { target: { value: "航拍乡墅庭院" } });
    fireEvent.click(open);
    expect(await screen.findByText(/1800 积分/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "确认费用并提交" }));
    expect(
      await screen.findByText("提交结果未知，请安全重试。"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("提交未成功确认，请核对任务及流水"),
    ).toBeInTheDocument();
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "关闭",
      }),
    );

    fireEvent.click(open);
    expect(await screen.findByText(/2250 积分/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "确认费用并提交" }));
    expect(
      await screen.findByText("提交结果仍未知，请继续安全重试。"),
    ).toBeInTheDocument();
    const firstRequest = api.createIndependentVideoTask.mock.calls[0]?.[0];
    const secondRequest = api.createIndependentVideoTask.mock.calls[1]?.[0];
    expect(secondRequest).toEqual({
      ...firstRequest,
      quote_token: "qv2250",
      max_credits: 2250,
    });

    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "关闭",
      }),
    );
    fireEvent.change(prompt, { target: { value: "夜景乡墅庭院" } });
    fireEvent.click(open);
    expect(await screen.findByText(/2250 积分/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "确认费用并提交" }));
    await waitFor(() =>
      expect(api.createIndependentVideoTask).toHaveBeenCalledTimes(3),
    );
    const thirdRequest = api.createIndependentVideoTask.mock.calls[2]?.[0];
    expect(thirdRequest.prompt_text).toBe("夜景乡墅庭院");
    expect(thirdRequest.idempotency_key).not.toBe(firstRequest.idempotency_key);
  });

  it("视频参数被拒绝时明确未创建任务且未扣费", async () => {
    api.createIndependentVideoTask.mockRejectedValueOnce(
      Object.assign(new Error("生成参数无效，请检查后重试"), {
        status: 422,
        code: "H3_REQUIRES_CLOUD_STORAGE",
      }),
    );
    live.loadStudioData.mockResolvedValue(emptyStudioData);
    render(<StudioWorkspace currentUser={reviewUser} />);
    await openVideoPage();
    fireEvent.change(screen.getByLabelText("提示词"), {
      target: { value: "庭院镜头" },
    });
    fireEvent.click(await findEnabledButton("生成视频"));
    fireEvent.click(await findEnabledButton("确认费用并提交"));
    expect(
      await screen.findByText("提交被拒绝 · 未创建任务 · 未扣费"),
    ).toBeInTheDocument();
    expect(api.createIndependentVideoTask).toHaveBeenCalledOnce();
  });

  it("提示词导入：从我的提示词一键回填", async () => {
    api.listUserSavedPrompts.mockResolvedValue([
      {
        id: "sp-1",
        project_id: "project-a",
        name: "庭院黄昏",
        prompt_text: "黄昏光线下的庭院推进镜头",
        created_at: "2026-09-06 12:00:00",
      },
    ]);
    live.loadStudioData.mockResolvedValue(emptyStudioData);
    render(<StudioWorkspace currentUser={reviewUser} />);
    await openVideoPage();

    fireEvent.click(screen.getByRole("button", { name: "导入提示词" }));
    fireEvent.click(await screen.findByText("庭院黄昏"));

    expect((screen.getByLabelText("提示词") as HTMLTextAreaElement).value).toBe(
      "黄昏光线下的庭院推进镜头",
    );
  });
});
