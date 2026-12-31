import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { Profiler, useCallback, useLayoutEffect, useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  MaterialItem,
  MaterialUsagesResponse,
  ViralDetailViewResponse,
  ViralVideoItem,
} from "../api";
import { measureStudio } from "../test/measureStudio";
import type {
  StudioContextValue,
  StudioPublishDraft,
  StudioState,
  StudioVideo,
} from "./types";

const {
  useStudio,
  createOralTask,
  createScriptFromAudioTask,
  getLatestScriptFromAudioTask,
  getLatestViralScriptFromAudioTask,
  getOralPrice,
  listOralAvatars,
  listOralVoices,
  fetchViralVideoMedia,
  fetchViralVideoStatistics,
  fetchViralVideo,
  openViralVideoDetail,
  getWorkspacePricing,
  createViralImportTask,
  getViralImportTask,
  listViralFavorites,
  listViralVideos,
  newViralSearchKey,
  refreshViralVideoResource,
  refreshViralVideoStatistics,
  downloadVideoToFile,
  fetchViralVideoSource,
  saveViralFavorite,
  removeViralFavorite,
  listMaterials,
  listTrainingMaterials,
  listMaterialGroups,
  listMaterialTags,
  bulkUpdateMaterials,
  createMaterialUploadIntent,
  uploadMaterial,
  completeMaterialUpload,
  putMaterial,
  updateMaterial,
  hideMaterial,
  downloadMaterialAsset,
  getAssetDownloadUrl,
  initiateReplicaPipeline,
  fetchReplicaPipeline,
  regenerateReplicaPipeline,
  confirmReplicaPipeline,
  quoteReplicaPipeline,
  findActiveReplicaPipeline,
  listReplicaPipelineCharacters,
  markReplicaGuideSeen,
  confirmFirstFrame,
  getMaterialBatchPreviews,
  getMaterialCachedPreview,
  getMaterialCacheUsage,
  getMaterialUsages,
  clearMaterialCache,
  evictMaterialCachedPreview,
  getStudioDraft,
  saveStudioDraft,
  resolveMaterials,
  createGenerationTaskPreviewUrl,
  createPublishRecord,
  optimizePublishCopy,
  fetchCoverStyles,
  generateCoverFromTemplate,
  listPublishRecords,
  cancelPublishRecord,
  retryPublishRecord,
  syncPublishRecord,
  deletePublishRecord,
} = vi.hoisted(() => ({
  useStudio: vi.fn(),
  createOralTask: vi.fn(),
  createScriptFromAudioTask: vi.fn(),
  getLatestScriptFromAudioTask: vi.fn(),
  getLatestViralScriptFromAudioTask: vi.fn(
    async (): Promise<import("../api").ScriptFromAudioTask | null> => null,
  ),
  getOralPrice: vi.fn(),
  listOralAvatars: vi.fn(),
  listOralVoices: vi.fn(),
  fetchViralVideoMedia: vi.fn(),
  fetchViralVideoStatistics: vi.fn(),
  fetchViralVideo: vi.fn(),
  openViralVideoDetail: vi.fn(),
  initiateReplicaPipeline: vi.fn(),
  fetchReplicaPipeline: vi.fn(),
  regenerateReplicaPipeline: vi.fn(),
  confirmReplicaPipeline: vi.fn(),
  quoteReplicaPipeline: vi.fn(),
  findActiveReplicaPipeline: vi.fn(
    async (): Promise<{
      pipelineId: string | null;
      blockingPipelineId?: string;
    }> => ({
      pipelineId: null,
    }),
  ),
  listReplicaPipelineCharacters: vi.fn(),
  markReplicaGuideSeen: vi.fn(async (previouslySeen: boolean) => ({
    show: !previouslySeen,
  })),
  confirmFirstFrame: vi.fn(async () => ({})),
  // 默认空报价表：卡片「查看详情」不显示积分（需要报价的用例自行打桩）。
  getWorkspacePricing: vi.fn(async () => ({
    version: 1,
    configured: true,
    config: null,
    prices: [] as unknown[],
    recharge_rounding: "按支付金额换算，向下取整到整数积分",
  })),
  createViralImportTask: vi.fn(),
  getViralImportTask: vi.fn(),
  listViralFavorites: vi.fn(),
  listViralVideos: vi.fn(),
  newViralSearchKey: vi.fn(() => "viral-search-key"),
  refreshViralVideoResource: vi.fn(),
  refreshViralVideoStatistics: vi.fn(),
  downloadVideoToFile: vi.fn(),
  fetchViralVideoSource: vi.fn(),
  saveViralFavorite: vi.fn(),
  removeViralFavorite: vi.fn(),
  listMaterials: vi.fn(),
  listMaterialGroups: vi.fn(
    async (): Promise<{ items: { name: string; count: number }[] }> => ({
      items: [],
    }),
  ),
  listMaterialTags: vi.fn(
    async (): Promise<{ tag: string; count: number }[]> => [],
  ),
  bulkUpdateMaterials: vi.fn(),
  createMaterialUploadIntent: vi.fn(),
  uploadMaterial: vi.fn(),
  completeMaterialUpload: vi.fn(),
  putMaterial: vi.fn(),
  updateMaterial: vi.fn(),
  hideMaterial: vi.fn(),
  downloadMaterialAsset: vi.fn(),
  getAssetDownloadUrl: vi.fn(),
  getMaterialBatchPreviews: vi.fn(),
  getMaterialCachedPreview: vi.fn(),
  getMaterialUsages: vi.fn(
    async (_materialId: string): Promise<MaterialUsagesResponse> => ({
      producer: { total: 0, items: [] },
      reference: { total: 0, items: [] },
    }),
  ),
  getMaterialCacheUsage: vi.fn(),
  clearMaterialCache: vi.fn(),
  evictMaterialCachedPreview: vi.fn(),
  listTrainingMaterials: vi.fn(async () => ({
    items: [
      {
        id: "tm-1",
        title: "三步完成爆款复刻",
        description: "新手必看的完整流程演示",
        tags: ["入门教程"],
        external_url: "https://example.com/replica",
        folder_id: "folder-1",
        created_at: "2026-11-01T02:00:00Z",
      },
      {
        id: "tm-2",
        title: "结算规则讲义",
        description: "",
        tags: ["结算"],
        external_url: "https://example.com/settlement",
        folder_id: "",
        created_at: "2026-11-01T01:00:00Z",
      },
    ],
    folders: [
      {
        id: "folder-1",
        title: "入门课程",
        parent_id: "",
        sort_order: 10,
        material_count: 1,
      },
    ],
    tag_facet: ["入门教程", "结算"],
    page: 1,
    page_size: 24,
    total: 2,
  })),
  getStudioDraft: vi.fn(
    async (): Promise<{
      revision: number;
      payload: { drafts: StudioPublishDraft[] };
    }> => ({ revision: 1, payload: { drafts: [] } }),
  ),
  saveStudioDraft: vi.fn(),
  resolveMaterials: vi.fn(
    async (): Promise<{ items: MaterialItem[] }> => ({ items: [] }),
  ),
  createGenerationTaskPreviewUrl: vi.fn(),
  createPublishRecord: vi.fn(),
  optimizePublishCopy: vi.fn(),
  fetchCoverStyles: vi.fn(),
  generateCoverFromTemplate: vi.fn(),
  listPublishRecords: vi.fn(async (): Promise<unknown[]> => []),
  cancelPublishRecord: vi.fn(),
  retryPublishRecord: vi.fn(),
  syncPublishRecord: vi.fn(),
  deletePublishRecord: vi.fn(),
}));
vi.mock("./context", () => ({ useStudio }));
vi.mock("../api", async (importOriginal) => ({
  getReplicaPreflight: vi.fn(async () => ({
    analysisCredits: 8,
    firstFrameCredits: 12,
    firstFrameQuantity: 3,
    transcribeCredits: 10,
  })),
  readShotConsistencyIssues: (await importOriginal<typeof import("../api")>())
    .readShotConsistencyIssues,
  createOralTask,
  createScriptFromAudioTask,
  getLatestScriptFromAudioTask,
  getLatestViralScriptFromAudioTask,
  getCopyExtractionQuote: vi.fn(async () => ({
    credits: 18,
    unit_credits: "0.1",
  })),
  getOralPrice,
  listOralAvatars,
  listOralVoices,
  customerVisibleErrorMessage: (cause: unknown, fallback: string) =>
    cause instanceof Error ? cause.message : fallback,
  fetchViralVideoMedia,
  fetchViralVideoStatistics,
  fetchViralVideo,
  openViralVideoDetail,
  initiateReplicaPipeline,
  fetchReplicaPipeline,
  findActiveReplicaPipeline,
  listReplicaPipelineCharacters,
  markReplicaGuideSeen,
  confirmFirstFrame,
  confirmReplicaPipeline,
  cancelReplicaPipeline: vi.fn(),
  quoteReplicaPipeline,
  getRegenerationQuote: vi.fn(async () => ({ estimated_credits: 20 })),
  regenerateReplicaPipeline,
  quoteReplicaTotal: vi.fn(async () => ({
    analysisCredits: 8,
    firstFrameCredits: 12,
    firstFrameQuantity: 3,
    generationCredits: 30,
    totalCredits: 50,
    durationSeconds: 15,
    quoteToken: "total-quote-token",
    quoteExpiresAt: 2_000_000_000,
  })),
  replicaPipelineIdempotencyKey: (accountId: string, p: string, n: string) =>
    `replica-pipeline:${accountId}:${p}:${n}`,
  getWorkspacePricing,
  createViralImportTask,
  getViralImportTask,
  listViralFavorites,
  listViralVideos,
  newViralSearchKey,
  refreshViralVideoResource,
  refreshViralVideoStatistics,
  downloadVideoToFile,
  fetchViralVideoSource,
  saveViralFavorite,
  removeViralFavorite,
  listMaterials,
  listTrainingMaterials,
  listMaterialGroups,
  listMaterialTags,
  bulkUpdateMaterials,
  createMaterialUploadIntent,
  uploadMaterial,
  completeMaterialUpload,
  putMaterial,
  updateMaterial,
  hideMaterial,
  downloadMaterialAsset,
  getAssetDownloadUrl,
  getMaterialBatchPreviews,
  getMaterialCachedPreview,
  getMaterialCacheUsage,
  getMaterialUsages,
  clearMaterialCache,
  evictMaterialCachedPreview,
  getStudioDraft,
  saveStudioDraft,
  resolveMaterials,
  createGenerationTaskPreviewUrl,
  createPublishRecord,
  optimizePublishCopy,
  fetchCoverStyles,
  generateCoverFromTemplate,
  listPublishRecords,
  cancelPublishRecord,
  retryPublishRecord,
  syncPublishRecord,
  deletePublishRecord,
}));
const publishAccounts = vi.hoisted(() => ({
  canUseLocalPublishAccounts: vi.fn(() => false),
  listCloudPublishAccounts: vi.fn(async () => [] as unknown[]),
  listLocalPublishAccounts: vi.fn(async () => [] as unknown[]),
  openLocalPublishAccount: vi.fn(),
}));
vi.mock("./localPublishAccounts", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  ...publishAccounts,
}));
// 落实 §6.3 后「只播本地已缓存的视频」，而 jsdom 里 cacheAvailable() 恒为 false、
// viralCacheLocalUrl 恒返回 null —— 也就是单测里没有任何视频能播。因此只覆写
// 这两个碰 Tauri 的函数，其余（比例换算、角标文案、key 等）沿用真实实现：
// 默认 null 表示「未缓存」，需要测播放的用例自行 mockResolvedValue 一个地址。
const viralCacheBridge = vi.hoisted(() => ({
  viralCacheLocalUrl: vi.fn<
    (platform: string, videoId: string) => Promise<string | null>
  >(async () => null),
  ensureViralCacheForVideo: vi.fn(async () => {}),
  awaitViralCacheReady: vi.fn(async () => {}),
  // 本地缓存回收：真实实现要经过 Tauri，这里只验证接线（保留集算得对不对）。
  reclaimViralCache: vi.fn<
    (
      platform: string,
      retain: { platform: string; videoId: string }[],
    ) => Promise<string[]>
  >(async () => []),
  // 桌面端判定：jsdom 里恒为 false（走 Web 的服务端拉取链路），
  // 需要验证桌面链路的用例自行 mockReturnValue(true)。
  cacheAvailable: vi.fn(() => false),
}));
vi.mock("./viralCache", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  ...viralCacheBridge,
}));
// Tauri 边界：只覆写判定与两个桥接口。默认真实行为（jsdom 不在 Tauri 内）一致，
// 需要走真实缓存 hook 的用例再打开 isTauri，否则 hook 内部的 cacheAvailable()
// 会一路短路（模块内部调用不走上面的替身）。
const tauriNative = vi.hoisted(() => ({
  isTauri: vi.fn(() => false),
  invoke: vi.fn(async (command: string) =>
    command === "viral_cache_status" ? [] : undefined,
  ),
  listen: vi.fn(async () => () => {}),
}));
vi.mock("@tauri-apps/api/core", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  isTauri: tauriNative.isTauri,
  invoke: tauriNative.invoke,
  // 缓存文件用 asset 协议播放，路径拼装保持真实实现即可。
}));
vi.mock("@tauri-apps/api/event", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  listen: tauriNative.listen,
}));
// 素材库上传音频要先探测时长（服务端要求音频声明用途与时长）。jsdom 没有
// <audio> 解码与 URL.createObjectURL，因此只覆写探测函数，其余 live 实现保持真实。
const liveMediaProbes = vi.hoisted(() => ({
  readAudioDuration: vi.fn<() => Promise<number>>(),
}));
vi.mock("./live", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  ...liveMediaProbes,
}));
// 组件现在统一走 putMaterial。默认实现沿用旧的「传输 → 完成」两步，
// 这样既有用例针对 uploadMaterial / completeMaterialUpload 打的桩仍然生效；
// 需要覆盖复用路径的用例可以直接给 putMaterial 打桩（beforeEach 会复位到此实现）。
const defaultPutMaterial = async (
  intent: Parameters<typeof putMaterial>[0],
  file: Parameters<typeof putMaterial>[1],
  onProgress: Parameters<typeof putMaterial>[2],
) => {
  await uploadMaterial(intent, file, onProgress);
  return completeMaterialUpload(intent.asset_id);
};
putMaterial.mockImplementation(defaultPutMaterial);

class IntersectionObserverStub {
  observe() {}
  disconnect() {}
  unobserve() {}
  takeRecords() {
    return [];
  }
}
vi.stubGlobal("IntersectionObserver", IntersectionObserverStub);

import { saveReplicaPreference } from "./AdaptiveReplicaSetup";
import {
  AdaptiveReplicaControl,
  MaterialsPage,
  PublishPage,
  parsePublishDrafts,
  ViralCard,
  ViralDetailPage,
  ViralFavoriteButton,
  ViralPage,
  visiblePageButtons,
} from "./ContentPages";
import { readAudioDuration } from "./live";
import { PUBLISH_ACCOUNTS_CHANGED } from "./localPublishAccounts";
import { OralReplicaControl } from "./OralReplicaControl";
import { navigateStudioState } from "./state";

describe("素材分页窗口化", () => {
  it("页数不超过 7 时完整展示页码", () => {
    expect(visiblePageButtons(1, 3)).toEqual([1, 2, 3]);
    expect(visiblePageButtons(3, 7)).toEqual([1, 2, 3, 4, 5, 6, 7]);
  });

  it("页数较多时折叠为省略号并始终保留首末页与当前页邻域", () => {
    expect(visiblePageButtons(1, 13)).toEqual([1, 2, "…", 13]);
    expect(visiblePageButtons(2, 13)).toEqual([1, 2, 3, "…", 13]);
    expect(visiblePageButtons(7, 13)).toEqual([1, "…", 6, 7, 8, "…", 13]);
    expect(visiblePageButtons(13, 13)).toEqual([1, "…", 12, 13]);
  });
});

function finishAdaptiveGuide() {
  const guide = within(
    screen.getByRole("dialog", { name: "一键复刻使用教程" }),
  );
  fireEvent.click(guide.getByRole("button", { name: "下一步" }));
  expect(guide.getByText(/AI 视频选已发布的人物场景形象/)).toBeInTheDocument();
  fireEvent.click(guide.getByRole("button", { name: "下一步" }));
  fireEvent.click(guide.getByRole("button", { name: "知道了" }));
}

function studio(
  overrides: Partial<StudioContextValue> = {},
): StudioContextValue {
  return {
    state: {
      page: "viral",
      draft: {
        id: "draft-1",
        selectedShotId: "shot-1",
        script: {
          id: "script-1",
          title: "",
          original: "",
          text: "",
          version: 1,
          confirmed: false,
        },
        prompt: "",
        referenceIds: [],
        resolution: "768P",
        ratio: "16:9",
        duration: 4,
        count: 1,
        frameConfirmed: false,
        style: "standard",
        subtitles: false,
        quoteRevision: 1,
      },
      savedScripts: [],
      favorites: [],
    },
    data: {
      people: [],
      assets: [
        {
          id: "audio-1",
          name: "张工讲预算.wav",
          kind: "audio",
          group: "口播音频",
          source: "素材库",
          saved: true,
          personId: "person-1",
        },
      ],
      videos: [
        {
          id: "dy-1",
          title: "农村建房预算，别只盯着主体",
          author: "乡墅建房笔记",
          platform: "抖音",
          category: "建房预算",
          poster: "/studio/demo.jpg",
          duration: "01:28",
          likes: 18000,
          collections: 842,
          shares: 326,
          description: "主体之外，门窗、水电、防水和庭院也要列进预算清单。",
          platformKey: "douyin",
          nativeId: "native-dy-1",
          homepageFeatured: true,
          pushedAt: "2026-09-30T00:00:00Z",
          availability: "available",
          verified: true,
          tags: ["农村自建房", "建房预算"],
          hasPlayableAudio: true,
        },
        {
          id: "wx-1",
          title: "新中式庭院的三个细节",
          author: "庭院设计老周",
          platform: "视频号",
          category: "庭院案例",
          poster: "/studio/demo-2.jpg",
          duration: "01:12",
          likes: 9800,
          collections: 430,
          shares: 92,
          description: "从动线、植物和夜景灯光说庭院。",
          platformKey: "wechat_channels",
          nativeId: "native-wx-1",
          homepageFeatured: true,
          pushedAt: "2026-09-30T00:00:00Z",
          availability: "available",
          publishedDisplay: "3天前",
          likeDisplay: "1.2万",
          tags: ["庭院案例", "别墅设计"],
          hasPlayableAudio: false,
        },
      ],
      tasks: [],
      projects: [],
      errors: [],
      materials: [],
      loading: false,
      stats: null,
    },
    review: true,
    user: {} as StudioContextValue["user"],
    navigate: vi.fn(),
    patchDraft: vi.fn(),
    patchState: vi.fn(),
    // 详情和列表从同一份视频数据读取，模拟工作台对子页面更新的提交。
    updateData: vi.fn((update) => {
      const current = useStudio();
      if (
        current.state.page === "viral-detail" ||
        current.state.selectedVideoId
      )
        current.data = update(current.data);
    }),
    notify: vi.fn(),
    openPicker: vi.fn(),
    openLive: vi.fn(),
    requestGeneration: vi.fn(),
    saveDraft: vi.fn(),
    discardSavedDraft: vi.fn(),
    confirmFinalDraft: vi.fn(),
    extractScriptFromUpload: vi.fn(),
    refresh: vi.fn(),
    ...overrides,
  };
}

function material(
  id: string,
  overrides: Partial<MaterialItem> = {},
): MaterialItem {
  return {
    id: `asset:${id}`,
    owner_user_id: "employee_1",
    asset_id: id,
    generation_task_id: null,
    project_id: null,
    person_id: null,
    tags: [],
    title: `${id}.png`,
    group: "我的上传",
    media_type: "image",
    source: "upload",
    status: "ready",
    delivery: "stored",
    content_type: "image/png",
    size_bytes: 1024,
    duration_seconds: null,
    created_at: "2026-09-08 10:00:00",
    hidden: false,
    saved: true,
    composite: false,
    allowed_uses: [],
    allowed_actions: ["preview", "download", "rename", "hide"],
    ...overrides,
  };
}

function StatefulViralPage({ value }: { value: StudioContextValue }) {
  const [data, setData] = useState(value.data);
  const updateData = useCallback(
    (update: Parameters<StudioContextValue["updateData"]>[0]) =>
      setData((current) => ({ ...current, ...update(current) })),
    [],
  );
  useStudio.mockReturnValue({
    ...value,
    data,
    updateData,
  });
  return <ViralPage />;
}

function StatefulPublishPage({ value }: { value: StudioContextValue }) {
  const [state, setState] = useState(value.state);
  const [data, setData] = useState(value.data);
  const patchState = useCallback(
    (patch: Partial<StudioState>) => {
      value.patchState(patch);
      setState((current) => ({ ...current, ...patch }));
    },
    [value.patchState],
  );
  const updateData = useCallback(
    (update: Parameters<StudioContextValue["updateData"]>[0]) => {
      value.updateData(update);
      setData((current) => ({ ...current, ...update(current) }));
    },
    [value.updateData],
  );
  useStudio.mockReturnValue({ ...value, state, data, patchState, updateData });
  return <PublishPage />;
}

function RenderWindowTrigger({ onLayout }: { onLayout?: () => void }) {
  useLayoutEffect(() => onLayout?.(), [onLayout]);
  return <ViralPage />;
}

function DetailRenderWindowTrigger({ onLayout }: { onLayout?: () => void }) {
  useLayoutEffect(() => onLayout?.(), [onLayout]);
  return <ViralDetailPage />;
}

function FavoriteRenderWindowTrigger({
  onLayout,
  onSavedChange,
}: {
  onLayout?: () => void;
  onSavedChange: (saved: boolean) => void;
}) {
  useLayoutEffect(() => onLayout?.(), [onLayout]);
  return (
    <ViralFavoriteButton
      video={studio().data.videos[0]}
      savedFromServer={false}
      onSavedChange={onSavedChange}
    />
  );
}

function viralDetailView(
  item: ViralVideoItem,
  billing: Partial<ViralDetailViewResponse["billing"]> = {},
) {
  return {
    item,
    billing: {
      charged: 0,
      unit: "call",
      deduped: true,
      billable: true,
      ...billing,
    },
  };
}

function viralItem(index: number, overrides: Partial<ViralVideoItem> = {}) {
  return {
    platform: "douyin" as const,
    videoId: `native-dy-${index}`,
    homepageFeatured: true,
    // 夹具代表管理员已发布的内容，私有导入与历史未发布条目需显式清空推送标记。
    pushedAt: "2026-09-30T00:00:00Z",
    category: "建房预算",
    title: `乡墅参考 ${index}`,
    author: "乡墅建房笔记",
    authorAvatar: null,
    verified: false,
    coverUrl: null,
    durationMs: 30_000,
    likes: 100 - index,
    comments: 1,
    shares: 2,
    collects: 3,
    publishedAt: 1_788_600_000 - index,
    publishedDisplay: null,
    likeDisplay: String(100 - index),
    tags: [],
    hasPlayableAudio: true,
    playUrl: null,
    isFavorite: false,
    availability: "available" as const,
    ...overrides,
  };
}

/** 未提供互动统计的卡片保留缺值，不能伪装成真实的 0。 */
function missingWechatVideo(): StudioVideo {
  const base = studio();
  return {
    ...base.data.videos[1],
    likes: null,
    likeDisplay: null,
    comments: null,
    shares: null,
    collections: null,
  };
}

describe("V1.4 内容与运营页面", () => {
  it.each([true, false])(
    "发布条目到期先移出，刷新失败也不保留（首页：%s）",
    async (homepageFeatured) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      vi.setSystemTime(new Date("2026-10-01T12:00:00Z"));
      try {
        // 客户本机时钟比服务器快1小时，排期仍按服务器窗口。
        listViralVideos
          .mockResolvedValueOnce({
            items: [
              viralItem(1, {
                title: "到期专题",
                homepageFeatured,
                homepageEndsAt: "2026-10-01T11:00:02Z",
              }),
            ],
            serverTime: "2026-10-01T11:00:00Z",
            nextChangeAt: null,
          })
          .mockRejectedValue(new Error("离线"));
        const base = studio();
        render(
          <StatefulViralPage
            value={studio({
              review: false,
              data: { ...base.data, videos: [] },
            })}
          />,
        );
        await screen.findByText("到期专题");
        await act(async () => {
          await vi.advanceTimersByTimeAsync(1_000);
        });
        expect(screen.getByText("到期专题")).toBeInTheDocument();
        await act(async () => {
          await vi.advanceTimersByTimeAsync(1_050);
        });
        expect(screen.queryByText("到期专题")).toBeNull();
        expect(listViralVideos).toHaveBeenCalledTimes(2);
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it.each([true, false])(
    "空页按下一上线边界展示发布条目（首页：%s）",
    async (homepageFeatured) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      vi.setSystemTime(new Date("2026-10-01T12:00:00Z"));
      try {
        listViralVideos
          .mockResolvedValueOnce({
            items: [],
            serverTime: "2026-10-01T12:00:00Z",
            nextChangeAt: "2026-10-01T12:00:02Z",
          })
          .mockResolvedValue({
            items: [
              viralItem(2, {
                title: "新上线专题",
                homepageFeatured,
                homepageStartsAt: "2026-10-01T12:00:02Z",
              }),
            ],
          });
        const base = studio();
        render(
          <StatefulViralPage
            value={studio({
              review: false,
              data: { ...base.data, videos: [] },
            })}
          />,
        );
        await act(async () => {
          await vi.advanceTimersByTimeAsync(50);
        });
        expect(screen.queryByText("新上线专题")).toBeNull();
        await act(async () => {
          await vi.advanceTimersByTimeAsync(2_050);
        });
        expect(screen.getByText("新上线专题")).toBeInTheDocument();
        expect(listViralVideos).toHaveBeenCalledTimes(2);
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it("默认首页保留低赞置首与跨页同序结果，不再二次按点赞排序", async () => {
    const base = studio();
    const first = base.data.videos[0];
    listViralVideos.mockReturnValue(new Promise(() => {}));
    const value = studio({
      review: false,
      data: {
        ...base.data,
        videos: [
          {
            ...first,
            id: "rank-low",
            title: "编排首位低赞",
            likes: 1,
            homepageRank: 1,
            homepageFeatured: true,
          },
          {
            ...first,
            id: "rank-high",
            title: "编排次位高赞",
            likes: 999,
            homepageRank: 2,
            homepageFeatured: true,
          },
          {
            ...first,
            id: "rank-tie",
            title: "服务端同序后条",
            likes: 1000,
            homepageRank: 2,
            homepageFeatured: true,
          },
        ],
      },
    });
    render(<StatefulViralPage value={value} />);
    const names = screen
      .getAllByText(/编排首位低赞|编排次位高赞|服务端同序后条/)
      .map((x) => x.textContent);
    expect(names).toEqual(["编排首位低赞", "编排次位高赞", "服务端同序后条"]);
  });

  beforeEach(() => {
    window.sessionStorage.clear();
    useStudio.mockReset();
    fetchViralVideoMedia.mockReset();
    // §6.3 之后只有本地已缓存的视频可播：默认「未缓存」，需要测播放的用例
    // 自行 mockResolvedValue 一个地址。
    viralCacheBridge.viralCacheLocalUrl.mockReset();
    viralCacheBridge.viralCacheLocalUrl.mockResolvedValue(null);
    viralCacheBridge.ensureViralCacheForVideo.mockReset();
    viralCacheBridge.ensureViralCacheForVideo.mockResolvedValue(undefined);
    viralCacheBridge.awaitViralCacheReady.mockReset();
    viralCacheBridge.awaitViralCacheReady.mockResolvedValue(undefined);
    viralCacheBridge.reclaimViralCache.mockReset();
    viralCacheBridge.reclaimViralCache.mockResolvedValue([]);
    viralCacheBridge.cacheAvailable.mockReset();
    viralCacheBridge.cacheAvailable.mockReturnValue(false);
    tauriNative.isTauri.mockReset();
    tauriNative.isTauri.mockReturnValue(false);
    fetchViralVideoSource.mockReset();
    downloadVideoToFile.mockReset();
    refreshViralVideoResource.mockReset();
    refreshViralVideoStatistics.mockReset();
    fetchViralVideoStatistics.mockReset();
    fetchViralVideo.mockReset();
    openViralVideoDetail.mockReset();
    // mockReset 会清掉实现：补回「空报价表」默认值，列表用例不需要逐个打桩。
    getWorkspacePricing.mockReset();
    getWorkspacePricing.mockImplementation(async () => ({
      version: 1,
      configured: true,
      config: null,
      prices: [] as unknown[],
      recharge_rounding: "按支付金额换算，向下取整到整数积分",
    }));
    createViralImportTask.mockReset();
    getViralImportTask.mockReset();
    initiateReplicaPipeline.mockReset();
    findActiveReplicaPipeline
      .mockReset()
      .mockResolvedValue({ pipelineId: null });
    listViralFavorites.mockReset();
    listViralVideos.mockReset();
    // mockReset 会清掉实现，幂等键生成器要补回默认值。
    newViralSearchKey.mockReset();
    newViralSearchKey.mockImplementation(() => "viral-search-key");
    saveViralFavorite.mockReset();
    removeViralFavorite.mockReset();
    listViralVideos.mockResolvedValue({
      platform: "douyin",
      sort: "hot",
      categories: [],
      items: [],
      fetchedAt: null,
      hasMore: false,
      nextCursor: null,
      total: 0,
    });
    listViralFavorites.mockResolvedValue({ items: [], total: 0 });
    saveViralFavorite.mockResolvedValue({ isFavorite: true });
    removeViralFavorite.mockResolvedValue({ isFavorite: false });
    createViralImportTask.mockResolvedValue({
      taskId: "import-1",
      status: "SUCCEEDED",
      projectId: "project-1",
      sourceAssetId: "asset-1",
      mediaKind: "video",
      canTranscribe: true,
      canAnalyze: true,
    });
    window.history.replaceState(null, "", "/");
    listTrainingMaterials.mockReset();
    // mockReset 清实现：补回培训素材默认页（空态/错误用例自行覆盖）。
    listTrainingMaterials.mockResolvedValue({
      items: [
        {
          id: "tm-1",
          title: "三步完成爆款复刻",
          description: "新手必看的完整流程演示",
          tags: ["入门教程"],
          external_url: "https://example.com/replica",
          folder_id: "folder-1",
          created_at: "2026-11-01T02:00:00Z",
        },
        {
          id: "tm-2",
          title: "结算规则讲义",
          description: "",
          tags: ["结算"],
          external_url: "https://example.com/settlement",
          folder_id: "",
          created_at: "2026-11-01T01:00:00Z",
        },
      ],
      folders: [
        {
          id: "folder-1",
          title: "入门课程",
          parent_id: "",
          sort_order: 10,
          material_count: 1,
        },
      ],
      tag_facet: ["入门教程", "结算"],
      page: 1,
      page_size: 24,
      total: 2,
    });
    listMaterials.mockReset();
    listMaterialGroups.mockReset().mockResolvedValue({ items: [] });
    listMaterialTags.mockReset().mockResolvedValue([]);
    bulkUpdateMaterials.mockReset();
    createMaterialUploadIntent.mockReset();
    uploadMaterial.mockReset();
    completeMaterialUpload.mockReset();
    putMaterial.mockReset().mockImplementation(defaultPutMaterial);
    updateMaterial.mockReset();
    hideMaterial.mockReset();
    vi.mocked(readAudioDuration).mockReset();
    downloadMaterialAsset.mockReset();
    getAssetDownloadUrl.mockReset();
    getMaterialCachedPreview
      .mockReset()
      .mockImplementation(async (_userId, assetId) => ({
        ...(await getAssetDownloadUrl(assetId)),
        cached: false,
        release: vi.fn(),
      }));
    getMaterialBatchPreviews
      .mockReset()
      .mockImplementation(
        async (
          _userId: string,
          entries: { id: string; populate: boolean }[],
        ) => {
          const previews: Record<
            string,
            { url: string; cached: boolean; release: () => unknown }
          > = {};
          for (const entry of entries) {
            previews[entry.id] = {
              ...(await getAssetDownloadUrl(entry.id)),
              cached: false,
              release: vi.fn(),
            };
          }
          return { previews, thumbnails: {} };
        },
      );
    getMaterialUsages.mockReset().mockResolvedValue({
      producer: { total: 0, items: [] },
      reference: { total: 0, items: [] },
    });
    getMaterialCacheUsage.mockReset().mockResolvedValue({
      bytes: 0,
      limitBytes: 256 * 1024 * 1024,
      available: true,
    });
    clearMaterialCache.mockReset().mockResolvedValue(undefined);
    evictMaterialCachedPreview.mockReset().mockResolvedValue(undefined);
    createGenerationTaskPreviewUrl.mockReset();
    getAssetDownloadUrl.mockResolvedValue({
      url: "https://storage.test/material",
    });
    createGenerationTaskPreviewUrl.mockResolvedValue(
      "https://provider.test/direct-result.mp4",
    );
  });

  it("爆款卡片主操作统一为详情和下载视频并保留收藏", () => {
    const value = studio();
    useStudio.mockReturnValue(value);
    const view = render(<ViralPage />);
    fireEvent.click(screen.getByRole("tab", { name: "视频号 30" }));
    expect(screen.getByText("新中式庭院的三个细节")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: "抖音 20" }));
    fireEvent.click(
      screen.getByRole("button", { name: "收藏 农村建房预算，别只盯着主体" }),
    );
    expect(value.patchState).toHaveBeenCalledWith({ favorites: ["dy-1"] });
    fireEvent.click(
      screen.getByRole("button", {
        name: "下载视频 农村建房预算，别只盯着主体",
      }),
    );
    // 审核示例只演示交互，不执行真实下载。
    expect(value.notify).toHaveBeenCalledWith("审核模式仅演示，不执行下载");
    // 一键复刻爆款常驻（用户拍板 2026-11-15）：按时长在详情页意图里分流，
    // 卡片不再按 4–30s 门槛隐藏入口。
    for (const actions of view.container.querySelectorAll(
      ".content-card-actions",
    )) {
      expect(
        [...actions.querySelectorAll("button")].map(
          (button) => button.textContent,
        ),
      ).toEqual(["一键复刻爆款", "提取文案", "查看详情", "下载视频"]);
    }
  });

  it("我的收藏读取当前平台并通过真实素材导入提取文案", async () => {
    const base = studio();
    const value = studio({
      review: false,
      data: { ...base.data, videos: [] },
    });
    listViralFavorites.mockResolvedValue({
      items: [
        {
          platform: "douyin",
          videoId: "favorite-native-1",
          pushedAt: "2026-09-30T00:00:00Z",
          category: "庭院案例",
          title: "已收藏的庭院视频",
          author: "乡墅作者",
          authorAvatar: null,
          verified: false,
          coverUrl: null,
          durationMs: 16_000,
          likes: 123,
          comments: 4,
          shares: 5,
          collects: 6,
          publishedAt: 1_788_600_000,
          publishedDisplay: "1天前",
          likeDisplay: "123",
          tags: ["庭院"],
          hasPlayableAudio: true,
          playUrl: null,
          isFavorite: true,
          availability: "available",
        },
      ],
      total: 1,
      hasMore: false,
      nextCursor: null,
    });
    useStudio.mockReturnValue(value);
    const view = render(<ViralPage />);

    fireEvent.click(screen.getByRole("tab", { name: "我的收藏" }));

    await waitFor(() =>
      expect(listViralFavorites).toHaveBeenCalledWith({
        platform: "douyin",
        limit: 12,
      }),
    );
    const update = vi.mocked(value.updateData).mock.calls.at(-1)?.[0];
    expect(update?.(value.data).videos).toEqual([
      expect.objectContaining({
        nativeId: "favorite-native-1",
        title: "已收藏的庭院视频",
      }),
    ]);
    useStudio.mockReturnValue({
      ...value,
      data: update?.(value.data) ?? value.data,
    });
    view.rerender(<ViralPage />);
    // 16 秒在 4–30s 复刻门槛内：卡片主 CTA（一键复刻）随列表数据渲染；
    // 提取文案仍经详情页意图发起。
    expect(
      screen.getByRole("button", { name: "一键复刻爆款：已收藏的庭院视频" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "收藏 已收藏的庭院视频" }),
    ).toHaveAttribute("aria-pressed", "true");
    // 提取文案入口在详情页：从收藏卡片进入详情后再发起。
    fireEvent.click(screen.getByRole("button", { name: "查看详情" }));
    expect(value.navigate).toHaveBeenCalledWith(
      "viral-detail",
      expect.objectContaining({ selectedVideoId: "douyin-favorite-native-1" }),
    );
  });

  it("收藏列表跨过服务端到期边界立即移出，刷新失败也不恢复过期内容", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.setSystemTime(new Date("2026-10-01T12:00:00Z"));
    try {
      const base = studio();
      listViralVideos.mockResolvedValue({
        items: [],
        serverTime: "2026-10-01T11:00:00Z",
        nextChangeAt: null,
      });
      listViralFavorites
        .mockResolvedValueOnce({
          items: [
            viralItem(51, {
              title: "即将到期的收藏",
              homepageFeatured: false,
              isFavorite: true,
              homepageEndsAt: "2026-10-01T11:00:02Z",
            }),
          ],
          hasMore: false,
          total: 1,
          serverTime: "2026-10-01T11:00:00Z",
          nextChangeAt: "2026-10-01T11:00:02Z",
        })
        .mockRejectedValue(new Error("刷新暂时离线"));
      render(
        <StatefulViralPage
          value={studio({ review: false, data: { ...base.data, videos: [] } })}
        />,
      );
      await act(async () => Promise.resolve());
      fireEvent.click(screen.getByRole("tab", { name: "我的收藏" }));
      await screen.findByText("即将到期的收藏");
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1_000);
      });
      expect(screen.getByText("即将到期的收藏")).toBeInTheDocument();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1_050);
      });
      expect(screen.queryByText("即将到期的收藏")).toBeNull();
      expect(listViralFavorites).toHaveBeenCalledTimes(2);
      expect(refreshViralVideoStatistics).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it.each(["首屏", "下一页"])(
    "收藏%s回执晚于到期时间到达时不会重新展示过期视频",
    async (page) => {
      const startedAt = Date.parse("2026-10-01T12:00:00Z");
      vi.useFakeTimers({ now: startedAt, toFake: ["Date"] });
      try {
        const base = studio();
        const expired = viralItem(61, {
          title: "迟到的过期收藏",
          isFavorite: true,
          homepageEndsAt: "2026-10-01T12:00:02Z",
        });
        const stable = viralItem(62, {
          title: "仍有效的收藏",
          isFavorite: true,
        });
        let resolveReply!: (value: {
          items: ViralVideoItem[];
          hasMore: boolean;
          nextCursor: null;
          total: number;
        }) => void;
        const pending = new Promise<{
          items: ViralVideoItem[];
          hasMore: boolean;
          nextCursor: null;
          total: number;
        }>((resolve) => {
          resolveReply = resolve;
        });
        listViralVideos.mockResolvedValue({
          items: [],
          serverTime: "2026-10-01T12:00:00Z",
          nextChangeAt: null,
        });
        if (page === "下一页")
          listViralFavorites.mockResolvedValueOnce({
            items: [stable],
            hasMore: true,
            nextCursor: "late-favorite-page-2",
            total: 2,
          });
        listViralFavorites.mockReturnValueOnce(pending);
        render(
          <StatefulViralPage
            value={studio({
              review: false,
              data: { ...base.data, videos: [] },
            })}
          />,
        );
        await act(async () => Promise.resolve());
        fireEvent.click(screen.getByRole("tab", { name: "我的收藏" }));
        if (page === "下一页") {
          await screen.findByText(stable.title);
          fireEvent.click(screen.getByRole("button", { name: "加载更多视频" }));
        }
        vi.setSystemTime(startedAt + 3_000);
        await act(async () => {
          resolveReply({
            items: [expired],
            hasMore: false,
            nextCursor: null,
            total: 1,
          });
        });

        expect(screen.queryByText(expired.title)).toBeNull();
        expect(listViralFavorites).toHaveBeenCalledTimes(
          page === "下一页" ? 2 : 1,
        );
        if (page === "下一页")
          expect(screen.getByText(stable.title)).toBeInTheDocument();
        else expect(screen.getByText("暂无收藏视频")).toBeInTheDocument();
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it("收藏列表同样排除未推送、下架和排期外的视频，保留非首页发布内容", async () => {
    const base = studio();
    const published = viralItem(51, {
      title: "可见的普通发布收藏",
      homepageFeatured: false,
      isFavorite: true,
    });
    const excluded = [
      viralItem(52, {
        title: "私有导入收藏",
        pushedAt: null,
        isFavorite: true,
      }),
      viralItem(53, {
        title: "历史首页收藏",
        pushedAt: undefined,
        homepageFeatured: true,
        isFavorite: true,
      }),
      viralItem(54, {
        title: "下架收藏",
        availability: "hidden",
        isFavorite: true,
      }),
      viralItem(55, {
        title: "不可用收藏",
        availability: "unavailable",
        isFavorite: true,
      }),
      viralItem(56, {
        title: "未来上线收藏",
        homepageStartsAt: new Date(Date.now() + 60_000).toISOString(),
        isFavorite: true,
      }),
      viralItem(57, {
        title: "已到期收藏",
        homepageEndsAt: new Date(Date.now() - 60_000).toISOString(),
        isFavorite: true,
      }),
    ];
    listViralFavorites.mockResolvedValue({
      items: [published, ...excluded],
      total: 7,
      hasMore: false,
    });
    render(
      <StatefulViralPage
        value={studio({ review: false, data: { ...base.data, videos: [] } })}
      />,
    );
    fireEvent.click(screen.getByRole("tab", { name: "我的收藏" }));

    await screen.findByText(published.title);
    for (const item of excluded)
      expect(screen.queryByText(item.title)).toBeNull();
    expect(
      screen.getByRole("button", { name: `收藏 ${published.title}` }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(fetchViralVideoStatistics).not.toHaveBeenCalled();
    expect(refreshViralVideoStatistics).not.toHaveBeenCalled();
  });

  it("收藏视频在详情页发起提取文案时走服务端导入链路", async () => {
    const base = studio();
    const value = studio({
      review: false,
      state: {
        ...base.state,
        selectedVideoId: "douyin-favorite-native-1",
      },
      data: {
        ...base.data,
        videos: [
          {
            id: "douyin-favorite-native-1",
            title: "已收藏的庭院视频",
            author: "乡墅作者",
            platform: "抖音",
            category: "庭院案例",
            poster: "",
            duration: "00:16",
            likes: 123,
            collections: 6,
            shares: 5,
            description: "",
            platformKey: "douyin",
            nativeId: "favorite-native-1",
          },
        ],
      },
    });
    openViralVideoDetail.mockResolvedValue(
      viralDetailView({
        platform: "douyin",
        videoId: "favorite-native-1",
        category: "庭院案例",
        title: "已收藏的庭院视频",
        author: "乡墅作者",
        authorAvatar: null,
        verified: false,
        coverUrl: null,
        durationMs: 16_000,
        likes: 123,
        comments: 4,
        shares: 5,
        collects: 6,
        publishedAt: 1_788_600_000,
        publishedDisplay: "1天前",
        likeDisplay: "123",
        tags: ["庭院"],
        hasPlayableAudio: true,
        playUrl: null,
        isFavorite: true,
        availability: "available",
      }),
    );
    useStudio.mockReturnValue(value);
    render(<ViralDetailPage />);

    const extract = await screen.findByRole("button", { name: "提取文案" });
    await waitFor(() => expect(extract).toBeEnabled());
    fireEvent.click(extract);

    await waitFor(() =>
      expect(value.extractScriptFromUpload).toHaveBeenCalledWith(
        "project-1",
        "asset-1",
      ),
    );
    expect(createViralImportTask).toHaveBeenCalledWith(
      "douyin",
      "favorite-native-1",
      "copy",
      expect.any(String),
    );
    expect(value.patchDraft).toHaveBeenCalledWith(
      expect.objectContaining({
        copyExtractionSource: expect.objectContaining({
          viral: expect.objectContaining({ videoId: "favorite-native-1" }),
        }),
      }),
      { persistNow: true },
    );
  });

  it("爆款详情导入来源项目后把真实资产交给文案工坊", async () => {
    const value = studio({
      state: {
        ...studio().state,
        page: "viral-detail",
        selectedVideoId: "dy-1",
      },
    });
    useStudio.mockReturnValue(value);
    const view = render(<ViralDetailPage />);
    expect(
      screen.getByRole("heading", { name: "农村建房预算，别只盯着主体" }),
    ).toBeInTheDocument();
    expect(screen.getByText("乡墅建房笔记")).toBeInTheDocument();
    expect(screen.getByText("抖音 · 建房预算 · 有原声")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "播放 农村建房预算，别只盯着主体" }),
    ).toBeInTheDocument();
    expect(view.container.querySelector("main")).toBeNull();
    expect(screen.queryByText("内容浏览示例审核")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
    expect(createViralImportTask).toHaveBeenCalledWith(
      "douyin",
      "native-dy-1",
      "copy",
      expect.any(String),
    );
    await waitFor(() => {
      expect(value.patchDraft).toHaveBeenCalledWith(
        expect.objectContaining({
          projectId: "project-1",
          sourceId: "asset-1",
          sourceAssetId: "asset-1",
        }),
        { persistNow: true },
      );
      expect(value.extractScriptFromUpload).toHaveBeenCalledWith(
        "project-1",
        "asset-1",
      );
    });
    expect(screen.getByText("参考素材已导入")).toBeInTheDocument();
  });

  it("有本人已完成转写时直接打开结果，只有确认重新转写才新建", async () => {
    const value = studio({
      review: false,
      state: {
        ...studio().state,
        page: "viral-detail",
        selectedVideoId: "dy-1",
      },
    });
    const task: import("../api").ScriptFromAudioTask = {
      id: "copy-reused",
      project_id: "prior-project",
      source_asset_id: "prior-audio",
      status: "SUCCEEDED",
      attempt: 1,
      result: { text: "上一次的原文" },
      error_code: null,
      error_message: null,
      retryable: false,
      created_at: "",
      updated_at: "",
      started_at: null,
      completed_at: null,
      charged_credits: 18,
    };
    getLatestViralScriptFromAudioTask.mockResolvedValueOnce(task);
    openViralVideoDetail.mockResolvedValue(viralDetailView(viralItem(1)));
    useStudio.mockReturnValue(value);
    render(<ViralDetailPage />);
    const view = await screen.findByRole("button", { name: "查看已提取文案" });
    fireEvent.click(view);
    expect(value.extractScriptFromUpload).toHaveBeenCalledWith(
      "prior-project",
      "prior-audio",
      undefined,
      { task },
    );
    expect(createViralImportTask).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "重新转写" }));
    expect(
      await screen.findByRole("dialog", { name: "重新转写文案" }),
    ).toBeInTheDocument();
    expect(createViralImportTask).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "确认重新转写" }));
    await waitFor(() =>
      expect(value.extractScriptFromUpload).toHaveBeenCalledWith(
        "project-1",
        "asset-1",
        undefined,
        { restart: true },
      ),
    );
  });

  it("详情标题、描述与互动数据独立于播放器，话题与口播操作清晰分区", () => {
    const value = studio({
      state: {
        ...studio().state,
        page: "viral-detail",
        selectedVideoId: "dy-1",
      },
    });
    useStudio.mockReturnValue(value);
    const view = render(<ViralDetailPage />);

    const player = view.container.querySelector(".content-player-viral");
    expect(player).not.toBeNull();
    if (!player) throw new Error("详情播放器缺失");
    expect(within(player as HTMLElement).queryByRole("heading")).toBeNull();
    expect(within(player as HTMLElement).queryByTitle("点赞")).toBeNull();

    const info = screen.getByRole("article");
    expect(
      within(info).getByRole("heading", {
        name: "农村建房预算，别只盯着主体",
      }),
    ).toBeInTheDocument();
    expect(
      within(info).getByRole("region", { name: "视频描述" }),
    ).toHaveTextContent("主体之外，门窗、水电、防水和庭院也要列进预算清单。");
    expect(within(info).getByText("#农村自建房")).toBeInTheDocument();
    expect(within(info).getByText("时长 01:28")).toBeInTheDocument();
    expect(within(info).getByTitle("点赞")).toHaveTextContent("1.8万");
    expect(within(info).getByTitle("评论")).toHaveTextContent("—");
    expect(within(info).getByTitle("转发")).toHaveTextContent("326");
    expect(within(info).getByTitle("收藏")).toHaveTextContent("842");
    expect(within(info).getByText("原平台收藏")).toBeInTheDocument();
    expect(
      within(screen.getByRole("region", { name: "视频口播文案" })).getByRole(
        "button",
        { name: "提取文案" },
      ),
    ).toBeInTheDocument();

    // 封面盒使用 fitContainer：无内联宽度钳制，前景按 cover 裁切填充。
    const wrapper = view.container.querySelector(
      ".content-player-viral-trigger > .video-preview",
    );
    expect(wrapper).toHaveClass("video-preview--fit");
    const foreground = view.container.querySelector(
      ".content-player-viral .video-preview__foreground",
    );
    expect(foreground).not.toBeNull();
  });

  it("同一爆款重挂载后复用幂等键，避免重复创建项目和任务", async () => {
    const value = studio({
      state: {
        ...studio().state,
        page: "viral-detail",
        selectedVideoId: "dy-1",
      },
    });
    useStudio.mockReturnValue(value);
    const firstView = render(<ViralDetailPage />);

    fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
    await waitFor(() => expect(createViralImportTask).toHaveBeenCalledOnce());
    const firstKey = createViralImportTask.mock.calls[0][3];
    firstView.unmount();
    useStudio.mockReturnValue(value);
    render(<ViralDetailPage />);

    fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
    await waitFor(() => expect(createViralImportTask).toHaveBeenCalledTimes(2));

    expect(createViralImportTask.mock.calls[1][3]).toBe(firstKey);
  });

  it("请求未完成时切换爆款来源会丢弃旧来源迟到结果", async () => {
    let resolveFirst: ((value: unknown) => void) | undefined;
    createViralImportTask.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveFirst = resolve;
        }),
    );
    const base = studio();
    let value = studio({
      state: { ...base.state, page: "viral-detail", selectedVideoId: "dy-1" },
    });
    useStudio.mockImplementation(() => value);
    const view = render(<ViralDetailPage />);
    fireEvent.click(screen.getByRole("button", { name: "提取文案" }));

    value = studio({
      state: { ...base.state, page: "viral-detail", selectedVideoId: "wx-1" },
    });
    view.rerender(<ViralDetailPage />);
    expect(screen.getByText("新中式庭院的三个细节")).toBeInTheDocument();

    await act(async () => {
      resolveFirst?.({
        taskId: "late-first",
        status: "SUCCEEDED",
        projectId: "project-first",
        sourceAssetId: "asset-first",
        mediaKind: "video",
        canTranscribe: true,
        canAnalyze: true,
      });
    });

    expect(value.patchDraft).not.toHaveBeenCalled();
    expect(value.navigate).not.toHaveBeenCalled();
    expect(value.extractScriptFromUpload).not.toHaveBeenCalled();
  });

  it("切换账户会隔离操作键并丢弃上一账户的迟到结果", async () => {
    let resolveFirst: ((value: unknown) => void) | undefined;
    createViralImportTask.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveFirst = resolve;
        }),
    );
    const base = studio();
    const accountA = {
      id: "customer-a",
      username: "customer-a",
      display_name: "客户A",
      role: "customer" as const,
    };
    const accountB = {
      id: "customer-b",
      username: "customer-b",
      display_name: "客户B",
      role: "customer" as const,
    };
    let value = studio({
      user: accountA,
      state: { ...base.state, page: "viral-detail", selectedVideoId: "dy-1" },
    });
    useStudio.mockImplementation(() => value);
    const view = render(<ViralDetailPage />);
    fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
    const accountAKey = createViralImportTask.mock.calls[0][3];

    value = studio({
      user: accountB,
      state: { ...base.state, page: "viral-detail", selectedVideoId: "dy-1" },
    });
    view.rerender(<ViralDetailPage />);
    await act(async () => {
      resolveFirst?.({
        id: "late-account-a",
        status: "SUCCEEDED",
        projectId: "project-a",
        sourceAssetId: "asset-a",
        canTranscribe: true,
        canAnalyze: true,
      });
    });
    expect(value.patchDraft).not.toHaveBeenCalled();

    createViralImportTask.mockResolvedValueOnce({
      id: "account-b-import",
      status: "SUCCEEDED",
      projectId: "project-b",
      sourceAssetId: "asset-b",
      canTranscribe: true,
      canAnalyze: true,
    });
    fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
    await waitFor(() => expect(createViralImportTask).toHaveBeenCalledTimes(2));
    expect(createViralImportTask.mock.calls[1][3]).not.toBe(accountAKey);

    value = studio({
      user: accountA,
      state: { ...base.state, page: "viral-detail", selectedVideoId: "dy-1" },
    });
    view.rerender(<ViralDetailPage />);
    createViralImportTask.mockResolvedValueOnce({
      id: "account-a-replay",
      status: "SUCCEEDED",
      projectId: "project-a",
      sourceAssetId: "asset-a",
      canTranscribe: true,
      canAnalyze: true,
    });
    fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
    await waitFor(() => expect(createViralImportTask).toHaveBeenCalledTimes(3));
    expect(createViralImportTask.mock.calls[2][3]).toBe(accountAKey);
  });

  it("视频号爆款使用平台与原生视频 ID 建立提取任务", async () => {
    const base = studio();
    const value = studio({
      state: { ...base.state, page: "viral-detail", selectedVideoId: "wx-1" },
    });
    useStudio.mockReturnValue(value);
    render(<ViralDetailPage />);

    fireEvent.click(screen.getByRole("button", { name: "提取文案" }));

    await waitFor(() =>
      expect(createViralImportTask).toHaveBeenCalledWith(
        "wechat_channels",
        "native-wx-1",
        "copy",
        expect.any(String),
      ),
    );
  });

  it("时长未知的爆款详情不提供手动复刻，仅音频来源可交给文案提取", async () => {
    createViralImportTask.mockResolvedValue({
      taskId: "audio-import",
      status: "SUCCEEDED",
      projectId: "audio-project",
      sourceAssetId: "audio-asset",
      mediaKind: "audio",
      canTranscribe: true,
      canAnalyze: false,
    });
    const value = studio({
      state: {
        ...studio().state,
        page: "viral-detail",
        selectedVideoId: "dy-1",
      },
    });
    useStudio.mockReturnValue(value);
    render(<ViralDetailPage />);

    expect(
      screen.queryByRole("button", { name: /复刻/ }),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
    await waitFor(() =>
      expect(value.extractScriptFromUpload).toHaveBeenCalledWith(
        "audio-project",
        "audio-asset",
      ),
    );
    expect(createViralImportTask).toHaveBeenCalledWith(
      "douyin",
      "native-dy-1",
      "copy",
      expect.any(String),
    );
  });

  it("超过30秒的爆款详情不提供手动复刻入口", async () => {
    const base = studio();
    const value = studio({
      data: {
        ...base.data,
        videos: [
          { ...base.data.videos[0], durationMs: 88_000 },
          ...base.data.videos.slice(1),
        ],
      },
      state: {
        ...base.state,
        page: "viral-detail",
        selectedVideoId: "dy-1",
      },
    });
    useStudio.mockReturnValue(value);
    render(<ViralDetailPage />);

    expect(
      screen.queryByRole("button", { name: /复刻/ }),
    ).not.toBeInTheDocument();
  });

  it("低于4秒的爆款详情不提供手动复刻入口", () => {
    const base = studio();
    const value = studio({
      data: {
        ...base.data,
        videos: [
          { ...base.data.videos[0], durationMs: 3_000 },
          ...base.data.videos.slice(1),
        ],
      },
      state: {
        ...base.state,
        page: "viral-detail",
        selectedVideoId: "dy-1",
      },
    });
    useStudio.mockReturnValue(value);
    render(<ViralDetailPage />);

    expect(
      screen.queryByRole("button", { name: /复刻/ }),
    ).not.toBeInTheDocument();
  });

  it("4–30秒的爆款详情提供手动复刻并带入参考素材", async () => {
    createViralImportTask.mockResolvedValue({
      taskId: "replica-import",
      status: "SUCCEEDED",
      projectId: "replica-project",
      sourceAssetId: "replica-asset",
      mediaKind: "video",
      canTranscribe: true,
      canAnalyze: true,
    });
    const base = studio();
    openViralVideoDetail.mockResolvedValue(
      viralDetailView(
        viralItem(1, {
          title: base.data.videos[0].title,
          durationMs: 4_000,
        }),
      ),
    );
    const value = studio({
      review: false,
      data: {
        ...base.data,
        videos: [
          { ...base.data.videos[0], durationMs: 4_000 },
          ...base.data.videos.slice(1),
        ],
      },
      state: {
        ...base.state,
        page: "viral-detail",
        selectedVideoId: "dy-1",
      },
    });
    useStudio.mockReturnValue(value);
    render(<ViralDetailPage />);

    await waitFor(() =>
      expect(screen.getByRole("button", { name: "手动复刻" })).toBeEnabled(),
    );
    fireEvent.click(screen.getByRole("button", { name: "手动复刻" }));
    await waitFor(() =>
      expect(createViralImportTask).toHaveBeenCalledWith(
        "douyin",
        "native-dy-1",
        "replica",
        expect.any(String),
      ),
    );
    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenCalledWith({
        projectId: "replica-project",
        sourceId: "replica-asset",
        sourceAssetId: "replica-asset",
      }),
    );
    expect(value.navigate).toHaveBeenCalledWith(
      "replica",
      expect.objectContaining({ returnTo: "viral-detail" }),
    );
  });

  it("不可转写的畸形成功不会写入文案草稿且再次点击使用新键", async () => {
    createViralImportTask.mockResolvedValue({
      taskId: "malformed-copy",
      status: "SUCCEEDED",
      projectId: "copy-project",
      sourceAssetId: "copy-asset",
      mediaKind: "video",
      canTranscribe: false,
      canAnalyze: true,
    });
    const value = studio({
      state: {
        ...studio().state,
        page: "viral-detail",
        selectedVideoId: "dy-1",
      },
    });
    useStudio.mockReturnValue(value);
    render(<ViralDetailPage />);

    fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
    expect(
      await screen.findByText("该来源暂不支持提取文案"),
    ).toBeInTheDocument();
    const malformedKey = createViralImportTask.mock.calls[0][3];
    fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
    await waitFor(() => expect(createViralImportTask).toHaveBeenCalledTimes(2));
    expect(createViralImportTask.mock.calls[1][3]).not.toBe(malformedKey);
    expect(value.patchDraft).not.toHaveBeenCalled();
    expect(value.extractScriptFromUpload).not.toHaveBeenCalled();
    expect(value.navigate).not.toHaveBeenCalled();
  });

  it("桌面端卡片下载视频复用本地缓存并走保存对话框", async () => {
    viralCacheBridge.cacheAvailable.mockReturnValue(true);
    viralCacheBridge.viralCacheLocalUrl.mockResolvedValue(
      "http://asset.localhost/viral-cache/douyin/native-dy-1.mp4",
    );
    downloadVideoToFile.mockResolvedValue({
      status: "saved",
      downloadId: "download-1",
      path: "C:/Downloads/native-dy-1.mp4",
    });
    const value = studio({ review: false });
    useStudio.mockReturnValue(value);
    render(<ViralPage />);

    fireEvent.click(
      screen.getByRole("button", {
        name: "下载视频 农村建房预算，别只盯着主体",
      }),
    );

    // 先确保本地缓存（已缓存则直接复用），再经保存对话框落盘。
    expect(viralCacheBridge.ensureViralCacheForVideo).toHaveBeenCalledWith(
      expect.objectContaining({
        platformKey: "douyin",
        nativeId: "native-dy-1",
      }),
    );
    await waitFor(() =>
      expect(value.notify).toHaveBeenCalledWith("视频已保存到所选位置"),
    );
    expect(downloadVideoToFile).toHaveBeenCalledWith(
      expect.any(Function),
      expect.stringContaining("农村建房预算"),
    );
    // 下载不产生服务端导入任务，也不进入文案工坊。
    expect(createViralImportTask).not.toHaveBeenCalled();
    expect(value.navigate).not.toHaveBeenCalled();
  });

  it.each([
    ["douyin", "抖音"],
    ["wechat_channels", "视频号"],
    ["xiaohongshu", "小红书"],
  ] as const)(
    "Web 下载 %s 使用归档签名地址并交给下载工具保存",
    async (platformKey, platform) => {
      const base = studio();
      const video: StudioVideo = {
        ...base.data.videos[0],
        platformKey,
        platform,
        playUrl: "https://source.test/expiring-direct.mp4",
      };
      const value = studio({ review: false });
      useStudio.mockReturnValue(value);
      const openWindow = vi.spyOn(window, "open").mockReturnValue(null);
      fetchViralVideoMedia.mockResolvedValue({
        kind: "video",
        url: "https://media.test/archived-signed.mp4",
        contentType: "video/mp4",
        cacheHit: true,
      });
      downloadVideoToFile.mockResolvedValue({ status: "saved" });
      render(<ViralCard video={video} active={false} onActivate={vi.fn()} />);

      fireEvent.click(
        screen.getByRole("button", { name: `下载视频 ${video.title}` }),
      );

      await waitFor(() => expect(downloadVideoToFile).toHaveBeenCalledOnce());
      expect(fetchViralVideoMedia).toHaveBeenCalledExactlyOnceWith(
        platformKey,
        video.nativeId,
        "video",
      );
      const [resolveUrl, filename] = downloadVideoToFile.mock.calls[0];
      await expect(resolveUrl()).resolves.toBe(
        "https://media.test/archived-signed.mp4",
      );
      expect(filename).toBe(`${video.title}.mp4`);
      expect(fetchViralVideoSource).not.toHaveBeenCalled();
      expect(openWindow).not.toHaveBeenCalled();
      expect(createViralImportTask).not.toHaveBeenCalled();
      openWindow.mockRestore();
    },
  );

  it("下载遇余额不足时打开钱包侧栏并透传服务端文案", async () => {
    viralCacheBridge.cacheAvailable.mockReturnValue(true);
    viralCacheBridge.ensureViralCacheForVideo.mockRejectedValueOnce(
      Object.assign(new Error("积分不足，本次需要 6 积分。"), {
        code: "INSUFFICIENT_CREDITS",
      }),
    );
    const value = studio({ review: false });
    useStudio.mockReturnValue(value);
    render(<ViralPage />);

    fireEvent.click(
      screen.getByRole("button", {
        name: "下载视频 农村建房预算，别只盯着主体",
      }),
    );

    await waitFor(() => expect(value.openLive).toHaveBeenCalledWith("wallet"));
    expect(value.notify).toHaveBeenCalledWith("积分不足，本次需要 6 积分。");
  });

  it("爆款详情首次允许提取文案时，立即点击也使用当前视频且只导入一次", async () => {
    openViralVideoDetail.mockResolvedValue(viralDetailView(viralItem(1)));
    useStudio.mockReturnValue(
      studio({
        review: false,
        state: {
          ...studio().state,
          page: "viral-detail",
          selectedVideoId: "dy-1",
        },
      }),
    );
    let clicked = false;
    render(
      <Profiler
        id="extract"
        onRender={() => {
          if (clicked) return;
          const extract = screen.queryByRole<HTMLButtonElement>("button", {
            name: "提取文案",
          });
          if (!extract || extract.disabled) return;
          clicked = true;
          extract.click();
        }}
      >
        <ViralDetailPage />
      </Profiler>,
    );
    await waitFor(() => expect(clicked).toBe(true));
    expect(createViralImportTask).toHaveBeenCalledExactlyOnceWith(
      "douyin",
      "native-dy-1",
      "copy",
      expect.any(String),
    );
  });

  it.each([true, false])(
    "爆款详情确认后直接导入提取文案（桌面：%s）",
    async (desktop) => {
      viralCacheBridge.cacheAvailable.mockReturnValue(desktop);
      openViralVideoDetail.mockResolvedValue(
        viralDetailView(viralItem(1, { title: studio().data.videos[0].title })),
      );
      const value = studio({
        review: false,
        state: {
          ...studio().state,
          page: "viral-detail",
          selectedVideoId: "dy-1",
        },
      });
      useStudio.mockReturnValue(value);
      render(<ViralDetailPage />);

      const extract = screen.getByRole("button", { name: "提取文案" });
      await waitFor(() => expect(extract).toBeEnabled());
      fireEvent.click(extract);

      // 共享文案缓存退役：不再前置查缓存，直接走服务端导入 → 转写。
      await waitFor(() =>
        expect(createViralImportTask).toHaveBeenCalledWith(
          "douyin",
          "native-dy-1",
          "copy",
          expect.any(String),
        ),
      );
    },
  );

  it("查看详情免费：卡片不再报价，也不再有已查看角标（2026-10-06 拍板）", async () => {
    listViralVideos.mockResolvedValue({
      platform: "douyin",
      sort: "hot",
      categories: [],
      items: [
        viralItem(1, { title: "未看过的视频" }),
        viralItem(2, { title: "历史已购的视频", detailCharged: true }),
      ],
      fetchedAt: "2026-09-07T12:00:00Z",
      hasMore: false,
      nextCursor: null,
      total: 2,
    });
    const base = studio();
    const value = studio({
      review: false,
      data: { ...base.data, videos: [] },
    });
    render(<StatefulViralPage value={value} />);

    // 两张卡片各一个不带价签的「查看详情」按钮，且不再渲染已查看角标。
    expect(
      await screen.findAllByRole("button", { name: "查看详情" }),
    ).toHaveLength(2);
    expect(screen.queryByText("已查看")).not.toBeInTheDocument();
    expect(screen.queryByText(/积分/)).not.toBeInTheDocument();
  });

  it.each(["douyin", "wechat_channels", "xiaohongshu"] as const)(
    "%s 详情只读取免费详情，不提供付费资源刷新或统计补采",
    async (platform) => {
      const base = studio();
      const item = viralItem(1, { platform, title: "管理员发布的视频" });
      openViralVideoDetail.mockResolvedValue(viralDetailView(item));
      useStudio.mockReturnValue(
        studio({
          review: false,
          data: { ...base.data, videos: [] },
          state: { ...base.state, page: "viral-detail" },
        }),
      );
      window.history.replaceState(
        null,
        "",
        `/?viralPlatform=${platform}&viralVideoId=${item.videoId}#studio/viral-detail`,
      );
      render(<ViralDetailPage />);

      expect(
        await screen.findByRole("heading", { name: item.title }),
      ).toBeInTheDocument();
      expect(openViralVideoDetail).toHaveBeenCalledExactlyOnceWith(
        platform,
        item.videoId,
      );
      expect(
        screen.queryByRole("button", { name: /刷新资源|补全统计/ }),
      ).toBeNull();
      expect(refreshViralVideoResource).not.toHaveBeenCalled();
      expect(fetchViralVideoStatistics).not.toHaveBeenCalled();
      expect(refreshViralVideoStatistics).not.toHaveBeenCalled();
      expect(fetchViralVideoSource).not.toHaveBeenCalled();
    },
  );

  it("正式爆款卡片缺少平台原生 ID 时明确报错且不进入伪项目", () => {
    const base = studio();
    const malformed = {
      ...base.data.videos[0],
      platformKey: undefined,
      nativeId: undefined,
    };
    const value = studio({
      review: false,
      data: { ...base.data, videos: [malformed] },
    });
    useStudio.mockReturnValue(value);
    render(<ViralPage />);

    fireEvent.click(
      screen.getByRole("button", { name: `下载视频 ${malformed.title}` }),
    );

    expect(value.notify).toHaveBeenCalledWith("该视频缺少可下载的平台标识");
    expect(value.patchDraft).not.toHaveBeenCalled();
    expect(value.navigate).not.toHaveBeenCalled();
  });

  it("导入排队时始终使用服务端返回的同一任务 ID 轮询", async () => {
    vi.useFakeTimers();
    try {
      createViralImportTask.mockResolvedValue({
        id: "server-import-1",
        status: "PENDING",
        projectId: "project-1",
        sourceAssetId: null,
        canTranscribe: false,
        canAnalyze: false,
      });
      getViralImportTask.mockResolvedValue({
        id: "server-import-1",
        status: "SUCCEEDED",
        projectId: "project-1",
        sourceAssetId: "asset-1",
        canTranscribe: true,
        canAnalyze: true,
      });
      const base = studio();
      const value = studio({
        state: {
          ...base.state,
          page: "viral-detail",
          selectedVideoId: "dy-1",
        },
      });
      useStudio.mockReturnValue(value);
      render(<ViralDetailPage />);

      fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1_000);
      });

      expect(getViralImportTask).toHaveBeenCalledWith("server-import-1");
      expect(value.patchDraft).toHaveBeenCalledWith(
        expect.objectContaining({
          projectId: "project-1",
          sourceId: "asset-1",
          sourceAssetId: "asset-1",
        }),
        { persistNow: true },
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it("第120次轮询成功时只写入一次草稿并保留操作键", async () => {
    vi.useFakeTimers();
    try {
      let polls = 0;
      createViralImportTask.mockResolvedValue({
        id: "boundary-success",
        status: "PENDING",
        projectId: "boundary-project",
        sourceAssetId: null,
      });
      getViralImportTask.mockImplementation(async () => {
        polls += 1;
        return polls >= 120
          ? {
              id: "boundary-success",
              status: "SUCCEEDED",
              projectId: "boundary-project",
              sourceAssetId: "boundary-asset",
              canTranscribe: true,
              canAnalyze: true,
            }
          : {
              id: "boundary-success",
              status: "PENDING",
              projectId: "boundary-project",
              sourceAssetId: null,
            };
      });
      const value = studio({
        state: {
          ...studio().state,
          page: "viral-detail",
          selectedVideoId: "dy-1",
        },
      });
      useStudio.mockReturnValue(value);
      render(<ViralDetailPage />);

      fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
      const firstKey = createViralImportTask.mock.calls[0][3];
      await act(async () => {
        await vi.advanceTimersByTimeAsync(120_000);
      });

      expect(getViralImportTask).toHaveBeenCalledTimes(120);
      expect(value.patchDraft).toHaveBeenCalledOnce();
      expect(value.patchDraft).toHaveBeenCalledWith(
        expect.objectContaining({
          projectId: "boundary-project",
          sourceId: "boundary-asset",
          sourceAssetId: "boundary-asset",
        }),
        { persistNow: true },
      );
      fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
      expect(createViralImportTask.mock.calls[1][3]).toBe(firstKey);
    } finally {
      vi.useRealTimers();
    }
  });

  it("第120次轮询永久失败时展示失败并清除操作键", async () => {
    vi.useFakeTimers();
    try {
      let polls = 0;
      createViralImportTask.mockResolvedValue({
        id: "boundary-failure",
        status: "PENDING",
        projectId: "boundary-project",
        sourceAssetId: null,
      });
      getViralImportTask.mockImplementation(async () => {
        polls += 1;
        return polls >= 120
          ? {
              id: "boundary-failure",
              status: "FAILED",
              projectId: "boundary-project",
              sourceAssetId: null,
              retryable: false,
              errorMessage: "来源归属已变化",
            }
          : {
              id: "boundary-failure",
              status: "PENDING",
              projectId: "boundary-project",
              sourceAssetId: null,
            };
      });
      const value = studio({
        state: {
          ...studio().state,
          page: "viral-detail",
          selectedVideoId: "dy-1",
        },
      });
      useStudio.mockReturnValue(value);
      render(<ViralDetailPage />);

      fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
      const firstKey = createViralImportTask.mock.calls[0][3];
      await act(async () => {
        await vi.advanceTimersByTimeAsync(120_000);
      });

      expect(getViralImportTask).toHaveBeenCalledTimes(120);
      expect(screen.getByText("来源归属已变化")).toBeInTheDocument();
      expect(value.patchDraft).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
      expect(createViralImportTask.mock.calls[1][3]).not.toBe(firstKey);
    } finally {
      vi.useRealTimers();
    }
  });

  it("离开爆款详情后，迟到的来源导入不会替换当前草稿或跳转", async () => {
    let resolve: ((value: unknown) => void) | undefined;
    createViralImportTask.mockImplementation(
      () =>
        new Promise((done) => {
          resolve = done;
        }),
    );
    const base = studio();
    const value = studio({
      state: { ...base.state, page: "viral-detail", selectedVideoId: "dy-1" },
    });
    useStudio.mockReturnValue(value);
    const view = render(<ViralDetailPage />);
    fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
    const firstKey = createViralImportTask.mock.calls[0][3];
    view.unmount();

    await act(async () => {
      resolve?.({
        taskId: "late-import",
        status: "SUCCEEDED",
        projectId: "late-project",
        sourceAssetId: "late-asset",
        mediaKind: "video",
        canTranscribe: true,
        canAnalyze: true,
      });
    });

    expect(value.patchDraft).not.toHaveBeenCalled();
    expect(value.navigate).not.toHaveBeenCalled();
    expect(value.updateData).not.toHaveBeenCalled();

    createViralImportTask.mockResolvedValueOnce({
      taskId: "replayed-import",
      status: "SUCCEEDED",
      projectId: "replayed-project",
      sourceAssetId: "replayed-asset",
      mediaKind: "video",
      canTranscribe: true,
      canAnalyze: true,
    });
    useStudio.mockReturnValue(value);
    render(<ViralDetailPage />);
    fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
    await waitFor(() => expect(createViralImportTask).toHaveBeenCalledTimes(2));
    expect(createViralImportTask.mock.calls[1][3]).toBe(firstKey);
  });

  it("导入轮询超时后保留旧键，再点接回同一导入任务而不新建项目（FIX-09）", async () => {
    vi.useFakeTimers();
    try {
      createViralImportTask.mockResolvedValue({
        id: "stalled-import",
        status: "PENDING",
        projectId: "stalled-project",
        sourceAssetId: null,
        retryable: true,
      });
      getViralImportTask.mockResolvedValue({
        id: "stalled-import",
        status: "RUNNING",
        projectId: "stalled-project",
        sourceAssetId: null,
        retryable: true,
      });
      const base = studio();
      const value = studio({
        user: {
          id: "customer-timeout",
          username: "customer-timeout",
          display_name: "超时客户",
          role: "customer",
        },
        state: {
          ...base.state,
          page: "viral-detail",
          selectedVideoId: "dy-1",
        },
      });
      useStudio.mockReturnValue(value);
      render(<ViralDetailPage />);

      fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
      const firstKey = createViralImportTask.mock.calls[0][3];
      await act(async () => {
        await vi.advanceTimersByTimeAsync(120_000);
      });
      expect(screen.getByText(/导入仍在后台进行/)).toBeInTheDocument();

      createViralImportTask.mockResolvedValueOnce({
        id: "stalled-import",
        status: "SUCCEEDED",
        projectId: "stalled-project",
        sourceAssetId: "stalled-asset",
        canTranscribe: true,
        canAnalyze: true,
      });
      fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
      await act(async () => {});

      expect(createViralImportTask).toHaveBeenCalledTimes(2);
      // 同一幂等键：服务端回放原任务，不会再建一个导入任务和空壳项目。
      expect(createViralImportTask.mock.calls[1][3]).toBe(firstKey);
    } finally {
      vi.useRealTimers();
    }
  });

  it("爆款导入失败时保持详情页并展示错误", async () => {
    createViralImportTask.mockRejectedValue(new Error("素材暂时无法获取"));
    const value = studio({
      state: {
        ...studio().state,
        page: "viral-detail",
        selectedVideoId: "dy-1",
      },
    });
    useStudio.mockReturnValue(value);
    const view = render(<ViralDetailPage />);
    expect(view.container.querySelector(".content-detail-grid")).toHaveClass(
      "content-detail-grid-viral",
    );
    expect(screen.getByText("▶ 播放")).toHaveClass("content-player-viral-play");
    fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
    await waitFor(() => {
      expect(screen.getByText(/素材暂时无法获取/)).toBeInTheDocument();
    });
    const firstKey = createViralImportTask.mock.calls[0][3];
    fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
    await waitFor(() => expect(createViralImportTask).toHaveBeenCalledTimes(2));
    expect(createViralImportTask.mock.calls[1][3]).toBe(firstKey);
    expect(value.navigate).not.toHaveBeenCalled();
  });

  it("永久失败后清除旧幂等键，再次点击创建新操作", async () => {
    createViralImportTask
      .mockResolvedValueOnce({
        id: "permanent-failure",
        status: "FAILED",
        retryable: false,
        errorMessage: "来源已过期",
      })
      .mockResolvedValueOnce({
        id: "replacement",
        status: "SUCCEEDED",
        projectId: "project-new",
        sourceAssetId: "asset-new",
        canTranscribe: true,
        canAnalyze: true,
      });
    const value = studio({
      user: {
        id: "customer-a",
        username: "customer-a",
        display_name: "客户A",
        role: "customer",
      },
      state: {
        ...studio().state,
        page: "viral-detail",
        selectedVideoId: "dy-1",
      },
    });
    useStudio.mockReturnValue(value);
    render(<ViralDetailPage />);

    fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
    await screen.findByText("来源已过期");
    const failedKey = createViralImportTask.mock.calls[0][3];
    fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
    await waitFor(() => expect(createViralImportTask).toHaveBeenCalledTimes(2));

    expect(createViralImportTask.mock.calls[1][3]).not.toBe(failedKey);
  });

  it("结果未知的网络异常保留幂等键供安全重放", async () => {
    createViralImportTask
      .mockRejectedValueOnce(new Error("network uncertain"))
      .mockResolvedValueOnce({
        id: "replayed",
        status: "SUCCEEDED",
        projectId: "project-replayed",
        sourceAssetId: "asset-replayed",
        canTranscribe: true,
        canAnalyze: true,
      });
    const value = studio({
      user: {
        id: "customer-a",
        username: "customer-a",
        display_name: "客户A",
        role: "customer",
      },
      state: {
        ...studio().state,
        page: "viral-detail",
        selectedVideoId: "dy-1",
      },
    });
    useStudio.mockReturnValue(value);
    render(<ViralDetailPage />);

    fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
    await screen.findByText("network uncertain");
    const uncertainKey = createViralImportTask.mock.calls[0][3];
    fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
    await waitFor(() => expect(createViralImportTask).toHaveBeenCalledTimes(2));

    expect(createViralImportTask.mock.calls[1][3]).toBe(uncertainKey);
  });

  it("过期的视频选择显示空态，不回退到任意视频", () => {
    const base = studio();
    useStudio.mockReturnValue(
      studio({
        review: false,
        state: {
          ...base.state,
          page: "viral-detail",
          selectedVideoId: "removed-video",
        },
      }),
    );
    render(<ViralDetailPage />);

    expect(screen.getByText("暂未选择参考视频")).toBeInTheDocument();
    expect(screen.queryByText("农村建房预算，别只盯着主体")).toBeNull();
  });

  it("爆款列表不向用户展示采集参数后台提示", () => {
    const value = studio();
    useStudio.mockReturnValue(value);
    render(<ViralPage />);

    expect(screen.queryByText("采集参数仅在管理后台配置。")).toBeNull();
    expect(screen.queryByText("内容浏览示例审核")).toBeNull();
  });

  it("爆款封面失败状态随封面地址更新而恢复", () => {
    const base = studio();
    const value = studio({
      data: { ...base.data, videos: [base.data.videos[0]] },
    });
    useStudio.mockReturnValue(value);
    const view = render(<ViralPage />);

    const brokenPoster = view.container.querySelector(
      ".viral-card-cover .video-preview__foreground",
    );
    expect(brokenPoster).not.toBeNull();
    if (!brokenPoster) return;
    fireEvent.error(brokenPoster);
    expect(
      view.container.querySelector(
        ".viral-card-cover .video-preview__foreground",
      ),
    ).toBeNull();

    const refreshed = {
      ...value,
      data: {
        ...value.data,
        videos: [{ ...value.data.videos[0], poster: "/studio/fresh.jpg" }],
      },
    };
    useStudio.mockReturnValue(refreshed);
    view.rerender(<ViralPage />);

    expect(
      view.container.querySelector(
        ".viral-card-cover .video-preview__foreground",
      ),
    ).toHaveAttribute("src", "/studio/fresh.jpg");
  });

  it("未命中本地缓存的视频点击播放时向服务端取签名地址直接播放，并触发按需缓存", async () => {
    fetchViralVideoMedia.mockResolvedValue({
      kind: "video",
      url: "https://media.test/signed/native-dy-1.mp4",
      contentType: "video/mp4",
      cacheHit: true,
    });
    const base = studio();
    const value = studio({
      data: {
        ...base.data,
        videos: [
          {
            ...base.data.videos[0],
            playUrl: "https://source.test/native-dy-1.mp4",
          },
        ],
      },
    });
    useStudio.mockReturnValue(value);
    const view = render(<ViralPage />);

    fireEvent.click(
      screen.getByRole("button", { name: "播放 农村建房预算，别只盯着主体" }),
    );

    // 人工推送模式下已上架素材必然已归档：未命中本地缓存时直接流式播放
    // 服务端下发的签名地址（COS 预签名/本地签名路由），不再要求先缓存。
    await waitFor(() =>
      expect(
        view.container.querySelector(
          ".viral-card-cover .video-preview__foreground",
        ),
      ).toHaveAttribute("src", "https://media.test/signed/native-dy-1.mp4"),
    );
    expect(fetchViralVideoMedia).toHaveBeenCalledWith(
      "douyin",
      "native-dy-1",
      "video",
    );
    // 播放使用归档签名地址，不触发已经关闭的源站直链抓取。
    expect(fetchViralVideoSource).not.toHaveBeenCalled();
    // 缓存同时踢起来：二次播放/离线场景直接命中本地。
    await waitFor(() =>
      expect(viralCacheBridge.ensureViralCacheForVideo).toHaveBeenCalledWith(
        expect.objectContaining({
          platformKey: "douyin",
          nativeId: "native-dy-1",
        }),
      ),
    );
  });

  it.each([true, false])(
    "只有已推送、可用且排期生效的条目进入公共网格（审核：%s）",
    (review) => {
      const base = studio();
      const published = {
        ...base.data.videos[0],
        homepageFeatured: false,
      };
      const excluded = (
        [
          {
            ...published,
            title: "私有链接导入",
            category: "链接导入",
            pushedAt: null,
          },
          {
            ...published,
            title: "历史首页标记无推送",
            homepageFeatured: true,
            pushedAt: undefined,
          },
          {
            ...published,
            title: "历史首页标记空推送",
            homepageFeatured: true,
            pushedAt: null,
          },
          { ...published, title: "已下架的推送", availability: "hidden" },
          { ...published, title: "不可用的推送", availability: "unavailable" },
          {
            ...published,
            title: "未来排期",
            homepageStartsAt: new Date(Date.now() + 60_000).toISOString(),
          },
          {
            ...published,
            title: "已过期排期",
            homepageEndsAt: new Date(Date.now() - 60_000).toISOString(),
          },
        ] satisfies StudioVideo[]
      ).map((video, index) => ({
        ...video,
        id: `excluded-${index}`,
        nativeId: `excluded-${index}`,
      }));
      listViralVideos.mockReturnValue(new Promise(() => {}));
      useStudio.mockReturnValue(
        studio({
          review,
          data: { ...base.data, videos: [published, ...excluded] },
        }),
      );
      render(<ViralPage />);

      expect(screen.getByText(published.title)).toBeInTheDocument();
      for (const video of excluded)
        expect(screen.queryByText(video.title)).toBeNull();
      expect(screen.queryByRole("button", { name: "链接导入" })).toBeNull();
      if (!review)
        expect(screen.getByRole("tab", { name: "抖音 1" })).toBeInTheDocument();
    },
  );

  it("每次列表刷新后把本地多余的缓存交给服务端回收（删除与下架连带清缓存）", async () => {
    const base = studio();
    // 链接导入的素材不进爆款网格，但同样在用本地缓存：回收时必须保留。
    const imported = {
      ...base.data.videos[0],
      id: "douyin-imported-1",
      nativeId: "imported-native-1",
      title: "刚从链接导入的参考视频",
      category: "链接导入",
      homepageFeatured: false,
      pushedAt: null,
    };
    useStudio.mockReturnValue(
      studio({ review: false, data: { ...base.data, videos: [imported] } }),
    );
    const stillServed = { ...viralItem(1), isFavorite: true };
    const hidden = { ...viralItem(2), availability: "unavailable" as const };
    listViralVideos.mockResolvedValue({
      platform: "douyin",
      sort: "hot",
      categories: [],
      items: [stillServed, hidden],
      fetchedAt: null,
      hasMore: false,
      nextCursor: null,
      total: 2,
    });
    render(<ViralPage />);

    await waitFor(() =>
      expect(viralCacheBridge.reclaimViralCache).toHaveBeenCalled(),
    );
    const [platform, retain] = viralCacheBridge.reclaimViralCache.mock.calls[0];
    expect(platform).toBe("douyin");
    const retained = new Set(retain.map((key) => key.videoId));
    // 仍在下发的条目与收藏由客户端先挡掉（服务端还会再挡一次）；素材一并保留。
    expect(retained.has("native-dy-1")).toBe(true);
    expect(retained.has("imported-native-1")).toBe(true);
    // 已下架的条目已经播不了，缓存留着没意义，交给服务端判定回收。
    expect(retained.has("native-dy-2")).toBe(false);
  });

  it("归档未就绪的视频标「素材未就绪」，不谎报缓存失败", async () => {
    // 真实缓存 hook 的早退条件是模块内的 cacheAvailable()，只能从 Tauri 判定这一层打开。
    tauriNative.isTauri.mockReturnValue(true);
    fetchViralVideoMedia.mockRejectedValue({
      code: "VIRAL_MEDIA_PREPARATION_BUSY",
    });
    const base = studio();
    useStudio.mockReturnValue(
      studio({
        review: false,
        data: { ...base.data, videos: [base.data.videos[0]] },
      }),
    );
    render(<ViralPage />);

    expect(await screen.findByText("素材未就绪")).toBeInTheDocument();
    expect(screen.queryByText("缓存失败（可重试）")).toBeNull();
    expect(fetchViralVideoMedia).toHaveBeenCalledWith(
      "douyin",
      "native-dy-1",
      "video",
    );
  });

  it("新卡片开始播放时暂停上一条并保留原播放器", async () => {
    const pause = vi
      .spyOn(HTMLMediaElement.prototype, "pause")
      .mockImplementation(() => {});
    // 两个视频都已缓存：§6.3 之后只有本地文件可播。
    viralCacheBridge.viralCacheLocalUrl.mockImplementation(
      async (_platform, videoId) => `asset://localhost/${videoId}.mp4`,
    );
    const base = studio();
    const second = {
      ...base.data.videos[0],
      id: "dy-2",
      nativeId: "native-dy-2",
      title: "第二条乡墅参考",
    };
    useStudio.mockReturnValue(
      studio({ data: { ...base.data, videos: [base.data.videos[0], second] } }),
    );
    render(<ViralPage />);

    fireEvent.click(
      screen.getByRole("button", { name: "播放 农村建房预算，别只盯着主体" }),
    );
    const firstPlayer = await screen.findByTitle("农村建房预算，别只盯着主体");
    fireEvent.click(
      screen.getByRole("button", { name: "播放 第二条乡墅参考" }),
    );
    await screen.findByTitle("第二条乡墅参考");

    expect(pause).toHaveBeenCalledWith();
    expect(firstPlayer).toBeInTheDocument();
    pause.mockRestore();
  });

  it("快速切换卡片时旧请求晚返回不会抢占播放", async () => {
    const resolvers = new Map<string, (value: string | null) => void>();
    viralCacheBridge.viralCacheLocalUrl.mockImplementation(
      (_platform, videoId) =>
        new Promise((resolve) => {
          resolvers.set(videoId, resolve);
        }),
    );
    const base = studio();
    const second = {
      ...base.data.videos[0],
      id: "dy-2",
      nativeId: "native-dy-2",
      title: "第二条乡墅参考",
    };
    useStudio.mockReturnValue(
      studio({ data: { ...base.data, videos: [base.data.videos[0], second] } }),
    );
    render(<ViralPage />);

    fireEvent.click(
      screen.getByRole("button", { name: "播放 农村建房预算，别只盯着主体" }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "播放 第二条乡墅参考" }),
    );
    // 两次点击都会去查本地缓存；先让后点击的那条返回并开始播放。
    await waitFor(() => expect(resolvers.has("native-dy-1")).toBe(true));
    await waitFor(() => expect(resolvers.has("native-dy-2")).toBe(true));
    resolvers.get("native-dy-2")?.("asset://localhost/native-dy-2.mp4");
    expect(await screen.findByTitle("第二条乡墅参考")).toHaveAttribute(
      "src",
      "asset://localhost/native-dy-2.mp4",
    );

    // 先点击的那条晚返回，不得抢走播放。
    resolvers.get("native-dy-1")?.("asset://localhost/native-dy-1.mp4");
    await waitFor(() => {
      expect(screen.queryByTitle("农村建房预算，别只盯着主体")).toBeNull();
    });
  });

  it("未提供的爆款统计逐项显示破折号", () => {
    const base = studio();
    useStudio.mockReturnValue(
      studio({
        data: {
          ...base.data,
          videos: [
            {
              ...base.data.videos[0],
              comments: null,
              shares: null,
              collections: null,
            },
          ],
        },
      }),
    );
    render(<ViralPage />);

    expect(screen.getByTitle("评论")).toHaveTextContent(/^—$/);
    expect(screen.getByTitle("转发")).toHaveTextContent(/^—$/);
    expect(screen.getByTitle("收藏")).toHaveTextContent(/^—$/);
  });

  it.each([0, 1])(
    "两平台卡片与详情逐字段区分未知、真零和已有统计：%s",
    (platformIndex) => {
      const base = studio();
      const tag = "已上架样例";
      const video = {
        ...base.data.videos[platformIndex],
        tags: [tag],
        likes: 1200,
        likeDisplay: null,
        comments: null,
        shares: 0,
        collections: null,
        statisticsUpdatedAt: "2026-10-12T08:00:00Z",
        statisticsCheckedAt: "2026-10-12T09:00:00Z",
        statisticsStatus: "partial" as const,
        statisticsSource:
          platformIndex === 0 ? "platform_search" : "platform_detail",
      };
      const value = studio({ data: { ...base.data, videos: [video] } });
      useStudio.mockReturnValue(value);
      const view = render(<ViralPage />);
      if (platformIndex === 1)
        fireEvent.click(screen.getByRole("tab", { name: /视频号/ }));
      expect(screen.queryByText(/统计来源：/)).not.toBeInTheDocument();
      // 标签已从卡片浮层移除，统计仍逐字段保留。
      expect(screen.queryByText(`#${tag}`)).not.toBeInTheDocument();
      expect(screen.getByTitle("点赞")).toHaveTextContent("1,200");
      expect(screen.getByTitle("评论")).toHaveTextContent(/^—$/);
      expect(screen.getByTitle("转发")).toHaveTextContent(/^0$/);
      expect(screen.getByTitle("收藏")).toHaveTextContent(/^—$/);
      view.unmount();
      useStudio.mockReturnValue({
        ...value,
        state: {
          ...value.state,
          page: "viral-detail",
          selectedVideoId: video.id,
        },
      });
      render(<ViralDetailPage />);
      expect(screen.getByTitle("点赞")).toHaveTextContent("1,200");
      expect(screen.getByTitle("评论")).toHaveTextContent(/^—$/);
      expect(screen.getByTitle("转发")).toHaveTextContent(/^0$/);
      expect(
        screen.queryByText(/统计来源：|最近核验：/),
      ).not.toBeInTheDocument();
      expect(screen.queryByText(/视频摘要/)).not.toBeInTheDocument();
      expect(screen.getByText(video.description)).toBeInTheDocument();
      expect(screen.getByText(`#${tag}`)).toBeInTheDocument();
      expect(screen.getByTitle("收藏")).toHaveTextContent(/^—$/);
    },
  );

  it("已有点赞与缺失评论保持响应原值，不自动读取统计缓存", async () => {
    listViralVideos.mockReturnValue(new Promise(() => {}));
    const base = studio();
    const video = {
      ...missingWechatVideo(),
      likes: 1200,
      statisticsUpdatedAt: "2026-10-12T08:00:00Z",
    };
    render(
      <StatefulViralPage
        value={studio({
          review: false,
          data: { ...base.data, videos: [video] },
        })}
      />,
    );
    fireEvent.click(screen.getByRole("tab", { name: /视频号/ }));
    expect(screen.queryByText(/本次部分指标未更新/)).not.toBeInTheDocument();
    expect(screen.getByTitle("点赞")).toHaveTextContent("1,200");
    expect(screen.getByTitle("评论")).toHaveTextContent(/^—$/);
    expect(
      screen.queryByText(/统计时间：2026-10-12T08:00:00Z/),
    ).not.toBeInTheDocument();
    await act(async () => Promise.resolve());
    expect(fetchViralVideoStatistics).not.toHaveBeenCalled();
    expect(refreshViralVideoStatistics).not.toHaveBeenCalled();
  });

  it("非首页发布条目在客户列表首屏和下一页可见，私有导入不混入", async () => {
    const base = studio();
    const first = viralItem(71, {
      homepageFeatured: false,
      title: "普通发布首屏",
    });
    const second = viralItem(72, {
      homepageFeatured: false,
      title: "普通发布次页",
    });
    const privateVideo = {
      ...base.data.videos[0],
      homepageFeatured: false,
      pushedAt: null,
      id: "private",
      nativeId: "private",
      title: "私有链接导入",
    };
    listViralVideos
      .mockResolvedValueOnce({
        platform: "douyin",
        sort: "hot",
        categories: [],
        items: [first],
        fetchedAt: null,
        hasMore: true,
        nextCursor: "published-page-2",
        total: 2,
      })
      .mockResolvedValueOnce({
        platform: "douyin",
        sort: "hot",
        categories: [],
        items: [second],
        fetchedAt: null,
        hasMore: false,
        nextCursor: null,
        total: 2,
      });
    render(
      <StatefulViralPage
        value={studio({
          review: false,
          data: { ...base.data, videos: [privateVideo] },
        })}
      />,
    );
    expect(await screen.findByText("普通发布首屏")).toBeInTheDocument();
    expect(screen.queryByText("私有链接导入")).not.toBeInTheDocument();
    fireEvent.click(
      await screen.findByRole("button", { name: "加载更多视频" }),
    );
    expect(await screen.findByText("普通发布次页")).toBeInTheDocument();
    expect(screen.getByText("普通发布首屏")).toBeInTheDocument();
    expect(listViralVideos).toHaveBeenNthCalledWith(1, "douyin", "hot", {
      limit: 12,
    });
    expect(listViralVideos).toHaveBeenNthCalledWith(2, "douyin", "hot", {
      limit: 12,
      cursor: "published-page-2",
    });
  });

  it.each([true, false])(
    "缺统计时保留缺值且没有补全入口或上游请求（审核：%s）",
    async (review) => {
      listViralVideos.mockReturnValue(new Promise(() => {}));
      const base = studio();
      const value = studio({
        review,
        data: { ...base.data, videos: [missingWechatVideo()] },
      });
      useStudio.mockReturnValue(value);
      const view = render(<ViralPage />);
      fireEvent.click(screen.getByRole("tab", { name: /视频号/ }));
      await act(async () => Promise.resolve());
      view.rerender(<ViralPage />);

      for (const label of ["点赞", "评论", "转发", "收藏"]) {
        expect(screen.getByTitle(label)).toHaveTextContent(/^—$/);
      }
      expect(
        screen.queryByRole("button", { name: /补全统计|刷新资源|忽略/ }),
      ).toBeNull();
      expect(screen.queryByText(/还没补全|补全只对|正在补全/)).toBeNull();
      expect(fetchViralVideoStatistics).not.toHaveBeenCalled();
      expect(refreshViralVideoStatistics).not.toHaveBeenCalled();
      expect(refreshViralVideoResource).not.toHaveBeenCalled();
      expect(getWorkspacePricing).not.toHaveBeenCalled();
      expect(value.openLive).not.toHaveBeenCalled();
    },
  );

  it("列表直接使用响应附带的统计，翻页与重渲染不另行补采", async () => {
    const base = studio();
    const first = viralItem(1, {
      platform: "wechat_channels",
      title: "响应内统计一",
      likes: 1200,
      likeDisplay: null,
      comments: 44,
      shares: 0,
      collects: null,
    });
    const second = viralItem(2, {
      platform: "wechat_channels",
      title: "响应内统计二",
      comments: 99,
    });
    listViralVideos
      .mockResolvedValueOnce({ items: [], hasMore: false })
      .mockResolvedValueOnce({
        items: [first],
        hasMore: true,
        nextCursor: "statistics-page-2",
      })
      .mockResolvedValueOnce({ items: [second], hasMore: false });
    const view = render(
      <StatefulViralPage
        value={studio({ review: false, data: { ...base.data, videos: [] } })}
      />,
    );
    await waitFor(() => expect(listViralVideos).toHaveBeenCalledOnce());
    fireEvent.click(screen.getByRole("tab", { name: /视频号/ }));
    await screen.findByText(first.title);
    expect(screen.getByTitle("点赞")).toHaveTextContent("1,200");
    expect(screen.getByTitle("评论")).toHaveTextContent("44");
    expect(screen.getByTitle("转发")).toHaveTextContent(/^0$/);
    expect(screen.getByTitle("收藏")).toHaveTextContent(/^—$/);
    fireEvent.click(screen.getByRole("button", { name: "加载更多视频" }));
    await screen.findByText(second.title);
    view.rerender(
      <StatefulViralPage
        value={studio({ review: false, data: { ...base.data, videos: [] } })}
      />,
    );
    expect(
      screen.getAllByTitle("评论").map((node) => node.textContent),
    ).toEqual(["44", "99"]);
    expect(fetchViralVideoStatistics).not.toHaveBeenCalled();
    expect(refreshViralVideoStatistics).not.toHaveBeenCalled();
    expect(refreshViralVideoResource).not.toHaveBeenCalled();
  });

  it("视频号详情使用免费详情响应附带统计，不单独读取或补采", async () => {
    const base = studio();
    const value = studio({
      review: false,
      state: {
        ...base.state,
        page: "viral-detail",
        selectedVideoId: "wx-1",
      },
    });
    openViralVideoDetail.mockResolvedValue(
      viralDetailView(
        viralItem(1, {
          platform: "wechat_channels",
          videoId: "native-wx-1",
          title: "服务端确认的庭院详情",
          likes: 1200,
          likeDisplay: null,
          comments: 44,
          shares: 0,
          collects: null,
        }),
      ),
    );
    useStudio.mockReturnValue(value);
    render(<ViralDetailPage />);

    expect(
      await screen.findByRole("heading", { name: "服务端确认的庭院详情" }),
    ).toBeInTheDocument();
    expect(screen.getByTitle("点赞")).toHaveTextContent("1,200");
    expect(screen.getByTitle("评论")).toHaveTextContent("44");
    expect(screen.getByTitle("转发")).toHaveTextContent(/^0$/);
    expect(screen.getByTitle("收藏")).toHaveTextContent(/^—$/);
    expect(openViralVideoDetail).toHaveBeenCalledExactlyOnceWith(
      "wechat_channels",
      "native-wx-1",
    );
    expect(fetchViralVideoStatistics).not.toHaveBeenCalled();
    expect(refreshViralVideoStatistics).not.toHaveBeenCalled();
  });

  it("爆款列表默认渲染前十二条并保留平台筛选", () => {
    const base = studio();
    const videos = Array.from({ length: 7 }, (_, index) => ({
      ...base.data.videos[0],
      id: `dy-${index + 1}`,
      title: `乡墅参考 ${index + 1}`,
    }));
    useStudio.mockReturnValue(studio({ data: { ...base.data, videos } }));
    render(<ViralPage />);
    expect(screen.getByText("乡墅参考 7")).toBeInTheDocument();
    expect(screen.getByText("乡墅参考 1")).toBeInTheDocument();
    expect(screen.queryByText("上拉加载更多…")).toBeNull();
  });

  it("爆款超出十二条时先渲染十二条并提供滚动加载占位", () => {
    const base = studio();
    const videos = Array.from({ length: 15 }, (_, index) => ({
      ...base.data.videos[0],
      id: `dy-${index + 1}`,
      title: `乡墅参考 ${index + 1}`,
    }));
    useStudio.mockReturnValue(studio({ data: { ...base.data, videos } }));
    render(<ViralPage />);
    expect(screen.getByText("乡墅参考 12")).toBeInTheDocument();
    expect(screen.queryByText("乡墅参考 13")).toBeNull();
    expect(screen.getByText("上拉加载更多…")).toBeInTheDocument();
  });

  it("爆款视频按热度或发布时间排序", () => {
    const base = studio();
    const videos = Array.from({ length: 7 }, (_, index) => ({
      ...base.data.videos[0],
      id: `dy-${index + 1}`,
      title: `排序参考 ${index + 1}`,
      likes: (index + 1) * 100,
      publishedAt: 1788600000 - index,
    }));
    useStudio.mockReturnValue(studio({ data: { ...base.data, videos } }));
    const view = render(<ViralPage />);

    const titles = () =>
      // 标题浮层压图（布局重设计后）：h3 在 cover 的 overlay-text 里。
      [...view.container.querySelectorAll(".viral-card-overlay-text h3")].map(
        (node) => node.textContent,
      );
    expect(titles()[0]).toBe("排序参考 7");
    fireEvent.change(screen.getByLabelText("排序方式"), {
      target: { value: "最新" },
    });
    expect(titles()[0]).toBe("排序参考 1");
  });

  it("切换最新排序时按当前平台重新读取列表", async () => {
    const value = studio({ review: false });
    useStudio.mockReturnValue(value);
    render(<ViralPage />);

    fireEvent.change(screen.getByLabelText("排序方式"), {
      target: { value: "最新" },
    });

    await waitFor(() =>
      expect(listViralVideos).toHaveBeenCalledWith("douyin", "latest", {
        limit: 12,
      }),
    );
  });

  it("非审核列表使用服务端游标分页，并提供可键盘触发的加载入口", async () => {
    const base = studio();
    const item = {
      platform: "douyin" as const,
      videoId: "native-dy-1",
      category: "建房预算",
      title: "农村建房预算，别只盯着主体",
      author: "乡墅建房笔记",
      authorAvatar: null,
      verified: true,
      coverUrl: "/studio/demo.jpg",
      durationMs: 88_000,
      likes: 18_000,
      comments: 10,
      shares: 20,
      collects: 30,
      publishedAt: 1_788_600_000,
      publishedDisplay: null,
      likeDisplay: "1.8万",
      tags: [],
      hasPlayableAudio: true,
      playUrl: null,
      isFavorite: false,
      availability: "available" as const,
    };
    listViralVideos
      .mockResolvedValueOnce({
        platform: "douyin",
        sort: "hot",
        categories: ["建房预算"],
        items: [item],
        fetchedAt: "2026-09-07T12:00:00Z",
        hasMore: true,
        nextCursor: "cursor-2",
        total: 13,
      })
      .mockResolvedValueOnce({
        platform: "douyin",
        sort: "hot",
        categories: ["建房预算"],
        items: [{ ...item, videoId: "native-dy-2", title: "第二页视频" }],
        fetchedAt: "2026-09-07T12:00:00Z",
        hasMore: false,
        nextCursor: null,
        total: 13,
      });
    useStudio.mockReturnValue(
      studio({ review: false, data: { ...base.data, videos: [] } }),
    );
    render(<ViralPage />);

    await waitFor(() =>
      expect(listViralVideos).toHaveBeenCalledWith("douyin", "hot", {
        limit: 12,
      }),
    );
    const loadMore = await screen.findByRole("button", {
      name: "加载更多视频",
    });
    fireEvent.keyDown(loadMore, { key: "Enter" });
    await waitFor(() =>
      expect(listViralVideos).toHaveBeenCalledWith("douyin", "hot", {
        limit: 12,
        cursor: "cursor-2",
      }),
    );
  });

  it("阶段三榜单切换范围后追加一页，每次只请求当前范围的两页", async () => {
    const base = studio({ review: false });
    const first = {
      items: Array.from({ length: 12 }, (_, index) => viralItem(index + 1)),
      hasMore: true,
      nextCursor: "cursor-2",
      total: 13,
    };
    const page = (cursor?: string) =>
      cursor === first.nextCursor
        ? {
            items: [viralItem(13)],
            hasMore: false,
            nextCursor: null,
            total: 13,
          }
        : first;
    listViralVideos.mockImplementation(async (_, __, options) =>
      page(options.cursor),
    );
    listViralFavorites.mockImplementation(async (options) =>
      page(options.cursor),
    );
    let renders = 0;
    const view = render(
      <Profiler
        id="viral"
        onRender={() => {
          renders++;
        }}
      >
        <StatefulViralPage
          value={{ ...base, data: { ...base.data, videos: [] } }}
        />
      </Profiler>,
    );
    await act(async () => {});
    const all = screen.getByRole("tab", { name: "全部爆款" });
    const saved = screen.getByRole("tab", { name: "我的收藏" });
    const counts = () => ({
      renders,
      videos: listViralVideos.mock.calls.length,
      favorites: listViralFavorites.mock.calls.length,
    });
    await measureStudio(
      "viral-list",
      async () => {
        const favorites = all.getAttribute("aria-selected") === "true";
        const before = counts();
        await act(async () => (favorites ? saved : all).click());
        const more = view.container.querySelector<HTMLButtonElement>(
          ".viral-reveal-sentinel",
        );
        expect(more).toHaveTextContent("加载更多视频");
        await act(async () => more?.click());
        expect(view.container.querySelectorAll(".viral-card")).toHaveLength(13);
        expect(screen.getByText("乡墅参考 13")).toBeInTheDocument();
        expect(more).not.toBeInTheDocument();
        expect(counts().favorites - before.favorites).toBe(favorites ? 2 : 0);
        expect(counts().videos - before.videos).toBe(favorites ? 0 : 2);
      },
      counts,
    );
  });

  it("搜索切到收藏再回搜索时丢弃旧深页，只追加新游标对应的结果", async () => {
    const base = studio({ review: false });
    const first = {
      items: [viralItem(1)],
      hasMore: true,
      nextCursor: "old",
      total: 2,
    };
    let resolveLate!: (value: typeof first) => void;
    const late = new Promise<typeof first>((resolve) => {
      resolveLate = resolve;
    });
    listViralVideos
      .mockResolvedValueOnce({ items: [viralItem(9)], total: 1 })
      .mockResolvedValueOnce(first)
      .mockReturnValueOnce(late)
      .mockResolvedValueOnce({ ...first, nextCursor: "new" })
      .mockResolvedValueOnce({
        items: [viralItem(3)],
        hasMore: false,
        nextCursor: null,
        total: 2,
      });
    render(<StatefulViralPage value={base} />);
    await screen.findByText("乡墅参考 9");
    fireEvent.change(screen.getByRole("searchbox"), {
      target: { value: " 庭院 " },
    });
    fireEvent.click(screen.getByRole("button", { name: "搜索已上架视频" }));
    fireEvent.click(
      await screen.findByRole("button", { name: "加载更多视频" }),
    );
    fireEvent.click(screen.getByRole("tab", { name: "我的收藏" }));
    await screen.findByText("暂无收藏视频");
    fireEvent.click(screen.getByRole("tab", { name: "全部爆款" }));
    const more = await screen.findByRole("button", { name: "加载更多视频" });
    await act(async () => resolveLate({ ...first, items: [viralItem(2)] }));
    expect(screen.queryByText("乡墅参考 2")).toBeNull();
    fireEvent.click(more);
    expect(await screen.findByText("乡墅参考 3")).toBeInTheDocument();
    expect(screen.getByText("乡墅参考 1")).toBeInTheDocument();
    expect(listViralVideos).toHaveBeenCalledTimes(5);
    expect(listViralVideos).toHaveBeenLastCalledWith("douyin", "hot", {
      keyword: "庭院",
      limit: 12,
      cursor: "new",
    });
    expect(listViralFavorites).toHaveBeenCalledOnce();
  });

  it("连续加载至少三十条并去除跨页重复项", async () => {
    const base = studio({ review: false });
    listViralVideos
      .mockResolvedValueOnce({
        platform: "douyin",
        sort: "hot",
        categories: ["建房预算"],
        items: Array.from({ length: 12 }, (_, index) => viralItem(index + 1)),
        fetchedAt: "2026-09-07T12:00:00Z",
        hasMore: true,
        nextCursor: "cursor-2",
        total: 31,
      })
      .mockResolvedValueOnce({
        platform: "douyin",
        sort: "hot",
        categories: ["建房预算"],
        items: [
          viralItem(12),
          ...Array.from({ length: 11 }, (_, index) => viralItem(index + 13)),
        ],
        fetchedAt: "2026-09-07T12:00:00Z",
        hasMore: true,
        nextCursor: "cursor-3",
        total: 31,
      })
      .mockResolvedValueOnce({
        platform: "douyin",
        sort: "hot",
        categories: ["建房预算"],
        items: Array.from({ length: 8 }, (_, index) => viralItem(index + 24)),
        fetchedAt: "2026-09-07T12:00:00Z",
        hasMore: false,
        nextCursor: null,
        total: 31,
      });

    render(
      <StatefulViralPage
        value={{ ...base, data: { ...base.data, videos: [] } }}
      />,
    );

    fireEvent.click(
      await screen.findByRole("button", { name: "加载更多视频" }),
    );
    expect(await screen.findByText("乡墅参考 23")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "加载更多视频" }));

    expect(await screen.findByText("乡墅参考 31")).toBeInTheDocument();
    expect(screen.getAllByText("乡墅参考 12")).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "加载更多视频" })).toBeNull();
  });

  it("分页请求在途时忽略连续触发，失败后保留同一游标供重试", async () => {
    const base = studio({ review: false });
    let resolvePage:
      | ((value: Awaited<ReturnType<typeof listViralVideos>>) => void)
      | undefined;
    listViralVideos
      .mockResolvedValueOnce({
        platform: "douyin",
        sort: "hot",
        categories: ["建房预算"],
        items: Array.from({ length: 12 }, (_, index) => viralItem(index + 1)),
        fetchedAt: "2026-09-07T12:00:00Z",
        hasMore: true,
        nextCursor: "cursor-2",
        total: 13,
      })
      .mockReturnValueOnce(
        new Promise((resolve) => {
          resolvePage = resolve;
        }),
      )
      .mockRejectedValueOnce(new Error("temporary failure"))
      .mockResolvedValueOnce({
        platform: "douyin",
        sort: "hot",
        categories: ["建房预算"],
        items: [viralItem(13)],
        fetchedAt: "2026-09-07T12:00:00Z",
        hasMore: false,
        nextCursor: null,
        total: 13,
      });
    render(
      <StatefulViralPage
        value={{ ...base, data: { ...base.data, videos: [] } }}
      />,
    );

    const loadMore = await screen.findByRole("button", {
      name: "加载更多视频",
    });
    fireEvent.click(loadMore);
    fireEvent.keyDown(loadMore, { key: "Enter" });
    expect(listViralVideos).toHaveBeenCalledTimes(2);

    resolvePage?.({
      platform: "douyin",
      sort: "hot",
      categories: ["建房预算"],
      items: [],
      fetchedAt: "2026-09-07T12:00:00Z",
      hasMore: true,
      nextCursor: "cursor-2",
      total: 13,
    });
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "加载更多视频" }),
      ).toBeEnabled(),
    );
    fireEvent.click(screen.getByRole("button", { name: "加载更多视频" }));
    expect(await screen.findByText("加载更多失败，请重试")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "加载更多视频" }));

    expect(await screen.findByText("乡墅参考 13")).toBeInTheDocument();
    expect(listViralVideos).toHaveBeenLastCalledWith("douyin", "hot", {
      limit: 12,
      cursor: "cursor-2",
    });
  });

  it("游标失效时清除当前上下文快照并自动恢复首屏", async () => {
    const base = studio({ review: false });
    listViralVideos
      .mockResolvedValueOnce({
        platform: "douyin",
        sort: "hot",
        categories: ["建房预算"],
        items: Array.from({ length: 12 }, (_, index) => viralItem(index + 1)),
        fetchedAt: "2026-09-07T12:00:00Z",
        hasMore: true,
        nextCursor: "expired-cursor",
        total: 13,
      })
      .mockRejectedValueOnce(
        Object.assign(new Error("分页游标无效，请刷新列表"), {
          code: "VIRAL_CURSOR_INVALID",
        }),
      )
      .mockResolvedValueOnce({
        platform: "douyin",
        sort: "hot",
        categories: ["建房预算"],
        items: [viralItem(31, { title: "恢复后的首屏" })],
        fetchedAt: "2026-09-07T12:01:00Z",
        hasMore: false,
        nextCursor: null,
        total: 1,
      });
    render(
      <StatefulViralPage
        value={{ ...base, data: { ...base.data, videos: [] } }}
      />,
    );

    fireEvent.click(
      await screen.findByRole("button", { name: "加载更多视频" }),
    );

    expect(await screen.findByText("恢复后的首屏")).toBeInTheDocument();
    expect(listViralVideos).toHaveBeenNthCalledWith(2, "douyin", "hot", {
      limit: 12,
      cursor: "expired-cursor",
    });
    expect(listViralVideos).toHaveBeenNthCalledWith(3, "douyin", "hot", {
      limit: 12,
    });
    expect(listViralVideos).toHaveBeenCalledTimes(3);
  });

  it("切换平台后丢弃上一平台迟到的分页结果", async () => {
    const base = studio();
    const updateData = vi.fn();
    const item = {
      platform: "douyin" as const,
      videoId: "native-dy-1",
      category: "建房预算",
      title: "抖音首页视频",
      author: "作者",
      authorAvatar: null,
      verified: false,
      coverUrl: "/studio/demo.jpg",
      durationMs: 30_000,
      likes: 100,
      comments: 1,
      shares: 2,
      collects: 3,
      publishedAt: 1_788_600_000,
      publishedDisplay: null,
      likeDisplay: "100",
      tags: [],
      hasPlayableAudio: true,
      playUrl: null,
      isFavorite: false,
      availability: "available" as const,
    };
    let resolveOldPage:
      | ((value: {
          platform: "douyin";
          sort: "hot";
          categories: string[];
          items: Array<typeof item>;
          fetchedAt: string;
          hasMore: boolean;
          nextCursor: null;
          total: number;
        }) => void)
      | undefined;
    listViralVideos
      .mockResolvedValueOnce({
        platform: "douyin",
        sort: "hot",
        categories: ["建房预算"],
        items: [item],
        fetchedAt: "2026-09-07T12:00:00Z",
        hasMore: true,
        nextCursor: "cursor-2",
        total: 2,
      })
      .mockReturnValueOnce(
        new Promise((resolve) => {
          resolveOldPage = resolve;
        }),
      )
      .mockResolvedValueOnce({
        platform: "wechat_channels",
        sort: "hot",
        categories: [],
        items: [],
        fetchedAt: "2026-09-07T12:00:01Z",
        hasMore: false,
        nextCursor: null,
        total: 0,
      });
    useStudio.mockReturnValue(
      studio({
        review: false,
        data: { ...base.data, videos: [] },
        updateData,
      }),
    );
    render(<ViralPage />);

    const loadMore = await screen.findByRole("button", {
      name: "加载更多视频",
    });
    updateData.mockClear();
    fireEvent.click(loadMore);
    fireEvent.click(screen.getByRole("tab", { name: /视频号/ }));
    await waitFor(() =>
      expect(listViralVideos).toHaveBeenCalledWith("wechat_channels", "hot", {
        limit: 12,
      }),
    );

    resolveOldPage?.({
      platform: "douyin",
      sort: "hot",
      categories: ["建房预算"],
      items: [{ ...item, videoId: "native-dy-late", title: "迟到的抖音视频" }],
      fetchedAt: "2026-09-07T12:00:00Z",
      hasMore: false,
      nextCursor: null,
      total: 2,
    });
    await Promise.resolve();

    expect(updateData).toHaveBeenCalledTimes(1);
  });

  it("冷库刷新时保持页面可用并显示采集状态", async () => {
    const base = studio();
    listViralVideos.mockResolvedValue({
      platform: "douyin",
      sort: "hot",
      categories: [],
      items: [],
      fetchedAt: null,
      stale: true,
      refreshing: true,
      refreshError: null,
      hasMore: false,
      nextCursor: null,
      total: 0,
    });
    useStudio.mockReturnValue(
      studio({ review: false, data: { ...base.data, videos: [] } }),
    );

    render(<ViralPage />);

    expect(
      await screen.findAllByText("正在采集爆款视频，当前先展示已缓存内容…"),
    ).not.toHaveLength(0);
    expect(screen.getByText("暂无爆款视频")).toBeInTheDocument();
  });

  it("切换账号后立即清除旧收藏并忽略上一账号的迟到响应", async () => {
    let current = studio({
      review: false,
      user: { id: "user-a" } as StudioContextValue["user"],
    });
    useStudio.mockImplementation(() => current);
    let resolveUserA!: (value: {
      platform: "douyin";
      sort: "hot";
      categories: string[];
      items: ViralVideoItem[];
      fetchedAt: null;
      hasMore: false;
      nextCursor: null;
      total: number;
    }) => void;
    listViralVideos.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveUserA = resolve;
      }),
    );
    const view = render(<ViralPage />);

    current = {
      ...current,
      user: { id: "user-b" } as StudioContextValue["user"],
    };
    listViralVideos.mockResolvedValueOnce({
      platform: "douyin",
      sort: "hot",
      categories: [],
      items: [viralItem(1, { isFavorite: false })],
      fetchedAt: null,
      hasMore: false,
      nextCursor: null,
      total: 1,
    });
    view.rerender(<ViralPage />);

    await waitFor(() => expect(listViralVideos).toHaveBeenCalledTimes(2));
    resolveUserA({
      platform: "douyin",
      sort: "hot",
      categories: [],
      items: [viralItem(1, { isFavorite: true })],
      fetchedAt: null,
      hasMore: false,
      nextCursor: null,
      total: 1,
    });
    await act(async () => Promise.resolve());

    expect(
      screen.getByRole("button", {
        name: "收藏 农村建房预算，别只盯着主体",
      }),
    ).toHaveAttribute("aria-pressed", "false");
  });

  it.each([
    ["全部", "成功"],
    ["全部", "失败"],
    ["收藏", "成功"],
    ["收藏", "失败"],
  ] as const)("%s深页在切换账号后忽略迟到%s", async (scope, outcome) => {
    let resolvePage!: (
      value: Awaited<ReturnType<typeof listViralVideos>>,
    ) => void;
    let rejectPage!: (reason: Error) => void;
    const deferred = new Promise<Awaited<ReturnType<typeof listViralVideos>>>(
      (resolve, reject) => {
        resolvePage = resolve;
        rejectPage = reject;
      },
    );
    const firstPage = {
      platform: "douyin" as const,
      sort: "hot" as const,
      categories: [],
      items: [viralItem(1, { isFavorite: scope === "收藏" })],
      fetchedAt: null,
      hasMore: true,
      nextCursor: "cursor-2",
      total: 2,
    };
    if (scope === "全部") {
      listViralVideos
        .mockResolvedValueOnce(firstPage)
        .mockReturnValueOnce(deferred)
        .mockReturnValueOnce(new Promise(() => undefined));
    } else {
      listViralFavorites
        .mockResolvedValueOnce(firstPage)
        .mockReturnValueOnce(deferred)
        .mockReturnValueOnce(new Promise(() => undefined));
    }
    const updateData = vi.fn();
    let current = studio({
      review: false,
      user: { id: "user-a" } as StudioContextValue["user"],
      updateData,
    });
    useStudio.mockImplementation(() => current);
    const view = render(<RenderWindowTrigger />);
    if (scope === "收藏") {
      fireEvent.click(screen.getByRole("tab", { name: "我的收藏" }));
    }
    fireEvent.click(
      await screen.findByRole("button", { name: "加载更多视频" }),
    );
    updateData.mockClear();

    current = {
      ...current,
      user: { id: "user-b" } as StudioContextValue["user"],
    };
    const settle = () => {
      if (outcome === "成功") {
        resolvePage({
          ...firstPage,
          items: [viralItem(2, { title: "旧账号迟到深页" })],
          hasMore: false,
          nextCursor: null,
        });
      } else {
        rejectPage(new Error("旧账号深页失败"));
      }
    };
    view.rerender(<RenderWindowTrigger onLayout={settle} />);
    await act(async () => Promise.resolve());

    expect(updateData).not.toHaveBeenCalled();
    expect(screen.queryByText("旧账号迟到深页")).toBeNull();
    expect(screen.queryByText("加载更多失败，请重试")).toBeNull();
  });

  it("新账号首屏尚未启动时不能沿用旧账号游标加载深页", async () => {
    listViralVideos
      .mockResolvedValueOnce({
        platform: "douyin",
        sort: "hot",
        categories: [],
        items: [viralItem(1)],
        fetchedAt: null,
        hasMore: true,
        nextCursor: "user-a-cursor",
        total: 2,
      })
      .mockReturnValueOnce(new Promise(() => undefined));
    let current = studio({
      review: false,
      user: { id: "user-a" } as StudioContextValue["user"],
    });
    useStudio.mockImplementation(() => current);
    const view = render(<RenderWindowTrigger />);
    await screen.findByRole("button", { name: "加载更多视频" });

    current = {
      ...current,
      user: { id: "user-b" } as StudioContextValue["user"],
    };
    view.rerender(
      <RenderWindowTrigger
        onLayout={() =>
          screen.getByRole("button", { name: "加载更多视频" }).click()
        }
      />,
    );

    expect(
      listViralVideos.mock.calls.filter(([, , options]) => options?.cursor),
    ).toHaveLength(0);
  });

  it("收藏使用持久化接口并在保存失败时回滚乐观状态", async () => {
    saveViralFavorite.mockRejectedValueOnce(new Error("收藏失败"));
    const value = studio({ review: false });
    listViralVideos.mockReturnValueOnce(new Promise(() => undefined));
    render(<StatefulViralPage value={value} />);

    const button = screen.getByRole("button", {
      name: "收藏 农村建房预算，别只盯着主体",
    });
    fireEvent.click(button);
    expect(button).toHaveAttribute("aria-pressed", "true");
    await waitFor(() =>
      expect(button).toHaveAttribute("aria-pressed", "false"),
    );
    expect(saveViralFavorite).toHaveBeenCalledWith("douyin", "native-dy-1");
    expect(value.notify).toHaveBeenCalledWith("收藏失败，已恢复原状态");
  });

  it("我的收藏移除卡片后请求失败仍由列表恢复，其他视频的选择不被回滚", async () => {
    const value = studio({ review: false });
    listViralFavorites.mockResolvedValueOnce({
      items: [viralItem(1), viralItem(2)],
      hasMore: false,
      total: 2,
    });
    let reject!: (reason: Error) => void;
    removeViralFavorite.mockReturnValueOnce(
      new Promise((_, onError) => {
        reject = onError;
      }),
    );
    render(<StatefulViralPage value={value} />);
    fireEvent.click(screen.getByRole("tab", { name: "我的收藏" }));
    const first = await screen.findByLabelText("收藏 乡墅参考 1");
    fireEvent.click(first);
    expect(first).not.toBeInTheDocument();
    await act(async () => screen.getByLabelText("收藏 乡墅参考 2").click());
    await act(async () => reject(new Error("移除失败")));
    expect(screen.getByLabelText("收藏 乡墅参考 1")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.queryByLabelText("收藏 乡墅参考 2")).toBeNull();
    expect(value.notify).toHaveBeenCalledWith("收藏失败，已恢复原状态");
    expect(removeViralFavorite).toHaveBeenCalledTimes(2);
  });

  it("取消收藏失败时恢复收藏状态且请求未完成期间不重复提交", async () => {
    let rejectRemoval!: (reason: Error) => void;
    removeViralFavorite.mockReturnValueOnce(
      new Promise((_resolve, reject) => {
        rejectRemoval = reject;
      }),
    );
    listViralVideos.mockResolvedValueOnce({
      platform: "douyin",
      sort: "hot",
      categories: [],
      items: [
        viralItem(1, {
          isFavorite: true,
          title: studio().data.videos[0].title,
        }),
      ],
      fetchedAt: null,
      hasMore: false,
      nextCursor: null,
      total: 1,
    });
    const value = studio({ review: false });
    render(<StatefulViralPage value={value} />);

    const button = await screen.findByRole("button", {
      name: "收藏 农村建房预算，别只盯着主体",
      pressed: true,
    });
    fireEvent.click(button);
    fireEvent.click(button);
    expect(removeViralFavorite).toHaveBeenCalledTimes(1);
    expect(button).toHaveAttribute("aria-pressed", "false");

    rejectRemoval(new Error("取消失败"));
    await waitFor(() => expect(button).toHaveAttribute("aria-pressed", "true"));
    expect(value.notify).toHaveBeenCalledWith("收藏失败，已恢复原状态");
  });

  it("账号渲染完成但被动 effect 尚未执行时仍回滚新账号收藏失败", async () => {
    saveViralFavorite.mockImplementationOnce(() => {
      throw new Error("新账号收藏失败");
    });
    let current = studio({
      review: false,
      user: { id: "user-a" } as StudioContextValue["user"],
    });
    useStudio.mockImplementation(() => current);
    const view = render(<RenderWindowTrigger />);

    vi.mocked(current.patchState).mockClear();
    vi.mocked(current.notify).mockClear();
    current = {
      ...current,
      user: { id: "user-b" } as StudioContextValue["user"],
    };
    view.rerender(
      <RenderWindowTrigger
        onLayout={() =>
          screen
            .getByRole("button", {
              name: "收藏 农村建房预算，别只盯着主体",
            })
            .click()
        }
      />,
    );
    await act(async () => Promise.resolve());

    expect(
      screen.getByRole("button", {
        name: "收藏 农村建房预算，别只盯着主体",
      }),
    ).toHaveAttribute("aria-pressed", "false");
    expect(current.notify).toHaveBeenCalledWith("收藏失败，已恢复原状态");
  });

  it("A到B再回A时旧收藏结算保持静默且不会永久禁用", async () => {
    let rejectUserA!: (reason: Error) => void;
    saveViralFavorite.mockReturnValueOnce(
      new Promise((_resolve, reject) => {
        rejectUserA = reject;
      }),
    );
    const userA = studio({
      review: false,
      user: { id: "user-a" } as StudioContextValue["user"],
    });
    let current = userA;
    useStudio.mockImplementation(() => current);
    const onSavedChange = vi.fn();
    const view = render(
      <FavoriteRenderWindowTrigger onSavedChange={onSavedChange} />,
    );
    fireEvent.click(screen.getByRole("button", { name: /收藏/ }));
    expect(saveViralFavorite).toHaveBeenCalledOnce();

    onSavedChange.mockClear();
    vi.mocked(userA.patchState).mockClear();
    vi.mocked(userA.notify).mockClear();
    current = {
      ...userA,
      user: { id: "user-b" } as StudioContextValue["user"],
    };
    view.rerender(
      <FavoriteRenderWindowTrigger onSavedChange={onSavedChange} />,
    );
    current = userA;
    view.rerender(
      <FavoriteRenderWindowTrigger
        onSavedChange={onSavedChange}
        onLayout={() => rejectUserA(new Error("用户 A 的旧请求失败"))}
      />,
    );
    await act(async () => Promise.resolve());

    expect(screen.getByRole("button", { name: /收藏/ })).toBeEnabled();
    expect(onSavedChange).not.toHaveBeenCalled();
    expect(userA.patchState).not.toHaveBeenCalled();
    expect(userA.notify).not.toHaveBeenCalled();
  });

  it("收藏按钮卸载后旧请求结算不再回滚或通知", async () => {
    let rejectRequest!: (reason: Error) => void;
    saveViralFavorite.mockReturnValueOnce(
      new Promise((_resolve, reject) => {
        rejectRequest = reject;
      }),
    );
    const value = studio({ review: false });
    useStudio.mockReturnValue(value);
    const onSavedChange = vi.fn();
    const view = render(
      <FavoriteRenderWindowTrigger onSavedChange={onSavedChange} />,
    );
    fireEvent.click(screen.getByRole("button", { name: /收藏/ }));
    onSavedChange.mockClear();
    vi.mocked(value.patchState).mockClear();
    vi.mocked(value.notify).mockClear();

    view.unmount();
    rejectRequest(new Error("卸载后的旧请求失败"));
    await act(async () => Promise.resolve());

    expect(onSavedChange).not.toHaveBeenCalled();
    expect(value.patchState).not.toHaveBeenCalled();
    expect(value.notify).not.toHaveBeenCalled();
  });

  it("详情地址保留平台和视频 ID，刷新后可从单条接口恢复", async () => {
    const base = studio();
    const item = {
      platform: "douyin" as const,
      videoId: "native-dy-1",
      category: "建房预算",
      title: "刷新恢复的视频",
      author: "乡墅建房笔记",
      authorAvatar: null,
      verified: true,
      coverUrl: "/studio/demo.jpg",
      durationMs: 88_000,
      likes: 18_000,
      comments: 10,
      shares: 20,
      collects: 30,
      publishedAt: 1_788_600_000,
      publishedDisplay: null,
      likeDisplay: "1.8万",
      tags: [],
      hasPlayableAudio: true,
      playUrl: null,
      isFavorite: false,
      availability: "available" as const,
    };
    openViralVideoDetail.mockResolvedValue(
      viralDetailView(item, { charged: 2, deduped: false }),
    );
    window.history.replaceState(
      null,
      "",
      "/?viralPlatform=douyin&viralVideoId=native-dy-1#studio/viral-detail",
    );
    useStudio.mockReturnValue(
      studio({
        review: false,
        data: { ...base.data, videos: [] },
        state: { ...base.state, page: "viral-detail" },
      }),
    );
    render(<ViralDetailPage />);

    expect(screen.getByText("正在读取视频详情…")).toBeInTheDocument();
    expect(
      await screen.findByRole("heading", { name: "刷新恢复的视频" }),
    ).toBeInTheDocument();
    expect(openViralVideoDetail).toHaveBeenCalledWith("douyin", "native-dy-1");
    // 查看详情免费：即便旧服务端回执里带了扣费数字，页面也不再展示计费回执。
    expect(screen.queryByText(/查看详情扣除/)).not.toBeInTheDocument();
    expect(screen.queryByText(/2\s*积分/)).not.toBeInTheDocument();
    expect(
      screen.getByText("转写可能消耗积分，成片生成前确认费用。"),
    ).toBeInTheDocument();
    expect(createViralImportTask).not.toHaveBeenCalled();
  });

  it.each(["viralExtractIntent", "viralReplicateIntent"] as const)(
    "服务端详情未决时不消费 %s，确认后显示引导或提取报价",
    async (intent) => {
      const base = studio();
      let resolveDetail!: (value: ViralDetailViewResponse) => void;
      openViralVideoDetail.mockReturnValue(
        new Promise((resolve) => {
          resolveDetail = resolve;
        }),
      );
      const value = studio({
        review: false,
        user: { ...base.user, id: `fresh-detail-${intent}` },
        data: {
          ...base.data,
          videos: [{ ...base.data.videos[0], durationMs: 10_000 }],
        },
        state: {
          ...base.state,
          page: "viral-detail",
          selectedVideoId: "dy-1",
          [intent]: true,
        },
      });
      useStudio.mockReturnValue(value);
      render(<ViralDetailPage />);

      expect(openViralVideoDetail).toHaveBeenCalledExactlyOnceWith(
        "douyin",
        "native-dy-1",
      );
      for (const name of ["提取文案", "手动复刻"]) {
        const button = screen.getByRole("button", { name });
        expect(button).toBeDisabled();
        fireEvent.click(button);
      }
      await act(async () => Promise.resolve());
      expect(createViralImportTask).not.toHaveBeenCalled();
      expect(value.patchState).not.toHaveBeenCalledWith({ [intent]: false });
      expect(value.patchDraft).not.toHaveBeenCalled();
      expect(value.navigate).not.toHaveBeenCalled();

      await act(async () => {
        resolveDetail(
          viralDetailView(
            viralItem(1, {
              title: "服务端确认可用",
              durationMs: 10_000,
            }),
          ),
        );
      });
      if (intent === "viralReplicateIntent") {
        expect(
          await screen.findByRole("dialog", { name: "一键复刻使用教程" }),
        ).toBeInTheDocument();
        expect(createViralImportTask).not.toHaveBeenCalled();
      } else {
        const transcript = screen.getByRole("region", { name: "视频口播文案" });
        expect(transcript).toHaveFocus();
        expect(createViralImportTask).not.toHaveBeenCalled();
        fireEvent.click(
          within(transcript).getByRole("button", { name: "提取文案" }),
        );
        await waitFor(() =>
          expect(createViralImportTask).toHaveBeenCalledExactlyOnceWith(
            "douyin",
            "native-dy-1",
            "copy",
            expect.any(String),
          ),
        );
      }
      expect(value.patchState).toHaveBeenCalledWith({ [intent]: false });
    },
  );

  it.each(["pending", "hidden", "unavailable", "error"] as const)(
    "8秒缓存视频详情为 %s 时禁止导入、自动意图和全自动复刻",
    async (result) => {
      const base = studio();
      const value = studio({
        review: false,
        data: {
          ...base.data,
          videos: [{ ...base.data.videos[0], durationMs: 8_000 }],
        },
        state: {
          ...base.state,
          page: "viral-detail",
          selectedVideoId: "dy-1",
          viralExtractIntent: true,
          viralReplicateIntent: true,
        },
      });
      if (result === "pending") {
        openViralVideoDetail.mockReturnValue(new Promise(() => {}));
      } else if (result === "error") {
        openViralVideoDetail.mockRejectedValue(new Error("详情网络断开"));
      } else {
        openViralVideoDetail.mockResolvedValue(
          viralDetailView(
            viralItem(1, {
              title: "服务端已撤回的视频",
              durationMs: 8_000,
              availability: result,
            }),
          ),
        );
      }
      useStudio.mockReturnValue(value);
      render(<ViralDetailPage />);

      if (result === "error") await screen.findByText("详情网络断开");
      else if (result === "pending") await act(async () => Promise.resolve());
      else await screen.findByRole("heading", { name: "服务端已撤回的视频" });
      expect(screen.queryByRole("button", { name: "一键自动复刻" })).toBeNull();
      expect(findActiveReplicaPipeline).not.toHaveBeenCalled();
      expect(initiateReplicaPipeline).not.toHaveBeenCalled();
      for (const name of ["提取文案", "手动复刻"]) {
        const button = screen.getByRole("button", { name });
        expect(button).toBeDisabled();
        fireEvent.click(button);
      }
      expect(createViralImportTask).not.toHaveBeenCalled();
      expect(value.extractScriptFromUpload).not.toHaveBeenCalled();
      expect(value.patchDraft).not.toHaveBeenCalled();
      expect(value.navigate).not.toHaveBeenCalled();
      expect(value.patchState).not.toHaveBeenCalledWith({
        viralExtractIntent: false,
      });
      expect(value.patchState).not.toHaveBeenCalledWith({
        viralReplicateIntent: false,
      });
    },
  );

  it.each(["viralExtractIntent", "viralReplicateIntent"] as const)(
    "视频A详情失败后离开再查看B不会沿用 %s，显式新动作才导入B",
    async (intent) => {
      const base = studio();
      const second = {
        ...base.data.videos[0],
        id: "dy-2",
        nativeId: "native-dy-2",
        title: "仅查看的视频B",
        durationMs: 20_000,
      };
      let current = studio({
        review: false,
        user: { ...base.user, id: `switch-detail-${intent}` },
        data: { ...base.data, videos: [base.data.videos[0], second] },
        state: {
          ...base.state,
          page: "viral-detail",
          selectedVideoId: "dy-1",
          [intent]: true,
        },
      });
      openViralVideoDetail
        .mockRejectedValueOnce(new Error("视频A详情读取失败"))
        .mockResolvedValueOnce(
          viralDetailView(
            viralItem(2, { title: second.title, durationMs: 20_000 }),
          ),
        );
      useStudio.mockImplementation(() => current);
      const view = render(<ViralDetailPage />);
      await screen.findByText("视频A详情读取失败");
      expect(createViralImportTask).not.toHaveBeenCalled();

      current = {
        ...current,
        state: navigateStudioState(current.state, "viral"),
      };
      view.rerender(<ViralPage />);
      current = {
        ...current,
        state: navigateStudioState(current.state, "viral-detail", {
          selectedVideoId: second.id,
        }),
      };
      view.rerender(<ViralDetailPage />);
      await waitFor(() =>
        expect(openViralVideoDetail).toHaveBeenCalledTimes(2),
      );
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "提取文案" })).toBeEnabled(),
      );
      expect(current.state.viralExtractIntent).toBe(false);
      expect(current.state.viralReplicateIntent).toBe(false);
      expect(createViralImportTask).not.toHaveBeenCalled();
      expect(current.navigate).not.toHaveBeenCalled();

      current = {
        ...current,
        state: navigateStudioState(current.state, "viral-detail", {
          selectedVideoId: second.id,
          [intent]: true,
        }),
      };
      view.rerender(<ViralDetailPage />);
      if (intent === "viralReplicateIntent") {
        expect(
          await screen.findByRole("dialog", { name: "一键复刻使用教程" }),
        ).toBeInTheDocument();
        expect(createViralImportTask).not.toHaveBeenCalled();
      } else {
        expect(createViralImportTask).not.toHaveBeenCalled();
        fireEvent.click(screen.getByRole("button", { name: "提取文案" }));
        await waitFor(() =>
          expect(createViralImportTask).toHaveBeenCalledExactlyOnceWith(
            "douyin",
            "native-dy-2",
            "copy",
            expect.any(String),
          ),
        );
      }
    },
  );

  it("已下架视频仍可查看详情，页面不出现任何计费回执", async () => {
    window.history.replaceState(
      null,
      "",
      "/?viralPlatform=douyin&viralVideoId=native-dy-1#studio/viral-detail",
    );
    const base = studio();
    openViralVideoDetail.mockResolvedValue(
      viralDetailView(
        viralItem(1, { title: "已下架的视频", availability: "hidden" }),
        {
          charged: 0,
          deduped: false,
          billable: false,
        },
      ),
    );
    useStudio.mockReturnValue(
      studio({
        review: false,
        data: { ...base.data, videos: [] },
        state: { ...base.state, page: "viral-detail" },
      }),
    );
    render(<ViralDetailPage />);

    expect(
      await screen.findByRole("heading", { name: "已下架的视频" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/未计费|扣积分|扣除/)).not.toBeInTheDocument();
  });

  it("查看详情失败时不展示计费回执，只提示失败原因", async () => {
    window.history.replaceState(
      null,
      "",
      "/?viralPlatform=douyin&viralVideoId=native-dy-1#studio/viral-detail",
    );
    const base = studio();
    // 失败即未完成计费：服务端同事务回滚，客户端不能留下「已扣费」的错觉。
    openViralVideoDetail.mockRejectedValue(new Error("视频详情暂不可用"));
    useStudio.mockReturnValue(
      studio({
        review: false,
        data: base.data,
        // 列表里已有条目：失败后仍可阅读免费字段，只是不给计费回执。
        state: { ...base.state, page: "viral-detail", selectedVideoId: "dy-1" },
      }),
    );
    render(<ViralDetailPage />);

    expect(await screen.findByText("视频详情暂不可用")).toBeInTheDocument();
    expect(screen.queryByText(/本次查看详情扣除/)).not.toBeInTheDocument();
    expect(screen.queryByText(/本次查看不再扣积分/)).not.toBeInTheDocument();
  });

  it("查看详情免费后不再有积分不足分支：失败只透传原因，不打开钱包", async () => {
    window.history.replaceState(
      null,
      "",
      "/?viralPlatform=douyin&viralVideoId=native-dy-1#studio/viral-detail",
    );
    const base = studio();
    const insufficient = Object.assign(new Error("积分不足"), {
      code: "INSUFFICIENT_CREDITS",
    });
    openViralVideoDetail.mockRejectedValue(insufficient);
    const value = studio({
      review: false,
      data: base.data,
      state: { ...base.state, page: "viral-detail", selectedVideoId: "dy-1" },
    });
    useStudio.mockReturnValue(value);
    render(<ViralDetailPage />);

    // 2026-10-06 拍板查看免费：这个分支理论上已不可达；若仍收到该错误，
    // 与普通失败同一处理——展示原因，不打开钱包。
    expect(await screen.findByText("积分不足")).toBeInTheDocument();
    expect(value.openLive).not.toHaveBeenCalled();
  });

  it("刷新带路由视频标识的详情时只读取一次", async () => {
    window.history.replaceState(
      null,
      "",
      "/?viralPlatform=douyin&viralVideoId=native-dy-1#studio/viral-detail?video=douyin-native-dy-1",
    );
    const base = studio();
    const value = studio({
      review: false,
      data: { ...base.data, videos: [] },
      state: {
        ...base.state,
        page: "viral-detail",
        selectedVideoId: "douyin-native-dy-1",
      },
    });
    function SharedDetail() {
      const [data, setData] = useState(value.data);
      useStudio.mockReturnValue({ ...value, data, updateData: setData });
      return <ViralDetailPage />;
    }
    openViralVideoDetail.mockResolvedValue(viralDetailView(viralItem(1)));
    render(<SharedDetail />);
    await screen.findByLabelText("收藏 乡墅参考 1");
    expect(openViralVideoDetail).toHaveBeenCalledExactlyOnceWith(
      "douyin",
      "native-dy-1",
    );
  });

  it("缓存详情收藏成功后，悬挂的详情回执不能覆盖新收藏", async () => {
    const base = studio();
    const value = studio({
      review: false,
      state: { ...base.state, page: "viral-detail", selectedVideoId: "dy-1" },
    });
    let finish!: (result: ReturnType<typeof viralDetailView>) => void;
    openViralVideoDetail.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    function SharedDetail() {
      const [data, setData] = useState(value.data);
      useStudio.mockReturnValue({ ...value, data, updateData: setData });
      return <ViralDetailPage />;
    }
    render(<SharedDetail />);
    const button = screen.getByLabelText("收藏 农村建房预算，别只盯着主体");
    await act(async () => button.click());
    expect(button).toHaveAttribute("aria-pressed", "true");
    await act(async () =>
      finish(viralDetailView(viralItem(1, { isFavorite: false }))),
    );
    expect(screen.getByLabelText("收藏 乡墅参考 1")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(saveViralFavorite).toHaveBeenCalledTimes(1);
  });

  it("列表刷新期间收藏成功以后，迟到的旧列表不能覆盖新收藏", async () => {
    const firstPage = {
      platform: "douyin" as const,
      sort: "hot" as const,
      categories: [],
      items: [viralItem(1, { isFavorite: false })],
      fetchedAt: null,
      hasMore: false,
      nextCursor: null,
      total: 1,
    };
    let finish!: (result: typeof firstPage) => void;
    listViralVideos.mockResolvedValueOnce(firstPage).mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    render(<StatefulViralPage value={studio({ review: false })} />);
    const button = await screen.findByLabelText("收藏 乡墅参考 1");
    fireEvent(window, new Event("focus"));
    expect(listViralVideos).toHaveBeenCalledTimes(2);
    await act(async () => button.click());
    expect(button).toHaveAttribute("aria-pressed", "true");
    await act(async () => finish(firstPage));
    expect(screen.getByLabelText("收藏 乡墅参考 1")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(saveViralFavorite).toHaveBeenCalledTimes(1);
  });

  it("详情收藏写回共享视频，历史别名和新标识合并为同一条", async () => {
    const base = studio();
    const value = studio({
      review: false,
      state: { ...base.state, page: "viral-detail", selectedVideoId: "dy-1" },
    });
    function SharedDetail() {
      const [data, setData] = useState(value.data);
      useStudio.mockReturnValue({ ...value, data, updateData: setData });
      return <ViralDetailPage />;
    }
    openViralVideoDetail.mockResolvedValueOnce(viralDetailView(viralItem(1)));
    render(<SharedDetail />);
    const button = await screen.findByLabelText("收藏 乡墅参考 1");
    await act(async () => button.click());
    expect(button).toHaveAttribute("aria-pressed", "true");
    expect(saveViralFavorite).toHaveBeenCalledExactlyOnceWith(
      "douyin",
      "native-dy-1",
    );
    expect(
      (useStudio() as StudioContextValue).data.videos.filter(
        (item) => item.nativeId === "native-dy-1",
      ),
    ).toEqual([
      expect.objectContaining({ title: "乡墅参考 1", isFavorite: true }),
    ]);
    expect(value.patchState).not.toHaveBeenCalledWith(
      expect.objectContaining({ favorites: expect.anything() }),
    );
  });

  it("详情页切换账号后重新读取当前账号的收藏状态", async () => {
    window.history.replaceState(
      null,
      "",
      "/?viralPlatform=douyin&viralVideoId=native-dy-1#studio/viral-detail",
    );
    const initial = studio();
    let current = studio({
      review: false,
      user: { id: "user-a" } as StudioContextValue["user"],
      state: {
        ...initial.state,
        page: "viral-detail",
        selectedVideoId: "dy-1",
      },
    });
    useStudio.mockImplementation(() => current);
    openViralVideoDetail
      .mockResolvedValueOnce(
        viralDetailView(
          viralItem(1, {
            title: "农村建房预算，别只盯着主体",
            isFavorite: true,
          }),
        ),
      )
      .mockResolvedValueOnce(
        viralDetailView(
          viralItem(1, {
            title: "农村建房预算，别只盯着主体",
            isFavorite: false,
          }),
        ),
      );
    const view = render(<ViralDetailPage />);

    const button = screen.getByRole("button", {
      name: "收藏 农村建房预算，别只盯着主体",
    });
    await waitFor(() => expect(button).toHaveAttribute("aria-pressed", "true"));
    current = {
      ...current,
      user: { id: "user-b" } as StudioContextValue["user"],
    };
    view.rerender(<ViralDetailPage />);

    await waitFor(() => expect(openViralVideoDetail).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(button).toHaveAttribute("aria-pressed", "false"),
    );
  });

  it("详情页账号已渲染时同步拒绝旧账号迟到成功", async () => {
    window.history.replaceState(
      null,
      "",
      "/?viralPlatform=douyin&viralVideoId=native-dy-1#studio/viral-detail",
    );
    let resolveUserA!: (value: ViralDetailViewResponse) => void;
    openViralVideoDetail
      .mockReturnValueOnce({
        // biome-ignore lint/suspicious/noThenProperty: 同步 thenable 用于复现 render 到 passive effect 之间的响应窗口。
        then(resolve: (value: ViralDetailViewResponse) => void) {
          resolveUserA = resolve;
          return { catch: () => undefined };
        },
      })
      .mockReturnValueOnce(new Promise(() => undefined));
    const initial = studio();
    let current = studio({
      review: false,
      user: { id: "user-a" } as StudioContextValue["user"],
      data: { ...initial.data, videos: [] },
      state: { ...initial.state, page: "viral-detail" },
    });
    useStudio.mockImplementation(() => current);
    const view = render(<DetailRenderWindowTrigger />);
    await waitFor(() => expect(openViralVideoDetail).toHaveBeenCalledTimes(1));

    vi.mocked(current.updateData).mockClear();
    current = {
      ...current,
      user: { id: "user-b" } as StudioContextValue["user"],
    };
    view.rerender(
      <DetailRenderWindowTrigger
        onLayout={() =>
          resolveUserA(
            viralDetailView(viralItem(1, { title: "用户 A 的迟到详情" })),
          )
        }
      />,
    );

    expect(current.updateData).not.toHaveBeenCalled();
    expect(screen.queryByText("用户 A 的迟到详情")).toBeNull();
  });

  it("非审核工作区不把示例三十条当作真实采集数据", () => {
    useStudio.mockReturnValue(
      studio({ review: false, data: { ...studio().data, videos: [] } }),
    );
    render(<ViralPage />);
    expect(screen.getByRole("tab", { name: "抖音 0" })).toBeInTheDocument();
    expect(screen.getByText("暂无爆款视频")).toBeInTheDocument();
    expect(
      screen.getByText("暂无已发布且可用的爆款视频，发布后自动展示。"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("采集参数仅在管理后台配置。"),
    ).not.toBeInTheDocument();
  });

  it("快手手动入口无需绑定账号，草稿读取失败仍可打开官方页面", async () => {
    createPublishRecord.mockClear();
    getStudioDraft.mockRejectedValueOnce(new Error("云端草稿暂不可用"));
    publishAccounts.listCloudPublishAccounts.mockResolvedValue([]);
    const value = studio({ review: false });
    useStudio.mockReturnValue(value);
    render(<PublishPage />);

    fireEvent.click(screen.getByRole("button", { name: "发布工具" }));
    const manual = within(screen.getByRole("region", { name: "快手手动发布" }));
    const link = manual.getByRole("link", { name: "前往快手手动发布" });
    expect(link).toHaveAttribute(
      "href",
      "https://cp.kuaishou.com/article/publish/video",
    );
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(manual.getByText(/手动上传并确认发布/)).toBeInTheDocument();
    expect(manual.getByRole("button", { name: "下载所选成片" })).toBeDisabled();
    await screen.findByText("云端草稿暂不可用");
    expect(link).not.toHaveAttribute("aria-disabled", "true");
    expect(createPublishRecord).not.toHaveBeenCalled();
  });

  it("快手手动发布复用所选成片下载和草稿文案，不创建自动发布记录", async () => {
    createPublishRecord.mockClear();
    publishAccounts.listCloudPublishAccounts.mockResolvedValue([]);
    downloadMaterialAsset.mockResolvedValue(undefined);
    const writeText = vi.fn(async (_text: string) => {});
    const clipboardDescriptor = Object.getOwnPropertyDescriptor(
      navigator,
      "clipboard",
    );
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    const base = studio();
    const value = studio({
      review: false,
      state: { ...base.state, selectedAssetId: "ready-video" },
      data: {
        ...base.data,
        tasks: [],
        assets: [
          {
            id: "ready-video",
            assetId: "ready-video",
            materialId: "asset:ready-video",
            name: "庭院成片",
            kind: "video",
            group: "成片",
            source: "任务中心",
            saved: true,
          },
        ],
      },
    });
    useStudio.mockReturnValue(value);
    try {
      render(<PublishPage />);
      await waitFor(() =>
        expect(screen.getByLabelText("发布标题")).toBeEnabled(),
      );
      fireEvent.change(screen.getByLabelText("发布标题"), {
        target: { value: "乡墅庭院设计" },
      });
      fireEvent.change(screen.getByLabelText("发布描述"), {
        target: { value: "手动发布说明" },
      });
      fireEvent.change(screen.getByLabelText("添加标签"), {
        target: { value: "庭院" },
      });
      fireEvent.keyDown(screen.getByLabelText("添加标签"), { key: "Enter" });
      fireEvent.click(screen.getByRole("button", { name: "发布工具" }));
      const manual = within(
        screen.getByRole("region", { name: "快手手动发布" }),
      );
      expect(manual.getByText("已选择：庭院成片")).toBeInTheDocument();
      fireEvent.click(manual.getByRole("button", { name: "下载所选成片" }));
      await waitFor(() =>
        expect(downloadMaterialAsset).toHaveBeenCalledWith(
          "asset:ready-video",
          "乡墅庭院设计.mp4",
        ),
      );
      const copy = manual.getByRole("button", { name: "复制快手发布文案" });
      await waitFor(() => expect(copy).toBeEnabled());
      fireEvent.click(copy);
      await waitFor(() =>
        expect(writeText).toHaveBeenCalledWith(
          "乡墅庭院设计\n手动发布说明\n#庭院",
        ),
      );
      expect(createPublishRecord).not.toHaveBeenCalled();
      expect(value.notify).not.toHaveBeenCalledWith(
        expect.stringMatching(/已提交发布|已发布/),
      );
    } finally {
      if (clipboardDescriptor)
        Object.defineProperty(navigator, "clipboard", clipboardDescriptor);
      else Reflect.deleteProperty(navigator, "clipboard");
    }
  });

  it("桌面快手链接调用固定官方页面命令且不自动发布", async () => {
    createPublishRecord.mockClear();
    tauriNative.isTauri.mockReturnValue(true);
    tauriNative.invoke.mockClear();
    useStudio.mockReturnValue(studio());
    render(<PublishPage />);

    fireEvent.click(screen.getByRole("button", { name: "发布工具" }));
    fireEvent.click(screen.getByRole("link", { name: "前往快手手动发布" }));
    await waitFor(() =>
      expect(tauriNative.invoke).toHaveBeenCalledWith("open_kuaishou_creator"),
    );
    expect(createPublishRecord).not.toHaveBeenCalled();
  });

  it("桌面官方页面打开失败显示原因并允许再次打开", async () => {
    tauriNative.isTauri.mockReturnValue(true);
    tauriNative.invoke.mockClear();
    tauriNative.invoke.mockRejectedValueOnce("无法打开快手创作者中心");
    useStudio.mockReturnValue(studio());
    render(<PublishPage />);

    fireEvent.click(screen.getByRole("button", { name: "发布工具" }));
    const link = screen.getByRole("link", { name: "前往快手手动发布" });
    fireEvent.click(link);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "无法打开快手创作者中心",
    );
    fireEvent.click(link);
    await waitFor(() => expect(tauriNative.invoke).toHaveBeenCalledTimes(2));
  });

  it.each([40, 4000])(
    "发布标题编辑不改变成片和草稿，任务换页时重查可交付性（%i 张图）",
    async (size) => {
      const value = studio();
      let reads = 0;
      value.state.selectedAssetId = "v49";
      value.state.publishDrafts = Array.from({ length: 50 }, (_, i) => ({
        id: `d${i}`,
        get assetId() {
          reads++;
          return `v${i}`;
        },
        title: `标题${i}`,
        platform: "抖音",
        account: "",
        description: "发布内容",
        tags: [],
      }));
      const image = {
        ...value.data.assets[0],
        personId: undefined,
        kind: "image" as const,
        group: "参考图",
      };
      value.data.assets = [
        ...Array.from({ length: size }, (_, i) => ({ ...image, id: `i${i}` })),
        ...Array.from({ length: 50 }, (_, i) => ({
          ...image,
          id: `v${i}`,
          name: `视频${i}`,
          kind: "video" as const,
          poster: "/poster.jpg",
        })),
      ];
      value.data = {
        ...value.data,
        tasks: Array.from({ length: size }, (_, i) => ({
          id: `t${i}`,
          title: "作品",
          type: "数字人口播",
          status: "completed",
          submitted: "今天",
          resultId: i === 0 ? "v49" : "v0",
        })),
      };
      useStudio.mockReturnValue(value);
      const view = render(<PublishPage />);
      const title = screen.getByLabelText("发布标题");
      expect(title).toHaveValue("标题49");
      await measureStudio(
        `publish-title-${size}`,
        (i) => {
          fireEvent.change(title, { target: { value: `编辑${i}` } });
        },
        () => ({ reads }),
      );
      expect((title as HTMLInputElement).value).toMatch(/^编辑/);
      expect(screen.getByAltText("视频49 视频预览")).toBeInTheDocument();
      useStudio.mockReturnValue({
        ...value,
        data: { ...value.data, tasks: value.data.tasks.slice(1) },
      });
      view.rerender(<PublishPage />);
      expect(screen.queryByAltText("视频49 视频预览")).not.toBeInTheDocument();
      expect(value.patchState).not.toHaveBeenCalled();
    },
  );

  it("审核示例发布草稿独立保存，不覆盖口播脚本", () => {
    const base = studio();
    const value = studio({
      state: {
        ...base.state,
        selectedAssetId: "completed-video",
        draft: {
          ...base.state.draft,
          script: {
            ...base.state.draft.script,
            text: "口播终稿不得被发布表单覆盖",
          },
        },
      },
      data: {
        ...base.data,
        assets: [
          ...base.data.assets,
          {
            id: "other-video",
            name: "不应被随机选作预览的视频.mp4",
            kind: "video",
            poster: "/studio/other.jpg",
            group: "成片",
            source: "任务中心",
            saved: true,
          },
          {
            id: "completed-video",
            name: "张工 · 建房预算确认版.mp4",
            kind: "video",
            poster: "/studio/completed.jpg",
            group: "成片",
            source: "任务中心",
            saved: true,
          },
        ],
        tasks: [
          {
            id: "task-completed",
            title: "张工 · 建房预算确认版",
            type: "数字人口播",
            status: "completed",
            submitted: "今天 09:27",
            resultId: "completed-video",
          },
        ],
      },
    });
    useStudio.mockReturnValue(value);
    const view = render(<PublishPage />);
    expect(
      screen.getByAltText("张工 · 建房预算确认版.mp4 视频预览"),
    ).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("发布标题"), {
      target: { value: "乡墅建房预算避坑清单" },
    });
    fireEvent.change(screen.getByLabelText("添加标签"), {
      target: { value: " #建房避坑 " },
    });
    fireEvent.click(screen.getByRole("button", { name: "添加话题标签" }));
    const footer = within(screen.getByRole("contentinfo"));
    expect(footer.getAllByRole("button")).toEqual([
      footer.getByRole("button", { name: "保存草稿" }),
      footer.getByRole("button", { name: "立即发布" }),
    ]);
    expect(
      screen.getByRole("button", { name: "移除标签 建房避坑" }),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("添加标签")).toHaveAttribute(
      "placeholder",
      "输入话题标签",
    );
    fireEvent.change(screen.getByLabelText("添加标签"), {
      target: { value: "建房避坑" },
    });
    fireEvent.keyDown(screen.getByLabelText("添加标签"), { key: "Enter" });
    expect(
      screen.getAllByRole("button", { name: "移除标签 建房避坑" }),
    ).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "保存草稿" }));
    expect(value.saveDraft).not.toHaveBeenCalled();
    expect(value.state.draft.script.text).toBe("口播终稿不得被发布表单覆盖");
    expect(
      screen.getByText("已保存审核示例草稿，未同步到云端。"),
    ).toBeInTheDocument();
    expect(value.patchState).toHaveBeenCalledWith({
      publishDrafts: [
        expect.objectContaining({
          assetId: "completed-video",
          coverId: "completed-video",
          description: "主体之外，门窗、水电、防水和庭院，也要提前规划。",
          platform: "抖音",
          tags: ["农村自建房", "建房预算", "建房避坑"],
          title: "乡墅建房预算避坑清单",
        }),
      ],
    });
    const savedState = (
      value.patchState as unknown as {
        mock: { calls: Array<[Partial<StudioState>]> };
      }
    ).mock.calls.at(-1)?.[0];
    view.unmount();
    useStudio.mockReturnValue(
      studio({
        ...value,
        state: { ...value.state, ...savedState },
      }),
    );
    render(<PublishPage />);
    expect(screen.getByLabelText("发布标题")).toHaveValue(
      "乡墅建房预算避坑清单",
    );
    expect(screen.getByLabelText("发布描述")).toHaveValue(
      "主体之外，门窗、水电、防水和庭院，也要提前规划。",
    );
    expect(
      screen.getByRole("button", { name: "移除标签 农村自建房" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "移除标签 建房避坑" }),
    ).toBeInTheDocument();
    expect(value.state.draft.script.text).toBe("口播终稿不得被发布表单覆盖");
    // Review mode never submits a real delivery.
    expect(screen.getByRole("button", { name: "立即发布" })).toBeDisabled();
  });

  it("发布草稿使用云端版本保存，失败保留表单且不提示成功", async () => {
    const base = studio();
    const value = studio({
      review: false,
      state: { ...base.state, selectedAssetId: "ready-video" },
      data: {
        ...base.data,
        tasks: [],
        assets: [
          {
            id: "ready-video",
            assetId: "ready-video",
            name: "成片",
            kind: "video",
            group: "成片",
            source: "任务中心",
            saved: true,
          },
        ],
      },
    });
    getStudioDraft.mockResolvedValueOnce({
      revision: 7,
      payload: { drafts: [] },
    });
    saveStudioDraft.mockRejectedValueOnce(
      new Error("云端草稿已在其他窗口更新"),
    );
    useStudio.mockReturnValue(value);
    render(<PublishPage />);
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "保存草稿" })).toBeEnabled(),
    );
    fireEvent.change(screen.getByLabelText("发布标题"), {
      target: { value: "新标题" },
    });
    fireEvent.click(screen.getByRole("button", { name: "保存草稿" }));
    await screen.findByText("云端草稿已在其他窗口更新");
    expect(saveStudioDraft).toHaveBeenCalledWith(
      "publishing",
      {
        drafts: [
          expect.objectContaining({ title: "新标题", assetId: "ready-video" }),
        ],
      },
      false,
      7,
    );
    expect(screen.getByLabelText("发布标题")).toHaveValue("新标题");
    expect(screen.queryByText("已保存到云端，可在刷新后继续编辑。")).toBeNull();
    saveStudioDraft.mockResolvedValueOnce({ revision: 8 });
    fireEvent.click(screen.getByRole("button", { name: "保存草稿" }));
    await screen.findByText("已保存到云端，可在刷新后继续编辑。");
    expect(value.patchState).toHaveBeenLastCalledWith({
      publishDrafts: [expect.objectContaining({ title: "新标题" })],
    });
  });

  it.each([
    [true, true],
    [false, true],
    [true, false],
    [false, false],
  ])(
    "历史发布成片按素材接口确认权限（可访问：%s，已有任务：%s）",
    async (available, hasRecentTask) => {
      const base = studio();
      const value = studio({
        review: false,
        state: { ...base.state, selectedAssetId: "historical-video" },
        data: {
          ...base.data,
          tasks: hasRecentTask
            ? [
                {
                  id: "new-task",
                  title: "近期成片",
                  type: "数字人口播",
                  status: "completed",
                  submitted: "今天",
                  resultId: "new-video",
                },
              ]
            : [],
          assets: [
            {
              id: "historical-video",
              name: "历史成片",
              kind: "video",
              group: "成片",
              source: "任务中心",
              saved: true,
              allowedActions: ["download"],
            },
          ],
        },
      });
      getStudioDraft.mockResolvedValueOnce({
        revision: 3,
        payload: {
          drafts: [
            {
              id: "old-draft",
              assetId: "historical-video",
              coverId: "asset:historical-cover",
              title: "旧发布草稿",
              description: "正文",
              account: "",
              platform: "抖音",
              tags: [],
            },
          ],
        },
      });
      resolveMaterials.mockResolvedValueOnce({
        items: available
          ? [
              material("historical-video", {
                media_type: "video",
                content_type: "video/mp4",
              }),
            ]
          : [],
      });
      useStudio.mockReturnValue(value);
      render(<PublishPage />);
      await waitFor(() =>
        expect(value.patchState).toHaveBeenCalledWith({
          publishDrafts: [expect.objectContaining({ id: "old-draft" })],
        }),
      );
      expect(resolveMaterials).toHaveBeenCalledWith([
        "asset:historical-video",
        "asset:historical-cover",
      ]);
      if (available) {
        const update = vi.mocked(value.updateData).mock.calls.at(-1)?.[0];
        const next = update?.(value.data);
        expect(
          next?.assets.find((asset) => asset.id === "historical-video")?.url,
        ).toBe("https://storage.test/material");
      }
      const save = screen.getByRole("button", { name: "保存草稿" });
      if (available) expect(save).toBeEnabled();
      else expect(save).toBeDisabled();
    },
  );

  it("正式模式不伪造已发布数量或已连接账号", async () => {
    const base = studio();
    const value = studio({
      review: false,
      state: { ...base.state, selectedAssetId: "completed-video" },
      data: {
        ...base.data,
        assets: [
          ...base.data.assets,
          {
            id: "completed-video",
            name: "乡墅建房预算确认版.mp4",
            kind: "video",
            poster: "/studio/completed.jpg",
            group: "成片",
            source: "任务中心",
            saved: true,
          },
        ],
        tasks: [
          {
            id: "task-completed",
            title: "乡墅建房预算确认版",
            type: "数字人口播",
            status: "completed",
            submitted: "今天 09:27",
            resultId: "completed-video",
          },
        ],
      },
    });
    useStudio.mockReturnValue(value);
    render(<PublishPage />);

    expect(screen.getByRole("heading", { name: "发布管理" })).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "草稿" }));
    expect(screen.getByText("草稿保存在云端，可反复编辑")).toBeInTheDocument();
    expect(screen.queryByText(/待发布\s*0/)).not.toBeInTheDocument();
    expect(screen.queryByText(/已发布\s*0/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "发布记录" }));
    expect(await screen.findByText("暂无发布记录")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "编辑发布" }));
    await screen.findByText("尚未连接该平台账号，请先扫码连接");
    expect(screen.getByRole("button", { name: "立即发布" })).toBeDisabled();
    fireEvent.click(
      screen.getByRole("button", { name: "前往用户档案管理账号" }),
    );
    expect(value.navigate).toHaveBeenCalledWith("profile");
  });

  it("选择服务端账号后可立即发布或按时区换算的定时发布", async () => {
    const confirm = vi.spyOn(window, "confirm");
    createPublishRecord.mockReset();
    const base = studio();
    const value = studio({
      review: false,
      state: { ...base.state, selectedAssetId: "ready-video" },
      data: {
        ...base.data,
        tasks: [],
        assets: [
          {
            id: "ready-video",
            assetId: "ready-video",
            materialId: "asset:ready-video",
            name: "成片",
            kind: "video",
            group: "成片",
            source: "任务中心",
            saved: true,
          },
        ],
      },
    });
    publishAccounts.listCloudPublishAccounts.mockResolvedValue([
      {
        id: "cloud-douyin",
        platform: "douyin",
        platform_user_id: "uid-1",
        username: "张工说乡墅",
        verified_at: 1,
        status: "connected",
        error_message: null,
        source: "cloud",
      },
      {
        id: "cloud-dead",
        platform: "douyin",
        platform_user_id: "uid-2",
        username: "失效账号",
        verified_at: 1,
        status: "invalid",
        error_message: "登录过期",
        source: "desktop",
      },
    ]);
    getStudioDraft.mockResolvedValueOnce({
      revision: 3,
      payload: { drafts: [] },
    });
    createPublishRecord.mockResolvedValue({
      id: "rec-1",
      platform: "douyin",
      scheduled_at: null,
      status: "queued",
    });
    useStudio.mockReturnValue(value);
    render(<PublishPage />);
    const select = await screen.findByLabelText("选择发布账号");
    fireEvent.change(select, { target: { value: "cloud-dead" } });
    expect(
      screen.getByText("该账号登录态已失效，请在用户档案中重新扫码后再发布。"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "立即发布" })).toBeDisabled();
    fireEvent.change(select, { target: { value: "cloud-douyin" } });
    fireEvent.change(screen.getByLabelText("发布标题"), {
      target: { value: "立即发的标题" },
    });
    fireEvent.click(screen.getByRole("button", { name: "立即发布" }));
    await waitFor(() =>
      expect(createPublishRecord).toHaveBeenCalledWith({
        account_id: "cloud-douyin",
        video_material_id: "asset:ready-video",
        cover_material_id: null,
        title: "立即发的标题",
        description: "",
        tags: [],
        scheduled_at: null,
      }),
    );
    expect(value.notify).toHaveBeenCalledWith("已提交发布 · 抖音");
    expect(listPublishRecords).toHaveBeenCalled();

    // Scheduled: the datetime-local value is local wall-clock time → ISO instant.
    fireEvent.click(screen.getByRole("radio", { name: "定时发布" }));
    const timeInput = screen.getByLabelText("定时发布时间");
    fireEvent.change(timeInput, { target: { value: "2020-01-01T10:00" } });
    fireEvent.click(screen.getByRole("button", { name: "定时发布" }));
    await screen.findByText("定时发布至少需要提前 3 分钟。");
    expect(createPublishRecord).toHaveBeenCalledTimes(1);
    const future = new Date(Date.now() + 3 * 60 * 60 * 1000);
    future.setSeconds(0, 0);
    const pad = (n: number) => String(n).padStart(2, "0");
    const local = `${future.getFullYear()}-${pad(future.getMonth() + 1)}-${pad(future.getDate())}T${pad(future.getHours())}:${pad(future.getMinutes())}`;
    fireEvent.change(timeInput, { target: { value: local } });
    createPublishRecord.mockResolvedValueOnce({
      id: "rec-2",
      platform: "douyin",
      scheduled_at: future.toISOString(),
      status: "queued",
    });
    fireEvent.click(screen.getByRole("button", { name: "定时发布" }));
    await waitFor(() => expect(createPublishRecord).toHaveBeenCalledTimes(2));
    expect(createPublishRecord.mock.calls[1][0].scheduled_at).toBe(
      future.toISOString(),
    );
    expect(value.notify).toHaveBeenCalledWith("已加入定时发布队列 · 抖音");
    expect(confirm).not.toHaveBeenCalled();
  });

  it("快手仅立即发布，确认前保留草稿且不发送发布请求", async () => {
    const confirm = vi
      .spyOn(window, "confirm")
      .mockReturnValueOnce(false)
      .mockReturnValueOnce(true);
    createPublishRecord.mockReset();
    createPublishRecord.mockResolvedValueOnce({
      id: "ks-record",
      platform: "kuaishou",
      scheduled_at: null,
      status: "queued",
    });
    publishAccounts.listCloudPublishAccounts.mockResolvedValueOnce([
      {
        id: "ks-cloud",
        platform: "kuaishou",
        platform_user_id: "ks-user",
        username: "庭院设计账号",
        verified_at: 1,
        status: "connected",
        error_message: null,
        source: "cloud",
      },
      {
        id: "other-account",
        platform: "douyin",
        platform_user_id: "dy-user",
        username: "抖音账号",
        status: "connected",
        source: "cloud",
      },
    ]);
    const base = studio();
    const value = studio({
      review: false,
      state: { ...base.state, selectedAssetId: "ks-video" },
      data: {
        ...base.data,
        tasks: [],
        assets: [
          {
            id: "ks-video",
            materialId: "asset:ks-video",
            name: "庭院成片",
            kind: "video",
            group: "成片",
            source: "任务中心",
            saved: true,
          },
          {
            id: "ks-cover",
            materialId: "asset:ks-cover",
            name: "庭院封面",
            kind: "image",
            group: "发布封面",
            source: "素材库",
            saved: true,
          },
        ],
      },
    });
    useStudio.mockReturnValue(value);
    render(<PublishPage />);
    const platform = screen.getByRole("button", { name: "快手" });
    await waitFor(() => expect(platform).toBeEnabled());
    fireEvent.click(screen.getByRole("radio", { name: "定时发布" }));
    fireEvent.change(screen.getByLabelText("定时发布时间"), {
      target: { value: "2026-12-01T12:00" },
    });
    const tagInput = screen.getByLabelText("添加标签");
    for (const tag of ["庭院", "设计", "自建房", "排水"]) {
      fireEvent.change(tagInput, { target: { value: tag } });
      fireEvent.keyDown(tagInput, { key: "Enter" });
    }
    fireEvent.click(platform);
    expect(platform).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText("快手目前仅支持立即发布。")).toBeInTheDocument();
    expect(screen.queryByLabelText("定时发布时间")).toBeNull();
    expect(screen.queryByRole("radio", { name: "定时发布" })).toBeNull();
    const accountSelect = await screen.findByLabelText("选择发布账号");
    expect(within(accountSelect).queryByText(/抖音账号/)).toBeNull();
    fireEvent.change(accountSelect, { target: { value: "ks-cloud" } });
    const submit = screen.getByRole("button", { name: "立即发布" });
    expect(submit).toBeDisabled();
    expect(screen.getByText(/请先移除多余标签/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "移除标签 排水" }));
    expect(tagInput).toBeDisabled();
    const title = screen.getByLabelText("发布标题");
    fireEvent.change(title, { target: { value: "  " } });
    expect(submit).toBeDisabled();
    expect(screen.getByText("请填写快手发布标题。")).toBeInTheDocument();
    fireEvent.change(title, { target: { value: " 庭院设计 " } });
    fireEvent.click(screen.getByRole("button", { name: "更换封面" }));
    fireEvent.click(screen.getByRole("button", { name: "选择封面 庭院封面" }));
    saveStudioDraft.mockResolvedValueOnce({ revision: 2 });
    fireEvent.click(screen.getByRole("button", { name: "保存草稿" }));
    await screen.findByText("已保存到云端，可在刷新后继续编辑。");
    expect(saveStudioDraft.mock.lastCall?.[1]).toEqual({
      drafts: [
        expect.objectContaining({
          platform: "快手",
          account: "ks-cloud",
          title: " 庭院设计 ",
          scheduledAt: undefined,
        }),
      ],
    });
    expect(saveStudioDraft.mock.lastCall?.[1].drafts[0]).not.toHaveProperty(
      "publish_confirmed",
    );
    expect(confirm).not.toHaveBeenCalled();
    expect(createPublishRecord).not.toHaveBeenCalled();
    fireEvent.click(submit);
    expect(confirm).toHaveBeenCalledWith(
      expect.stringContaining("庭院设计账号"),
    );
    expect(createPublishRecord).not.toHaveBeenCalled();
    fireEvent.click(submit);
    await waitFor(() =>
      expect(createPublishRecord).toHaveBeenCalledWith({
        account_id: "ks-cloud",
        video_material_id: "asset:ks-video",
        cover_material_id: "asset:ks-cover",
        title: "庭院设计",
        description: "",
        tags: ["庭院", "设计", "自建房"],
        scheduled_at: null,
        options: {},
        publish_confirmed: true,
      }),
    );
    expect(createPublishRecord).toHaveBeenCalledOnce();
    expect(value.notify).toHaveBeenCalledWith("已提交发布 · 快手");
  });

  it("小红书自动发布暂缓：选择时弹出正在开发中且不切换平台", async () => {
    createPublishRecord.mockReset();
    const base = studio();
    const value = studio({
      review: false,
      state: { ...base.state, selectedAssetId: "ready-video" },
      data: {
        ...base.data,
        tasks: [],
        assets: [
          {
            id: "ready-video",
            assetId: "ready-video",
            name: "成片",
            kind: "video",
            group: "成片",
            source: "任务中心",
            saved: true,
          },
        ],
      },
    });
    publishAccounts.listCloudPublishAccounts.mockResolvedValue([
      {
        id: "cloud-xhs",
        platform: "xiaohongshu",
        platform_user_id: "uid-x",
        username: "小红书号",
        verified_at: 1,
        status: "connected",
        error_message: null,
        source: "cloud",
      },
    ]);
    getStudioDraft.mockResolvedValueOnce({
      revision: 1,
      payload: { drafts: [] },
    });
    useStudio.mockReturnValue(value);
    render(<PublishPage />);
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "保存草稿" })).toBeEnabled(),
    );
    const xhsButton = screen.getByRole("button", { name: "小红书" });
    fireEvent.click(xhsButton);
    expect(value.notify).toHaveBeenCalledWith(
      "小红书自动发布正在开发中，敬请期待。",
    );
    // 平台停留在抖音：小红书按钮未激活，也不渲染小红书账号，不发起提交。
    expect(xhsButton).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByRole("button", { name: "抖音" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.queryByText("小红书号")).toBeNull();
    expect(createPublishRecord).not.toHaveBeenCalled();
  });

  it("直接进入发布页但未选择完成视频时不随机回退预览", () => {
    const base = studio();
    useStudio.mockReturnValue(
      studio({
        state: { ...base.state, selectedAssetId: "other-video" },
        data: {
          ...base.data,
          assets: [
            ...base.data.assets,
            {
              id: "other-video",
              name: "仍在生成的视频.mp4",
              kind: "video",
              poster: "/studio/other.jpg",
              group: "成片",
              source: "任务中心",
              saved: true,
            },
            {
              id: "completed-video",
              name: "不可随机回退的完成视频.mp4",
              kind: "video",
              poster: "/studio/completed.jpg",
              group: "成片",
              source: "任务中心",
              saved: true,
            },
          ],
          tasks: [
            {
              id: "task-completed",
              title: "不可随机回退的完成视频",
              type: "数字人口播",
              status: "completed",
              submitted: "今天 09:27",
              resultId: "completed-video",
            },
          ],
        },
      }),
    );
    render(<PublishPage />);

    expect(screen.getByText("暂无可发布成片")).toBeInTheDocument();
    expect(
      screen.queryByAltText("不可随机回退的完成视频.mp4 视频预览"),
    ).toBeNull();
    expect(screen.getByRole("button", { name: "保存草稿" })).toBeDisabled();
  });
});

function oralReplicaFixture(accountId: string) {
  const base = studio();
  const value = studio({
    review: false,
    user: { ...base.user, id: accountId },
    data: {
      ...base.data,
      people: [
        {
          id: "person-1",
          name: "本人",
          role: "",
          version: 1,
          scope: "",
          audience: "",
          expression: "",
          sceneLookCount: 0,
          photoIds: [],
          avatars: [
            {
              id: "a-1",
              name: "默认分身",
              imageId: "asset-1",
              ready: true,
              origin: "视频制作",
              duration: "00:15",
            },
          ],
          voices: [
            { id: "v-1", name: "默认声音", confirmed: true, status: "READY" },
          ],
        },
      ],
    },
  });
  saveReplicaPreference(
    accountId,
    "oral-defaults",
    JSON.stringify(["person-1", "a-1", "v-1"]),
  );
  useStudio.mockReturnValue(value);
  listOralAvatars.mockResolvedValue([
    { id: "a-1", status: "READY", source_kind: "VIDEO" },
  ]);
  listOralVoices.mockResolvedValue([
    { id: "v-1", status: "READY", confirmed: 1, demo_asset_id: "demo" },
  ]);
  createViralImportTask.mockResolvedValue({
    status: "SUCCEEDED",
    projectId: "p-oral",
    sourceAssetId: "asset-oral",
  });
  getLatestScriptFromAudioTask.mockResolvedValue({
    id: "asr-existing",
    status: "SUCCEEDED",
    source_asset_id: "asset-oral",
    result: { text: "原转写文案" },
  });
  getOralPrice.mockResolvedValue({
    quote_token: "quote-1",
    quote_expires_at: Math.floor(Date.now() / 1000) + 120,
    max_credits: 18,
    estimated_credits: 18,
  });
  // 本地上传没有平台原生 ID；两个上传素材也必须分别恢复。
  const video: StudioVideo = {
    ...base.data.videos[0],
    id: "upload:oral-a",
    platformKey: undefined,
    nativeId: undefined,
    durationMs: 45_000,
  };
  return { value, video };
}

function OralReplicaHarness({ video }: { video: StudioVideo }) {
  const [requested, setRequested] = useState(true);
  return (
    <OralReplicaControl
      video={video}
      requested={requested}
      onRequest={() => setRequested(true)}
      onHandled={() => setRequested(false)}
      importVideo={createViralImportTask}
    />
  );
}

async function prepareOralReplica() {
  fireEvent.click(
    await screen.findByRole("button", { name: "确认并提取口播" }),
  );
  const submit = await screen.findByRole("button", { name: "确认并生成口播" });
  await waitFor(() => expect(submit).toBeEnabled());
  return submit;
}

describe("数字人口播请求恢复", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    createOralTask.mockReset();
    getOralPrice.mockReset();
    getLatestScriptFromAudioTask.mockReset();
  });

  it("离页后晚到的成功回执仍保存任务号，重开只恢复原任务", async () => {
    const { video, value } = oralReplicaFixture("oral-late-receipt");
    let resolveSubmission!: (value: { id: string; status: string }) => void;
    createOralTask.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveSubmission = resolve;
        }),
    );
    const view = render(<OralReplicaHarness video={video} />);
    fireEvent.click(await prepareOralReplica());
    expect(createOralTask).toHaveBeenCalledOnce();
    view.unmount();
    await act(async () => {
      resolveSubmission({ id: "oral-late-accepted", status: "QUEUED" });
    });
    expect(value.navigate).not.toHaveBeenCalled();
    render(<OralReplicaHarness video={video} />);
    const receipt = await screen.findByRole("dialog", {
      name: "口播任务已受理",
    });
    expect(receipt).toHaveTextContent("oral-late-accepted");
    expect(createViralImportTask).toHaveBeenCalledOnce();
    expect(createOralTask).toHaveBeenCalledOnce();
    fireEvent.click(within(receipt).getByRole("button", { name: "查看任务" }));
    expect(value.navigate).toHaveBeenCalledWith("tasks");
  });

  it("刷新后保留未知受理请求，重新报价仍使用原文案、素材和幂等键", async () => {
    const { video } = oralReplicaFixture("oral-frozen-refresh");
    createOralTask
      .mockRejectedValueOnce(new Error("网络断开"))
      .mockResolvedValue({ id: "oral-resumed", status: "QUEUED" });
    const view = render(<OralReplicaHarness video={video} />);
    await prepareOralReplica();
    fireEvent.change(screen.getByLabelText("口播文案"), {
      target: { value: "用户确认过的最终文案" },
    });
    fireEvent.click(screen.getByRole("button", { name: "获取口播报价" }));
    fireEvent.click(
      await screen.findByRole("button", { name: "确认并生成口播" }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent("网络断开");
    const firstRequest = createOralTask.mock.calls[0]?.[0];
    view.unmount();
    getOralPrice.mockResolvedValue({
      quote_token: "quote-2",
      quote_expires_at: Math.floor(Date.now() / 1000) + 120,
      max_credits: 21,
      estimated_credits: 21,
    });
    render(
      <OralReplicaHarness video={{ ...video, title: "后来变化的标题" }} />,
    );
    expect(await screen.findByLabelText("口播文案")).toHaveValue(
      "用户确认过的最终文案",
    );
    expect(screen.getByLabelText("口播文案")).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "更换默认分身和声音" }),
    ).toBeDisabled();
    expect(screen.queryByRole("button", { name: "确认并生成口播" })).toBeNull();
    expect(createViralImportTask).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole("button", { name: "获取口播报价" }));
    fireEvent.click(
      await screen.findByRole("button", { name: "继续核对原口播任务" }),
    );
    await screen.findByRole("dialog", { name: "口播任务已受理" });
    expect(createOralTask).toHaveBeenCalledTimes(2);
    expect(createOralTask.mock.calls[1]?.[0]).toEqual({
      ...firstRequest,
      quoteToken: "quote-2",
      maxCredits: 21,
    });
    expect(JSON.stringify(window.localStorage)).not.toContain("quote-1");
    expect(JSON.stringify(window.localStorage)).not.toContain("quote-2");
  });

  it("重开后已同键重试时，旧页面晚到的明确拒绝不能清掉正在恢复的请求", async () => {
    const { video } = oralReplicaFixture("oral-late-rejection-overlap");
    let rejectOriginal!: (reason: unknown) => void;
    let resolveRetry!: (value: { id: string; status: string }) => void;
    createOralTask
      .mockImplementationOnce(
        () =>
          new Promise((_resolve, reject) => {
            rejectOriginal = reject;
          }),
      )
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveRetry = resolve;
          }),
      );
    const original = render(<OralReplicaHarness video={video} />);
    fireEvent.click(await prepareOralReplica());
    original.unmount();
    const retry = render(<OralReplicaHarness video={video} />);
    fireEvent.click(
      await screen.findByRole("button", { name: "获取口播报价" }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "继续核对原口播任务" }),
    );
    expect(createOralTask).toHaveBeenCalledTimes(2);
    expect(createOralTask.mock.calls[1]?.[0].idempotencyKey).toBe(
      createOralTask.mock.calls[0]?.[0].idempotencyKey,
    );
    await act(async () => {
      rejectOriginal(
        Object.assign(new Error("原报价过期"), { code: "QUOTE_EXPIRED" }),
      );
    });
    retry.unmount();
    await act(async () => {
      resolveRetry({ id: "oral-overlap-accepted", status: "QUEUED" });
    });
    render(<OralReplicaHarness video={video} />);
    expect(
      await screen.findByRole("dialog", { name: "口播任务已受理" }),
    ).toHaveTextContent("oral-overlap-accepted");
    expect(createOralTask).toHaveBeenCalledTimes(2);
  });

  it("待核对请求按账号与 video.id 隔离，不串到另一个上传视频", async () => {
    const { video, value } = oralReplicaFixture("oral-isolation-a");
    createOralTask.mockRejectedValue(new Error("网络断开"));
    const view = render(<OralReplicaHarness video={video} />);
    fireEvent.click(await prepareOralReplica());
    await screen.findByRole("alert");
    view.unmount();
    const otherVideo = render(
      <OralReplicaHarness video={{ ...video, id: "upload:oral-b" }} />,
    );
    expect(
      await screen.findByRole("dialog", { name: "用数字人口播复刻" }),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("口播文案")).toBeNull();
    otherVideo.unmount();
    oralReplicaFixture("oral-isolation-b");
    const otherAccount = render(<OralReplicaHarness video={video} />);
    expect(
      await screen.findByRole("dialog", { name: "用数字人口播复刻" }),
    ).toBeInTheDocument();
    otherAccount.unmount();
    useStudio.mockReturnValue(value);
    render(<OralReplicaHarness video={video} />);
    expect(await screen.findByLabelText("口播文案")).toBeDisabled();
    expect(createOralTask).toHaveBeenCalledOnce();
  });

  it("首次明确拒绝后允许修正文案，未知结果后的拒绝仍保留原请求", async () => {
    const { video } = oralReplicaFixture("oral-rejected-vs-uncertain");
    createOralTask
      .mockRejectedValueOnce(
        Object.assign(new Error("文案不符合要求"), {
          code: "ORAL_REQUEST_INVALID",
        }),
      )
      .mockRejectedValueOnce(new Error("网络断开"))
      .mockRejectedValueOnce(
        Object.assign(new Error("暂时无法核对"), {
          code: "ORAL_REQUEST_INVALID",
        }),
      );
    render(<OralReplicaHarness video={video} />);
    fireEvent.click(await prepareOralReplica());
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "文案不符合要求",
    );
    expect(screen.getByLabelText("口播文案")).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "确认并生成口播" }));
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent("网络断开"),
    );
    fireEvent.click(screen.getByRole("button", { name: "继续核对原口播任务" }));
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent("暂时无法核对"),
    );
    expect(screen.getByLabelText("口播文案")).toBeDisabled();
    expect(createOralTask.mock.calls[0]?.[0].idempotencyKey).not.toBe(
      createOralTask.mock.calls[1]?.[0].idempotencyKey,
    );
    expect(createOralTask.mock.calls[1]?.[0].idempotencyKey).toBe(
      createOralTask.mock.calls[2]?.[0].idempotencyKey,
    );
  });

  it("无法持久保存恢复信息时阻止付费提交，内存回退不能绕过检查", async () => {
    const { video } = oralReplicaFixture("oral-storage-unavailable");
    render(<OralReplicaHarness video={video} />);
    const submit = await prepareOralReplica();
    const storage = vi
      .spyOn(Storage.prototype, "setItem")
      .mockImplementation(() => {
        throw new DOMException("Storage unavailable", "QuotaExceededError");
      });
    try {
      fireEvent.click(submit);
      expect(await screen.findByRole("alert")).toHaveTextContent(
        "无法保存任务恢复信息",
      );
      fireEvent.click(submit);
      fireEvent.click(
        await screen.findByRole("button", { name: "获取口播报价" }),
      );
      fireEvent.click(
        await screen.findByRole("button", { name: "继续核对原口播任务" }),
      );
      await screen.findByRole("alert");
      expect(createOralTask).not.toHaveBeenCalled();
    } finally {
      storage.mockRestore();
    }
  });
});

describe("数字人口播编辑草稿", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    createOralTask.mockReset();
    getOralPrice.mockReset();
    getLatestScriptFromAudioTask.mockReset();
  });

  it("改稿关闭后直接恢复编辑稿，刷新也不会被原转写覆盖", async () => {
    const { video } = oralReplicaFixture("oral-edited-draft");
    const view = render(<OralReplicaHarness video={video} />);
    await prepareOralReplica();
    fireEvent.change(screen.getByLabelText("口播文案"), {
      target: { value: "  我改写的第一段\n保留换行和空格  " },
    });
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: "关闭" }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "一键复刻 · 数字人口播" }),
    );
    expect(await screen.findByLabelText("口播文案")).toHaveValue(
      "  我改写的第一段\n保留换行和空格  ",
    );
    expect(screen.getByLabelText("口播文案")).toBeEnabled();
    expect(screen.getByRole("button", { name: "获取口播报价" })).toBeEnabled();
    expect(createViralImportTask).toHaveBeenCalledOnce();
    expect(getLatestScriptFromAudioTask).toHaveBeenCalledOnce();
    view.unmount();
    render(<OralReplicaHarness video={video} />);
    expect(await screen.findByLabelText("口播文案")).toHaveValue(
      "  我改写的第一段\n保留换行和空格  ",
    );
    expect(screen.queryByRole("button", { name: "确认并生成口播" })).toBeNull();
    expect(getOralPrice).toHaveBeenCalledOnce();
    expect(createViralImportTask).toHaveBeenCalledOnce();
    expect(createOralTask).not.toHaveBeenCalled();
    expect(JSON.stringify(window.localStorage)).not.toContain("quote-1");
  });

  it("主动清空的草稿也会保存，并与其他账号、上传视频隔离", async () => {
    const { video, value } = oralReplicaFixture("oral-empty-draft-a");
    const view = render(<OralReplicaHarness video={video} />);
    await prepareOralReplica();
    fireEvent.change(screen.getByLabelText("口播文案"), {
      target: { value: "" },
    });
    view.unmount();
    const otherVideo = render(
      <OralReplicaHarness video={{ ...video, id: "upload:different-draft" }} />,
    );
    expect(
      await screen.findByRole("dialog", { name: "用数字人口播复刻" }),
    ).toBeInTheDocument();
    otherVideo.unmount();
    oralReplicaFixture("oral-empty-draft-b");
    const otherAccount = render(<OralReplicaHarness video={video} />);
    expect(
      await screen.findByRole("dialog", { name: "用数字人口播复刻" }),
    ).toBeInTheDocument();
    otherAccount.unmount();
    useStudio.mockReturnValue(value);
    render(<OralReplicaHarness video={video} />);
    expect(await screen.findByLabelText("口播文案")).toHaveValue("");
    expect(screen.getByRole("button", { name: "获取口播报价" })).toBeDisabled();
    expect(getLatestScriptFromAudioTask).toHaveBeenCalledOnce();
  });

  it("编辑后更换默认素材仍保留文案，不再提取原视频", async () => {
    const { video, value } = oralReplicaFixture("oral-draft-change-assets");
    value.data.people[0].voices.push({
      id: "v-2",
      name: "第二个声音",
      confirmed: true,
      status: "READY",
    });
    createOralTask.mockResolvedValue({
      id: "oral-new-voice",
      status: "QUEUED",
    });
    const view = render(<OralReplicaHarness video={video} />);
    await prepareOralReplica();
    fireEvent.change(screen.getByLabelText("口播文案"), {
      target: { value: "更换声音时保留我编辑的文案" },
    });
    fireEvent.click(screen.getByRole("button", { name: "更换素材" }));
    fireEvent.change(screen.getByLabelText("口播声音"), {
      target: { value: "v-2" },
    });
    fireEvent.click(screen.getByRole("button", { name: "保存默认素材并继续" }));
    expect(await screen.findByLabelText("口播文案")).toHaveValue(
      "更换声音时保留我编辑的文案",
    );
    view.unmount();
    render(<OralReplicaHarness video={video} />);
    fireEvent.click(
      await screen.findByRole("button", { name: "获取口播报价" }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "确认并生成口播" }),
    );
    await screen.findByRole("dialog", { name: "口播任务已受理" });
    expect(createOralTask).toHaveBeenCalledWith(
      expect.objectContaining({
        voiceId: "v-2",
        scriptText: "更换声音时保留我编辑的文案",
      }),
    );
    expect(createViralImportTask).toHaveBeenCalledOnce();
    expect(getLatestScriptFromAudioTask).toHaveBeenCalledOnce();
  });

  it("受理后须显式新建版本；新版本草稿刷新后保留并使用新请求键", async () => {
    const { video } = oralReplicaFixture("oral-explicit-new-version");
    createOralTask.mockResolvedValue({
      id: "oral-first-version",
      status: "QUEUED",
    });
    const view = render(<OralReplicaHarness video={video} />);
    fireEvent.click(await prepareOralReplica());
    const receipt = await screen.findByRole("dialog", {
      name: "口播任务已受理",
    });
    const previousKey = createOralTask.mock.calls[0]?.[0].idempotencyKey;
    fireEvent.click(
      within(receipt).getByRole("button", { name: "新建一个口播版本" }),
    );
    fireEvent.change(screen.getByLabelText("口播文案"), {
      target: { value: "第二版的文案" },
    });
    view.unmount();
    render(<OralReplicaHarness video={video} />);
    expect(await screen.findByLabelText("口播文案")).toHaveValue(
      "第二版的文案",
    );
    expect(screen.getByLabelText("口播文案")).toBeEnabled();
    expect(createOralTask).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole("button", { name: "获取口播报价" }));
    fireEvent.click(
      await screen.findByRole("button", { name: "确认并生成口播" }),
    );
    await screen.findByRole("dialog", { name: "口播任务已受理" });
    expect(createOralTask).toHaveBeenCalledTimes(2);
    expect(createOralTask.mock.calls[1]?.[0].idempotencyKey).not.toBe(
      previousKey,
    );
    expect(createOralTask.mock.calls[1]?.[0].scriptText).toBe("第二版的文案");
    expect(getLatestScriptFromAudioTask).toHaveBeenCalledOnce();
  });
});

describe("全自动复刻入口（M8 v1）", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    findActiveReplicaPipeline.mockResolvedValue({ pipelineId: null });
    fetchReplicaPipeline.mockReset();
  });

  describe("复刻进度轮询", () => {
    const source = {
      id: "sample",
      title: "轮询素材",
      durationMs: 12000,
      platformKey: "douyin",
      nativeId: "1",
    } as const;
    const settled = {
      id: "pipe",
      status: "NEEDS_REVIEW_SETTLED",
      batchId: "initial",
    };
    const delivered = { id: "pipe", status: "DELIVERED" };
    const advance = (ms: number) =>
      act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
      });
    beforeEach(() => {
      vi.useFakeTimers();
      useStudio.mockReturnValue(studio({ review: false }));
      findActiveReplicaPipeline.mockResolvedValue({ pipelineId: "pipe" });
    });
    afterEach(() => {
      vi.useRealTimers();
    });

    it("历史回放：异号终态不能停止当前轮询，恢复后只采用本任务的进度", async () => {
      fetchReplicaPipeline
        .mockResolvedValueOnce({ id: "other", status: "DELIVERED" })
        .mockResolvedValueOnce({
          id: "pipe",
          status: "GENERATING",
          progress: { step: 4, total: 5, label: "正在生成成片" },
        })
        .mockResolvedValueOnce(delivered);
      render(<AdaptiveReplicaControl video={source} />);
      await advance(0);
      expect(screen.getByRole("alert")).toHaveTextContent(/进度暂未同步/);
      expect(screen.queryByText("全自动复刻：已交付")).toBeNull();
      await advance(5000);
      expect(screen.getByText("全自动复刻：正在生成成片")).toBeVisible();
      expect(screen.queryByRole("alert")).toBeNull();
      await advance(10000);
      expect(screen.getByText("全自动复刻：已交付")).toBeVisible();
      expect(fetchReplicaPipeline.mock.calls).toEqual([
        ["pipe"],
        ["pipe"],
        ["pipe"],
      ]);
      expect(confirmReplicaPipeline).not.toHaveBeenCalled();
    });

    it("慢请求完成后再计时，离页终止下一轮", async () => {
      fetchReplicaPipeline.mockImplementation(
        () =>
          new Promise((resolve) => {
            setTimeout(
              () => resolve({ id: "pipe", status: "ANALYZING" }),
              8000,
            );
          }),
      );
      const view = render(<AdaptiveReplicaControl video={source} />);
      await advance(0);
      await advance(12_999);
      expect(fetchReplicaPipeline).toHaveBeenCalledTimes(1);
      await advance(1);
      expect(fetchReplicaPipeline).toHaveBeenCalledTimes(2);
      view.unmount();
      await advance(20_000);
      expect(fetchReplicaPipeline).toHaveBeenCalledTimes(2);
    });

    it.each([
      "DELIVERED",
      "DELIVERED_PARTIAL",
      "FAILED",
      "EXPIRED",
      "CANCELLED",
    ])("%s 终态停止读取", async (status) => {
      fetchReplicaPipeline.mockResolvedValue({ id: "pipe", status });
      render(<AdaptiveReplicaControl video={source} />);
      await advance(0);
      await advance(15_000);
      expect(fetchReplicaPipeline).toHaveBeenCalledTimes(1);
    });

    it("成片已交付时只提示查看与下载，状态带着复核标记也不提示复核", async () => {
      // 旧版状态接口会带 reviewRequired；自动核对的结论不对客户展示。
      const legacyDelivered = {
        id: "pipe",
        status: "DELIVERED",
        reviewRequired: true,
      };
      fetchReplicaPipeline.mockResolvedValue(legacyDelivered);
      render(<AdaptiveReplicaControl video={source} />);
      await advance(0);
      expect(
        screen.getByText(/成片已生成，可在任务中心查看与下载/),
      ).toBeInTheDocument();
      expect(screen.queryByText(/需人工复核/)).not.toBeInTheDocument();
    });

    it("无可访问的原项目时不提供空白项目入口", async () => {
      fetchReplicaPipeline.mockResolvedValue({
        id: "pipe",
        status: "FAILED",
        projectId: null,
        videoId: null,
      });
      render(<AdaptiveReplicaControl video={source} />);
      await advance(0);
      expect(screen.getByText(/不会自动.*扣费/)).toBeVisible();
      expect(screen.queryByText(/打开原项目|转手动继续/)).toBeNull();
    });

    it("首帧失败后展示原任务费用和另行发起的代价，打开原项目不重拆", async () => {
      const value = studio({ review: false });
      useStudio.mockReturnValue(value);
      fetchReplicaPipeline.mockResolvedValue({
        id: "pipe",
        status: "FAILED",
        projectId: "original",
        stageDetail: {
          sourceAssetId: "source-1",
          failureMessage: "首帧候选未通过质检，请在原项目查看。",
        },
        feeSummary: { settledCredits: 30, reservedCredits: 2, newCredits: 0 },
      });
      render(<AdaptiveReplicaControl video={source} />);
      await advance(0);
      expect(screen.getByText(/已结算 30 积分.*仍预占 2 积分/)).toBeVisible();
      expect(screen.getByText(/不会自动.*扣费/)).toBeVisible();
      expect(screen.getByText(/重新发起.*重新报价.*重新拆解/)).toBeVisible();
      fireEvent.click(screen.getByRole("button", { name: "打开原项目继续" }));
      expect(value.navigate).toHaveBeenCalledWith(
        "replica",
        expect.objectContaining({
          draft: expect.objectContaining({
            projectId: "original",
            sourceAssetId: "source-1",
          }),
        }),
      );
      expect(initiateReplicaPipeline).not.toHaveBeenCalled();
    });

    it("待处理仍检查原任务，断网保留上次状态并冻结付费动作，恢复后清除提示", async () => {
      fetchReplicaPipeline
        .mockResolvedValueOnce(settled)
        .mockRejectedValueOnce(new Error("offline"))
        .mockResolvedValue(delivered);
      render(<AdaptiveReplicaControl video={source} />);
      await advance(0);
      await advance(5000);
      expect(screen.getByRole("alert")).toHaveTextContent(/进度暂未同步/);
      expect(screen.getByText("全自动复刻：待核对（已收口）")).toBeVisible();
      expect(screen.getByRole("button", { name: "重新生成" })).toBeDisabled();
      expect(
        screen.queryByRole("button", { name: /重新发起|全自动复刻/ }),
      ).toBeNull();
      await advance(5000);
      expect(screen.getByText("全自动复刻：已交付")).toBeVisible();
      expect(screen.queryByRole("alert")).toBeNull();
      expect(initiateReplicaPipeline).not.toHaveBeenCalled();
    });

    it.each([
      [1, undefined, false],
      [1, 1, false],
      [3, 2, true],
    ] as const)(
      "成片恢复同步时隐藏重做及接受部分成果入口，已恢复 %s 条 / 共 %s 条",
      async (deliverableCount, quantity, canRegenerate) => {
        fetchReplicaPipeline
          .mockResolvedValueOnce({
            ...settled,
            deliverableCount,
            quantity,
            canRegenerate,
          })
          .mockResolvedValue(delivered);
        render(
          <AdaptiveReplicaControl
            video={source}
            presentation="detail"
            secondaryAction={<button type="button">手动复刻</button>}
          />,
        );
        await advance(0);
        expect(screen.getByText(/成片已恢复，正在同步/)).toBeVisible();
        expect(screen.queryByText(/未交付全部成果/)).toBeNull();
        expect(
          screen.queryByRole("button", {
            name: /重新生成|接受已有成果|打开原项目|手动复刻/,
          }),
        ).toBeNull();
        await advance(5000);
        expect(screen.getByText("全自动复刻：已交付")).toBeVisible();
      },
    );

    it("多条成片仅部分恢复时保留允许的重做及接受部分成果入口", async () => {
      fetchReplicaPipeline.mockResolvedValue({
        ...settled,
        deliverableCount: 1,
        quantity: 2,
        canRegenerate: true,
      });
      render(<AdaptiveReplicaControl video={source} />);
      await advance(0);
      expect(screen.queryByText(/成片已恢复，正在同步/)).toBeNull();
      expect(screen.getByRole("button", { name: "重新生成" })).toBeEnabled();
      expect(
        screen.getByRole("button", { name: "接受已有成果" }),
      ).toBeEnabled();
    });

    it("重生成受理后不被晚到的旧状态覆盖，补读失败也不会提示重复付费", async () => {
      const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
      try {
        fetchReplicaPipeline
          .mockResolvedValueOnce(settled)
          .mockImplementationOnce(
            () =>
              new Promise((resolve) => {
                setTimeout(() => resolve(settled), 3000);
              }),
          )
          .mockRejectedValueOnce(new Error("offline"))
          .mockResolvedValue(delivered);
        regenerateReplicaPipeline.mockResolvedValueOnce({
          pipelineId: "pipe",
          status: "GENERATING",
          batchId: "new",
        });
        render(<AdaptiveReplicaControl video={source} />);
        await advance(0);
        await advance(5000);
        fireEvent.click(screen.getByRole("button", { name: "重新生成" }));
        await advance(0);
        await advance(3000);
        expect(screen.getByText("全自动复刻：生成视频中")).toBeVisible();
        expect(screen.queryByRole("button", { name: "重新生成" })).toBeNull();
        expect(screen.getByRole("alert")).toHaveTextContent(/进度暂未同步/);
        await advance(2000);
        expect(screen.getByText("全自动复刻：已交付")).toBeVisible();
        expect(regenerateReplicaPipeline).toHaveBeenCalledOnce();
      } finally {
        confirm.mockRestore();
      }
    });

    it("旧版费用确认只发一次，确认响应丢失时先核对原任务", async () => {
      fetchReplicaPipeline.mockResolvedValue({
        id: "pipe",
        status: "AWAIT_CONFIRM",
      });
      quoteReplicaPipeline.mockResolvedValueOnce({ estimatedCredits: 20 });
      confirmReplicaPipeline.mockRejectedValueOnce(new Error("offline"));
      render(<AdaptiveReplicaControl video={source} />);
      await advance(0);
      fetchReplicaPipeline
        .mockRejectedValueOnce(new Error("offline"))
        .mockResolvedValue(delivered);
      const button = screen.getByRole("button", { name: /确认并生成/ });
      fireEvent.click(button);
      fireEvent.click(button);
      await advance(0);
      expect(screen.getByRole("alert")).toHaveTextContent(/进度暂未同步/);
      expect(button).toBeDisabled();
      await advance(5000);
      expect(screen.getByText("全自动复刻：已交付")).toBeVisible();
      expect(confirmReplicaPipeline).toHaveBeenCalledOnce();
      expect(quoteReplicaPipeline).toHaveBeenCalledOnce();
    });

    it("同一视频换号后仅轮询新账号任务，忽略旧响应", async () => {
      fetchReplicaPipeline
        .mockImplementationOnce(
          () =>
            new Promise((resolve) => {
              setTimeout(() => resolve({ id: "pipe", status: "FAILED" }), 1000);
            }),
        )
        .mockResolvedValue({ id: "pipe-new", status: "ANALYZING" });
      const view = render(<AdaptiveReplicaControl video={source} />);
      await advance(0);
      const base = studio();
      useStudio.mockReturnValue(
        studio({ review: false, user: { ...base.user, id: "new-owner" } }),
      );
      findActiveReplicaPipeline.mockResolvedValue({ pipelineId: "pipe-new" });
      view.rerender(<AdaptiveReplicaControl video={source} />);
      await advance(0);
      await advance(6000);
      expect(fetchReplicaPipeline.mock.calls.map(([id]) => id)).toEqual([
        "pipe",
        "pipe-new",
        "pipe-new",
      ]);
      expect(screen.getByText("全自动复刻：拆解分镜与文案")).toBeVisible();
    });
  });

  it("分镜冲突停在待确认，并直接进入对应项目修正", async () => {
    const value = studio({ review: false });
    value.state.draft.projectId = "old-project";
    value.state.draft.prompt = "上一项目提示词";
    value.state.draft.promptEdited = true;
    useStudio.mockReturnValue(value);
    findActiveReplicaPipeline.mockResolvedValue({
      pipelineId: "pipeline-review",
    });
    fetchReplicaPipeline.mockResolvedValue({
      id: "pipeline-review",
      projectId: "project-review",
      platform: "upload",
      videoId: "source-review",
      status: "ANALYZING",
      stage: "analyze",
      createdAt: "2026-11-23T00:00:00Z",
      awaitingSince: null,
      stageDetail: {
        storyboardReview: {
          analysisVersionId: "analysis-review",
          shotCardVersionId: "shots-review",
          issues: [
            {
              code: "MOTION_CONFLICT",
              shot_id: "s1",
              message: "人物动作与运动状态矛盾",
            },
          ],
        },
      },
    });
    render(
      <AdaptiveReplicaControl
        video={{ id: "source-review", title: "待确认素材", durationMs: 10000 }}
        uploadedSource={{
          projectId: "project-review",
          assetId: "source-review",
        }}
      />,
    );
    expect(
      await screen.findByText("全自动复刻：拆解已完成，1 处待确认"),
    ).toBeInTheDocument();
    expect(screen.getByText("s1：人物动作与运动状态矛盾")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "确认分镜后继续" }));
    expect(value.refresh).toHaveBeenCalled();
    expect(value.navigate).toHaveBeenCalledWith(
      "replica",
      expect.objectContaining({
        storyboardReviewProjectId: "project-review",
        draft: expect.objectContaining({
          projectId: "project-review",
          prompt: "",
          sourceAssetId: "source-review",
        }),
      }),
    );
    expect(initiateReplicaPipeline).not.toHaveBeenCalled();
  });

  it.each([
    ["庭院案例", 4_000],
    ["管理员上传", 30_000],
    ["管理员上传", 30_001],
  ] as const)(
    "%s %i 毫秒详情保留任务恢复与复刻入口",
    async (category, durationMs) => {
      const nativeId = "replica-native-1";
      const base = studio();
      const value = studio({
        review: false,
        user: { ...base.user, id: `ai-${durationMs}` },
        state: { ...base.state, selectedVideoId: `douyin-${nativeId}` },
        data: {
          ...base.data,
          videos: [
            {
              id: `douyin-${nativeId}`,
              title: "全自动复刻样例",
              author: "乡墅作者",
              platform: "抖音",
              category,
              poster: "",
              duration: `00:${String(durationMs / 1000).padStart(2, "0")}`,
              durationMs,
              likes: 123,
              comments: 4,
              shares: 5,
              collections: 6,
              description: "",
              platformKey: "douyin",
              nativeId,
            },
          ],
        },
      });
      openViralVideoDetail.mockResolvedValue(
        viralDetailView({
          platform: "douyin",
          videoId: nativeId,
          category,
          title: "全自动复刻样例",
          author: "乡墅作者",
          authorAvatar: null,
          verified: false,
          coverUrl: null,
          durationMs,
          likes: 123,
          comments: 4,
          shares: 5,
          collects: 6,
          publishedAt: 1_788_600_000,
          publishedDisplay: "1天前",
          likeDisplay: "123",
          tags: ["庭院"],
          hasPlayableAudio: true,
          playUrl: null,
          isFavorite: false,
          availability: "available",
        }),
      );
      vi.mocked(listReplicaPipelineCharacters).mockResolvedValue({
        characters: [
          {
            characterVersionId: "cv-1",
            name: "主角",
            versionNumber: 1,
            appearanceType: "scene",
            baseCharacterVersionIds: [],
          },
        ],
      });
      vi.mocked(initiateReplicaPipeline).mockResolvedValue({
        id: "rplc-1",
        projectId: "p-1",
        status: "ENQUEUED",
        replay: false,
      });
      const { quoteReplicaTotal } = await import("../api");
      const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(true);
      useStudio.mockReturnValue(value);
      const view = render(<ViralDetailPage />);
      if (durationMs > 30_000) {
        expect(
          await screen.findByRole("button", { name: "一键复刻 · 数字人口播" }),
        ).toBeEnabled();
        expect(
          screen.queryByRole("button", { name: "一键自动复刻" }),
        ).not.toBeInTheDocument();
        expect(initiateReplicaPipeline).not.toHaveBeenCalled();
        confirmSpy.mockRestore();
        view.unmount();
        return;
      }
      const entry = await screen.findByRole("button", { name: "一键自动复刻" });
      await waitFor(() => expect(entry).toBeEnabled());
      expect(
        screen.queryByRole("button", { name: "刷新资源（按次计费）" }),
      ).not.toBeInTheDocument();
      fireEvent.click(entry);
      expect(initiateReplicaPipeline).not.toHaveBeenCalled();
      await screen.findByRole("dialog", { name: "一键复刻使用教程" });
      finishAdaptiveGuide();
      const setup = await screen.findByRole("dialog", {
        name: "设置 AI 视频默认场景形象",
      });
      fireEvent.change(within(setup).getByLabelText("人物场景形象"), {
        target: { value: "cv-1" },
      });
      fireEvent.click(
        within(setup).getByRole("button", { name: "保存默认场景形象并继续" }),
      );
      await waitFor(() => expect(confirmSpy).toHaveBeenCalledOnce());
      expect(confirmSpy.mock.calls[0]?.[0]).toContain("主角 · 版本 1");
      expect(confirmSpy.mock.calls[0]?.[0]).toMatch(
        /最高 50 积分[\s\S]*拆解 8，首帧 12（3 张），成片 30，时长 15 秒/,
      );
      confirmSpy.mockRestore();
      await waitFor(() =>
        expect(initiateReplicaPipeline).toHaveBeenCalledOnce(),
      );
      expect(
        vi.mocked(initiateReplicaPipeline).mock.calls[0]?.[0],
      ).toMatchObject({
        platform: "douyin",
        videoId: nativeId,
        characterVersionId: "cv-1",
        totalQuoteToken: "total-quote-token",
        maxTotalCredits: 50,
        idempotencyKey: vi.mocked(quoteReplicaTotal).mock.calls.at(-1)?.[0]
          .idempotencyKey,
      });
      await waitFor(() =>
        expect(screen.getByRole("status")).toHaveTextContent("全自动复刻"),
      );
      view.unmount();
      vi.mocked(findActiveReplicaPipeline).mockResolvedValueOnce({
        pipelineId: "rplc-1",
      });
      vi.mocked(fetchReplicaPipeline).mockResolvedValue({
        id: "rplc-1",
        projectId: "p-1",
        platform: "douyin",
        videoId: nativeId,
        status: "ANALYZING",
        stage: "analyze",
        createdAt: "2026-11-12T00:00:00Z",
        awaitingSince: null,
      });
      const resumed = render(<ViralDetailPage />);
      await waitFor(() =>
        expect(screen.getByRole("status")).toHaveTextContent("拆解分镜与文案"),
      );
      expect(findActiveReplicaPipeline).toHaveBeenLastCalledWith(
        "douyin",
        nativeId,
      );
      expect(initiateReplicaPipeline).toHaveBeenCalledOnce();
      expect(screen.queryByRole("button", { name: "一键自动复刻" })).toBeNull();
      expect(screen.getByRole("button", { name: "手动复刻" })).toBeEnabled();
      resumed.unmount();
      // 切换账号时卸载旧轮询，不能沿用上一账号的任务状态。
      useStudio.mockReturnValue({
        ...value,
        user: { ...value.user, id: "another-user" },
      });
      vi.mocked(findActiveReplicaPipeline).mockRejectedValueOnce(
        new Error("network"),
      );
      const failedRecovery = render(<ViralDetailPage />);
      expect(await screen.findByRole("alert")).toHaveTextContent(
        "已有复刻任务查询失败",
      );
      expect(screen.queryByRole("button", { name: "一键自动复刻" })).toBeNull();
      expect(screen.getByRole("button", { name: "手动复刻" })).toBeEnabled();
      fireEvent.click(screen.getByRole("button", { name: "重新检查任务" }));
      await waitFor(() =>
        expect(
          screen.getByRole("button", { name: "一键自动复刻" }),
        ).toBeEnabled(),
      );
      expect(screen.queryByRole("status")).toBeNull();
      expect(initiateReplicaPipeline).toHaveBeenCalledOnce();
      failedRecovery.unmount();
    },
  );
  it("30.001 秒自动转写、复用默认素材，改稿后重新报价，只有确认才生成", async () => {
    const base = studio();
    const value = studio({
      review: false,
      user: { ...base.user, id: "oral-adaptive-test" },
      state: {
        ...base.state,
        selectedVideoId: "dy-1",
        viralReplicateIntent: true,
      },
      data: {
        ...base.data,
        people: [
          {
            id: "person-1",
            name: "本人",
            role: "",
            version: 1,
            scope: "",
            audience: "",
            expression: "",
            sceneLookCount: 0,
            photoIds: [],
            avatars: [
              {
                id: "a-1",
                name: "默认分身",
                imageId: "asset-1",
                ready: true,
                origin: "视频制作",
                duration: "00:15",
              },
            ],
            voices: [
              { id: "v-1", name: "默认声音", confirmed: true, status: "READY" },
              { id: "v-2", name: "未确认声音", confirmed: false },
            ],
          },
        ],
      },
    });
    openViralVideoDetail.mockResolvedValue(
      viralDetailView(viralItem(1, { durationMs: 30_001 })),
    );
    listOralAvatars.mockResolvedValue([
      { id: "a-1", status: "READY", source_kind: "VIDEO" },
    ]);
    listOralVoices.mockResolvedValue([
      { id: "v-1", status: "READY", confirmed: 1, demo_asset_id: "demo" },
    ]);
    createViralImportTask.mockResolvedValue({
      status: "SUCCEEDED",
      canTranscribe: true,
      projectId: "p-oral",
      sourceAssetId: "asset-oral",
    });
    const transcript = {
      id: "asr-1",
      status: "SUCCEEDED",
      source_asset_id: "asset-oral",
      result: { text: "已转写的内容" },
    };
    getLatestScriptFromAudioTask
      .mockResolvedValueOnce(null)
      .mockResolvedValue(transcript);
    createScriptFromAudioTask.mockResolvedValue(transcript);
    const quoteFixture = "fixture-quote";
    getOralPrice.mockResolvedValue({
      quote_token: quoteFixture,
      quote_expires_at: Math.floor(Date.now() / 1000) + 120,
      max_credits: 18,
      estimated_credits: 18,
    });
    createOralTask
      .mockRejectedValueOnce(new Error("网络断开"))
      .mockResolvedValue({ id: "oral-1", status: "PENDING" });
    useStudio.mockReturnValue(value);
    const view = render(<ViralDetailPage />);
    await screen.findByRole("dialog", { name: "一键复刻使用教程" });
    finishAdaptiveGuide();
    const setup = await screen.findByRole("dialog", {
      name: "设置数字人口播默认素材",
    });
    fireEvent.change(within(setup).getByLabelText("人物"), {
      target: { value: "person-1" },
    });
    expect(within(setup).queryByText("未确认声音")).not.toBeInTheDocument();
    fireEvent.change(within(setup).getByLabelText("视频分身"), {
      target: { value: "a-1" },
    });
    fireEvent.change(within(setup).getByLabelText("口播声音"), {
      target: { value: "v-1" },
    });
    fireEvent.click(
      within(setup).getByRole("button", { name: "保存默认素材并继续" }),
    );
    expect(createViralImportTask).not.toHaveBeenCalled();
    const prepare = screen.getByRole("button", { name: "确认并提取口播" });
    await waitFor(() => expect(prepare).toBeEnabled());
    fireEvent.click(prepare);
    const generate = await screen.findByRole("button", {
      name: "确认并生成口播",
    });
    expect(createViralImportTask).toHaveBeenCalledWith(
      "douyin",
      "native-dy-1",
      "copy",
      expect.any(String),
    );
    expect(initiateReplicaPipeline).not.toHaveBeenCalled();
    expect(createOralTask).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText("口播文案"), {
      target: { value: "改好的文案" },
    });
    expect(generate).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "获取口播报价" }));
    fireEvent.click(
      await screen.findByRole("button", { name: "确认并生成口播" }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent("网络断开");
    expect(value.navigate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "继续核对原口播任务" }));
    await waitFor(() => expect(value.navigate).toHaveBeenCalledWith("tasks"));
    expect(createOralTask).toHaveBeenCalledTimes(2);
    expect(createOralTask).toHaveBeenLastCalledWith(
      expect.objectContaining({
        identityId: "person-1",
        avatarId: "a-1",
        voiceId: "v-1",
        scriptText: "改好的文案",
        quoteToken: "fixture-quote",
        maxCredits: 18,
        idempotencyKey: expect.any(String),
      }),
    );
    expect(createOralTask.mock.calls[1]?.[0].idempotencyKey).toEqual(
      createOralTask.mock.calls[0]?.[0].idempotencyKey,
    );
    view.unmount();
    render(<ViralDetailPage />);
    const receipt = await screen.findByRole("dialog", {
      name: "口播任务已受理",
    });
    expect(receipt).toHaveTextContent("oral-1");
    expect(
      screen.queryByRole("dialog", { name: "一键复刻使用教程" }),
    ).toBeNull();
    expect(
      screen.queryByRole("dialog", { name: "设置数字人口播默认素材" }),
    ).toBeNull();
    expect(createScriptFromAudioTask).toHaveBeenCalledOnce();
    expect(createOralTask).toHaveBeenCalledTimes(2);
  });

  it("首次关闭教程后不再自动弹出，仍允许手动查看", async () => {
    const base = studio();
    const value = studio({
      review: false,
      user: { ...base.user, id: "adaptive-guide-dismiss" },
      state: { ...base.state, selectedVideoId: "dy-1" },
    });
    openViralVideoDetail.mockResolvedValue(
      viralDetailView(viralItem(1, { durationMs: 30_001 })),
    );
    useStudio.mockReturnValue(value);
    const view = render(<ViralDetailPage />);
    fireEvent.click(
      await screen.findByRole("button", { name: "一键复刻 · 数字人口播" }),
    );
    const guide = await screen.findByRole("dialog", {
      name: "一键复刻使用教程",
    });
    fireEvent.click(within(guide).getByRole("button", { name: "关闭" }));
    expect(createViralImportTask).not.toHaveBeenCalled();
    view.unmount();
    render(<ViralDetailPage />);
    fireEvent.click(
      await screen.findByRole("button", { name: "一键复刻 · 数字人口播" }),
    );
    expect(
      await screen.findByRole("dialog", { name: "设置数字人口播默认素材" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("dialog", { name: "一键复刻使用教程" }),
    ).toBeNull();
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: "关闭" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "使用教程" }));
    expect(
      screen.getByRole("dialog", { name: "一键复刻使用教程" }),
    ).toBeInTheDocument();
  });

  it("已在另一客户端看过的账号跳过自动教程", async () => {
    const base = studio();
    const value = studio({
      review: false,
      user: { ...base.user, id: "guide-seen-on-another-device" },
      state: { ...base.state, selectedVideoId: "dy-1" },
    });
    useStudio.mockReturnValue(value);
    openViralVideoDetail.mockResolvedValue(
      viralDetailView(viralItem(1, { durationMs: 30_001 })),
    );
    markReplicaGuideSeen.mockResolvedValueOnce({ show: false });
    render(<ViralDetailPage />);
    fireEvent.click(
      await screen.findByRole("button", { name: "一键复刻 · 数字人口播" }),
    );
    expect(
      await screen.findByRole("dialog", { name: "设置数字人口播默认素材" }),
    ).toBeInTheDocument();
    expect(markReplicaGuideSeen).toHaveBeenLastCalledWith(false);
    expect(
      screen.queryByRole("dialog", { name: "一键复刻使用教程" }),
    ).toBeNull();
  });

  it("从另一视频的详情页恢复当前账号的在途复刻", async () => {
    const base = studio();
    const value = studio({
      review: false,
      user: { ...base.user, id: "replica-account-resume" },
      state: { ...base.state, selectedVideoId: "dy-1" },
    });
    useStudio.mockReturnValue(value);
    openViralVideoDetail.mockResolvedValue(
      viralDetailView(viralItem(1, { durationMs: 12_000 })),
    );
    findActiveReplicaPipeline.mockResolvedValueOnce({
      pipelineId: null,
      blockingPipelineId: "other-video-pipeline",
    });
    fetchReplicaPipeline.mockResolvedValueOnce({
      id: "other-video-pipeline",
      projectId: "other-project",
      status: "ANALYZING",
    });
    render(<ViralDetailPage />);
    fireEvent.click(
      await screen.findByRole("button", { name: "继续已有复刻" }),
    );
    await waitFor(() =>
      expect(fetchReplicaPipeline).toHaveBeenCalledWith("other-video-pipeline"),
    );
    expect(
      screen.getByRole("button", { name: "返回当前视频" }),
    ).toBeInTheDocument();
    expect(initiateReplicaPipeline).not.toHaveBeenCalled();
  });

  it.each([
    [
      "FIRST_FRAMING",
      { firstFrame: { reviewState: "submission_uncertain" } },
      "首帧结果待核对",
    ],
    ["GENERATING", { reviewState: "submission_uncertain" }, "成片结果待核对"],
    ["NEEDS_REVIEW", { stageDetail: { uncertain: true } }, "成片结果待核对"],
  ] as const)(
    "%s 回执未明时只提示核对原任务",
    async (status, review, label) => {
      const base = studio();
      useStudio.mockReturnValue(
        studio({
          review: false,
          state: { ...base.state, selectedVideoId: "dy-1" },
        }),
      );
      openViralVideoDetail.mockResolvedValue(
        viralDetailView(viralItem(1, { durationMs: 12_000 })),
      );
      findActiveReplicaPipeline.mockResolvedValueOnce({
        pipelineId: "pending",
      });
      fetchReplicaPipeline.mockResolvedValueOnce({
        id: "pending",
        status,
        ...review,
      });

      render(<ViralDetailPage />);
      expect(await screen.findByText(`全自动复刻：${label}`)).toBeVisible();
      expect(screen.getByText(/无需重复提交/)).toBeVisible();
      expect(
        screen.queryByRole("button", { name: /重新生成|重新发起/ }),
      ).toBeNull();
    },
  );

  it.each([false, true, undefined])(
    "只在明确禁止时隐藏成片重生成，canRegenerate=%s",
    async (canRegenerate) => {
      const base = studio();
      useStudio.mockReturnValue(
        studio({
          review: false,
          state: { ...base.state, selectedVideoId: "dy-1" },
        }),
      );
      openViralVideoDetail.mockResolvedValue(
        viralDetailView(viralItem(1, { durationMs: 12_000 })),
      );
      findActiveReplicaPipeline.mockResolvedValueOnce({
        pipelineId: "settled",
      });
      fetchReplicaPipeline.mockResolvedValueOnce({
        id: "settled",
        status: "NEEDS_REVIEW_SETTLED",
        projectId: "original-project",
        batchId: "batch-1",
        canRegenerate,
      });

      render(<ViralDetailPage />);
      await screen.findByRole("button", { name: "打开原项目" });
      expect(Boolean(screen.queryByRole("button", { name: "重新生成" }))).toBe(
        canRegenerate !== false,
      );
      if (canRegenerate === false)
        expect(screen.queryByText(/核对价格后重新生成/)).toBeNull();
    },
  );

  it("源画面或人物更新后，选首帧的卡片说明要去原项目重新生成", async () => {
    const base = studio();
    useStudio.mockReturnValue(
      studio({
        review: false,
        user: { ...base.user, id: "replica-frame-review-stale" },
        state: { ...base.state, selectedVideoId: "dy-1" },
      }),
    );
    openViralVideoDetail.mockResolvedValue(
      viralDetailView(viralItem(1, { durationMs: 19_000 })),
    );
    findActiveReplicaPipeline.mockResolvedValueOnce({
      pipelineId: "stale-frame",
    });
    fetchReplicaPipeline.mockResolvedValueOnce({
      id: "stale-frame",
      projectId: "original-project",
      status: "FIRST_FRAMING",
      progress: { step: 3, total: 5, label: "等待重新选定首帧" },
      stageDetail: {
        firstFrame: {
          review: {
            candidatesVersionId: "frame-pool",
            assetIds: [],
            inputsChanged: true,
          },
        },
      },
    });
    render(<ViralDetailPage />);
    expect(
      await screen.findByText(/源画面或人物已更新，之前的候选不再可用/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/选一张与第一镜头衔接的首帧/)).toBeNull();
    expect(screen.queryByRole("button", { name: "使用候选 1" })).toBeNull();
    expect(
      screen.getByRole("button", { name: "打开原项目" }),
    ).toBeInTheDocument();
  });

  it("候选全被自动质检否决时，卡片说明原因并在每张图下标注问题", async () => {
    // 2026-12-30 生产：四张候选全因「只换头、未换装」被否，客户只看到四张图，
    // 不知道为什么停下来等他选。
    const base = studio();
    useStudio.mockReturnValue(
      studio({
        review: false,
        user: { ...base.user, id: "replica-frame-rejected" },
        state: { ...base.state, selectedVideoId: "dy-1" },
      }),
    );
    openViralVideoDetail.mockResolvedValue(
      viralDetailView(viralItem(1, { durationMs: 19_000 })),
    );
    findActiveReplicaPipeline.mockResolvedValueOnce({
      pipelineId: "rejected-frame",
    });
    fetchReplicaPipeline.mockResolvedValueOnce({
      id: "rejected-frame",
      projectId: "original-project",
      status: "FIRST_FRAMING",
      firstFrame: {
        substage: "candidates",
        generatedCount: 2,
        checkedCount: 2,
        passedCount: 0,
        candidatesVersionId: "frame-pool",
        autoRetryStopped: "STRUCTURAL_QUALITY_FAILURE",
        candidates: [
          {
            assetId: "candidate-image",
            state: "rejected",
            issueCodes: ["HEAD_ONLY_REPLACEMENT", "OUTFIT_MISMATCH"],
            issues: ["只替换了局部头脸", "目标人物服装不符"],
          },
          {
            assetId: "candidate-image-2",
            state: "rejected",
            issueCodes: ["IDENTITY_REVIEW"],
            issues: ["目标人物相似度中等，需人工确认"],
          },
        ],
      },
      stageDetail: {
        sourceAssetId: "imported-video",
        firstFrame: {
          review: {
            candidatesVersionId: "frame-pool",
            assetIds: ["candidate-image", "candidate-image-2"],
          },
        },
      },
    });
    getAssetDownloadUrl.mockImplementation(async (id: string) => ({
      url: `https://signed/${id}`,
    }));
    render(<ViralDetailPage />);
    expect(
      await screen.findByText(/已质检 2 张候选，均未通过自动质检/),
    ).toBeInTheDocument();
    expect(screen.getByText(/自动重试已暂停/)).toBeInTheDocument();
    expect(
      await screen.findByText("只替换了局部头脸；目标人物服装不符"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("目标人物相似度中等，需人工确认"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "使用候选 1" }),
    ).toBeInTheDocument();
  });

  function setupFrameReview() {
    const base = studio();
    const value = studio({
      review: false,
      user: { ...base.user, id: "replica-frame-review" },
      state: { ...base.state, selectedVideoId: "dy-1" },
    });
    useStudio.mockReturnValue(value);
    openViralVideoDetail.mockResolvedValue(
      viralDetailView(viralItem(1, { durationMs: 19_000 })),
    );
    findActiveReplicaPipeline.mockResolvedValueOnce({
      pipelineId: "pending-frame",
    });
    // 每一轮轮询都读回同一条：提交确认会停一轮轮询再恢复，之后的读取若换成别的
    // 编号（此前只有首读有数据、后续都是空），卡片会按「读回的不是这条流水线」
    // 收起处理入口（评审 R3-03）。
    fetchReplicaPipeline.mockResolvedValue({
      id: "pending-frame",
      projectId: "original-project",
      status: "FIRST_FRAMING",
      stageDetail: {
        sourceAssetId: "imported-video",
        firstFrame: {
          sourceFrameAssetId: "source-frame",
          sourceFrameTimeSeconds: 0,
          openingShot: { scene: "乡墅前庭" },
          review: {
            candidatesVersionId: "frame-pool",
            assetIds: ["candidate-image"],
          },
        },
      },
    });
    return value;
  }

  it("签名基准：候选首帧失效后只重签该图，加载成功才可选择", async () => {
    const value = setupFrameReview();
    getAssetDownloadUrl.mockImplementation(async (id: string) => ({
      url: `https://signed/${id}/${getAssetDownloadUrl.mock.calls.length}`,
    }));
    render(<ViralDetailPage />);
    const image = () => screen.getByRole("img", { name: "候选首帧 1" });
    const choose = () => screen.getByRole("button", { name: "使用候选 1" });
    await screen.findByRole("img", { name: "候选首帧 1" });
    expect(getAssetDownloadUrl).toHaveBeenCalledWith("candidate-image", {
      fresh: false,
    });
    fireEvent.load(image());
    await measureStudio(
      "candidate-sign-retry",
      async () => {
        expect(choose()).toBeEnabled();
        const before = getAssetDownloadUrl.mock.calls.length;
        fireEvent.error(image());
        const retry = screen.getByRole("button", {
          name: "重试加载候选首帧 1",
        });
        await act(async () => {
          fireEvent.click(retry);
        });
        expect(getAssetDownloadUrl).toHaveBeenCalledTimes(before + 1);
        expect(getAssetDownloadUrl).toHaveBeenLastCalledWith(
          "candidate-image",
          {
            fresh: true,
          },
        );
        expect(image()).toHaveAttribute(
          "src",
          `https://signed/candidate-image/${before + 1}`,
        );
        expect(choose()).toBeDisabled();
        fireEvent.load(image());
        expect(choose()).toBeEnabled();
      },
      () => ({
        signatures: getAssetDownloadUrl.mock.calls.length,
        confirmations: confirmFirstFrame.mock.calls.length,
        writes: vi.mocked(value.patchDraft).mock.calls.length,
      }),
    );
    expect(confirmFirstFrame).not.toHaveBeenCalled();
    expect(value.patchDraft).not.toHaveBeenCalled();
  });

  it("首帧候选可见后提交原批次确认，打开的是已拆解项目", async () => {
    const value = setupFrameReview();
    getAssetDownloadUrl
      .mockResolvedValueOnce({ url: "https://signed/source-frame" })
      .mockResolvedValueOnce({ url: "https://signed/candidate-image" });
    render(<ViralDetailPage />);
    expect(
      await screen.findByRole("img", { name: "原片 0.00 秒" }),
    ).toBeInTheDocument();
    const image = await screen.findByRole("img", { name: "候选首帧 1" });
    const choose = screen.getByRole("button", { name: "使用候选 1" });
    expect(choose).toBeDisabled();
    fireEvent.load(image);
    fireEvent.click(choose);
    await screen.findByRole("button", { name: "已提交确认" });
    expect(confirmFirstFrame).toHaveBeenCalledWith(
      "original-project",
      "candidate-image",
      {
        candidatesVersionId: "frame-pool",
        allowUnverified: true,
      },
    );
    fireEvent.click(screen.getByRole("button", { name: "打开原项目" }));
    expect(value.navigate).toHaveBeenCalledWith(
      "replica",
      expect.objectContaining({
        draft: expect.objectContaining({
          projectId: "original-project",
          sourceAssetId: "imported-video",
        }),
      }),
    );
    expect(initiateReplicaPipeline).not.toHaveBeenCalled();
  });

  it("培训素材超过1000条时继续读取全部分页并能检索末尾记录", async () => {
    useStudio.mockReturnValue(studio());
    // 仅替换本用例的 11 次分页请求；消费完后恢复原有模拟数据，
    // 防止后续跳转、搜索测试被千条素材夹具污染。
    for (let currentPage = 1; currentPage <= 11; currentPage += 1) {
      const rows = currentPage <= 10 ? 100 : 1;
      listTrainingMaterials.mockResolvedValueOnce({
        items: Array.from({ length: rows }, (_, index) => ({
          id: `tm-${currentPage}-${index}`,
          title:
            currentPage === 11
              ? "最后一条教材"
              : `培训素材-${currentPage}-${index}`,
          description: "",
          tags: ["入门教程"],
          external_url: `https://example.com/${currentPage}/${index}`,
          folder_id: "",
          created_at: "2026-11-01T02:00:00Z",
        })),
        folders: [],
        tag_facet: ["入门教程"],
        page: currentPage,
        page_size: 100,
        total: 1001,
      });
    }
    render(<MaterialsPage />);
    await waitFor(() =>
      expect(listTrainingMaterials).toHaveBeenCalledTimes(11),
    );
    expect(listTrainingMaterials).toHaveBeenNthCalledWith(
      1,
      expect.objectContaining({ page: 1, pageSize: 100 }),
    );
    expect(listTrainingMaterials).toHaveBeenNthCalledWith(
      11,
      expect.objectContaining({ page: 11, pageSize: 100 }),
    );
    const searchBox = await screen.findByRole("searchbox", {
      name: "搜索素材",
    });
    fireEvent.change(searchBox, { target: { value: "最后一条" } });
    expect(await screen.findByText("最后一条教材")).toBeInTheDocument();
    expect(screen.getByText("共 1 个素材")).toBeInTheDocument();
  });

  it("素材库按文件夹浏览并通过卡片跳转到外部网址", async () => {
    useStudio.mockReturnValue(studio());
    listTrainingMaterials.mockResolvedValueOnce({
      items: [
        {
          id: "tm-1",
          title: "三步完成爆款复刻",
          description: "新手必看的完整流程演示",
          tags: ["入门教程"],
          external_url: "https://example.com/replica",
          folder_id: "folder-root",
          created_at: "2026-11-01T02:00:00Z",
        },
        {
          id: "tm-2",
          title: "结算规则讲义",
          description: "",
          tags: ["结算"],
          external_url: "https://example.com/settlement",
          folder_id: "",
          created_at: "2026-11-01T01:00:00Z",
        },
      ],
      folders: [
        {
          id: "folder-root",
          title: "入门课程",
          parent_id: "",
          sort_order: 10,
          material_count: 1,
        },
        {
          id: "folder-child",
          title: "第一章",
          parent_id: "folder-root",
          sort_order: 0,
          material_count: 0,
        },
      ],
      tag_facet: ["入门教程", "结算"],
      page: 1,
      page_size: 24,
      total: 2,
    });
    const openSpy = vi.spyOn(window, "open").mockImplementation(() => null);
    try {
      render(<MaterialsPage />);
      // 根视图：显示全部素材 + 顶层文件夹（不显示子文件夹）。
      const folderButton = await screen.findByRole("button", {
        name: /入门课程/,
      });
      expect(screen.getByText("三步完成爆款复刻")).toBeInTheDocument();
      expect(screen.getByText("结算规则讲义")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /第一章/ })).toBeNull();

      // 点击素材卡片：在软件端新窗口打开外部网址。
      fireEvent.click(
        screen.getByRole("button", { name: "打开三步完成爆款复刻" }),
      );
      expect(openSpy).toHaveBeenCalledWith(
        "https://example.com/replica",
        "_blank",
        "noopener,noreferrer",
      );

      // 进入文件夹：只显示直接归属该文件夹的素材，并显示子文件夹与面包屑。
      fireEvent.click(folderButton);
      expect(await screen.findByText("三步完成爆款复刻")).toBeInTheDocument();
      expect(screen.queryByText("结算规则讲义")).toBeNull();
      expect(
        screen.getByRole("button", { name: /第一章/ }),
      ).toBeInTheDocument();
      // 进入空的子文件夹 → 空态。
      fireEvent.click(screen.getByRole("button", { name: /第一章/ }));
      expect(
        await screen.findByText("这个文件夹里还没有上架的素材。"),
      ).toBeInTheDocument();
      // 面包屑返回根视图。
      fireEvent.click(screen.getByRole("button", { name: "全部素材" }));
      expect(await screen.findByText("结算规则讲义")).toBeInTheDocument();
    } finally {
      openSpy.mockRestore();
    }
  });

  it("素材库标签筛选联动重新拉取并保留站内搜索", async () => {
    useStudio.mockReturnValue(studio());
    render(<MaterialsPage />);
    await screen.findByText("三步完成爆款复刻");
    listTrainingMaterials.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "#入门教程" }));
    await waitFor(() =>
      expect(listTrainingMaterials).toHaveBeenCalledWith(
        expect.objectContaining({ tags: ["入门教程"], page: 1 }),
      ),
    );
    const searchBox = await screen.findByRole("searchbox", {
      name: "搜索素材",
    });
    fireEvent.change(searchBox, { target: { value: "讲义" } });
    expect(await screen.findByText("结算规则讲义")).toBeInTheDocument();
    expect(screen.queryByText("三步完成爆款复刻")).not.toBeInTheDocument();
    fireEvent.change(searchBox, { target: { value: "#入门教程" } });
    expect(await screen.findByText("三步完成爆款复刻")).toBeInTheDocument();
    expect(screen.queryByText("结算规则讲义")).not.toBeInTheDocument();
  });
});

describe("发布封面标题与确认", () => {
  const generatedImage = {
    coverId: "provider-cover",
    url: "https://provider.test/cover.jpg",
    imageBase64: "aW1hZ2U=",
  };
  const drafts: StudioPublishDraft[] = ["A", "B"].map((name) => ({
    id: `publish-video-${name}`,
    assetId: `video-${name}`,
    coverId: `video-${name}`,
    platform: "抖音",
    account: "account-1",
    title: `发布 ${name}`,
    description: "",
    tags: [],
  }));

  function workspace() {
    const base = studio();
    return studio({
      review: false,
      user: { ...base.user, id: "user-A", role: "customer" },
      state: { ...base.state, selectedAssetId: "video-A" },
      data: {
        ...base.data,
        assets: ["A", "B"].map((name) => ({
          id: `video-${name}`,
          assetId: `video-${name}`,
          materialId: `asset:video-${name}`,
          name: `视频 ${name}`,
          kind: "video" as const,
          group: "成片",
          source: "任务中心",
          saved: true,
        })),
      },
    });
  }

  function pending<T>() {
    let resolve!: (value: T) => void;
    const promise = new Promise<T>((complete) => {
      resolve = complete;
    });
    return { promise, resolve };
  }

  async function openTemplates() {
    await waitFor(() =>
      expect(screen.getByLabelText("发布标题")).toBeEnabled(),
    );
    const coverToggle = screen.queryByRole("button", { name: "更换封面" });
    if (coverToggle) fireEvent.click(coverToggle);
    fireEvent.click(screen.getByRole("tab", { name: "模板封面" }));
    const template = await screen.findByRole("button", {
      name: "选择模板 简洁",
    });
    fireEvent.click(template);
  }

  async function generatePreview() {
    fireEvent.click(screen.getByRole("button", { name: "生成封面" }));
    await screen.findByAltText("生成的封面预览");
  }

  beforeEach(() => {
    useStudio.mockReset();
    tauriNative.isTauri.mockReturnValue(false);
    publishAccounts.canUseLocalPublishAccounts.mockReturnValue(false);
    publishAccounts.listCloudPublishAccounts.mockReset().mockResolvedValue([
      {
        id: "account-1",
        platform: "douyin",
        username: "发布账号",
        platform_user_id: "platform-user",
        status: "connected",
        source: "cloud",
      },
    ]);
    getStudioDraft.mockReset().mockResolvedValue({
      revision: 1,
      payload: { drafts },
    });
    saveStudioDraft.mockReset().mockResolvedValue({ revision: 2 });
    resolveMaterials.mockReset().mockResolvedValue({
      items: [
        ...["A", "B"].map((name) =>
          material(`video-${name}`, {
            title: `视频 ${name}`,
            media_type: "video",
            content_type: "video/mp4",
          }),
        ),
        material("generated-cover", { group: "发布封面" }),
      ],
    });
    fetchCoverStyles.mockReset().mockResolvedValue([
      { id: "simple", title: "简洁", url: "https://provider.test/simple.jpg" },
      { id: "bold", title: "醒目", url: "https://provider.test/bold.jpg" },
    ]);
    generateCoverFromTemplate.mockReset().mockResolvedValue(generatedImage);
    createMaterialUploadIntent.mockReset().mockResolvedValue({
      asset_id: "generated-cover",
      material_id: "asset:generated-cover",
    });
    putMaterial
      .mockReset()
      .mockResolvedValue(material("generated-cover", { group: "发布封面" }));
    getAssetDownloadUrl.mockReset().mockResolvedValue({
      url: "https://storage.test/selected-cover.jpg",
    });
    createPublishRecord.mockReset().mockResolvedValue({
      id: "publish-record",
      platform: "douyin",
      status: "queued",
      scheduled_at: null,
    });
    listPublishRecords.mockReset().mockResolvedValue([]);
    optimizePublishCopy.mockReset();
  });

  it("发布表单首次开放编辑时已经显示云端标题和描述", async () => {
    getStudioDraft.mockResolvedValueOnce({
      revision: 7,
      payload: { drafts: [{ ...drafts[0], description: "云端描述" }] },
    });
    const opened: string[][] = [];
    render(
      <Profiler
        id="publish"
        onRender={() => {
          const title = screen.queryByLabelText<HTMLInputElement>("发布标题");
          const description =
            screen.queryByLabelText<HTMLTextAreaElement>("发布描述");
          if (title && description && !description.disabled) {
            opened.push([title.value, description.value]);
          }
        }}
      >
        <StatefulPublishPage value={workspace()} />
      </Profiler>,
    );
    await waitFor(() =>
      expect(screen.getByLabelText("发布描述")).toHaveValue("云端描述"),
    );
    expect(opened[0]).toEqual(["发布 A", "云端描述"]);
    expect(getStudioDraft).toHaveBeenCalledTimes(1);
    expect(resolveMaterials).toHaveBeenCalledTimes(1);
  });

  it("发布草稿仅签可预览素材，签名失败仍保留可下载成片及草稿", async () => {
    resolveMaterials.mockResolvedValueOnce({
      items: [
        material("video-A", {
          media_type: "video",
          allowed_actions: ["download"],
        }),
        material("video-B", {
          media_type: "video",
          allowed_actions: ["preview", "download"],
        }),
        material("task", { asset_id: null, generation_task_id: "task" }),
      ],
    });
    getAssetDownloadUrl.mockRejectedValueOnce(new Error("签名失败"));
    render(<StatefulPublishPage value={workspace()} />);
    await screen.findByText(
      "部分草稿素材预览暂时不可用，可重新加载；草稿内容已保留。",
    );
    expect(getAssetDownloadUrl).toHaveBeenCalledExactlyOnceWith("video-B");
    expect(screen.getByLabelText("发布标题")).toHaveValue("发布 A");
    expect(screen.getByRole("button", { name: "保存草稿" })).toBeEnabled();
    const ctx = useStudio.mock.results.at(-1)?.value as StudioContextValue;
    expect(
      ctx.data.assets.find((asset) => asset.id === "video-B")?.url,
    ).toBeUndefined();
  });

  it.each(["成片信息", "草稿副本", "发布账号"])(
    "刷新%s不覆盖当前未保存的发布文案",
    async (source) => {
      optimizePublishCopy.mockResolvedValueOnce({ text: "新建议" });
      render(<StatefulPublishPage value={workspace()} />);
      await waitFor(() =>
        expect(screen.getByLabelText("发布标题")).toHaveValue("发布 A"),
      );
      fireEvent.change(screen.getByLabelText("发布描述"), {
        target: { value: "编辑中的描述" },
      });
      expect(screen.getByLabelText("发布描述")).toHaveValue("编辑中的描述");
      const ctx = useStudio.mock.results.at(-1)?.value as StudioContextValue;
      await act(async () => {
        if (source === "发布账号") {
          window.dispatchEvent(new Event(PUBLISH_ACCOUNTS_CHANGED));
        } else if (source === "草稿副本") {
          ctx.patchState({
            publishDrafts: drafts.map((draft) => ({ ...draft })),
          });
        } else {
          ctx.updateData((current) => ({
            ...current,
            assets: current.assets.map((asset) => ({ ...asset })),
          }));
        }
      });
      expect(screen.getByLabelText("发布描述")).toHaveValue("编辑中的描述");
      expect(getStudioDraft).toHaveBeenCalledTimes(1);
      if (source === "发布账号") {
        expect(publishAccounts.listCloudPublishAccounts).toHaveBeenCalledTimes(
          2,
        );
      }
      fireEvent.click(screen.getByRole("button", { name: "AI 优化发布标题" }));
      await screen.findByRole("button", { name: "采用建议" });
      expect(optimizePublishCopy).toHaveBeenCalledWith(
        expect.objectContaining({
          title: "发布 A",
          description: "编辑中的描述",
        }),
        expect.any(AbortSignal),
      );
      expect(createPublishRecord).not.toHaveBeenCalled();
    },
  );

  it.each(["失败", "成功"])(
    "主动重读云端草稿%s时只应用已经取得的版本",
    async (outcome) => {
      render(<StatefulPublishPage value={workspace()} />);
      await waitFor(() =>
        expect(screen.getByLabelText("发布标题")).toHaveValue("发布 A"),
      );
      fireEvent.change(screen.getByLabelText("发布描述"), {
        target: { value: "未保存的手写描述" },
      });
      if (outcome === "失败") {
        getStudioDraft.mockRejectedValueOnce(new Error("重读失败"));
      } else {
        getStudioDraft.mockResolvedValueOnce({
          revision: 1,
          payload: { drafts },
        });
      }
      fireEvent.click(screen.getByRole("button", { name: "发布工具" }));
      fireEvent.click(
        screen.getByRole("button", { name: "重新加载云端草稿与本机账号" }),
      );
      if (outcome === "失败") {
        await screen.findByText("重读失败");
        expect(screen.getByLabelText("发布描述")).toHaveValue(
          "未保存的手写描述",
        );
      } else {
        await waitFor(() => {
          expect(screen.getByLabelText("发布描述")).toBeEnabled();
          expect(screen.getByLabelText("发布描述")).toHaveValue("");
        });
      }
      expect(getStudioDraft).toHaveBeenCalledTimes(2);
    },
  );

  it("成片暂时不可用再恢复时保留当前输入", async () => {
    render(<StatefulPublishPage value={workspace()} />);
    await waitFor(() =>
      expect(screen.getByLabelText("发布标题")).toHaveValue("发布 A"),
    );
    fireEvent.change(screen.getByLabelText("发布描述"), {
      target: { value: "尚未保存" },
    });
    const ctx = useStudio.mock.results.at(-1)?.value as StudioContextValue;
    const assets = ctx.data.assets;
    act(() => ctx.updateData((current) => ({ ...current, assets: [] })));
    expect(
      screen.getByRole("button", { name: "AI 优化发布标题" }),
    ).toBeDisabled();
    act(() => ctx.updateData((current) => ({ ...current, assets })));
    expect(screen.getByLabelText("发布描述")).toHaveValue("尚未保存");
    expect(
      screen.getByRole("button", { name: "AI 优化发布标题" }),
    ).toBeEnabled();
  });

  it("打开素材不可用的草稿再返回时只发布和保存当前成片的文案", async () => {
    getStudioDraft.mockResolvedValueOnce({
      revision: 1,
      payload: {
        drafts: [
          { ...drafts[0], description: "成片 A 的描述" },
          { ...drafts[1], description: "成片 B 的描述" },
        ],
      },
    });
    resolveMaterials.mockResolvedValueOnce({
      items: [
        material("video-A", { media_type: "video", content_type: "video/mp4" }),
      ],
    });
    render(<StatefulPublishPage value={workspace()} />);
    await waitFor(() =>
      expect(screen.getByLabelText("发布标题")).toHaveValue("发布 A"),
    );
    fireEvent.click(screen.getByRole("button", { name: "草稿" }));
    fireEvent.click(screen.getByRole("button", { name: /发布 B/ }));
    expect(screen.getByLabelText("发布标题")).toHaveValue("发布 B");
    expect(screen.getByRole("button", { name: "保存草稿" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "立即发布" })).toBeDisabled();

    const ctx = useStudio.mock.results.at(-1)?.value as StudioContextValue;
    act(() => ctx.patchState({ selectedAssetId: "video-A" }));
    expect(screen.getByLabelText("发布标题")).toHaveValue("发布 A");
    fireEvent.click(screen.getByRole("button", { name: "立即发布" }));
    await waitFor(() =>
      expect(createPublishRecord).toHaveBeenCalledWith(
        expect.objectContaining({
          video_material_id: "asset:video-A",
          title: "发布 A",
          description: "成片 A 的描述",
        }),
      ),
    );
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "保存草稿" })).toBeEnabled(),
    );
    fireEvent.click(screen.getByRole("button", { name: "保存草稿" }));
    await screen.findByText("已保存到云端，可在刷新后继续编辑。");
    expect(saveStudioDraft.mock.calls[0][1].drafts).toMatchObject([
      { assetId: "video-A", title: "发布 A", description: "成片 A 的描述" },
      { assetId: "video-B", title: "发布 B", description: "成片 B 的描述" },
    ]);
    expect(createPublishRecord).toHaveBeenCalledOnce();
  });

  it("切换用户后不沿用上个用户正在编辑的描述", async () => {
    const value = workspace();
    const view = render(<StatefulPublishPage value={value} />);
    await waitFor(() =>
      expect(screen.getByLabelText("发布标题")).toHaveValue("发布 A"),
    );
    fireEvent.change(screen.getByLabelText("发布描述"), {
      target: { value: "仅用户 A 可见" },
    });
    getStudioDraft.mockRejectedValueOnce(new Error("新用户加载失败"));
    view.rerender(
      <StatefulPublishPage
        value={{ ...value, user: { ...value.user, id: "user-B" } }}
      />,
    );
    await screen.findByText("新用户加载失败");
    expect(screen.getByLabelText("发布描述")).toHaveValue("");
    expect(screen.getByLabelText("发布描述")).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "草稿" }));
    expect(screen.queryByText("发布 A")).not.toBeInTheDocument();
    expect(screen.queryByText("发布 B")).not.toBeInTheDocument();
  });

  it("发布文案分别生成建议，采用时只回填对应字段", async () => {
    optimizePublishCopy
      .mockResolvedValueOnce({ text: "三步看懂乡墅庭院设计" })
      .mockResolvedValueOnce({ text: "从大门到入户，看看庭院的采光与动线。" });
    render(<StatefulPublishPage value={workspace()} />);
    const optimizeTitle = screen.getByRole("button", {
      name: "AI 优化发布标题",
    });
    await waitFor(() => expect(optimizeTitle).toBeEnabled());
    const title = screen.getByLabelText("发布标题");
    const description = screen.getByLabelText("发布描述");
    fireEvent.change(description, { target: { value: "原始描述" } });
    fireEvent.click(optimizeTitle);
    const applyTitle = await screen.findByRole("button", { name: "采用建议" });
    expect(title).toHaveValue("发布 A");
    expect(optimizePublishCopy).toHaveBeenNthCalledWith(
      1,
      {
        field: "title",
        platform: "抖音",
        title: "发布 A",
        description: "原始描述",
      },
      expect.any(AbortSignal),
    );
    fireEvent.click(applyTitle);
    expect(title).toHaveValue("三步看懂乡墅庭院设计");
    expect(description).toHaveValue("原始描述");
    fireEvent.click(screen.getByRole("button", { name: "AI 优化发布描述" }));
    const applyDescription = await screen.findByRole("button", {
      name: "采用建议",
    });
    expect(description).toHaveValue("原始描述");
    expect(optimizePublishCopy).toHaveBeenNthCalledWith(
      2,
      {
        field: "description",
        platform: "抖音",
        title: "三步看懂乡墅庭院设计",
        description: "原始描述",
      },
      expect.any(AbortSignal),
    );
    fireEvent.click(applyDescription);
    expect(title).toHaveValue("三步看懂乡墅庭院设计");
    expect(description).toHaveValue("从大门到入户，看看庭院的采光与动线。");
    expect(createPublishRecord).not.toHaveBeenCalled();
  });

  it("请求中的字段继续编辑后会丢弃旧建议，失败时保留手写原文", async () => {
    const result = pending<{ text: string }>();
    optimizePublishCopy
      .mockReturnValueOnce(result.promise)
      .mockRejectedValueOnce(new Error("AI 优化暂时失败，请稍后重试。"));
    render(<StatefulPublishPage value={workspace()} />);
    const optimize = screen.getByRole("button", { name: "AI 优化发布标题" });
    await waitFor(() => expect(optimize).toBeEnabled());
    fireEvent.click(optimize);
    expect(optimize).toBeDisabled();
    const title = screen.getByLabelText("发布标题");
    fireEvent.change(title, { target: { value: "手工调整后的标题" } });
    expect(optimizePublishCopy.mock.calls[0][1].aborted).toBe(true);
    await act(async () => result.resolve({ text: "迟到的建议" }));
    expect(screen.queryByText("迟到的建议")).not.toBeInTheDocument();
    fireEvent.click(optimize);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "AI 优化暂时失败",
    );
    expect(title).toHaveValue("手工调整后的标题");
  });

  it("默认直接显示发布标题，独立编辑后可恢复跟随且保留所选模板", async () => {
    render(<StatefulPublishPage value={workspace()} />);
    await openTemplates();
    expect(screen.getByLabelText("封面标题")).toHaveValue("发布 A");
    fireEvent.change(screen.getByLabelText("发布标题"), {
      target: { value: "新的发布标题" },
    });
    expect(screen.getByLabelText("封面标题")).toHaveValue("新的发布标题");
    fireEvent.change(screen.getByLabelText("封面标题"), {
      target: { value: "单独的封面标题" },
    });
    expect(screen.getByLabelText("发布标题")).toHaveValue("新的发布标题");
    fireEvent.change(screen.getByLabelText("发布标题"), {
      target: { value: "再次修改发布标题" },
    });
    expect(screen.getByLabelText("封面标题")).toHaveValue("单独的封面标题");
    fireEvent.click(screen.getByRole("button", { name: "使用发布标题" }));
    expect(screen.getByLabelText("封面标题")).toHaveValue("再次修改发布标题");
    await generatePreview();
    expect(generateCoverFromTemplate).toHaveBeenCalledWith({
      template: "simple",
      content: "再次修改发布标题",
      canvasPreset: "9:16",
    });
  });

  it("独立封面标题与模板保存到云端，重开保留且旧草稿仍可解析", async () => {
    const view = render(<StatefulPublishPage value={workspace()} />);
    await openTemplates();
    fireEvent.change(screen.getByLabelText("封面标题"), {
      target: { value: "独立保存的封面标题" },
    });
    fireEvent.click(screen.getByRole("button", { name: "保存草稿" }));
    await screen.findByText("已保存到云端，可在刷新后继续编辑。");
    const payload = saveStudioDraft.mock.calls[0][1];
    expect(payload.drafts[0]).toMatchObject({
      title: "发布 A",
      coverTitleOverride: "独立保存的封面标题",
      coverTemplateId: "simple",
    });
    expect(parsePublishDrafts(drafts)).toEqual(drafts);
    getStudioDraft.mockResolvedValue({ revision: 2, payload });
    view.unmount();
    render(<StatefulPublishPage value={workspace()} />);
    await openTemplates();
    expect(screen.getByLabelText("封面标题")).toHaveValue("独立保存的封面标题");
    expect(screen.getByLabelText("发布标题")).toHaveValue("发布 A");
  });

  it.each(["   ", "字".repeat(501)])(
    "拒绝空白或过长封面标题",
    async (title) => {
      render(<StatefulPublishPage value={workspace()} />);
      await openTemplates();
      fireEvent.change(screen.getByLabelText("封面标题"), {
        target: { value: title },
      });
      expect(screen.getByLabelText("封面标题")).toHaveValue(title);
      expect(screen.getByLabelText("封面标题")).not.toHaveAttribute(
        "maxlength",
      );
      const generate = screen.getByRole("button", { name: "生成封面" });
      expect(generate).toBeDisabled();
      fireEvent.click(generate);
      expect(generateCoverFromTemplate).not.toHaveBeenCalled();
    },
  );

  it("传实际封面标题生成真实预览，确认前不上传，使用后才传入发布记录", async () => {
    const value = workspace();
    render(<StatefulPublishPage value={value} />);
    await openTemplates();
    expect(screen.getByAltText("简洁")).toHaveAttribute(
      "src",
      "https://provider.test/simple.jpg",
    );
    fireEvent.change(screen.getByLabelText("封面标题"), {
      target: { value: "  预算先看这三项  " },
    });
    await generatePreview();
    expect(generateCoverFromTemplate).toHaveBeenCalledWith({
      template: "simple",
      content: "预算先看这三项",
      canvasPreset: "9:16",
    });
    expect(screen.getByAltText("生成的封面预览")).toHaveAttribute(
      "src",
      `data:image/jpeg;base64,${generatedImage.imageBase64}`,
    );
    expect(screen.getByText("封面标题：预算先看这三项")).toBeInTheDocument();
    expect(screen.getByText("模板：简洁")).toBeInTheDocument();
    expect(screen.getByText("对应成片：视频 A")).toBeInTheDocument();
    expect(createMaterialUploadIntent).not.toHaveBeenCalled();
    expect(value.notify).not.toHaveBeenCalledWith(
      expect.stringMatching(/已应用/),
    );
    fireEvent.click(screen.getByRole("button", { name: "使用此封面" }));
    await screen.findByRole("button", { name: "已使用此封面" });
    expect(putMaterial).toHaveBeenCalledOnce();
    const selected = screen.getByRole("button", {
      name: "选择封面 generated-cover.png",
    });
    expect(selected).toHaveClass("is-selected");
    expect(selected.querySelector("img")).toHaveAttribute(
      "src",
      "https://storage.test/selected-cover.jpg",
    );
    fireEvent.click(screen.getByRole("button", { name: "立即发布" }));
    await waitFor(() =>
      expect(createPublishRecord).toHaveBeenCalledWith(
        expect.objectContaining({
          cover_material_id: "asset:generated-cover",
          title: "发布 A",
        }),
      ),
    );
  });

  it.each(["标题", "模板"])(
    "生成期间修改%s，旧回包保留旧快照且不能应用",
    async (change) => {
      const result = pending<typeof generatedImage>();
      generateCoverFromTemplate.mockReturnValueOnce(result.promise);
      render(<StatefulPublishPage value={workspace()} />);
      await openTemplates();
      fireEvent.click(screen.getByRole("button", { name: "生成封面" }));
      expect(screen.getByRole("button", { name: "保存草稿" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "立即发布" })).toBeDisabled();
      if (change === "标题")
        fireEvent.change(screen.getByLabelText("封面标题"), {
          target: { value: "更新后的标题" },
        });
      else
        fireEvent.click(screen.getByRole("button", { name: "选择模板 醒目" }));
      await act(async () => result.resolve(generatedImage));
      expect(screen.getByText("封面标题：发布 A")).toBeInTheDocument();
      expect(screen.getByText("模板：简洁")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "使用此封面" })).toBeDisabled();
      expect(createMaterialUploadIntent).not.toHaveBeenCalled();
      expect(
        screen.getByText("封面标题或模板已变化，请重新生成。"),
      ).toBeInTheDocument();
    },
  );

  it("已应用封面过期后保存重开仍阻止发布，选择成片预览图可继续", async () => {
    const view = render(<StatefulPublishPage value={workspace()} />);
    await openTemplates();
    await generatePreview();
    fireEvent.click(screen.getByRole("button", { name: "使用此封面" }));
    await screen.findByRole("button", { name: "已使用此封面" });
    fireEvent.change(screen.getByLabelText("发布标题"), {
      target: { value: "发布标题已改变" },
    });
    expect(screen.getByRole("button", { name: "立即发布" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "保存草稿" }));
    await screen.findByText("已保存到云端，可在刷新后继续编辑。");
    const payload = saveStudioDraft.mock.calls[0][1];
    expect(payload.drafts[0].appliedCoverGeneration).toEqual({
      assetId: "generated-cover",
      templateId: "simple",
      title: "发布 A",
    });
    expect(JSON.stringify(payload)).not.toContain(generatedImage.imageBase64);
    getStudioDraft.mockResolvedValue({ revision: 2, payload });
    view.unmount();
    render(<StatefulPublishPage value={workspace()} />);
    await screen.findByText(/当前封面的标题或模板已变化/);
    expect(screen.getByRole("button", { name: "立即发布" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "更换封面" }));
    fireEvent.click(screen.getByRole("button", { name: "选择封面 视频 A" }));
    expect(screen.getByRole("button", { name: "立即发布" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "立即发布" }));
    await waitFor(() =>
      expect(createPublishRecord).toHaveBeenCalledWith(
        expect.objectContaining({ cover_material_id: null }),
      ),
    );
  });

  it("上传失败保留候选且不报成功，重试应用无需重新生成", async () => {
    const value = workspace();
    putMaterial.mockRejectedValueOnce(new Error("上传暂时失败"));
    render(<StatefulPublishPage value={value} />);
    await openTemplates();
    await generatePreview();
    fireEvent.click(screen.getByRole("button", { name: "使用此封面" }));
    await screen.findByText("上传暂时失败");
    expect(screen.getByAltText("生成的封面预览")).toBeInTheDocument();
    expect(value.notify).not.toHaveBeenCalledWith(
      expect.stringMatching(/已应用/),
    );
    const apply = screen.getByRole("button", { name: "使用此封面" });
    expect(apply).toBeEnabled();
    fireEvent.click(apply);
    await screen.findByRole("button", { name: "已使用此封面" });
    expect(generateCoverFromTemplate).toHaveBeenCalledOnce();
    expect(putMaterial).toHaveBeenCalledTimes(2);
    expect(value.notify).toHaveBeenCalledExactlyOnceWith(
      "封面已应用，可继续发布。",
    );
  });

  it.each(["拒绝签名", "空地址"])(
    "上传后%s仍不应用，可保留候选重试",
    async (failure) => {
      const value = workspace();
      render(<StatefulPublishPage value={value} />);
      await openTemplates();
      await generatePreview();
      if (failure === "拒绝签名")
        getAssetDownloadUrl.mockRejectedValueOnce(new Error("签名读取失败"));
      else getAssetDownloadUrl.mockResolvedValueOnce({ url: "" });
      fireEvent.click(screen.getByRole("button", { name: "使用此封面" }));
      await screen.findByText(
        failure === "拒绝签名" ? "签名读取失败" : "读取封面预览失败，请重试。",
      );
      expect(
        screen.getByRole("button", { name: "选择封面 视频 A" }),
      ).toHaveClass("is-selected");
      expect(value.notify).not.toHaveBeenCalled();
      expect(screen.getByAltText("生成的封面预览")).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "使用此封面" }));
      await screen.findByRole("button", { name: "已使用此封面" });
      expect(generateCoverFromTemplate).toHaveBeenCalledOnce();
      expect(value.notify).toHaveBeenCalledExactlyOnceWith(
        "封面已应用，可继续发布。",
      );
    },
  );

  it("切换草稿后旧生成返回不覆盖新草稿的结果，也不提前释放新操作", async () => {
    const first = pending<typeof generatedImage>();
    const second = pending<typeof generatedImage>();
    generateCoverFromTemplate
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);
    render(<StatefulPublishPage value={workspace()} />);
    await openTemplates();
    fireEvent.click(screen.getByRole("button", { name: "生成封面" }));
    fireEvent.click(screen.getByRole("button", { name: "草稿" }));
    fireEvent.click(
      screen.getByText("发布 B").closest("button") as HTMLButtonElement,
    );
    expect(screen.getByLabelText("封面标题")).toHaveValue("发布 B");
    fireEvent.click(screen.getByRole("button", { name: "选择模板 醒目" }));
    fireEvent.click(screen.getByRole("button", { name: "生成封面" }));
    await act(async () => first.resolve(generatedImage));
    expect(screen.queryByAltText("生成的封面预览")).toBeNull();
    expect(screen.getByRole("button", { name: "保存草稿" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "立即发布" })).toBeDisabled();
    await act(async () =>
      second.resolve({ ...generatedImage, imageBase64: "bmV3" }),
    );
    expect(screen.getByText("对应成片：视频 B")).toBeInTheDocument();
    expect(screen.getByText("封面标题：发布 B")).toBeInTheDocument();
    expect(screen.getByAltText("生成的封面预览")).toHaveAttribute(
      "src",
      "data:image/jpeg;base64,bmV3",
    );
    expect(createMaterialUploadIntent).not.toHaveBeenCalled();
  });

  it.each(["切换用户", "卸载", "重载草稿", "改为只读角色"])(
    "%s后丢弃旧生成返回",
    async (action) => {
      const value = workspace();
      const result = pending<typeof generatedImage>();
      generateCoverFromTemplate.mockReturnValueOnce(result.promise);
      const view = render(<StatefulPublishPage value={value} />);
      await openTemplates();
      fireEvent.click(screen.getByRole("button", { name: "生成封面" }));
      if (action === "切换用户")
        view.rerender(
          <StatefulPublishPage
            value={{
              ...value,
              user: { ...value.user, id: "user-B" },
            }}
          />,
        );
      else if (action === "卸载") view.unmount();
      else if (action === "改为只读角色")
        view.rerender(
          <StatefulPublishPage
            value={{
              ...value,
              user: { ...value.user, role: "auditor" },
            }}
          />,
        );
      else {
        fireEvent.click(screen.getByRole("button", { name: "发布工具" }));
        fireEvent.click(
          screen.getByRole("button", { name: "重新加载云端草稿与本机账号" }),
        );
      }
      await act(async () => result.resolve(generatedImage));
      expect(screen.queryByAltText("生成的封面预览")).toBeNull();
      expect(createMaterialUploadIntent).not.toHaveBeenCalled();
      expect(value.notify).not.toHaveBeenCalled();
      if (action === "改为只读角色")
        expect(screen.getByRole("button", { name: "生成封面" })).toBeDisabled();
    },
  );

  it("应用上传中切换用户会中止传输，迟到返回不绑定到新用户", async () => {
    const value = workspace();
    const upload = pending<MaterialItem>();
    putMaterial.mockReturnValueOnce(upload.promise);
    const view = render(<StatefulPublishPage value={value} />);
    await openTemplates();
    await generatePreview();
    fireEvent.click(screen.getByRole("button", { name: "使用此封面" }));
    await waitFor(() => expect(putMaterial).toHaveBeenCalledOnce());
    const signal = putMaterial.mock.calls[0][3] as AbortSignal;
    view.rerender(
      <StatefulPublishPage
        value={{
          ...value,
          user: { ...value.user, id: "user-B" },
        }}
      />,
    );
    expect(signal.aborted).toBe(true);
    await act(async () =>
      upload.resolve(material("late-cover", { group: "发布封面" })),
    );
    expect(
      screen.queryByRole("button", { name: "选择封面 late-cover.png" }),
    ).toBeNull();
    expect(value.notify).not.toHaveBeenCalled();
  });

  it("手动上传同图复用素材ID也可替代过期生成封面，改标题不阻止发布", async () => {
    getStudioDraft.mockResolvedValue({
      revision: 1,
      payload: {
        drafts: [
          {
            ...drafts[0],
            coverId: "generated-cover",
            coverTemplateId: "simple",
            appliedCoverGeneration: {
              assetId: "generated-cover",
              templateId: "simple",
              title: "旧标题",
            },
          },
        ],
      },
    });
    putMaterial.mockResolvedValue(
      material("generated-cover", { group: "发布封面" }),
    );
    render(<StatefulPublishPage value={workspace()} />);
    await screen.findByText(/当前封面的标题或模板已变化/);
    fireEvent.change(screen.getByLabelText("上传发布封面"), {
      target: {
        files: [new File(["cover"], "自定义.jpg", { type: "image/jpeg" })],
      },
    });
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "立即发布" })).toBeEnabled(),
    );
    fireEvent.change(screen.getByLabelText("发布标题"), {
      target: { value: "再改发布标题" },
    });
    expect(screen.getByRole("button", { name: "立即发布" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "立即发布" }));
    await waitFor(() =>
      expect(createPublishRecord).toHaveBeenCalledWith(
        expect.objectContaining({ cover_material_id: "asset:generated-cover" }),
      ),
    );
  });
});

describe("爆款详情描述与默认素材", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.history.replaceState(null, "", "/");
    openViralVideoDetail.mockReset();
    findActiveReplicaPipeline
      .mockReset()
      .mockResolvedValue({ pipelineId: null });
    listReplicaPipelineCharacters
      .mockReset()
      .mockResolvedValue({ characters: [] });
    initiateReplicaPipeline.mockReset();
  });

  function renderDescription(overrides: Partial<StudioVideo>) {
    const base = studio();
    useStudio.mockReturnValue(
      studio({
        state: { ...base.state, selectedVideoId: "dy-1" },
        data: {
          ...base.data,
          videos: [{ ...base.data.videos[0], ...overrides }],
        },
      }),
    );
    return render(<ViralDetailPage />);
  }

  it.each([
    ["独立描述", "农村建房预算", "门窗、水电与庭院费用都要计入预算。"],
    ["描述与标题相同", "农村建房预算要列全", "农村建房预算要列全"],
  ])(
    "免费详情返回%s时仍展示真实发布描述",
    async (_case, title, description) => {
      const base = studio();
      useStudio.mockReturnValue(
        studio({
          review: false,
          user: { ...base.user, id: `detail-description-${_case}` },
          state: { ...base.state, selectedVideoId: "dy-1" },
        }),
      );
      openViralVideoDetail.mockResolvedValue(
        viralDetailView(
          viralItem(1, {
            title,
            sourceDescription: description,
            tags: ["建房预算"],
          }),
        ),
      );
      render(<ViralDetailPage />);

      await waitFor(() =>
        expect(
          within(screen.getByRole("region", { name: "视频描述" })).getByText(
            description,
          ),
        ).toBeInTheDocument(),
      );
      expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(
        title,
      );
      expect(screen.getByText("#建房预算")).toBeInTheDocument();
      expect(createViralImportTask).not.toHaveBeenCalled();
      expect(initiateReplicaPipeline).not.toHaveBeenCalled();
    },
  );

  it("描述为空时保留标题中的完整多行原文，不截成一句话", () => {
    const original = [
      "回乡建房，宅基地审批需要准备哪些材料？",
      ...Array.from(
        { length: 8 },
        (_, index) => `第 ${index + 1} 项：准备原始资料，按当地要求核对。`,
      ),
      "#乡村生活 #宅基地建房",
    ].join("\n");
    renderDescription({ title: original, description: "   ", tags: [] });

    const description = screen.getByRole("region", { name: "视频描述" });
    expect(description.querySelector("p")?.textContent).toBe(original);
  });

  it("标题、描述与话题全空时不保留空描述区域", () => {
    renderDescription({ title: " ", description: "\n", tags: [] });
    expect(screen.queryByRole("region", { name: "视频描述" })).toBeNull();
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(
      "未命名视频",
    );
  });

  it("超过三行的长描述可展开和收起，原文保持完整", () => {
    const height = vi
      .spyOn(HTMLElement.prototype, "scrollHeight", "get")
      .mockReturnValue(200);
    try {
      const original = Array.from(
        { length: 8 },
        (_, index) => `完整发布内容第 ${index + 1} 段`,
      ).join("\n");
      renderDescription({ description: original });
      const description = screen.getByRole("region", { name: "视频描述" });
      const expand = within(description).getByRole("button", {
        name: "展开全文",
      });
      expect(expand).toHaveAttribute("aria-expanded", "false");
      expect(
        document.getElementById(expand.getAttribute("aria-controls") ?? "")
          ?.textContent,
      ).toBe(original);

      fireEvent.click(expand);
      const collapse = within(description).getByRole("button", {
        name: "收起",
      });
      expect(collapse).toHaveAttribute("aria-expanded", "true");
      expect(description.querySelector("p")?.textContent).toBe(original);
      fireEvent.click(collapse);
      expect(
        within(description).getByRole("button", { name: "展开全文" }),
      ).toHaveAttribute("aria-expanded", "false");
      expect(description.querySelector("p")?.textContent).toBe(original);
    } finally {
      height.mockRestore();
    }
  });

  function adaptiveFixture(accountId: string) {
    const base = studio();
    const value = studio({
      review: false,
      user: { ...base.user, id: accountId },
    });
    const video = { ...base.data.videos[0], durationMs: 24_000 };
    useStudio.mockReturnValue(value);
    return { value, video };
  }

  it("预检拒绝后不再显示核对中，重新检查成功才开放自动复刻", async () => {
    const { getReplicaPreflight } = await import("../api");
    vi.mocked(getReplicaPreflight).mockResolvedValueOnce({
      unavailableReason: "全自动复刻暂未开放。",
    });
    const { video } = adaptiveFixture("detail-preflight-disabled");
    render(<AdaptiveReplicaControl video={video} presentation="detail" />);

    expect(await screen.findByText("全自动复刻暂未开放。")).toBeInTheDocument();
    expect(screen.queryByText("正在核对复刻档位和费用。")).toBeNull();
    expect(screen.getByRole("button", { name: "一键自动复刻" })).toBeDisabled();
    expect(initiateReplicaPipeline).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "重新检查档位和费用" }));
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "一键自动复刻" }),
      ).toBeEnabled(),
    );
    expect(screen.queryByText("全自动复刻暂未开放。")).toBeNull();
  });

  it("预检费用字段缺失时显示可重试的失败，而不是无限加载", async () => {
    const { getReplicaPreflight } = await import("../api");
    vi.mocked(getReplicaPreflight).mockResolvedValueOnce({});
    const { video } = adaptiveFixture("detail-preflight-incomplete");
    render(<AdaptiveReplicaControl video={video} presentation="detail" />);

    expect(
      await screen.findByText("复刻费用数据不完整，请重试。"),
    ).toBeInTheDocument();
    expect(screen.queryByText("正在核对复刻档位和费用。")).toBeNull();
    expect(screen.getByRole("button", { name: "一键自动复刻" })).toBeDisabled();
  });

  it("详情摘要按真实可用版本显示默认人物，普通入口保持原样", async () => {
    const { video } = adaptiveFixture("detail-character-valid");
    saveReplicaPreference(
      "detail-character-valid",
      "short-character",
      "cv-real",
    );
    listReplicaPipelineCharacters.mockResolvedValue({
      characters: [
        {
          characterVersionId: "cv-real",
          name: "真实主角",
          versionNumber: 7,
          appearanceType: "scene",
          baseCharacterVersionIds: [],
        },
      ],
    });
    const view = render(
      <AdaptiveReplicaControl video={video} presentation="detail" />,
    );
    expect(
      await within(
        screen.getByRole("group", { name: "默认场景形象" }),
      ).findByText("真实主角 · 版本 7"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "更换默认场景形象" }),
    ).toBeEnabled();
    expect(screen.getByRole("button", { name: "一键自动复刻" })).toBeEnabled();
    expect(initiateReplicaPipeline).not.toHaveBeenCalled();

    view.unmount();
    listReplicaPipelineCharacters.mockClear();
    render(<AdaptiveReplicaControl video={video} />);
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "全自动复刻" })).toBeEnabled(),
    );
    expect(screen.queryByRole("group", { name: "默认场景形象" })).toBeNull();
    expect(listReplicaPipelineCharacters).not.toHaveBeenCalled();
  });

  it("上传详情切换项目后按新项目重新查询默认场景", async () => {
    const { value, video } = adaptiveFixture("detail-upload-project");
    saveReplicaPreference(value.user.id, "short-character", "cv-real");
    listReplicaPipelineCharacters.mockResolvedValue({ characters: [] });
    const view = render(
      <AdaptiveReplicaControl
        video={video}
        presentation="detail"
        uploadedSource={{ projectId: "project-a", assetId: "asset-1" }}
      />,
    );
    await waitFor(() =>
      expect(listReplicaPipelineCharacters).toHaveBeenLastCalledWith(
        "project-a",
      ),
    );
    view.rerender(
      <AdaptiveReplicaControl
        video={video}
        presentation="detail"
        uploadedSource={{ projectId: "project-b", assetId: "asset-1" }}
      />,
    );
    await waitFor(() =>
      expect(listReplicaPipelineCharacters).toHaveBeenLastCalledWith(
        "project-b",
      ),
    );
  });

  it("旧基础默认只映射到同人物唯一场景，摘要、报价和发起使用同一版本", async () => {
    const { value, video } = adaptiveFixture("detail-base-mapped");
    saveReplicaPreference(value.user.id, "short-character", "base-1");
    saveReplicaPreference(value.user.id, "guide-v1", "1");
    listReplicaPipelineCharacters.mockResolvedValue({
      characters: [
        {
          characterVersionId: "scene-other",
          name: "其他人物",
          versionNumber: 1,
          appearanceType: "scene",
          baseCharacterVersionIds: ["base-2"],
        },
        {
          characterVersionId: "scene-1",
          name: "主角",
          versionNumber: 3,
          appearanceType: "scene",
          baseCharacterVersionIds: ["base-1"],
        },
      ],
    });
    initiateReplicaPipeline.mockResolvedValue({
      id: "scene-pipeline",
      projectId: "p-1",
      status: "ENQUEUED",
      replay: false,
    });
    const { quoteReplicaTotal } = await import("../api");
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    render(<AdaptiveReplicaControl video={video} presentation="detail" />);
    expect(await screen.findByText("主角 · 版本 3")).toBeInTheDocument();
    expect(listReplicaPipelineCharacters).toHaveBeenLastCalledWith(undefined);
    const start = screen.getByRole("button", { name: "一键自动复刻" });
    await waitFor(() => expect(start).toBeEnabled());
    fireEvent.click(start);
    await waitFor(() => expect(initiateReplicaPipeline).toHaveBeenCalledOnce());
    expect(listReplicaPipelineCharacters).toHaveBeenLastCalledWith(undefined);
    expect(confirm.mock.calls[0]?.[0]).toContain("主角 · 版本 3");
    expect(quoteReplicaTotal).toHaveBeenCalledWith(
      expect.objectContaining({ characterVersionId: "scene-1" }),
    );
    expect(initiateReplicaPipeline).toHaveBeenCalledWith(
      expect.objectContaining({ characterVersionId: "scene-1" }),
    );
    confirm.mockRestore();
  });

  it("已展示的默认场景被替换时必须重新选择，取消后重试也不能直接报价", async () => {
    const { value, video } = adaptiveFixture("detail-scene-replaced");
    saveReplicaPreference(value.user.id, "short-character", "base-1");
    saveReplicaPreference(value.user.id, "guide-v1", "1");
    const original = {
      characterVersionId: "scene-a",
      name: "主角",
      versionNumber: 1,
      appearanceType: "scene",
      baseCharacterVersionIds: ["base-1"],
    };
    const replacement = {
      ...original,
      characterVersionId: "scene-b",
      versionNumber: 2,
    };
    listReplicaPipelineCharacters
      .mockResolvedValueOnce({ characters: [original] })
      .mockResolvedValue({ characters: [replacement] });
    const { quoteReplicaTotal } = await import("../api");
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    render(<AdaptiveReplicaControl video={video} presentation="detail" />);
    expect(await screen.findByText("主角 · 版本 1")).toBeInTheDocument();
    const start = screen.getByRole("button", { name: "一键自动复刻" });
    await waitFor(() => expect(start).toBeEnabled());
    fireEvent.click(start);
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("combobox")).toHaveValue("");
    expect(quoteReplicaTotal).not.toHaveBeenCalled();
    expect(confirm).not.toHaveBeenCalled();
    expect(initiateReplicaPipeline).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "关闭" }));
    fireEvent.click(start);
    const retry = await screen.findByRole("dialog");
    expect(within(retry).getByRole("combobox")).toHaveValue("");
    expect(quoteReplicaTotal).not.toHaveBeenCalled();
    fireEvent.change(within(retry).getByRole("combobox"), {
      target: { value: "scene-b" },
    });
    fireEvent.click(
      within(retry).getByRole("button", { name: "保存默认场景形象并继续" }),
    );
    await waitFor(() => expect(confirm).toHaveBeenCalledOnce());
    expect(confirm.mock.calls[0]?.[0]).toContain("主角 · 版本 2");
    expect(quoteReplicaTotal).toHaveBeenCalledWith(
      expect.objectContaining({ characterVersionId: "scene-b" }),
    );
    expect(initiateReplicaPipeline).not.toHaveBeenCalled();
    confirm.mockRestore();
  });

  it.each([
    ["未设默认", "", []],
    ["基础版无映射", "base-1", []],
    ["基础版映射冲突", "base-1", ["base-1"]],
  ] as const)("%s时须明确选择场景，过滤基础版", async (label, saved, ids) => {
    const { value, video } = adaptiveFixture(label);
    if (saved) saveReplicaPreference(value.user.id, "short-character", saved);
    saveReplicaPreference(value.user.id, "guide-v1", "1");
    const characters = [
      {
        characterVersionId: "base-1",
        name: "基础版",
        versionNumber: 1,
        appearanceType: "base",
      },
      ...["scene-1", "scene-2"].map((characterVersionId) => ({
        characterVersionId,
        name: "场景",
        versionNumber: 2,
        appearanceType: "scene",
        baseCharacterVersionIds: [...ids],
      })),
    ];
    listReplicaPipelineCharacters.mockResolvedValue({ characters });
    const { quoteReplicaTotal } = await import("../api");
    render(<AdaptiveReplicaControl video={video} presentation="detail" />);
    const start = screen.getByRole("button", { name: "一键自动复刻" });
    await waitFor(() => expect(start).toBeEnabled());
    fireEvent.click(start);
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("combobox")).toHaveValue("");
    expect(within(dialog).queryByRole("option", { name: /基础版/ })).toBeNull();
    expect(within(dialog).getAllByRole("option")).toHaveLength(3);
    expect(quoteReplicaTotal).not.toHaveBeenCalled();
    expect(initiateReplicaPipeline).not.toHaveBeenCalled();
  });

  it("旧服务只返回未标记的版本时提示创建场景，禁止报价或发起", async () => {
    const { value, video } = adaptiveFixture("detail-legacy-server");
    saveReplicaPreference(value.user.id, "short-character", "base-1");
    saveReplicaPreference(value.user.id, "guide-v1", "1");
    const legacy = {
      characters: [
        { characterVersionId: "base-1", name: "主角", versionNumber: 1 },
      ],
    };
    listReplicaPipelineCharacters.mockResolvedValue(legacy);
    const { quoteReplicaTotal } = await import("../api");
    render(<AdaptiveReplicaControl video={video} presentation="detail" />);
    const start = screen.getByRole("button", { name: "一键自动复刻" });
    await waitFor(() => expect(start).toBeEnabled());
    fireEvent.click(start);
    expect(
      await screen.findByText(/人物库创建并发布场景形象/),
    ).toBeInTheDocument();
    expect(quoteReplicaTotal).not.toHaveBeenCalled();
    expect(initiateReplicaPipeline).not.toHaveBeenCalled();
  });

  it("已失效的默认人物不能冒充有效版本，允许重新选择", async () => {
    const { video } = adaptiveFixture("detail-character-expired");
    saveReplicaPreference(
      "detail-character-expired",
      "short-character",
      "cv-retired",
    );
    listReplicaPipelineCharacters.mockResolvedValue({
      characters: [
        {
          characterVersionId: "cv-current",
          name: "可用主角",
          versionNumber: 2,
          appearanceType: "scene",
          baseCharacterVersionIds: [],
        },
      ],
    });
    render(<AdaptiveReplicaControl video={video} presentation="detail" />);
    expect(await screen.findByText("默认素材暂不可用")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "选择场景形象" }));
    const dialog = await screen.findByRole("dialog", {
      name: "设置 AI 视频默认场景形象",
    });
    expect(within(dialog).getByLabelText("人物场景形象")).toHaveValue("");
    expect(
      within(dialog).getByRole("button", { name: "保存默认场景形象" }),
    ).toBeDisabled();
    expect(
      within(dialog).getByRole("option", { name: "可用主角 · 版本 2" }),
    ).toBeInTheDocument();
    expect(initiateReplicaPipeline).not.toHaveBeenCalled();
  });

  it("切换账号后不展示旧账号默认人物，旧请求晚返回也不会覆盖", async () => {
    const { value, video } = adaptiveFixture("detail-character-owner-a");
    const oldCharacter = {
      characterVersionId: "cv-a",
      name: "账号甲主角",
      versionNumber: 1,
      appearanceType: "scene" as const,
      baseCharacterVersionIds: [],
    };
    saveReplicaPreference(
      value.user.id,
      "short-character",
      oldCharacter.characterVersionId,
    );
    let resolveOld!: (result: { characters: (typeof oldCharacter)[] }) => void;
    listReplicaPipelineCharacters.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveOld = resolve;
        }),
    );
    const view = render(
      <AdaptiveReplicaControl
        key={value.user.id}
        video={video}
        presentation="detail"
      />,
    );
    expect(screen.getByRole("group", { name: "默认场景形象" })).toHaveAttribute(
      "aria-busy",
      "true",
    );

    const nextUser = { ...value.user, id: "detail-character-owner-b" };
    useStudio.mockReturnValue({ ...value, user: nextUser });
    view.rerender(
      <AdaptiveReplicaControl
        key={nextUser.id}
        video={video}
        presentation="detail"
      />,
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "选择场景形象" }),
      ).toBeEnabled(),
    );
    await act(async () => {
      resolveOld({ characters: [oldCharacter] });
    });
    expect(
      screen.getByRole("group", { name: "默认场景形象" }),
    ).toHaveTextContent("尚未设置");
    expect(screen.queryByText("账号甲主角 · 版本 1")).toBeNull();
    expect(initiateReplicaPipeline).not.toHaveBeenCalled();
  });

  it("初始人物读取晚返回时不得覆盖后来保存的新默认", async () => {
    const { value, video } = adaptiveFixture("detail-character-race");
    const oldCharacter = {
      characterVersionId: "cv-old",
      name: "旧主角",
      versionNumber: 1,
      appearanceType: "scene" as const,
      baseCharacterVersionIds: [],
    };
    const newCharacter = {
      characterVersionId: "cv-new",
      name: "新主角",
      versionNumber: 2,
      appearanceType: "scene" as const,
      baseCharacterVersionIds: [],
    };
    saveReplicaPreference(
      value.user.id,
      "short-character",
      oldCharacter.characterVersionId,
    );
    saveReplicaPreference(value.user.id, "guide-v1", "1");
    let resolveInitial!: (result: {
      characters: (typeof oldCharacter)[];
    }) => void;
    listReplicaPipelineCharacters
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveInitial = resolve;
          }),
      )
      .mockResolvedValueOnce({ characters: [newCharacter] });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    try {
      render(<AdaptiveReplicaControl video={video} presentation="detail" />);
      const start = screen.getByRole("button", { name: "一键自动复刻" });
      await waitFor(() => expect(start).toBeEnabled());
      fireEvent.click(start);
      const dialog = await screen.findByRole("dialog", {
        name: "设置 AI 视频默认场景形象",
      });
      fireEvent.change(within(dialog).getByLabelText("人物场景形象"), {
        target: { value: newCharacter.characterVersionId },
      });
      fireEvent.click(
        within(dialog).getByRole("button", { name: "保存默认场景形象并继续" }),
      );
      expect(
        screen.getByRole("group", { name: "默认场景形象" }),
      ).toHaveTextContent("新主角 · 版本 2");
      await act(async () => {
        resolveInitial({ characters: [oldCharacter] });
      });
      expect(
        screen.getByRole("group", { name: "默认场景形象" }),
      ).toHaveTextContent("新主角 · 版本 2");
      expect(
        within(screen.getByRole("group", { name: "默认场景形象" })).queryByText(
          "旧主角 · 版本 1",
        ),
      ).toBeNull();
      expect(initiateReplicaPipeline).not.toHaveBeenCalled();
    } finally {
      confirm.mockRestore();
    }
  });

  it("口播摘要展示已保存的真实素材，取消更换后下次仍使用原默认", async () => {
    const { value, video } = oralReplicaFixture("detail-oral-cancel");
    value.data.people[0].portrait = "/real-person.jpg";
    value.data.people[0].voices.push({
      id: "v-2",
      name: "新声音",
      confirmed: true,
      status: "READY",
    });
    const props = {
      video,
      presentation: "detail" as const,
      onRequest: vi.fn(),
      onHandled: vi.fn(),
      importVideo: createViralImportTask,
    };
    const view = render(<OralReplicaControl {...props} requested={false} />);
    const summary = screen.getByRole("group", { name: "默认分身和声音" });
    expect(summary).toHaveTextContent("默认分身 · 默认声音");
    expect(summary.querySelector("img")).toHaveAttribute(
      "src",
      "/real-person.jpg",
    );
    fireEvent.click(screen.getByRole("button", { name: "更换默认分身和声音" }));
    const dialog = screen.getByRole("dialog", {
      name: "设置数字人口播默认素材",
    });
    fireEvent.change(within(dialog).getByLabelText("口播声音"), {
      target: { value: "v-2" },
    });
    expect(summary).toHaveTextContent("默认分身 · 默认声音");
    fireEvent.click(within(dialog).getByRole("button", { name: "关闭" }));
    expect(summary).toHaveTextContent("默认分身 · 默认声音");

    view.rerender(<OralReplicaControl {...props} requested />);
    const preparation = await screen.findByRole("dialog", {
      name: "用数字人口播复刻",
    });
    expect(preparation).toHaveTextContent("默认声音");
    expect(preparation).not.toHaveTextContent("新声音");
    expect(createOralTask).not.toHaveBeenCalled();
  });

  it("口播默认声音失效与账号切换时不沿用旧名称", () => {
    const { value, video } = oralReplicaFixture("detail-oral-invalid");
    value.data.people[0].voices[0].confirmed = false;
    const props = {
      video,
      presentation: "detail" as const,
      onRequest: vi.fn(),
      onHandled: vi.fn(),
      importVideo: createViralImportTask,
      requested: false,
    };
    const view = render(<OralReplicaControl key={value.user.id} {...props} />);
    expect(
      screen.getByRole("group", { name: "默认分身和声音" }),
    ).toHaveTextContent("默认素材暂不可用");
    expect(
      screen.getByRole("button", { name: "选择分身和声音" }),
    ).toBeEnabled();
    expect(screen.queryByText("默认分身 · 默认声音")).toBeNull();

    const nextUser = { ...value.user, id: "detail-oral-no-default" };
    useStudio.mockReturnValue({ ...value, user: nextUser });
    view.rerender(<OralReplicaControl key={nextUser.id} {...props} />);
    expect(
      screen.getByRole("group", { name: "默认分身和声音" }),
    ).toHaveTextContent("尚未设置");
    expect(screen.queryByText("默认分身 · 默认声音")).toBeNull();
  });
});
