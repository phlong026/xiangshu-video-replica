import { readFileSync } from "node:fs";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { Profiler, StrictMode, useState, useSyncExternalStore } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ReplicaPipelineListPage } from "../api";
import { measureStudio } from "../test/measureStudio";
import { sampleFactsShot } from "../test/shotFacts";
import { ViralDetailPage } from "./ContentPages";
import { studioVideoFromViral } from "./live";
import { DEFAULT_OPENING_ACTION, replicaInputKey } from "./PromptEditor";
import { createState, navigateStudioState, patchStudioDraft } from "./state";
import type { StudioAsset, StudioContextValue } from "./types";

const { useStudio } = vi.hoisted(() => ({
  useStudio: vi.fn<() => StudioContextValue>(),
}));

vi.mock("./context", () => ({ useStudio }));

// 复刻模块（模块①）：部分 mock api/live，其余保持原实现。
const replicaApi = vi.hoisted(() => ({
  openViralVideoDetail: vi.fn(),
  createViralImportTask: vi.fn(),
  getLatestViralScriptFromAudioTask: vi.fn(async () => null),
  findActiveReplicaPipeline: vi.fn(async () => ({ pipelineId: null })),
  listReplicaPipelines: vi.fn(
    async (): Promise<ReplicaPipelineListPage> => ({
      items: [],
      nextCursor: null,
      total: 0,
    }),
  ),
  getReplicaPreflight: vi.fn(async () => ({
    analysisCredits: 8,
    firstFrameCredits: 12,
    firstFrameQuantity: 3,
    transcribeCredits: 10,
  })),
  getCopyExtractionQuote: vi.fn(async () => ({ credits: 18 })),
  getAssetDownloadUrl: vi.fn(),
  getProject: vi.fn().mockResolvedValue(null),
  getMaterialBatchPreviews: vi.fn(),
  selectCharacterReferences: vi.fn(),
  startVideoAnalysis: vi.fn(),
  getAnalysisTask: vi.fn(),
  cancelAnalysisTask: vi.fn(),
  waitForAnalysisTask: vi.fn(),
  getLatestProjectShotCards: vi.fn(),
  getLatestProjectAnalysis: vi
    .fn()
    .mockResolvedValue({ id: "av-x", payload: {} }),
  resolveMaterials: vi.fn().mockResolvedValue({ items: [] }),
  getLatestGenerationPrompt: vi.fn(),
  getLatestScriptVersion: vi.fn(),
  fetchViralCopyExtractions: vi.fn(),
  deleteStudioSavedScript: vi.fn(),
  getLatestScriptRewriteTask: vi.fn<
    (...args: [string, string?, string?]) => Promise<unknown>
  >(async () => null),
  getScriptRewriteTask: vi.fn(),
  rewriteProjectScript: vi.fn(),
  waitForScriptRewriteTask: vi.fn(),
  getLatestProjectFirstFrameSelection: vi.fn(),
  getGenerationPriceQuote: vi.fn(),
  saveGenerationPrompt: vi.fn(),
  createScriptVersion: vi.fn(),
  compileGenerationPrompt: vi.fn(),
  saveShotCards: vi.fn(),
  createPromptOptimization: vi.fn(),
  // 成片就地消费面板：批次详情 + 预签名播放地址 + 下载通道
  getGenerationBatch: vi.fn(),
  createGenerationTaskPreviewUrl: vi.fn(),
  createGenerationResultPreviewUrl: vi.fn(),
  downloadGenerationTaskResult: vi.fn(),
  downloadGenerationResult: vi.fn(),
}));
const replicaLive = vi.hoisted(() => ({
  readAudioDuration: vi.fn(),
  readVideoDuration: vi.fn(),
  readVideoFirstFrame: vi.fn(),
  uploadWorkbenchSourceVideo: vi.fn(),
  uploadStudioMaterial: vi.fn(),
  runReplicaGeneration: vi.fn(),
  loadSavedScriptList: vi.fn(async () => []),
  validateOralAudioFile: vi.fn(),
}));
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  ...replicaApi,
}));
vi.mock("./live", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  ...replicaLive,
}));

// 人物替换（模块②）：叶子组件打桩，专测组合与置位链路。
vi.mock("../CharacterSelection", () => ({
  CharacterSelection: (props: {
    onVersionChange?: (s: unknown) => void;
    preferredVersionId?: string;
    readOnly?: boolean;
  }) => (
    <>
      <button
        data-preferred={props.preferredVersionId}
        data-read-only={String(Boolean(props.readOnly))}
        type="button"
        onClick={() =>
          props.onVersionChange?.({
            character_version_id: "cv-1",
            character_snapshot: { identity: { id: "ident-1" } },
          })
        }
      >
        stub-选择人物
      </button>
    </>
  ),
}));
vi.mock("../SourceFrameSelection", () => ({
  SourceFrameSelection: (props: {
    onProcessingChange?: (busy: boolean) => void;
    onSelectionChange?: (s: unknown) => void;
    readOnly?: boolean;
    refreshToken?: number;
  }) => (
    <>
      <button
        data-read-only={String(Boolean(props.readOnly))}
        data-refresh-token={String(props.refreshToken ?? 0)}
        type="button"
        onClick={() =>
          props.onSelectionChange?.({
            id: "sfv-1",
            payload: { timestamp_seconds: 0.1 },
          })
        }
      >
        stub-确认源画面
      </button>
      <button type="button" onClick={() => props.onProcessingChange?.(true)}>
        stub-开始取帧
      </button>
      <button type="button" onClick={() => props.onProcessingChange?.(false)}>
        stub-结束取帧
      </button>
      <button
        type="button"
        onClick={() =>
          props.onSelectionChange?.({
            id: "sfv-2",
            payload: {
              source_frame_asset_id: "frame-1.5",
              requested_timestamps_seconds: [0, 1.5, 2.5],
              candidates: [
                { asset_id: "frame-1.5", timestamp_seconds: 2.5, score: null },
              ],
            },
          })
        }
      >
        stub-切换源画面
      </button>
      <button
        type="button"
        onClick={() => props.onSelectionChange?.({ id: "sfv-3", payload: {} })}
      >
        stub-未知时间源画面
      </button>
    </>
  ),
}));
vi.mock("../FirstFrameSelection", () => ({
  FirstFrameSelection: (props: {
    analysisVersionId?: string;
    currentShotCardVersionId?: string;
    onBusyChange?: (busy: boolean) => void;
    onSelectionChange?: (s: unknown) => void;
    onSourceFrameRefresh?: () => void;
    shotCardVersionId?: string;
    generationBlockedReason?: string;
    referenceSelection?: { id: string } | null;
    readOnly?: boolean;
  }) => (
    <>
      {props.referenceSelection ? (
        <span>stub-参考匹配-{props.referenceSelection.id}</span>
      ) : null}
      <button
        data-analysis={props.analysisVersionId}
        data-current-shot-card={props.currentShotCardVersionId}
        data-shot-card={props.shotCardVersionId}
        data-blocked={props.generationBlockedReason}
        data-read-only={String(Boolean(props.readOnly))}
        type="button"
        onClick={() =>
          props.onSelectionChange?.({
            id: "ffv-1",
            payload: {
              first_frame_candidates_version_id: "cand-1",
              first_frame_asset_id: "ff-asset-1",
            },
          })
        }
      >
        stub-确认置换首帧
      </button>
      <button type="button" onClick={() => props.onBusyChange?.(true)}>
        stub-开始出图
      </button>
      <button type="button" onClick={() => props.onBusyChange?.(false)}>
        stub-结束出图
      </button>
      <button
        type="button"
        onClick={() =>
          props.onSelectionChange?.({
            id: "ffv-2",
            payload: {
              first_frame_candidates_version_id: "cand-2",
              first_frame_asset_id: "ff-asset-1",
            },
          })
        }
      >
        stub-更新置换首帧版本
      </button>
      <button type="button" onClick={() => props.onSelectionChange?.(null)}>
        stub-撤销置换首帧
      </button>
      <button type="button" onClick={() => props.onSourceFrameRefresh?.()}>
        stub-触发源画面刷新
      </button>
    </>
  ),
}));

import {
  CopyPage,
  OralPage,
  ReplacementPage,
  ReplicaPage,
  VideoPage,
} from "./CreationPages";

function studio(
  overrides: Partial<StudioContextValue> = {},
): StudioContextValue {
  return {
    state: {
      page: "copy",
      draft: {
        id: "draft-1",
        ipId: "person-1",
        sourceId: "source-1",
        sourceAssetId: "source-1",
        projectId: "project-1",
        selectedShotId: "shot-2",
        originalImageId: "original-1",
        imageId: "target-1",
        firstFrameId: "frame-1",
        avatarId: "avatar-1",
        voiceId: "voice-1",
        audioId: "audio-1",
        script: {
          id: "script-1",
          title: "建房预算",
          original: "原始文案",
          text: "已确认的乡墅口播终稿",
          version: 3,
          confirmed: true,
        },
        prompt: "庭院镜头缓慢推进",
        referenceIds: ["reference-1"],
        resolution: "768P",
        ratio: "16:9",
        duration: 8,
        count: 1,
        frameConfirmed: true,
        style: "standard",
        subtitles: false,
        quoteRevision: 1,
      },
      savedScripts: [],
      favorites: [],
    },
    data: {
      people: [
        {
          id: "person-1",
          name: "张工",
          role: "乡墅设计师",
          version: 1,
          scope: "乡墅设计",
          audience: "自建房家庭",
          expression: "专业通俗",
          sceneLookCount: 0,
          photoIds: [],
          avatars: [
            {
              id: "avatar-1",
              name: "设计室讲解",
              imageId: "target-1",
              ready: true,
              origin: "视频制作",
              duration: "00:42",
            },
          ],
          voices: [
            {
              id: "voice-1",
              name: "张工本人音色 V1",
              confirmed: true,
              isDefault: true,
            },
          ],
        },
      ],
      assets: [
        {
          id: "original-1",
          name: "原始画面",
          kind: "image",
          group: "项目",
          source: "视频复刻",
          saved: true,
        },
        {
          id: "target-1",
          name: "张工庭院讲解",
          kind: "image",
          group: "人物照片",
          personId: "person-1",
          source: "人物库场景造型",
          saved: true,
        },
        {
          id: "frame-1",
          name: "乡墅首帧",
          kind: "image",
          group: "项目",
          source: "人物置换",
          saved: true,
        },
        {
          id: "reference-1",
          name: "乡墅外观.jpg",
          kind: "image",
          group: "参考素材",
          source: "素材库",
          saved: true,
        },
        {
          id: "audio-1",
          name: "建房预算-录音.wav",
          kind: "audio",
          duration: "00:42",
          group: "完整口播音频",
          source: "素材库",
          saved: true,
        },
      ],
      videos: [],
      tasks: [],
      projects: [],
      errors: [],
      materials: [],
      loading: false,
      stats: null,
    },
    review: true,
    user: {
      id: "customer-1",
      username: "customer-1",
      display_name: "客户",
      role: "customer",
    },
    navigate: vi.fn(),
    patchDraft: vi.fn(),
    patchState: vi.fn(),
    updateData: vi.fn(),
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

const referenceCapabilities = {
  extended_modes_enabled: true,
  t2v_enabled: true,
  i2v_enabled: true,
  r2v_enabled: true,
  last_frame_enabled: true,
  max_reference_images: 8,
  max_reference_videos: 3,
  max_reference_audios: 3,
  max_quantity: 4,
};

const SIX_SECTION_PROMPT = [
  "subject_definitions: <Subject 1> 主讲人。",
  "summary: 一句话概述。",
  "retention_analysis: 保留镜头推进。",
  "detailed_description: [Shot 1] At 00:00.000 开场。",
  "overall_soundscape: 自然环境音。",
  "non_diegetic_music: 无。",
].join("\n");

describe("V1.4 创作页面", () => {
  beforeEach(() => {
    // PromptEditor 的优化恢复状态按 scope 写 localStorage，跨测试必须清空。
    localStorage.clear();
    useStudio.mockReset();
    replicaLive.loadSavedScriptList.mockReset().mockResolvedValue([]);
    replicaApi.getAssetDownloadUrl.mockReset();
    replicaApi.selectCharacterReferences.mockReset();
    replicaApi.createPromptOptimization.mockReset();
    replicaApi.getLatestGenerationPrompt.mockReset().mockResolvedValue({
      stale: false,
      stale_reasons: [],
      version: null,
    });
    replicaApi.getLatestScriptRewriteTask.mockReset();
    replicaApi.getLatestScriptRewriteTask.mockResolvedValue(null);
    sessionStorage.clear();
    replicaApi.getScriptRewriteTask.mockReset();
    replicaApi.rewriteProjectScript.mockReset();
    replicaApi.waitForScriptRewriteTask.mockReset();
    replicaLive.uploadStudioMaterial.mockReset();
    replicaLive.readAudioDuration.mockReset();
    replicaLive.readVideoDuration.mockReset();
    replicaLive.readVideoFirstFrame.mockReset();
    replicaLive.readVideoFirstFrame.mockResolvedValue(undefined);
    replicaApi.getMaterialBatchPreviews.mockReset();
    replicaApi.getMaterialBatchPreviews.mockResolvedValue({
      previews: {},
      thumbnails: {},
    });
    replicaLive.validateOralAudioFile.mockReset();
    replicaLive.readAudioDuration.mockResolvedValue(42);
    replicaLive.validateOralAudioFile.mockReturnValue(undefined);
    replicaApi.getAssetDownloadUrl.mockImplementation(async (assetId) => ({
      url: `https://signed.example/${assetId}.png`,
    }));
  });

  it("sizes the replica columns from the current source video and resets on replacement", () => {
    const value = studio();
    const asset = {
      id: "source-1",
      name: "来源视频".repeat(40),
      kind: "video" as const,
      url: "/portrait.mp4",
      group: "项目",
      source: "上传",
      saved: true,
    };
    value.data.assets.push(asset);
    useStudio.mockReturnValue(value);
    const view = render(<ReplicaPage />);
    const row = view.container.querySelector(".media-row") as HTMLElement;
    const video = row.querySelector("video");
    if (!video) throw new Error("replica source preview missing");
    Object.defineProperties(video, {
      videoWidth: { value: 1920 },
      videoHeight: { value: 1080 },
    });
    fireEvent.loadedMetadata(video);
    expect(row.style.getPropertyValue("--row-ratio")).toBe(String(1920 / 1080));
    asset.url = "/next.mp4";
    view.rerender(<ReplicaPage />);
    expect(row.style.getPropertyValue("--row-ratio")).toBe(String(9 / 16));
  });

  // 参考视频的签名地址 15 分钟过期，首屏又只给最新几个项目签：一键复刻失败后
  // 打开原项目，客户常看到参考视频黑屏（2026-12-19 生产截图）。
  it("参考视频地址失效时重新签地址并换上", async () => {
    const value = studio({ review: false });
    value.data.assets.push({
      id: "source-1",
      name: "来源视频",
      kind: "video" as const,
      url: "https://signed.example/expired.mp4",
      group: "项目",
      source: "上传",
      saved: true,
    });
    useStudio.mockReturnValue(value);
    const view = render(<ReplicaPage />);
    const video = view.container.querySelector(".creation-replica-video video");
    if (!video) throw new Error("replica source preview missing");
    fireEvent.error(video);
    await waitFor(() =>
      expect(
        view.container.querySelector(".creation-replica-video video"),
      ).toHaveAttribute("src", "https://signed.example/source-1.png"),
    );
    expect(replicaApi.getAssetDownloadUrl).toHaveBeenCalledWith("source-1", {
      fresh: true,
    });
  });

  it("签名基准：来源视频重签后仍无法播放时，等待手动重试并保留草稿", async () => {
    const value = studio({ review: false });
    value.data.assets.push({
      id: "source-1",
      name: "来源视频",
      kind: "video",
      group: "项目",
      source: "上传",
      saved: true,
    });
    useStudio.mockReturnValue(value);
    const draft = structuredClone(value.state.draft);
    const view = render(<ReplicaPage />);
    const video = () =>
      view.container.querySelector(".creation-replica-video video");
    await waitFor(() =>
      expect(video()).toHaveAttribute(
        "src",
        "https://signed.example/source-1.png",
      ),
    );
    const sign = replicaApi.getAssetDownloadUrl;
    await measureStudio(
      "source-sign-retry",
      async () => {
        const current = video();
        if (!current) throw new Error("参考视频缺失");
        const before = sign.mock.calls.length;
        fireEvent.error(current);
        const retry = screen.getByRole("button", { name: "重新读取参考视频" });
        expect(video()).toBeNull();
        expect(sign).toHaveBeenCalledTimes(before);
        await act(async () => {
          fireEvent.click(retry);
        });
        expect(sign).toHaveBeenCalledTimes(before + 1);
        expect(sign).toHaveBeenLastCalledWith("source-1", { fresh: true });
        expect(video()).toHaveAttribute(
          "src",
          "https://signed.example/source-1.png",
        );
        expect(value.state.draft).toEqual(draft);
      },
      () => ({
        signatures: sign.mock.calls.length,
        writes: vi.mocked(value.patchDraft).mock.calls.length,
        generations: vi.mocked(value.requestGeneration).mock.calls.length,
      }),
    );
    expect(value.patchDraft).not.toHaveBeenCalled();
    expect(value.requestGeneration).not.toHaveBeenCalled();
  });

  it("切换项目后迟到的来源签名不能覆盖新视频或触发重复重签", async () => {
    let resolveOld: ((response: { url: string }) => void) | undefined;
    const sign = replicaApi.getAssetDownloadUrl;
    sign.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveOld = resolve;
      }),
    );
    const value = studio({ review: false });
    for (const id of ["source-1", "source-2"]) {
      value.data.assets.push({
        id,
        name: "来源视频",
        kind: "video",
        group: "项目",
        source: "上传",
        saved: true,
      });
    }
    useStudio.mockReturnValue(value);
    const view = render(<ReplicaPage />);
    expect(sign).toHaveBeenCalledExactlyOnceWith("source-1", { fresh: true });
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        projectId: "project-2",
        sourceId: "source-2",
        sourceAssetId: "source-2",
      },
    };
    view.rerender(<ReplicaPage />);
    const video = () =>
      view.container.querySelector(".creation-replica-video video");
    await waitFor(() =>
      expect(video()).toHaveAttribute(
        "src",
        "https://signed.example/source-2.png",
      ),
    );
    await act(async () => {
      resolveOld?.({ url: "https://signed.example/old.mp4" });
    });
    expect(video()).toHaveAttribute(
      "src",
      "https://signed.example/source-2.png",
    );
    expect(sign).toHaveBeenCalledTimes(2);
    expect(value.patchDraft).not.toHaveBeenCalled();
  });

  it("项目来源没有可播放地址时主动签一次", async () => {
    const value = studio({ review: false });
    value.data.assets.push({
      id: "source-1",
      name: "来源视频",
      kind: "video" as const,
      group: "项目",
      source: "上传",
      saved: true,
    });
    useStudio.mockReturnValue(value);
    const view = render(<ReplicaPage />);
    await waitFor(() =>
      expect(
        view.container.querySelector(".creation-replica-video video"),
      ).toHaveAttribute("src", "https://signed.example/source-1.png"),
    );
    expect(replicaApi.getAssetDownloadUrl).toHaveBeenCalledWith("source-1", {
      fresh: true,
    });
  });

  // 审核演示工作台（/review/v1.4）只展示静态样例，这个页面的其他读取都跳过它。
  it("审核演示模式不为没有地址的来源视频签地址", () => {
    const value = studio();
    value.data.assets.push({
      id: "source-1",
      name: "来源视频",
      kind: "video" as const,
      group: "项目",
      source: "上传",
      saved: true,
    });
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    expect(replicaApi.getAssetDownloadUrl).not.toHaveBeenCalledWith(
      "source-1",
      { fresh: true },
    );
  });

  it("重签参考视频地址失败时给出重试入口，重试成功后换上新地址", async () => {
    const value = studio({ review: false });
    value.data.assets.push({
      id: "source-1",
      name: "来源视频",
      kind: "video" as const,
      url: "https://signed.example/expired.mp4",
      group: "项目",
      source: "上传",
      saved: true,
    });
    useStudio.mockReturnValue(value);
    replicaApi.getAssetDownloadUrl.mockRejectedValueOnce(new Error("签名失败"));
    const view = render(<ReplicaPage />);
    const video = view.container.querySelector(".creation-replica-video video");
    if (!video) throw new Error("replica source preview missing");
    fireEvent.error(video);
    const retry = await screen.findByRole("button", {
      name: "重新读取参考视频",
    });
    expect(screen.getByText(/参考视频暂时无法播放/)).toBeInTheDocument();
    fireEvent.click(retry);
    await waitFor(() =>
      expect(
        view.container.querySelector(".creation-replica-video video"),
      ).toHaveAttribute("src", "https://signed.example/source-1.png"),
    );
    expect(
      screen.queryByRole("button", { name: "重新读取参考视频" }),
    ).toBeNull();
  });

  it("源视频画幅到达后对齐草稿画幅，编译上下文不再停在默认 9:16", () => {
    const value = studio({ review: false });
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        firstFrameId: undefined,
        ratio: "9:16",
      },
    };
    value.data.assets.push({
      id: "source-1",
      name: "来源视频",
      kind: "video" as const,
      url: "/landscape.mp4",
      group: "项目",
      source: "上传",
      saved: true,
    });
    useStudio.mockReturnValue(value);
    const view = render(<ReplicaPage />);
    const video = view.container.querySelector(".creation-replica-video video");
    if (!video) throw new Error("replica source preview missing");
    Object.defineProperties(video, {
      videoWidth: { value: 1920 },
      videoHeight: { value: 1080 },
    });
    fireEvent.loadedMetadata(video);
    expect(value.patchDraft).toHaveBeenCalledWith({ ratio: "16:9" });
  });

  it("已选首帧的图片比例优先于源视频，草稿画幅跟随首帧", () => {
    const value = studio({ review: false });
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        firstFrameId: "ff-1",
        ratio: "1:1",
      },
    };
    value.data.assets.push(
      {
        id: "source-1",
        name: "来源视频",
        kind: "video" as const,
        url: "/landscape.mp4",
        group: "项目",
        source: "上传",
        saved: true,
      },
      {
        id: "ff-1",
        name: "新首帧",
        kind: "image" as const,
        url: "/portrait.png",
        group: "项目",
        source: "人物置换",
        saved: true,
      },
    );
    useStudio.mockReturnValue(value);
    const view = render(<ReplicaPage />);
    const sourceVideo = view.container.querySelector(
      ".creation-replica-video video",
    );
    if (!sourceVideo) throw new Error("replica source preview missing");
    Object.defineProperties(sourceVideo, {
      videoWidth: { value: 1920 },
      videoHeight: { value: 1080 },
    });
    fireEvent.loadedMetadata(sourceVideo);
    expect(value.patchDraft).not.toHaveBeenCalledWith({ ratio: "16:9" });

    const frameImage = view.container.querySelector(
      ".creation-final-preview img",
    );
    if (!frameImage) throw new Error("first frame preview missing");
    Object.defineProperties(frameImage, {
      naturalWidth: { value: 1080 },
      naturalHeight: { value: 1920 },
    });
    fireEvent.load(frameImage);
    expect(value.patchDraft).toHaveBeenCalledWith({ ratio: "9:16" });
  });

  it("审计员只读查看时不对齐草稿画幅", () => {
    const value = studio({
      review: false,
      user: {
        id: "auditor-1",
        username: "auditor-1",
        display_name: "审计员",
        role: "auditor",
      },
    });
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        firstFrameId: undefined,
        ratio: "9:16",
      },
    };
    value.data.assets.push({
      id: "source-1",
      name: "来源视频",
      kind: "video" as const,
      url: "/landscape.mp4",
      group: "项目",
      source: "上传",
      saved: true,
    });
    useStudio.mockReturnValue(value);
    const view = render(<ReplicaPage />);
    const video = view.container.querySelector(".creation-replica-video video");
    if (!video) throw new Error("replica source preview missing");
    Object.defineProperties(video, {
      videoWidth: { value: 1920 },
      videoHeight: { value: 1080 },
    });
    fireEvent.loadedMetadata(video);
    expect(value.patchDraft).not.toHaveBeenCalledWith({ ratio: "16:9" });
  });

  it("提取原文后不显示二创编辑框或终稿按钮", () => {
    const value = studio();
    value.state.draft.script = {
      ...value.state.draft.script,
      text: "原始文案",
      confirmed: false,
      resultKind: "extracted",
    };
    useStudio.mockReturnValue(value);
    render(<CopyPage />);
    expect(screen.getByLabelText("来源原文")).toHaveValue("原始文案");
    expect(screen.queryByLabelText("二创文案")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "确认终稿" }),
    ).not.toBeInTheDocument();
  });

  // 有来源视频的项目记录：二创提交的来源 ID 从项目记录取（不再信任草稿残留）。
  const projectWithReferenceVideo = {
    id: "project-1",
    owner_user_id: "user-1",
    name: "带来源视频的项目",
    status: "READY" as const,
    reference_asset_id: "source-1",
    reference_upload_status: "READY" as const,
    analysis_status: "READY" as const,
  };

  it("按要求二创无需人物，向同一个接口传原文和补充要求", async () => {
    const value = studio({ review: false });
    value.state.draft = {
      ...value.state.draft,
      ipId: undefined,
      rewriteMethod: "custom",
      rewriteInstructions: "更口语化",
      rewriteLength: "200",
    };
    value.data = {
      ...value.data,
      projects: [projectWithReferenceVideo],
    };
    replicaApi.rewriteProjectScript.mockResolvedValue({
      id: "custom-1",
      project_id: "project-1",
      identity_id: null,
      source_asset_id: "source-1",
      source_text: "原始文案",
      instructions: "目标约 200 字。\n更口语化",
      status: "SUCCEEDED",
      result: { rewritten_text: "按要求生成的文案" },
    });
    useStudio.mockReturnValue(value);
    render(<CopyPage />);
    fireEvent.click(screen.getByRole("button", { name: "生成二创文案" }));
    expect(replicaApi.rewriteProjectScript).toHaveBeenCalledWith(
      "project-1",
      "原始文案",
      undefined,
      "source-1",
      expect.any(String),
      "目标约 200 字。\n更口语化",
    );
    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenCalledWith(
        expect.objectContaining({
          script: expect.objectContaining({
            text: "按要求生成的文案",
            resultKind: "rewritten",
          }),
        }),
      ),
    );
  });

  it("原文面板展示改写字符上限计数（M5）", () => {
    const value = studio({ review: false });
    useStudio.mockReturnValue(value);
    render(<CopyPage />);
    // 默认原文「原始文案」4 字符：计数与上限并排展示。
    expect(screen.getByText(/4\s*\/\s*20000\s*字符/)).toBeInTheDocument();
  });

  it("原文超过改写上限时给出超限提示且不能生成（M5）", () => {
    const value = studio({ review: false });
    value.state.draft = {
      ...value.state.draft,
      script: {
        ...value.state.draft.script,
        original: "超".repeat(20001),
      },
    };
    useStudio.mockReturnValue(value);
    render(<CopyPage />);
    expect(screen.getByText(/超过改写上限/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "生成二创文案" })).toBeDisabled();
  });

  it("解析文案项目没有来源视频，二创按纯文本提交且不带来源 ID", async () => {
    const value = studio({ review: false });
    value.state.draft = {
      ...value.state.draft,
      ipId: undefined,
      rewriteMethod: "custom",
      rewriteInstructions: "调整开头",
      sourceId: undefined,
      sourceAssetId: undefined,
    };
    value.data = {
      ...value.data,
      projects: [
        {
          id: "project-1",
          owner_user_id: "user-1",
          name: "解析文案项目",
          status: "READY",
          reference_asset_id: null,
          reference_upload_status: "NOT_STARTED",
          analysis_status: "NOT_READY",
        },
      ],
    };
    replicaApi.rewriteProjectScript.mockResolvedValue({
      id: "text-only-1",
      project_id: "project-1",
      identity_id: null,
      source_asset_id: null,
      source_text: "原始文案",
      instructions: "调整开头",
      status: "SUCCEEDED",
      result: { rewritten_text: "纯文本改写结果" },
    });
    useStudio.mockReturnValue(value);
    render(<CopyPage />);
    expect(
      screen.getByText("纯文本二创：该文案来自解析结果，直接基于正文改写。"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "生成二创文案" }));
    expect(replicaApi.rewriteProjectScript).toHaveBeenCalledWith(
      "project-1",
      "原始文案",
      undefined,
      undefined,
      expect.any(String),
      "调整开头",
    );
    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenCalledWith(
        expect.objectContaining({
          script: expect.objectContaining({
            text: "纯文本改写结果",
            resultKind: "rewritten",
          }),
        }),
      ),
    );
  });

  // 提取文案（爆款链接、只上传音轨）的项目没有参考视频：二创按纯文本提交、不带
  // 来源 ID，但草稿里的展示来源是音轨资产或爆款视频 ID。结果校验必须对齐「本次
  // 请求发出去的来源」，否则服务端已是 SUCCEEDED 的正文会被丢弃，并报出「改写未
  // 返回完整正文，请重试。」——用户无论点多少次、刷新多少次都拿不到稿子。
  it.each<
    [string, string, string | undefined, string | null, string | undefined]
  >([
    // 名称、草稿 sourceId、草稿 sourceAssetId、项目参考视频、提交时带的来源
    ["音轨资产只在 sourceId", "audio-asset-1", undefined, null, undefined],
    [
      "音轨资产同时写入 sourceAssetId",
      "audio-asset-1",
      "audio-asset-1",
      null,
      undefined,
    ],
    ["爆款视频 ID 只在 sourceId", "douyin-7231", undefined, null, undefined],
    [
      "复刻参考视频项目（来源本来就一致）",
      "source-1",
      undefined,
      "source-1",
      "source-1",
    ],
  ])(
    "二创结果按提交口径校验来源：%s",
    async (_name, sourceId, sourceAssetId, referenceAssetId, submittedSourceAssetId) => {
      const value = studio({ review: false });
      value.state.draft = {
        ...value.state.draft,
        ipId: undefined,
        rewriteMethod: "custom",
        rewriteInstructions: "调整开头；更口语化",
        sourceId,
        sourceAssetId,
      };
      value.data = {
        ...value.data,
        projects: [
          {
            id: "project-1",
            owner_user_id: "user-1",
            name: "提取文案项目",
            status: "READY" as const,
            reference_asset_id: referenceAssetId,
            script_source_asset_id: "audio-asset-1",
            reference_upload_status: "NOT_STARTED" as const,
            analysis_status: "NOT_READY" as const,
          },
        ],
      };
      replicaApi.rewriteProjectScript.mockResolvedValue({
        id: "text-only-source-1",
        project_id: "project-1",
        identity_id: null,
        // 服务端回显的就是请求里带的来源，不会是别的值。
        source_asset_id: submittedSourceAssetId ?? null,
        source_text: "原始文案",
        instructions: "调整开头；更口语化",
        status: "SUCCEEDED",
        result: { rewritten_text: "提取文案项目的二创正文" },
      });
      useStudio.mockReturnValue(value);
      render(<CopyPage />);
      fireEvent.click(screen.getByRole("button", { name: "生成二创文案" }));
      await waitFor(() =>
        expect(replicaApi.rewriteProjectScript).toHaveBeenCalledWith(
          "project-1",
          "原始文案",
          undefined,
          submittedSourceAssetId,
          expect.any(String),
          "调整开头；更口语化",
        ),
      );
      await waitFor(() =>
        expect(value.patchDraft).toHaveBeenCalledWith(
          expect.objectContaining({
            script: expect.objectContaining({
              text: "提取文案项目的二创正文",
              resultKind: "rewritten",
            }),
          }),
        ),
      );
      expect(value.notify).not.toHaveBeenCalledWith(
        "改写未返回完整正文，请重试。",
      );
    },
  );

  it.each([450, 5000])(
    "文案字数可选自定义，%s 字随改写要求提交",
    async (wordCount) => {
      const value = studio({ review: false });
      value.state.draft.rewriteMethod = "custom";
      value.state.draft.rewriteInstructions = "更口语化";
      value.data = {
        ...value.data,
        projects: [projectWithReferenceVideo],
      };
      value.patchDraft = vi.fn((patch) => {
        value.state.draft = { ...value.state.draft, ...patch };
      });
      replicaApi.rewriteProjectScript.mockReturnValue(new Promise(() => {}));
      useStudio.mockReturnValue(value);
      const view = render(<CopyPage />);
      expect(screen.queryByText("目标长度")).not.toBeInTheDocument();
      fireEvent.change(screen.getByLabelText("文案字数"), {
        target: { value: "custom" },
      });
      view.rerender(<CopyPage />);
      expect(
        screen.getByRole("button", { name: "生成二创文案" }),
      ).toBeDisabled();
      fireEvent.change(screen.getByLabelText("自定义文案字数"), {
        target: { value: String(wordCount) },
      });
      view.rerender(<CopyPage />);
      expect(screen.getByLabelText("自定义文案字数")).toHaveValue(wordCount);
      fireEvent.click(screen.getByRole("button", { name: "生成二创文案" }));
      expect(replicaApi.rewriteProjectScript).toHaveBeenCalledWith(
        "project-1",
        "原始文案",
        undefined,
        "source-1",
        expect.any(String),
        `目标约 ${wordCount} 字。\n更口语化`,
      );
    },
  );

  it.each([undefined, 0, -1, 1.5, 5001])(
    "自定义字数 %s 不合法时禁止生成",
    (wordCount) => {
      const value = studio({ review: false });
      value.state.draft.rewriteMethod = "custom";
      value.state.draft.rewriteInstructions = "更口语化";
      value.state.draft.rewriteLength = "custom";
      value.state.draft.rewriteWordCount = wordCount;
      useStudio.mockReturnValue(value);
      render(<CopyPage />);
      expect(screen.getByLabelText("自定义文案字数")).toHaveAttribute(
        "aria-invalid",
        "true",
      );
      expect(
        screen.getByText("请输入1至5000之间的整数文案字数。"),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "生成二创文案" }),
      ).toBeDisabled();
      expect(replicaApi.rewriteProjectScript).not.toHaveBeenCalled();
    },
  );

  it("改写基准：文案工坊提交后等待受理任务，按原项目与来源回填", async () => {
    const value = studio({ review: false });
    value.state.draft.rewriteMethod = "custom";
    value.state.draft.rewriteInstructions = "更口语化";
    value.data = { ...value.data, projects: [projectWithReferenceVideo] };
    const otherPage = "studio:pending-replica-rewrite:customer-1";
    sessionStorage.setItem(otherPage, "其他页面的恢复记录");
    const task = {
      id: "copy-task",
      project_id: "project-1",
      identity_id: null,
      source_asset_id: "source-1",
      source_text: "原始文案",
      instructions: "更口语化",
      status: "RUNNING",
      result: null,
    };
    replicaApi.rewriteProjectScript.mockResolvedValue(task);
    replicaApi.waitForScriptRewriteTask.mockResolvedValue({
      ...task,
      status: "SUCCEEDED",
      result: { rewritten_text: "  新稿  " },
    });
    useStudio.mockReturnValue(value);
    render(<CopyPage />);
    const button = screen.getByRole("button", { name: "生成二创文案" });
    const writes = vi.mocked(value.patchDraft);
    await measureStudio(
      "copy",
      async () => {
        await act(async () => fireEvent.click(button));
        expect(writes.mock.lastCall?.[0].script?.text).toBe("新稿");
        expect(writes.mock.lastCall?.[0].pendingRewrite).toBeUndefined();
        expect(
          sessionStorage.getItem("studio:pending-copy:customer-1"),
        ).toBeNull();
      },
      () => ({
        requests: replicaApi.rewriteProjectScript.mock.calls.length,
        waits: replicaApi.waitForScriptRewriteTask.mock.calls.length,
        latest: replicaApi.getLatestScriptRewriteTask.mock.calls.length,
        writes: writes.mock.calls.length,
      }),
    );
    expect(replicaApi.waitForScriptRewriteTask).toHaveBeenCalledTimes(
      replicaApi.rewriteProjectScript.mock.calls.length,
    );
    expect(sessionStorage.getItem(otherPage)).toBe("其他页面的恢复记录");
  });

  it("已有结果重新生成后离开并返回可恢复，人工改稿转为候选", async () => {
    const value = studio({ review: false });
    value.state.draft.rewriteMethod = "custom";
    value.state.draft.rewriteInstructions = "更口语化";
    value.data = {
      ...value.data,
      projects: [projectWithReferenceVideo],
    };
    const task = {
      id: "recover-new",
      project_id: "project-1",
      identity_id: null,
      source_asset_id: "source-1",
      source_text: "原始文案",
      instructions: "更口语化",
      status: "RUNNING",
      result: null,
    };
    replicaApi.rewriteProjectScript.mockResolvedValue(task);
    replicaApi.waitForScriptRewriteTask.mockReturnValueOnce(
      new Promise(() => {}),
    );
    useStudio.mockReturnValue(value);
    const view = render(<CopyPage />);
    fireEvent.click(screen.getByRole("button", { name: "生成二创文案" }));
    await waitFor(() =>
      expect(replicaApi.waitForScriptRewriteTask).toHaveBeenCalledWith(
        "recover-new",
      ),
    );
    view.unmount();
    // 云端仍是提交前草稿，而本地已收到服务端 taskId。
    const acceptedPending = JSON.parse(
      sessionStorage.getItem("studio:pending-copy:customer-1") ?? "null",
    );
    expect(acceptedPending.taskId).toBe("recover-new");
    value.state.draft.pendingRewrite = {
      ...acceptedPending,
      taskId: undefined,
    };
    value.state.draft.script = {
      ...value.state.draft.script,
      text: "离开期间人工修改",
    };
    replicaApi.getScriptRewriteTask.mockResolvedValue({
      ...task,
      status: "SUCCEEDED",
      result: { rewritten_text: "恢复的新结果" },
    });
    const restoredView = render(<CopyPage />);
    vi.mocked(value.patchDraft).mockImplementation((patch) => {
      value.state.draft = patchStudioDraft(value.state.draft, patch);
      restoredView.rerender(<CopyPage />);
    });
    await waitFor(() =>
      expect(replicaApi.getScriptRewriteTask).toHaveBeenCalledWith(
        "recover-new",
      ),
    );
    expect(
      await screen.findByRole("button", { name: "应用候选稿" }),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("二创文案")).toHaveValue("离开期间人工修改");
    value.state.draft.script = {
      ...value.state.draft.script,
      original: "新的来源原文",
    };
    restoredView.rerender(<CopyPage />);
    expect(
      screen.queryByRole("button", { name: "应用候选稿" }),
    ).not.toBeInTheDocument();
  });

  it.each([402, 422])("明确提交失败 %s 时清除待恢复记录", async (status) => {
    const value = studio({ review: false });
    replicaApi.rewriteProjectScript.mockRejectedValue({
      status,
      message: "未受理",
    });
    useStudio.mockReturnValue(value);
    render(<CopyPage />);
    fireEvent.click(screen.getByRole("button", { name: "生成二创文案" }));
    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenCalledWith({
        pendingRewrite: undefined,
      }),
    );
    expect(sessionStorage.getItem("studio:pending-copy:customer-1")).toBeNull();
  });

  it.each([false, true])(
    "已受理任务失败后根据 retryable=%s 决定复用请求编号",
    async (retryable) => {
      const value = studio({ review: false });
      value.state.draft.rewriteMethod = "custom";
      value.state.draft.rewriteInstructions = "简洁表达";
      vi.mocked(value.patchDraft).mockImplementation(
        (patch: Partial<typeof value.state.draft>) => {
          Object.assign(value.state.draft, patch);
        },
      );
      const task = {
        id: "failed-task",
        project_id: "project-1",
        identity_id: null,
        source_asset_id: "source-1",
        source_text: "原始文案",
        instructions: "简洁表达",
        status: "FAILED",
        result: null,
        retryable,
        error_code: "DEEPSEEK_REQUEST_FAILED",
        error_message: "配置需要检查",
      };
      replicaApi.rewriteProjectScript.mockResolvedValue(task);
      useStudio.mockReturnValue(value);
      render(<CopyPage />);
      fireEvent.click(screen.getByRole("button", { name: "生成二创文案" }));
      await waitFor(() =>
        expect(value.notify).toHaveBeenCalledWith(
          "文案优化服务暂时不可用，请稍后重试；如持续失败，请联系客服。",
        ),
      );
      const key = replicaApi.rewriteProjectScript.mock.calls[0]?.[4];
      if (!retryable) {
        expect(value.state.draft.pendingRewrite).toBeUndefined();
        expect(
          sessionStorage.getItem("studio:pending-copy:customer-1"),
        ).toBeNull();
      }
      fireEvent.click(screen.getByRole("button", { name: "生成二创文案" }));
      await waitFor(() =>
        expect(replicaApi.rewriteProjectScript).toHaveBeenCalledTimes(2),
      );
      const retriedKey = replicaApi.rewriteProjectScript.mock.calls[1]?.[4];
      if (retryable) expect(retriedKey).toBe(key);
      else expect(retriedKey).not.toBe(key);
    },
  );

  it("响应丢失的请求重进页面不误取历史任务，重试沿用幂等键", async () => {
    const value = studio({ review: false });
    replicaApi.rewriteProjectScript.mockRejectedValue(new Error("网络中断"));
    useStudio.mockReturnValue(value);
    const view = render(<CopyPage />);
    fireEvent.click(screen.getByRole("button", { name: "生成二创文案" }));
    await waitFor(() => expect(value.notify).toHaveBeenCalledWith("网络中断"));
    const key = replicaApi.rewriteProjectScript.mock.calls[0]?.[4];
    view.unmount();
    // A new device/session restores the cloud pending record, without the
    // original browser's idempotency-key map.
    value.state.draft.pendingRewrite = JSON.parse(
      sessionStorage.getItem("studio:pending-copy:customer-1") ?? "null",
    );
    expect(value.state.draft.pendingRewrite?.requestKey).toBe(key);
    sessionStorage.clear();
    value.state.draft.script = {
      ...value.state.draft.script,
      version: value.state.draft.script.version + 1,
    };
    replicaApi.getLatestScriptRewriteTask.mockClear();
    render(<CopyPage />);
    expect(replicaApi.getLatestScriptRewriteTask).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "生成二创文案" }));
    await waitFor(() =>
      expect(replicaApi.rewriteProjectScript).toHaveBeenCalledTimes(2),
    );
    expect(replicaApi.rewriteProjectScript.mock.calls[1]?.[4]).toBe(key);
  });

  it("旧 IP 档案任务不得作为当前人物资料的结果恢复", async () => {
    const value = studio({ review: false });
    value.state.draft.script = {
      ...value.state.draft.script,
      text: "",
      confirmed: false,
      resultKind: "extracted",
    };
    replicaApi.getLatestScriptRewriteTask.mockResolvedValue({
      id: "old-profile",
      project_id: "project-1",
      identity_id: "person-1",
      source_asset_id: "source-1",
      source_text: "原始文案",
      status: "SUCCEEDED",
      ip_profile_snapshot: { display_name: "张工", role: "旧职业" },
      result: { rewritten_text: "旧职业稿" },
    });
    useStudio.mockReturnValue(value);
    render(<CopyPage />);
    await waitFor(() =>
      expect(replicaApi.getLatestScriptRewriteTask).toHaveBeenCalled(),
    );
    await Promise.resolve();
    expect(value.patchDraft).not.toHaveBeenCalled();
    expect(screen.queryByLabelText("二创文案")).not.toBeInTheDocument();
  });

  it("文案终稿可带入数字人口播并保留同一草稿", () => {
    const value = studio();
    useStudio.mockReturnValue(value);
    render(<CopyPage />);
    fireEvent.click(screen.getByRole("button", { name: "用于数字人口播" }));
    expect(value.navigate).toHaveBeenCalledWith("oral", { returnTo: "copy" });
  });

  it("未选择人物 IP 时用于数字人口播仍可跳转，并提示进入口播页后补选", () => {
    const base = studio();
    const value = studio({
      state: {
        ...base.state,
        draft: { ...base.state.draft, ipId: undefined },
      },
    });
    useStudio.mockReturnValue(value);
    render(<CopyPage />);
    expect(
      screen.getByText("未选择人物 IP，进入数字人口播页后可选择"),
    ).toBeInTheDocument();
    const oralButton = screen.getByRole("button", { name: "用于数字人口播" });
    expect(oralButton).toBeEnabled();
    fireEvent.click(oralButton);
    expect(value.navigate).toHaveBeenCalledWith("oral", { returnTo: "copy" });
  });

  it("我的文案：未命名标题按正文首行兜底，卡片展示时间与字数", async () => {
    const value = studio({ review: false });
    value.state.savedScripts = [
      {
        id: "saved-unnamed",
        title: "未命名文案",
        original: "",
        text: "回老家修房子，这五步要千万不要做。\n第二步是不要做地下室。",
        version: 1,
        confirmed: false,
        updatedAt: "2026-11-14T09:09:00+00:00",
      },
      {
        id: "saved-titled",
        title: "预算清单",
        original: "",
        text: "先讲预算。",
        version: 2,
        confirmed: true,
        updatedAt: "2026-11-15T08:00:00+00:00",
      },
    ];
    useStudio.mockReturnValue(value);
    render(<CopyPage />);

    fireEvent.click(await screen.findByRole("tab", { name: "我的文案" }));

    // 兜底标题 = 正文第一行（title 为空或「未命名文案」都算未命名）。
    expect(
      screen.getByText("回老家修房子，这五步要千万不要做。"),
    ).toBeInTheDocument();
    expect(screen.getByText("预算清单")).toBeInTheDocument();
    expect(screen.getByText("2026-11-14 09:09 · 29 字")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^预算清单/ })).toHaveTextContent(
      "已确认",
    );
  });

  it("我的文案：删除需确认，确认后调删除接口并刷新列表", async () => {
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(true);
    replicaApi.deleteStudioSavedScript.mockReset();
    replicaApi.deleteStudioSavedScript.mockResolvedValue({ deleted: true });
    const value = studio({ review: false });
    value.state.savedScripts = [
      {
        id: "saved-delete-me",
        title: "待删除的文案",
        original: "",
        text: "正文内容。",
        version: 1,
        confirmed: false,
        updatedAt: "2026-11-15T08:00:00+00:00",
      },
    ];
    useStudio.mockReturnValue(value);
    render(<CopyPage />);

    fireEvent.click(await screen.findByRole("tab", { name: "我的文案" }));
    fireEvent.click(screen.getByRole("button", { name: "删除待删除的文案" }));

    await waitFor(() =>
      expect(value.notify).toHaveBeenCalledWith("已删除该文案。"),
    );
    expect(confirmSpy).toHaveBeenCalledWith(
      expect.stringContaining("待删除的文案"),
    );
    expect(replicaApi.deleteStudioSavedScript).toHaveBeenCalledWith(
      "saved-delete-me",
    );
    // 删除后刷新列表：loadSavedScriptList 默认返回空数组。
    await waitFor(() =>
      expect(value.patchState).toHaveBeenCalledWith(
        expect.objectContaining({ savedScripts: [] }),
      ),
    );
    confirmSpy.mockRestore();
  });

  it("我的文案：删除取消时不调删除接口", async () => {
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(false);
    replicaApi.deleteStudioSavedScript.mockReset();
    const value = studio({ review: false });
    value.state.savedScripts = [
      {
        id: "saved-keep",
        title: "保留的文案",
        original: "",
        text: "正文内容。",
        version: 1,
        confirmed: false,
        updatedAt: "2026-11-15T08:00:00+00:00",
      },
    ];
    useStudio.mockReturnValue(value);
    render(<CopyPage />);

    fireEvent.click(await screen.findByRole("tab", { name: "我的文案" }));
    fireEvent.click(screen.getByRole("button", { name: "删除保留的文案" }));

    expect(confirmSpy).toHaveBeenCalled();
    expect(replicaApi.deleteStudioSavedScript).not.toHaveBeenCalled();
    confirmSpy.mockRestore();
  });

  it.each(["成功", "失败"])(
    "提取记录重进后，旧请求%s不能覆盖新详情或中断读取",
    async (outcome) => {
      const page = (text: string) => ({
        items: [
          {
            platform: "douyin",
            videoId: "video-1",
            title: "同一视频",
            lastExtractedAt: "2026-11-14T09:09:00+00:00",
            times: 2,
            text,
            updatedAt: null,
          },
        ],
      });
      let finishOld!: () => void;
      let finishNew!: () => void;
      replicaApi.fetchViralCopyExtractions
        .mockReset()
        .mockReturnValueOnce(
          new Promise((resolve, reject) => {
            finishOld = () =>
              outcome === "成功"
                ? resolve(page("旧正文"))
                : reject(new Error("旧请求失败"));
          }),
        )
        .mockReturnValueOnce(
          new Promise((resolve) => {
            finishNew = () => resolve(page("新正文"));
          }),
        );
      useStudio.mockReturnValue(studio({ review: false }));
      render(<CopyPage />);
      const history = await screen.findByRole("tab", { name: "提取记录" });
      fireEvent.click(history);
      fireEvent.click(screen.getByRole("tab", { name: "我的文案" }));
      fireEvent.click(history);
      expect(replicaApi.fetchViralCopyExtractions).toHaveBeenCalledTimes(2);
      if (outcome === "失败") {
        await act(async () => finishOld());
        expect(screen.getByText("正在读取提取记录…")).toBeInTheDocument();
        expect(screen.queryByText("旧请求失败")).toBeNull();
      }
      await act(async () => finishNew());
      fireEvent.click(await screen.findByRole("button", { name: "查看" }));
      if (outcome === "成功") await act(async () => finishOld());
      expect(
        screen.getByRole("dialog", { name: "提取记录详情" }),
      ).toHaveTextContent("新正文");
    },
  );

  it("提取记录：无标题记录按正文首行兜底，裸视频 ID 退到元信息行", async () => {
    replicaApi.fetchViralCopyExtractions.mockReset().mockResolvedValue({
      items: [
        {
          platform: "douyin",
          videoId: "7706102670993509675",
          title: "",
          lastExtractedAt: "2026-11-14T09:09:00+00:00",
          times: 3,
          text: "放下你手里的东西。哎呦，你打我脸干嘛？我排了半天队，全街最好看的一盒。",
          updatedAt: null,
        },
        {
          platform: "kuaishou",
          videoId: "kv-123",
          title: "老家修房子，这五点千万不要做",
          lastExtractedAt: "2026-10-15T13:14:00+00:00",
          times: 1,
          text: "回老家修房子，这五步要千万不要做。首先是能做坡屋顶。",
          updatedAt: null,
        },
      ],
    });
    const value = studio({ review: false });
    useStudio.mockReturnValue(value);
    render(<CopyPage />);

    fireEvent.click(await screen.findByRole("tab", { name: "提取记录" }));

    // 无标题 → 正文首行兜底（截 28 字加省略号）；有标题的原样保留。
    expect(
      await screen.findByText(
        "放下你手里的东西。哎呦，你打我脸干嘛？我排了半天队，全街…",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("老家修房子，这五点千万不要做"),
    ).toBeInTheDocument();
    // 元信息：时间 · 提取次数 · 短 ID；裸 19 位长 ID 不再当标题出现。
    expect(
      screen.getByText("2026-11-14 09:09 · 提取 3 次 · 770610…9675"),
    ).toBeInTheDocument();
    expect(screen.getByText("2026-10-15 13:14 · kv-123")).toBeInTheDocument();
    expect(screen.queryByText("douyin · 7706102670993509675")).toBeNull();
  });

  it("我的文案打开查看时跟随原列表更新，删除后不能载入旧正文", async () => {
    const value = studio({ review: false });
    const script = {
      id: "saved-view",
      title: "预算清单",
      original: "",
      text: "原来正文",
      version: 2,
      confirmed: true,
      updatedAt: "2026-11-15T08:00:00+00:00",
    };
    value.state.savedScripts = [script];
    useStudio.mockReturnValue(value);
    const view = render(<CopyPage />);
    fireEvent.click(await screen.findByRole("tab", { name: "我的文案" }));
    fireEvent.click(await screen.findByRole("button", { name: "查看" }));
    const dialog = screen.getByRole("dialog", { name: "预算清单" });
    expect(dialog).toHaveTextContent("原来正文");

    value.state = {
      ...value.state,
      savedScripts: [{ ...script, text: "最新正文", version: 3 }],
    };
    view.rerender(<CopyPage />);
    expect(dialog).toHaveTextContent("最新正文");
    value.state = { ...value.state, savedScripts: [] };
    view.rerender(<CopyPage />);
    expect(dialog).not.toBeInTheDocument();
  });

  it("我的文案与提取记录都可打开查看全文并从弹窗直接使用", async () => {
    // 用户要求两列表都能「打开查看」：列表露预览，全文进弹层，
    // 弹窗内提供 载入工坊/复用 的直达动作，不必先回列表再点。
    replicaApi.fetchViralCopyExtractions.mockReset().mockResolvedValue({
      items: [
        {
          platform: "douyin",
          videoId: "7706102670993509675",
          title: "",
          lastExtractedAt: "2026-11-14T09:09:00+00:00",
          times: 2,
          text: "放下你手里的东西。哎呦，你打我脸干嘛？我排了半天队。",
          updatedAt: null,
        },
      ],
    });
    const value = studio({ review: false });
    value.state.savedScripts = [
      {
        id: "saved-view",
        title: "预算清单",
        original: "",
        text: "主体砖混每平米约1200元，框架结构每平米约1500元。",
        version: 2,
        confirmed: true,
        updatedAt: "2026-11-15T08:00:00+00:00",
      },
    ];
    useStudio.mockReturnValue(value);
    render(<CopyPage />);

    // 我的文案：查看 → 全文弹窗 → 载入工坊会关闭弹窗并写入草稿。
    fireEvent.click(await screen.findByRole("tab", { name: "我的文案" }));
    fireEvent.click(await screen.findByRole("button", { name: "查看" }));
    const scriptDialog = await screen.findByRole("dialog", {
      name: "预算清单",
    });
    expect(scriptDialog).toHaveTextContent(
      "主体砖混每平米约1200元，框架结构每平米约1500元。",
    );
    fireEvent.click(
      within(scriptDialog).getByRole("button", { name: "载入工坊编辑" }),
    );
    await waitFor(() => expect(scriptDialog).not.toBeInTheDocument());
    expect(value.patchDraft).toHaveBeenCalledWith(
      expect.objectContaining({
        script: expect.objectContaining({ id: "saved-view" }),
      }),
    );

    // 提取记录：查看 → 全文弹窗 → 复用到工坊同样直达。
    fireEvent.click(await screen.findByRole("tab", { name: "提取记录" }));
    const viewButtons = await screen.findAllByRole("button", { name: "查看" });
    fireEvent.click(viewButtons[0]);
    const extractionDialog = await screen.findByRole("dialog", {
      name: "提取记录详情",
    });
    expect(extractionDialog).toHaveTextContent(
      "放下你手里的东西。哎呦，你打我脸干嘛？我排了半天队。",
    );
    fireEvent.click(
      within(extractionDialog).getByRole("button", { name: "复用到工坊" }),
    );
    expect(value.notify).toHaveBeenCalledWith(
      "已复用提取文案，请核对后确认终稿。",
    );
  });

  it("审计员可查看创作内容但文案、视频与口播提交控件只读", () => {
    const value = studio({
      review: false,
      user: {
        id: "auditor-1",
        username: "auditor-1",
        display_name: "审计员",
        role: "auditor",
      },
    });
    value.state.savedScripts = [
      {
        id: "saved-audit-script",
        title: "审计历史文案",
        original: "历史原稿",
        text: "历史终稿",
        version: 2,
        confirmed: true,
      },
    ];
    useStudio.mockReturnValue(value);
    const view = render(<CopyPage />);

    expect(screen.getByLabelText("二创文案")).toBeDisabled();
    expect(screen.getByRole("button", { name: "保存版本" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "确认终稿" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "更换人物" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "更换人物" }));
    expect(value.openPicker).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("tab", { name: "我的文案" }));
    // 锚定开头：卡片主按钮名以标题开头；删除按钮的 aria-label 是「删除…」开头。
    const savedScript = screen.getByRole("button", {
      name: /^审计历史文案/,
    });
    expect(savedScript).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "删除审计历史文案" }),
    ).toBeDisabled();
    fireEvent.click(savedScript);
    expect(value.patchDraft).not.toHaveBeenCalled();

    value.state = { ...value.state, page: "video" };
    view.rerender(<VideoPage />);
    expect(screen.getByLabelText("提示词")).toBeDisabled();
    expect(screen.getByRole("button", { name: "生成视频" })).toBeDisabled();

    value.data.assets.push({
      id: "reference-video",
      name: "参考运镜.mp4",
      kind: "video",
      group: "参考素材",
      source: "素材库",
      saved: true,
    });
    value.state = {
      ...value.state,
      page: "reference",
      draft: {
        ...value.state.draft,
        referenceIds: ["reference-1", "reference-video", "ghost-reference"],
      },
    };
    view.rerender(<VideoPage />);
    expect(screen.getByRole("button", { name: "整理参考素材" })).toBeDisabled();
    vi.mocked(value.patchDraft).mockClear();
    fireEvent.click(screen.getByRole("button", { name: "整理参考素材" }));
    expect(value.patchDraft).not.toHaveBeenCalled();

    value.state = { ...value.state, page: "oral" };
    view.rerender(<OralPage />);
    expect(screen.getByRole("button", { name: "生成口播视频" })).toBeDisabled();
    expect(value.saveDraft).not.toHaveBeenCalled();
    expect(value.confirmFinalDraft).not.toHaveBeenCalled();
    expect(value.requestGeneration).not.toHaveBeenCalled();
  });

  it("复刻入口在同一纵向长页展示三个业务区域", () => {
    const value = studio();
    value.state = { ...value.state, page: "replica" };
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    expect(
      screen.getByRole("heading", { name: "1 视频拆解" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "2 首帧置换" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "3 文案与生成" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: /1 视频拆解/ })).toBeNull();
    expect(
      screen.queryByRole("button", { name: /下一步|返回首帧/ }),
    ).toBeNull();
  });

  it("历史人物置换链接兼容进入同一复刻长页", () => {
    const value = replacementStudio();
    useStudio.mockReturnValue(value);

    render(<ReplacementPage />);

    expect(
      screen.getByRole("heading", { name: "1 视频拆解" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "2 首帧置换" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "3 文案与生成" }),
    ).toBeInTheDocument();
  });

  it("视频复刻优先显示草稿来源，不被历史列表选择覆盖", () => {
    const value = studio();
    value.data.assets.push({
      id: "source-1",
      name: "当前草稿来源",
      kind: "video",
      duration: "00:08",
      group: "项目",
      source: "用户上传",
      saved: true,
    });
    value.data.videos.push({
      id: "history-video",
      title: "历史浏览视频",
      author: "作者",
      platform: "抖音",
      category: "建房预算",
      poster: "",
      duration: "00:30",
      likes: 1,
      collections: 0,
      shares: 0,
      description: "历史内容",
    });
    value.state = { ...value.state, selectedVideoId: "history-video" };
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    // 参考视频面板不再显示来源标注行，改由播放器的时长角标观察选中的是哪一个：
    // 两个候选都无封面，Media 因此各自渲染自己的时长，优先级一错就会翻成 00:30。
    expect(screen.getByText("00:08")).toBeInTheDocument();
    expect(screen.queryByText("00:30")).not.toBeInTheDocument();
  });

  it("审核模式展示完整三镜头并用当前IP人物图作为目标首帧", () => {
    const value = studio();
    value.data.assets.push({
      id: "source-1",
      name: "来源视频",
      kind: "video",
      group: "项目",
      source: "上传",
      saved: true,
    });
    const target = value.data.assets.find((asset) => asset.id === "target-1");
    const frame = value.data.assets.find((asset) => asset.id === "frame-1");
    if (target) target.url = "/target-person.png";
    if (frame) frame.url = "/unrelated-frame.png";
    useStudio.mockReturnValue(value);

    const { container } = render(<ReplicaPage />);

    expect(container.querySelectorAll(".creation-shot-card")).toHaveLength(0);
    // 摘要卡片与完整分镜合并为一张可编辑表后，镜头内容落在单元格输入框里。
    expect(container.querySelectorAll(".shot-table tbody tr")).toHaveLength(3);
    expect(screen.getByDisplayValue("镜头缓推庭院")).toBeInTheDocument();
    expect(screen.getByDisplayValue("人物出镜讲解")).toBeInTheDocument();
    expect(
      screen.getByRole("columnheader", { name: "运动" }),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("最终提示词")).toBeInTheDocument();
  });

  it("文案工坊可直接更换参与二创的人物IP", () => {
    const value = studio();
    useStudio.mockReturnValue(value);
    render(<CopyPage />);

    fireEvent.click(screen.getByRole("button", { name: "更换人物" }));

    expect(value.openPicker).toHaveBeenCalledWith("person");
  });

  it("阶段三草稿：改写中手改保留正文，候选可应用且随草稿切换", async () => {
    const value = studio({ review: false });
    value.data.projects = [projectWithReferenceVideo];
    const task = {
      id: "rewrite-1",
      project_id: "project-1",
      identity_id: "person-1",
      source_asset_id: "source-1",
      source_text: "原始文案",
      ip_profile_snapshot: {
        display_name: "张工",
        role: "乡墅设计师",
        service_scope: "乡墅设计",
        target_audience: "自建房家庭",
        expression_style: "专业通俗",
      },
      status: "PENDING",
      result: null,
    };
    replicaApi.rewriteProjectScript.mockResolvedValue(task);
    let renders = 0;
    function DraftPage() {
      const [draft, setDraft] = useState(value.state.draft);
      useStudio.mockReturnValue({
        ...value,
        state: { ...value.state, draft },
        patchDraft: (patch) =>
          setDraft((current) => patchStudioDraft(current, patch)),
      });
      return <CopyPage />;
    }
    render(
      <Profiler
        id="copy"
        onRender={() => {
          renders++;
        }}
      >
        <DraftPage />
      </Profiler>,
    );
    const editor = screen.getByLabelText("二创文案");
    const generate = screen.getByRole("button", { name: "生成二创文案" });
    const makeCandidate = async (index: number) => {
      let finish!: () => void;
      replicaApi.waitForScriptRewriteTask.mockReturnValueOnce(
        new Promise((resolve) => {
          finish = () =>
            resolve({
              ...task,
              status: "SUCCEEDED",
              result: { rewritten_text: `候选稿${index}` },
            });
        }),
      );
      await act(async () => fireEvent.click(generate));
      expect(generate).toBeDisabled();
      fireEvent.change(editor, { target: { value: `手改稿${index}` } });
      await act(async () => finish());
      expect(editor).toHaveValue(`手改稿${index}`);
      expect(screen.getByText(`候选稿${index}`)).toBeVisible();
      expect(useStudio().state.draft.pendingRewrite).toBeUndefined();
    };
    await measureStudio(
      "copy-candidate",
      async (index) => {
        await makeCandidate(index);
        fireEvent.click(screen.getByRole("button", { name: "应用候选稿" }));
        expect(editor).toHaveValue(`候选稿${index}`);
        expect(useStudio().state.draft.rewriteCandidate).toBeUndefined();
      },
      () => ({
        renders,
        requests: replicaApi.rewriteProjectScript.mock.calls.length,
      }),
    );
    await makeCandidate(100);
    act(() => useStudio().patchDraft({ ipId: "person-2" }));
    expect(screen.queryByText("候选稿100")).toBeNull();
    act(() => useStudio().patchDraft({ ipId: "person-1" }));
    expect(screen.queryByText("候选稿100")).toBeNull();
    await makeCandidate(101);
    const candidate = useStudio().state.draft.rewriteCandidate;
    if (!candidate) throw new Error("草稿缺少候选稿");
    act(() =>
      useStudio().patchDraft({
        rewriteCandidate: { ...candidate, text: "恢复的候选稿" },
      }),
    );
    expect(screen.getByText("恢复的候选稿")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "应用候选稿" }));
    expect(editor).toHaveValue("恢复的候选稿");
  });

  it("按当前项目、来源原文和人物IP发起异步二创", async () => {
    const value = studio({ review: false });
    value.state = {
      ...value.state,
      draft: { ...value.state.draft, scriptEdited: false },
    };
    value.data = {
      ...value.data,
      projects: [projectWithReferenceVideo],
    };
    replicaApi.rewriteProjectScript.mockResolvedValue({
      id: "rewrite-1",
      project_id: "project-1",
      identity_id: "person-1",
      source_asset_id: "source-1",
      source_text: "原始文案",
      ip_profile_snapshot: {
        display_name: "张工",
        role: "乡墅设计师",
        service_scope: "乡墅设计",
        target_audience: "自建房家庭",
        expression_style: "专业通俗",
        profile_version: 7,
      },
      status: "PENDING",
      result: null,
    });
    replicaApi.waitForScriptRewriteTask.mockResolvedValue({
      id: "rewrite-1",
      project_id: "project-1",
      identity_id: "person-1",
      source_asset_id: "source-1",
      source_text: "原始文案",
      ip_profile_snapshot: {
        display_name: "张工",
        role: "乡墅设计师",
        service_scope: "乡墅设计",
        target_audience: "自建房家庭",
        expression_style: "专业通俗",
        profile_version: 7,
      },
      status: "SUCCEEDED",
      result: { rewritten_text: "张工定位的二创稿" },
    });
    useStudio.mockReturnValue(value);
    render(<CopyPage />);

    fireEvent.click(screen.getByRole("button", { name: "生成二创文案" }));

    expect(replicaApi.rewriteProjectScript).toHaveBeenCalledWith(
      "project-1",
      "原始文案",
      "person-1",
      "source-1",
      expect.any(String),
      "",
    );
    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenCalledWith({
        pendingRewrite: undefined,
        rewriteCandidate: undefined,
        script: expect.objectContaining({
          text: "张工定位的二创稿",
          confirmed: false,
        }),
        scriptEdited: true,
      }),
    );
  });

  it("缺少来源项目时禁用二创并隐藏两条标记的提示", () => {
    const value = studio({ review: false });
    value.state.draft.projectId = undefined;
    useStudio.mockReturnValue(value);
    render(<CopyPage />);

    const rewrite = screen.getByRole("button", { name: "生成二创文案" });
    expect(rewrite).toBeDisabled();
    expect(
      screen.queryByText(/保留原文信息，生成后可继续编辑/),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("当前文案缺少来源项目。"),
    ).not.toBeInTheDocument();
    fireEvent.click(rewrite);
    expect(replicaApi.rewriteProjectScript).not.toHaveBeenCalled();
  });

  it.each([
    ["缺少人物 IP", { ipId: undefined }, "请先选择参与二创的人物 IP。"],
    [
      "正文为空",
      { script: { ...studio().state.draft.script, text: "", original: "" } },
      "请先提取待改写正文。",
    ],
  ])("%s时禁用二创并显示原因", (_name, draftPatch, message) => {
    const value = studio({ review: false });
    value.state.draft = { ...value.state.draft, ...draftPatch };
    useStudio.mockReturnValue(value);
    render(<CopyPage />);

    expect(screen.getByRole("button", { name: "生成二创文案" })).toBeDisabled();
    expect(screen.getByText(message)).toBeInTheDocument();
    expect(replicaApi.rewriteProjectScript).not.toHaveBeenCalled();
  });

  it("改写失败保留原稿并可重试", async () => {
    const value = studio({ review: false });
    value.state = {
      ...value.state,
      draft: { ...value.state.draft, scriptEdited: false },
    };
    // 提交与校验都按项目记录取来源，项目列表必须真的带上参考视频，否则请求发的是
    // undefined 而 mock 回的是 source-1，校验口径会被这条不一致的夹具体现不出来。
    value.data = {
      ...value.data,
      projects: [projectWithReferenceVideo],
    };
    replicaApi.rewriteProjectScript
      .mockRejectedValueOnce(new Error("临时失败"))
      .mockResolvedValueOnce({
        id: "rewrite-retry",
        project_id: "project-1",
        identity_id: "person-1",
        source_asset_id: "source-1",
        source_text: "原始文案",
        ip_profile_snapshot: {
          display_name: "张工",
          role: "乡墅设计师",
          service_scope: "乡墅设计",
          target_audience: "自建房家庭",
          expression_style: "专业通俗",
          profile_version: 7,
        },
        status: "SUCCEEDED",
        result: { rewritten_text: "重试成功稿" },
      });
    useStudio.mockReturnValue(value);
    render(<CopyPage />);
    const rewrite = screen.getByRole("button", { name: "生成二创文案" });

    fireEvent.click(rewrite);
    await waitFor(() => expect(value.notify).toHaveBeenCalledWith("临时失败"));
    expect(
      vi.mocked(value.patchDraft).mock.calls.some(([patch]) => patch.script),
    ).toBe(false);
    expect(screen.getByLabelText("二创文案")).toHaveValue(
      "已确认的乡墅口播终稿",
    );

    fireEvent.click(rewrite);
    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenCalledWith(
        expect.objectContaining({
          script: expect.objectContaining({ text: "重试成功稿" }),
        }),
      ),
    );
    expect(replicaApi.rewriteProjectScript).toHaveBeenCalledTimes(2);
    expect(replicaApi.rewriteProjectScript.mock.calls[1]?.[4]).toBe(
      replicaApi.rewriteProjectScript.mock.calls[0]?.[4],
    );
  });

  it("仅恢复同人物且同正文的未完成改写任务", async () => {
    const value = studio({ review: false });
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        scriptEdited: false,
        script: { ...value.state.draft.script, text: "", confirmed: false },
      },
    };
    value.data = {
      ...value.data,
      projects: [projectWithReferenceVideo],
    };
    replicaApi.getLatestScriptRewriteTask.mockResolvedValue({
      id: "rewrite-restored",
      project_id: "project-1",
      identity_id: "person-1",
      source_asset_id: "source-1",
      source_text: "原始文案",
      ip_profile_snapshot: {
        display_name: "张工",
        role: "乡墅设计师",
        service_scope: "乡墅设计",
        target_audience: "自建房家庭",
        expression_style: "专业通俗",
        profile_version: 7,
      },
      status: "RUNNING",
      result: null,
    });
    replicaApi.waitForScriptRewriteTask.mockResolvedValue({
      id: "rewrite-restored",
      project_id: "project-1",
      identity_id: "person-1",
      source_asset_id: "source-1",
      source_text: "原始文案",
      ip_profile_snapshot: {
        display_name: "张工",
        role: "乡墅设计师",
        service_scope: "乡墅设计",
        target_audience: "自建房家庭",
        expression_style: "专业通俗",
        profile_version: 7,
      },
      status: "SUCCEEDED",
      result: { rewritten_text: "恢复完成的同稿结果" },
    });
    useStudio.mockReturnValue(value);
    render(<CopyPage />);

    expect(replicaApi.getLatestScriptRewriteTask).toHaveBeenCalledWith(
      "project-1",
      "person-1",
      "source-1",
    );
    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenCalledWith(
        expect.objectContaining({
          script: expect.objectContaining({ text: "恢复完成的同稿结果" }),
        }),
      ),
    );
  });

  it("A到B再回A后旧人物请求不得覆盖当前稿", async () => {
    let resolveOld: ((value: unknown) => void) | undefined;
    const oldResult = new Promise((resolve) => {
      resolveOld = resolve;
    });
    replicaApi.rewriteProjectScript.mockResolvedValue({
      id: "rewrite-old",
      project_id: "project-1",
      identity_id: "person-1",
      source_asset_id: "source-1",
      source_text: "原始文案",
      ip_profile_snapshot: {
        display_name: "张工",
        role: "乡墅设计师",
        service_scope: "乡墅设计",
        target_audience: "自建房家庭",
        expression_style: "专业通俗",
        profile_version: 7,
      },
      status: "PENDING",
      result: null,
    });
    replicaApi.waitForScriptRewriteTask.mockReturnValue(oldResult);
    const original = studio({ review: false });
    original.state = {
      ...original.state,
      draft: { ...original.state.draft, scriptEdited: false },
    };
    let current = original;
    useStudio.mockImplementation(() => current);
    const view = render(<CopyPage />);
    fireEvent.click(screen.getByRole("button", { name: "生成二创文案" }));
    await waitFor(() =>
      expect(replicaApi.waitForScriptRewriteTask).toHaveBeenCalled(),
    );

    current = {
      ...original,
      state: {
        ...original.state,
        draft: { ...original.state.draft, ipId: "person-2" },
      },
    };
    view.rerender(<CopyPage />);
    current = original;
    view.rerender(<CopyPage />);
    resolveOld?.({
      id: "rewrite-old",
      project_id: "project-1",
      identity_id: "person-1",
      source_asset_id: "source-1",
      source_text: "原始文案",
      ip_profile_snapshot: {
        display_name: "张工",
        role: "乡墅设计师",
        service_scope: "乡墅设计",
        target_audience: "自建房家庭",
        expression_style: "专业通俗",
        profile_version: 7,
      },
      status: "SUCCEEDED",
      result: { rewritten_text: "迟到的旧A稿" },
    });

    await Promise.resolve();
    expect(
      vi.mocked(original.patchDraft).mock.calls.some(([patch]) => patch.script),
    ).toBe(false);
    expect(original.notify).not.toHaveBeenCalledWith(
      expect.stringContaining("完成"),
    );
  });

  it("同项目同人物同正文切换来源后不得恢复旧来源任务", async () => {
    let resolveOld: ((value: unknown) => void) | undefined;
    replicaApi.getLatestScriptRewriteTask.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveOld = resolve;
      }),
    );
    const sourceA = studio({ review: false });
    sourceA.state = {
      ...sourceA.state,
      draft: {
        ...sourceA.state.draft,
        sourceId: "source-a",
        sourceAssetId: "source-a",
        scriptEdited: false,
      },
    };
    const sourceB = {
      ...sourceA,
      state: {
        ...sourceA.state,
        draft: {
          ...sourceA.state.draft,
          sourceId: "source-b",
          sourceAssetId: "source-b",
        },
      },
    };
    let current = sourceA;
    useStudio.mockImplementation(() => current);
    const view = render(<CopyPage />);
    current = sourceB;
    view.rerender(<CopyPage />);
    resolveOld?.({
      id: "rewrite-source-a",
      project_id: "project-1",
      identity_id: "person-1",
      source_asset_id: "source-a",
      source_text: "原始文案",
      ip_profile_snapshot: {
        display_name: "张工",
        role: "乡墅设计师",
        service_scope: "乡墅设计",
        target_audience: "自建房家庭",
        expression_style: "专业通俗",
        profile_version: 7,
      },
      status: "RUNNING",
      result: null,
    });

    await Promise.resolve();
    expect(replicaApi.waitForScriptRewriteTask).not.toHaveBeenCalled();
    expect(sourceA.patchDraft).not.toHaveBeenCalled();
  });

  it("审核示例与只读账号不调用改写接口", () => {
    const reviewValue = studio({ review: true });
    useStudio.mockReturnValue(reviewValue);
    const view = render(<CopyPage />);
    expect(screen.getByRole("button", { name: "生成二创文案" })).toBeDisabled();
    expect(screen.getByText("审核示例不调用业务接口。")).toBeInTheDocument();
    view.unmount();

    const auditor = studio({
      review: false,
      user: {
        id: "auditor-1",
        username: "audit",
        display_name: "审核",
        role: "auditor",
      },
    });
    auditor.state = {
      ...auditor.state,
      draft: { ...auditor.state.draft, scriptEdited: false },
    };
    useStudio.mockReturnValue(auditor);
    render(<CopyPage />);
    expect(screen.getByRole("button", { name: "生成二创文案" })).toBeDisabled();
    expect(
      screen.getByText("当前账号为只读权限，不能改写文案。"),
    ).toBeInTheDocument();
    expect(replicaApi.rewriteProjectScript).not.toHaveBeenCalled();
  });

  function replacementStudio() {
    const value = studio({ review: false });
    value.state = {
      ...value.state,
      page: "replacement",
      draft: { ...value.state.draft, projectId: "project-1" },
    };
    value.data = {
      ...value.data,
      projects: [
        {
          id: "project-1",
          name: "替换测试项目",
          owner_user_id: "employee_1",
          status: "ACTIVE",
          reference_asset_id: "asset-1",
          reference_upload_status: "READY",
          analysis_status: "READY",
        },
      ],
    };
    return value;
  }

  it("人物替换：无项目时引导先准备项目", () => {
    const value = studio({ review: false });
    value.state = createState("replacement");
    value.data = { ...value.data, projects: [] };
    useStudio.mockReturnValue(value);
    render(<ReplacementPage />);
    expect(screen.getByText("先完成视频拆解")).toBeInTheDocument();
    expect(
      screen.getAllByRole("button", { name: "返回视频拆解" }),
    ).toHaveLength(2);
  });

  it("人物替换：首次挂载保留当前项目已确认首帧", () => {
    const value = replacementStudio();
    value.state.draft.firstFrameId = "frame-1";
    value.state.draft.firstFrameSelectionVersionId = "ffv-saved";
    useStudio.mockReturnValue(value);

    render(<ReplacementPage />);

    expect(value.patchDraft).not.toHaveBeenCalledWith(
      expect.objectContaining({ firstFrameId: undefined }),
    );
  });

  it("人物替换：切换项目时清理上一项目的首帧确认", () => {
    const value = replacementStudio();
    useStudio.mockReturnValue(value);
    const view = render(<ReplacementPage />);
    vi.mocked(value.patchDraft).mockClear();
    value.data.projects.push({
      ...value.data.projects[0],
      id: "project-2",
      name: "替换测试项目 2",
    });
    value.state = {
      ...value.state,
      draft: { ...value.state.draft, projectId: "project-2" },
    };

    view.rerender(<ReplacementPage />);

    expect(value.patchDraft).toHaveBeenCalledWith(
      expect.objectContaining({
        firstFrameId: undefined,
        firstFrameSelectionVersionId: undefined,
        frameConfirmed: false,
      }),
    );
  });

  it("人物替换：审核模式在工作台内展示完整三段示例", () => {
    const value = replacementStudio();
    value.review = true;
    useStudio.mockReturnValue(value);

    const { container } = render(<ReplacementPage />);

    expect(screen.getByText("源画面")).toBeInTheDocument();
    expect(screen.getByText("场景形象")).toBeInTheDocument();
    const sceneSelect = screen.getByLabelText("人物场景形象");
    expect(sceneSelect).toBeDisabled();
    expect(
      within(sceneSelect).getByRole("option", { name: /张工·.*庭院讲解/ }),
    ).toBeInTheDocument();
    expect(screen.getByText("置换首帧")).toBeInTheDocument();
    expect(screen.getAllByText(/审核示例/).length).toBeGreaterThan(0);
    expect(
      container.querySelectorAll(".creation-review-candidates figure"),
    ).toHaveLength(3);
    // 三段示例与最终预览都改由媒体行承载，不再使用旧的 stage/final 网格。
    expect(container.querySelector(".creation-replica-video")).not.toBeNull();
    expect(container.querySelector(".creation-final-preview")).not.toBeNull();
    const analysisPanel = container.querySelector(".creation-replica-analyze");
    expect(analysisPanel).not.toBeNull();
    // 拆解控制只保留标题与操作，镜头细节全部落在同一张可编辑分镜表里。
    const shotList = container.querySelector(".creation-shot-list");
    expect(shotList).not.toBeNull();
    expect(
      within(shotList as HTMLElement).getByDisplayValue("推进"),
    ).toBeInTheDocument();
    expect(
      within(shotList as HTMLElement).getByDisplayValue("中景"),
    ).toBeInTheDocument();
    expect(
      within(shotList as HTMLElement).getAllByDisplayValue("切镜"),
    ).toHaveLength(3);
    expect(
      container.querySelector(
        ".creation-shot-list .creation-shot-summary-list",
      ),
    ).toBeNull();
    // ③ 折叠：完整分镜表默认收起，展开入口文案随之调整。
    expect(
      screen.getByText("展开编辑完整分镜").closest("details"),
    ).not.toHaveAttribute("open");
    expect(
      screen.getByRole("button", { name: "存入我的提示词" }),
    ).toBeDisabled();
    expect(replicaApi.selectCharacterReferences).not.toHaveBeenCalled();
    expect(replicaApi.getLatestGenerationPrompt).not.toHaveBeenCalled();
    expect(value.patchDraft).not.toHaveBeenCalledWith(
      expect.objectContaining({ firstFrameId: undefined }),
    );
  });

  it("人物替换：无需预生成提示词，确认首帧后进入最终合成", async () => {
    const value = replacementStudio();
    replicaApi.selectCharacterReferences.mockResolvedValue({
      id: "crs-1",
      payload: {},
    });
    value.state.draft.prompt = "";
    useStudio.mockReturnValue(value);
    render(<ReplacementPage />);

    fireEvent.click(screen.getByRole("button", { name: "stub-选择人物" }));
    fireEvent.click(screen.getByRole("button", { name: "stub-确认源画面" }));
    await waitFor(() =>
      expect(replicaApi.selectCharacterReferences).toHaveBeenCalledWith(
        "project-1",
        {
          character_version_id: "cv-1",
          source_frame_selection_version_id: "sfv-1",
        },
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "stub-确认置换首帧" }));

    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenCalledWith({
        firstFrameId: "ff-asset-1",
        firstFrameSelectionVersionId: "ffv-1",
        frameConfirmed: true,
      }),
    );
    expect(
      screen.getByRole("heading", { name: "3 文案与生成" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /下一步/ })).toBeNull();
    expect(value.navigate).not.toHaveBeenCalled();
  });

  it("人物替换：首帧提交遇源画面过期后让源画面面板重读", async () => {
    const value = replacementStudio();
    replicaApi.selectCharacterReferences.mockResolvedValue({
      id: "crs-1",
      payload: {},
    });
    useStudio.mockReturnValue(value);
    render(<ReplacementPage />);

    fireEvent.click(screen.getByRole("button", { name: "stub-选择人物" }));
    fireEvent.click(screen.getByRole("button", { name: "stub-确认源画面" }));
    await waitFor(() =>
      expect(replicaApi.selectCharacterReferences).toHaveBeenCalled(),
    );
    const sourcePanel = screen.getByRole("button", {
      name: "stub-确认源画面",
    });
    expect(sourcePanel).toHaveAttribute("data-refresh-token", "0");
    fireEvent.click(
      screen.getByRole("button", { name: "stub-触发源画面刷新" }),
    );
    await waitFor(() =>
      expect(sourcePanel).toHaveAttribute("data-refresh-token", "1"),
    );
  });

  it("人物替换：同资产新确认版本会更新，撤销后清空交接", async () => {
    const value = replacementStudio();
    replicaApi.selectCharacterReferences.mockResolvedValue({
      id: "crs-1",
      payload: {},
    });
    useStudio.mockReturnValue(value);
    render(<ReplacementPage />);

    fireEvent.click(screen.getByRole("button", { name: "stub-选择人物" }));
    fireEvent.click(screen.getByRole("button", { name: "stub-确认源画面" }));
    await waitFor(() =>
      expect(replicaApi.selectCharacterReferences).toHaveBeenCalled(),
    );
    fireEvent.click(screen.getByRole("button", { name: "stub-确认置换首帧" }));
    fireEvent.click(
      screen.getByRole("button", { name: "stub-更新置换首帧版本" }),
    );

    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenCalledWith({
        firstFrameId: "ff-asset-1",
        firstFrameSelectionVersionId: "ffv-2",
        frameConfirmed: true,
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "stub-撤销置换首帧" }));
    expect(value.patchDraft).toHaveBeenLastCalledWith({
      firstFrameId: undefined,
      firstFrameSelectionVersionId: undefined,
      frameConfirmed: false,
    });
  });

  it("切换源画面时一次写入新取帧并撤销旧首帧，保留用户输入", () => {
    const value = replacementStudio();
    const draft = {
      ...value.state.draft,
      firstFrameId: "old-frame",
      firstFrameSelectionVersionId: "old-selection",
      frameConfirmed: true,
      promptEdited: true,
    };
    value.state.draft = draft;
    useStudio.mockReturnValue(value);
    render(<ReplacementPage />);
    vi.mocked(value.patchDraft).mockClear();
    let latest = value.state.draft;
    vi.mocked(value.patchDraft).mockImplementation((patch) => {
      latest = patchStudioDraft(latest, patch);
    });
    fireEvent.click(screen.getByRole("button", { name: "stub-确认源画面" }));
    expect(value.patchDraft).toHaveBeenCalledTimes(1);
    expect(latest).toMatchObject({
      sourceFrameSelectionVersionId: "sfv-1",
      sourceFrameTimestampSeconds: 0.1,
      firstFrameId: undefined,
      firstFrameSelectionVersionId: undefined,
      frameConfirmed: false,
      quoteRevision: draft.quoteRevision + 1,
      prompt: draft.prompt,
      promptEdited: true,
      script: draft.script,
    });
  });

  it("人物参考匹配失败后重试会发起第二次请求并呈现成功结果", async () => {
    const value = replacementStudio();
    replicaApi.selectCharacterReferences
      .mockRejectedValueOnce(new Error("匹配服务暂时不可用"))
      .mockResolvedValueOnce({ id: "crs-retry", payload: {} });
    useStudio.mockReturnValue(value);
    render(<ReplacementPage />);

    fireEvent.click(screen.getByRole("button", { name: "stub-选择人物" }));
    fireEvent.click(screen.getByRole("button", { name: "stub-确认源画面" }));
    expect(await screen.findByText("匹配服务暂时不可用")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "重试匹配人物参考" }));

    expect(
      await screen.findByText("stub-参考匹配-crs-retry"),
    ).toBeInTheDocument();
    expect(replicaApi.selectCharacterReferences).toHaveBeenCalledTimes(2);
    expect(screen.queryByText("匹配服务暂时不可用")).toBeNull();
  });

  it("人物参考匹配防重复重试并忽略切换源帧前的迟到结果", async () => {
    let resolveRetry:
      | ((value: { id: string; payload: object }) => void)
      | undefined;
    replicaApi.selectCharacterReferences
      .mockRejectedValueOnce(new Error("首次匹配失败"))
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveRetry = resolve;
          }),
      )
      .mockResolvedValueOnce({ id: "crs-new-source", payload: {} });
    const value = replacementStudio();
    useStudio.mockReturnValue(value);
    render(<ReplacementPage />);

    fireEvent.click(screen.getByRole("button", { name: "stub-选择人物" }));
    fireEvent.click(screen.getByRole("button", { name: "stub-确认源画面" }));
    const retry = await screen.findByRole("button", {
      name: "重试匹配人物参考",
    });
    fireEvent.click(retry);
    fireEvent.click(retry);
    await waitFor(() =>
      expect(replicaApi.selectCharacterReferences).toHaveBeenCalledTimes(2),
    );

    fireEvent.click(screen.getByRole("button", { name: "stub-切换源画面" }));
    expect(
      await screen.findByText("stub-参考匹配-crs-new-source"),
    ).toBeInTheDocument();
    resolveRetry?.({ id: "crs-old-source", payload: {} });
    await Promise.resolve();

    expect(screen.queryByText("stub-参考匹配-crs-old-source")).toBeNull();
    expect(replicaApi.selectCharacterReferences).toHaveBeenLastCalledWith(
      "project-1",
      {
        character_version_id: "cv-1",
        source_frame_selection_version_id: "sfv-2",
      },
    );
  });

  it("同项目 ID 的数据对象刷新不会取消正在进行的匹配", async () => {
    let resolveMatch:
      | ((value: { id: string; payload: object }) => void)
      | undefined;
    replicaApi.selectCharacterReferences.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveMatch = resolve;
        }),
    );
    const initial = replacementStudio();
    let current = initial;
    useStudio.mockImplementation(() => current);
    const view = render(<ReplacementPage />);

    fireEvent.click(screen.getByRole("button", { name: "stub-选择人物" }));
    fireEvent.click(screen.getByRole("button", { name: "stub-确认源画面" }));
    await waitFor(() =>
      expect(replicaApi.selectCharacterReferences).toHaveBeenCalledTimes(1),
    );
    current = {
      ...current,
      data: {
        ...current.data,
        projects: current.data.projects.map((project) => ({ ...project })),
      },
    };
    view.rerender(<ReplacementPage />);
    resolveMatch?.({ id: "crs-same-project", payload: {} });

    expect(
      await screen.findByText("stub-参考匹配-crs-same-project"),
    ).toBeInTheDocument();
    expect(replicaApi.selectCharacterReferences).toHaveBeenCalledTimes(1);
  });

  it("源帧 A 切到 B 再返回 A 时会重新匹配并隔离前两次迟到响应", async () => {
    const resolvers: Array<(value: { id: string; payload: object }) => void> =
      [];
    replicaApi.selectCharacterReferences.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolvers.push(resolve);
        }),
    );
    const value = replacementStudio();
    useStudio.mockReturnValue(value);
    render(<ReplacementPage />);

    fireEvent.click(screen.getByRole("button", { name: "stub-选择人物" }));
    fireEvent.click(screen.getByRole("button", { name: "stub-确认源画面" }));
    await waitFor(() => expect(resolvers).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "stub-切换源画面" }));
    await waitFor(() => expect(resolvers).toHaveLength(2));
    fireEvent.click(screen.getByRole("button", { name: "stub-确认源画面" }));
    await waitFor(() => expect(resolvers).toHaveLength(3));

    resolvers[2]?.({ id: "crs-a-current", payload: {} });
    expect(
      await screen.findByText("stub-参考匹配-crs-a-current"),
    ).toBeInTheDocument();
    resolvers[0]?.({ id: "crs-a-old", payload: {} });
    resolvers[1]?.({ id: "crs-b-old", payload: {} });
    await Promise.resolve();

    expect(screen.queryByText("stub-参考匹配-crs-a-old")).toBeNull();
    expect(screen.queryByText("stub-参考匹配-crs-b-old")).toBeNull();
    expect(replicaApi.selectCharacterReferences).toHaveBeenCalledTimes(3);
  });

  it("源帧 A 匹配已失败后切到 B 再返回 A 会发起新请求", async () => {
    replicaApi.selectCharacterReferences
      .mockRejectedValueOnce(new Error("A 匹配失败"))
      .mockResolvedValueOnce({ id: "crs-b", payload: {} })
      .mockResolvedValueOnce({ id: "crs-a-retry", payload: {} });
    const value = replacementStudio();
    useStudio.mockReturnValue(value);
    render(<ReplacementPage />);

    fireEvent.click(screen.getByRole("button", { name: "stub-选择人物" }));
    fireEvent.click(screen.getByRole("button", { name: "stub-确认源画面" }));
    expect(await screen.findByText("A 匹配失败")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "stub-切换源画面" }));
    expect(await screen.findByText("stub-参考匹配-crs-b")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "stub-确认源画面" }));

    expect(
      await screen.findByText("stub-参考匹配-crs-a-retry"),
    ).toBeInTheDocument();
    expect(replicaApi.selectCharacterReferences).toHaveBeenCalledTimes(3);
  });

  it("同一源帧版本重复回调不重复匹配也不清除已确认首帧", async () => {
    let resolveMatch:
      | ((value: { id: string; payload: object }) => void)
      | undefined;
    replicaApi.selectCharacterReferences.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveMatch = resolve;
        }),
    );
    const value = replacementStudio();
    useStudio.mockReturnValue(value);
    render(<ReplacementPage />);

    fireEvent.click(screen.getByRole("button", { name: "stub-选择人物" }));
    fireEvent.click(screen.getByRole("button", { name: "stub-确认源画面" }));
    await waitFor(() =>
      expect(replicaApi.selectCharacterReferences).toHaveBeenCalledTimes(1),
    );
    fireEvent.click(screen.getByRole("button", { name: "stub-确认置换首帧" }));
    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenLastCalledWith({
        firstFrameId: "ff-asset-1",
        firstFrameSelectionVersionId: "ffv-1",
        frameConfirmed: true,
      }),
    );

    fireEvent.click(screen.getByRole("button", { name: "stub-确认源画面" }));
    expect(replicaApi.selectCharacterReferences).toHaveBeenCalledTimes(1);
    expect(value.patchDraft).toHaveBeenLastCalledWith({
      firstFrameId: "ff-asset-1",
      firstFrameSelectionVersionId: "ffv-1",
      frameConfirmed: true,
    });

    resolveMatch?.({ id: "crs-same-source", payload: {} });
    expect(
      await screen.findByText("stub-参考匹配-crs-same-source"),
    ).toBeInTheDocument();
  });

  it("视频页按确认首帧 ID 恢复签名预览并交给生成请求", async () => {
    const value = studio({ review: false });
    value.videoCapabilitiesStatus = "ready";
    value.videoCapabilities = {
      extended_modes_enabled: false,
      t2v_enabled: false,
      i2v_enabled: true,
      r2v_enabled: false,
      last_frame_enabled: false,
      max_reference_images: 8,
      max_reference_videos: 3,
      max_reference_audios: 3,
      max_quantity: 4,
    };
    value.state = {
      ...value.state,
      page: "video",
      draft: {
        ...value.state.draft,
        firstFrameId: "ff-asset-new",
        firstFrameSelectionVersionId: "ffv-new",
        frameConfirmed: true,
      },
    };
    value.data = {
      ...value.data,
      assets: value.data.assets.filter((asset) => asset.id !== "frame-1"),
    };
    value.updateData = vi.fn((update) => {
      value.data = update(value.data);
    });
    useStudio.mockReturnValue(value);

    render(<VideoPage />);

    expect(screen.getByRole("button", { name: "生成视频" })).toBeDisabled();
    expect(
      await screen.findByRole("img", { name: "首帧预览" }),
    ).toHaveAttribute("src", "https://signed.example/ff-asset-new.png");
    expect(replicaApi.getAssetDownloadUrl).toHaveBeenCalledWith("ff-asset-new");
    expect(value.data.assets[0]).toMatchObject({
      id: "ff-asset-new",
      assetId: "ff-asset-new",
      kind: "image",
      source: "人物置换",
    });

    const generate = screen.getByRole("button", { name: "生成视频" });
    expect(generate).toBeEnabled();
    fireEvent.click(generate);
    expect(value.requestGeneration).toHaveBeenCalledWith("视频生成");
    expect(value.state.draft.firstFrameId).toBe("ff-asset-new");
  });

  it("首帧 ID 切换后忽略旧签名请求的迟到响应", async () => {
    let resolveOld: ((value: { url: string }) => void) | undefined;
    let resolveNew: ((value: { url: string }) => void) | undefined;
    replicaApi.getAssetDownloadUrl.mockImplementation(
      (assetId: string) =>
        new Promise((resolve) => {
          if (assetId === "ff-old") resolveOld = resolve;
          if (assetId === "ff-new") resolveNew = resolve;
        }),
    );
    const initial = studio({ review: false });
    initial.state = {
      ...initial.state,
      page: "video",
      draft: { ...initial.state.draft, firstFrameId: "ff-old" },
    };
    initial.data = {
      ...initial.data,
      assets: initial.data.assets.filter((asset) => asset.id !== "frame-1"),
    };
    let current = initial;
    current.updateData = vi.fn((update) => {
      current.data = update(current.data);
    });
    useStudio.mockImplementation(() => current);
    const view = render(<VideoPage />);

    current = {
      ...current,
      state: {
        ...current.state,
        draft: { ...current.state.draft, firstFrameId: "ff-new" },
      },
    };
    view.rerender(<VideoPage />);
    resolveNew?.({ url: "https://signed.example/new.png" });
    expect(
      await screen.findByRole("img", { name: "首帧预览" }),
    ).toHaveAttribute("src", "https://signed.example/new.png");

    resolveOld?.({ url: "https://signed.example/old.png" });
    await Promise.resolve();
    expect(screen.getByRole("img", { name: "首帧预览" })).toHaveAttribute(
      "src",
      "https://signed.example/new.png",
    );
    expect(current.data.assets.some((asset) => asset.id === "ff-old")).toBe(
      false,
    );
  });

  it("首帧签名读取失败后可重试并恢复预览", async () => {
    replicaApi.getAssetDownloadUrl
      .mockRejectedValueOnce(new Error("签名服务暂时不可用"))
      .mockResolvedValueOnce({ url: "https://signed.example/retried.png" });
    const value = studio({ review: false });
    value.state = {
      ...value.state,
      page: "video",
      draft: { ...value.state.draft, firstFrameId: "ff-retry" },
    };
    value.data = {
      ...value.data,
      assets: value.data.assets.filter((asset) => asset.id !== "frame-1"),
    };
    value.data.assets.push({
      id: "ff-retry",
      assetId: "ff-retry",
      name: "待恢复的已确认首帧",
      kind: "image",
      group: "置换首帧",
      source: "人物置换",
      saved: true,
    });
    useStudio.mockImplementation(function useVideoWorkspace() {
      const [data, setData] = useState(value.data);
      const updateData: StudioContextValue["updateData"] = (update) =>
        setData((current) => ({ ...current, ...update(current) }));
      return { ...value, data, updateData };
    });

    render(<VideoPage />);

    expect(await screen.findByText("首帧预览加载失败")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "重试加载首帧" }));
    expect(
      await screen.findByRole("img", { name: "首帧预览" }),
    ).toHaveAttribute("src", "https://signed.example/retried.png");
    expect(replicaApi.getAssetDownloadUrl).toHaveBeenCalledTimes(2);
  });

  it("参考模式未开放时可主动刷新而不提交付费任务", () => {
    const value = studio();
    const retry = vi.fn();
    value.state = { ...value.state, page: "reference" };
    useStudio.mockReturnValue({
      ...value,
      review: false,
      videoCapabilitiesStatus: "ready",
      videoCapabilities: {
        extended_modes_enabled: false,
        t2v_enabled: false,
        i2v_enabled: true,
        r2v_enabled: false,
        last_frame_enabled: false,
        max_reference_images: 8,
        max_reference_videos: 3,
        max_reference_audios: 3,
        max_quantity: 4,
      },
      retryVideoCapabilities: retry,
    });
    render(<VideoPage />);
    fireEvent.click(screen.getByRole("button", { name: "刷新开放状态" }));
    expect(retry).toHaveBeenCalledOnce();
    expect(screen.getByRole("button", { name: "生成视频" })).toBeDisabled();
  });

  it.each(["loading", "error", "closed", "closed-image", "open-image"])(
    "文图生视频按能力状态决定能否提交：%s",
    (state) => {
      const value = studio({ review: false });
      value.state = {
        ...value.state,
        page: "video",
        draft: {
          ...value.state.draft,
          firstFrameId: state.endsWith("image") ? "frame-1" : undefined,
        },
      };
      value.data.assets = value.data.assets.map((asset) =>
        asset.id === "frame-1"
          ? { ...asset, url: "https://assets.example/frame.png" }
          : asset,
      );
      value.videoCapabilitiesStatus =
        state === "loading" || state === "error" ? state : "ready";
      value.videoCapabilities =
        state === "loading"
          ? undefined
          : {
              extended_modes_enabled: false,
              t2v_enabled: false,
              i2v_enabled: state !== "closed-image",
              r2v_enabled: false,
              last_frame_enabled: false,
              max_reference_images: 8,
              max_reference_videos: 3,
              max_reference_audios: 3,
              max_quantity: 4,
            };
      value.retryVideoCapabilities = vi.fn();
      useStudio.mockReturnValue(value);
      render(<VideoPage />);
      const submit = screen.getByRole("button", { name: "生成视频" });
      if (state === "open-image") {
        expect(submit).toBeEnabled();
      } else {
        expect(submit).toBeDisabled();
        if (state.startsWith("closed") || state === "error") {
          fireEvent.click(
            screen.getByRole("button", {
              name: state.startsWith("closed")
                ? "刷新开放状态"
                : "重试读取视频能力",
            }),
          );
          expect(value.retryVideoCapabilities).toHaveBeenCalledOnce();
        }
      }
    },
  );

  it.each(["completed", "cancelled"] as const)(
    "终态 %s 不继续显示等待提示",
    async (status) => {
      replicaApi.getGenerationBatch.mockResolvedValue({
        tasks: [
          {
            id: "task-1",
            status: "SUCCEEDED",
            direct_result_available: true,
            result_asset_id: null,
          },
        ],
      } as unknown as never);
      replicaApi.createGenerationTaskPreviewUrl.mockResolvedValue(
        "https://cdn.example/final.mp4",
      );
      replicaApi.downloadGenerationTaskResult.mockResolvedValue({
        status: "started",
      });
      const value = studio();
      value.state = {
        ...value.state,
        page: "video",
        draft: {
          ...value.state.draft,
          firstFrameId: undefined,
          videoBatchId: "done",
        },
      };
      value.data = {
        ...value.data,
        tasks: [
          {
            id: "done",
            backendKind: "generation_batch",
            backendId: "done",
            title: "庭院",
            type: "视频生成",
            status,
            submitted: "2026-09-15T03:45:09+00:00",
          },
        ],
      };
      useStudio.mockReturnValue(value);
      render(<VideoPage />);
      if (status === "completed") {
        // 成片就地消费：本页拿到预签名地址直接播，并能就地下载。
        expect(await screen.findByLabelText("成片预览")).toHaveAttribute(
          "src",
          "https://cdn.example/final.mp4",
        );
        expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
        fireEvent.click(screen.getByRole("button", { name: /下载成片/ }));
        await waitFor(() =>
          expect(replicaApi.downloadGenerationTaskResult).toHaveBeenCalledWith(
            "task-1",
            "task-1.mp4",
          ),
        );
      } else {
        expect(screen.getByText("任务已取消")).toBeInTheDocument();
        expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
        expect(
          screen.queryByRole("button", { name: /下载成片/ }),
        ).not.toBeInTheDocument();
      }
      expect(screen.queryByText(/已等待/)).not.toBeInTheDocument();
    },
  );

  it.each([
    { status: "running", remainingStatus: "RUNNING" },
    { status: "partial", remainingStatus: "FAILED" },
    { status: "uncertain", remainingStatus: "SUBMISSION_UNCERTAIN" },
  ] as const)(
    "批次一条成功且其余为 $remainingStatus 时保留播放器与批次说明",
    async ({ status, remainingStatus }) => {
      replicaApi.getGenerationBatch.mockResolvedValue({
        tasks: [
          {
            id: "successful-task",
            status: "SUCCEEDED",
            direct_result_available: true,
            result_asset_id: null,
          },
          ...Array.from({ length: 3 }, (_, index) => ({
            id: `remaining-task-${index}`,
            status: remainingStatus,
            direct_result_available: false,
            result_asset_id: null,
          })),
        ],
      } as unknown as never);
      replicaApi.createGenerationTaskPreviewUrl.mockResolvedValue(
        "https://cdn.example/first-result.mp4",
      );
      const value = studio();
      value.state = {
        ...value.state,
        page: "video",
        draft: {
          ...value.state.draft,
          firstFrameId: undefined,
          videoBatchId: "mixed-batch",
          count: 4,
        },
      };
      value.data = {
        ...value.data,
        tasks: [
          {
            id: "mixed-batch",
            backendKind: "generation_batch",
            backendId: "mixed-batch",
            title: "庭院四条批次",
            type: "视频生成",
            status,
            deliverableCount: 1,
            progress: 25,
            submitted: new Date(Date.now() - 70_000).toISOString(),
            credits:
              status === "partial" ? { charged: 8, refunded: 24 } : undefined,
          },
        ],
      };
      useStudio.mockReturnValue(value);
      render(<VideoPage />);

      expect(await screen.findByLabelText("成片预览")).toHaveAttribute(
        "src",
        "https://cdn.example/first-result.mp4",
      );
      expect(screen.getByRole("button", { name: /下载成片/ })).toBeEnabled();
      if (status === "running") {
        expect(
          screen.getByRole("progressbar", { name: "生成进度" }),
        ).toHaveAttribute("value", "25");
        expect(screen.getByText(/已等待/)).toBeInTheDocument();
      } else if (status === "partial") {
        expect(screen.getByText(/其余未生成成功/)).toBeInTheDocument();
        expect(screen.getByText(/已自动退回 24 积分/)).toHaveTextContent(
          "实扣 8 积分",
        );
      } else {
        expect(screen.getByText(/其余任务状态待确认/)).toBeInTheDocument();
        expect(
          screen.getByText(/确认未成功后，暂扣的积分会自动退回/),
        ).toBeInTheDocument();
      }
    },
  );

  it.each([
    [
      "failed",
      { charged: 0, refunded: 8 },
      "已自动退回 8 积分，可用积分已恢复。",
    ],
    ["failed", undefined, "暂扣的积分会在失败处理完成后自动退回"],
    ["cancelled", { charged: 0, refunded: 16 }, "暂扣的 16 积分已退回"],
  ] as const)(
    "%s 任务卡片直接交代积分去向（%j）",
    (status, credits, expected) => {
      const value = studio();
      value.state = {
        ...value.state,
        page: "video",
        draft: {
          ...value.state.draft,
          firstFrameId: undefined,
          videoBatchId: "done",
        },
      };
      value.data = {
        ...value.data,
        tasks: [
          {
            id: "done",
            backendKind: "generation_batch",
            backendId: "done",
            title: "庭院",
            type: "视频生成",
            status,
            submitted: "2026-09-15T03:45:09+00:00",
            credits,
          },
        ],
      };
      useStudio.mockReturnValue(value);
      render(<VideoPage />);
      expect(screen.getByText(new RegExp(expected))).toBeInTheDocument();
      // 旧文案与用户刚看到的余额矛盾（提交时已经暂扣过），不能再出现。
      expect(screen.queryByText(/不会扣费/)).not.toBeInTheDocument();
    },
  );

  it.each([
    "2026-09-15T03:45:09+00:00",
    "2026-09-15T03:45:09Z",
    "2026-09-15 03:45:09",
    "2026-09-15 03:45:09.123456+00",
    "2026-09-15 11:45:09+08",
  ])("生成等待时长正确读取时区时间 %s", (submitted) => {
    const clock = vi
      .spyOn(Date, "now")
      .mockReturnValue(Date.parse("2026-09-15T03:46:19Z"));
    const value = studio();
    value.state = {
      ...value.state,
      page: "video",
      draft: {
        ...value.state.draft,
        firstFrameId: undefined,
        videoBatchId: "running",
      },
    };
    value.data = {
      ...value.data,
      tasks: [
        {
          id: "running",
          title: "庭院",
          type: "视频生成",
          status: "running",
          submitted,
        },
      ],
    };
    useStudio.mockReturnValue(value);
    render(<VideoPage />);
    expect(screen.getByText("已等待 1 分 10 秒")).toBeInTheDocument();
    clock.mockRestore();
  });

  it("历史视频任务不遮挡新首帧加载失败与重试", async () => {
    replicaApi.getAssetDownloadUrl.mockRejectedValue(
      new Error("签名服务暂时不可用"),
    );
    const value = studio({ review: false });
    value.state = {
      ...value.state,
      page: "video",
      draft: {
        ...value.state.draft,
        firstFrameId: "ff-after-task",
        videoBatchId: "old-video-task",
      },
    };
    value.data = {
      ...value.data,
      assets: value.data.assets.filter((asset) => asset.id !== "frame-1"),
      tasks: [
        {
          id: "old-video-task",
          title: "上一次视频生成",
          type: "视频生成",
          status: "completed",
          submitted: "今天 10:00",
        },
      ],
    };
    useStudio.mockReturnValue(value);

    render(<VideoPage />);

    expect(await screen.findByText("首帧预览加载失败")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "重试加载首帧" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "生成视频" })).toBeDisabled();
  });

  it("视频生成在文图和多参考两种模式之间切换", () => {
    const value = studio({
      state: { ...studio().state, page: "video" },
    });
    useStudio.mockReturnValue(value);
    render(<VideoPage />);
    fireEvent.click(screen.getByRole("tab", { name: "参考生视频" }));
    expect(value.navigate).toHaveBeenCalledWith("reference");
  });

  it("首尾帧空卡片从卡片内选择素材库或本地上传", () => {
    const value = studio();
    value.state = {
      ...value.state,
      page: "video",
      draft: {
        ...value.state.draft,
        firstFrameId: undefined,
        tailFrameId: undefined,
      },
    };
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    expect(
      screen.getByRole("button", { name: "添加首帧" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "添加尾帧" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "本机上传" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "添加首帧" }));
    const dialog = screen.getByRole("dialog", { name: "选择首帧来源" });
    expect(
      within(dialog).getByRole("button", { name: "从素材库选择" }),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByRole("button", { name: "本机上传" }),
    ).toBeInTheDocument();
    fireEvent.click(
      within(dialog).getByRole("button", { name: "从素材库选择" }),
    );
    expect(value.openPicker).toHaveBeenCalledWith("first-frame");
    expect(screen.queryByRole("dialog", { name: "选择首帧来源" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "添加尾帧" }));
    fireEvent.click(
      within(screen.getByRole("dialog", { name: "选择尾帧来源" })).getByRole(
        "button",
        { name: "从素材库选择" },
      ),
    );
    expect(value.openPicker).toHaveBeenCalledWith("tail-frame");
  });

  it("已选首帧在原卡片预览并可点击更换", () => {
    const value = studio();
    value.state = { ...value.state, page: "video" };
    value.data.assets = value.data.assets.map((asset) =>
      asset.id === "frame-1"
        ? { ...asset, url: "https://assets.example/frame.png" }
        : asset,
    );
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    const card = screen.getByRole("button", { name: "更换首帧" });
    expect(within(card).getByRole("img", { name: "首帧" })).toHaveAttribute(
      "src",
      "https://assets.example/frame.png",
    );
    fireEvent.click(card);
    expect(
      screen.getByRole("dialog", { name: "选择首帧来源" }),
    ).toBeInTheDocument();
  });

  it("首帧来源弹层复用本地上传链路并在完成后关闭", async () => {
    const value = studio({ review: false });
    value.state = {
      ...value.state,
      page: "video",
      draft: { ...value.state.draft, firstFrameId: undefined },
    };
    replicaLive.uploadStudioMaterial.mockResolvedValue({
      id: "local-first",
      name: "first.jpg",
      kind: "image",
      url: "https://assets.example/local-first.jpg",
      group: "首帧素材",
      source: "本机上传",
      saved: true,
    });
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    fireEvent.click(screen.getByRole("button", { name: "添加首帧" }));
    fireEvent.change(screen.getByLabelText("上传首帧"), {
      target: {
        files: [new File(["image"], "first.jpg", { type: "image/jpeg" })],
      },
    });

    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenCalledWith({
        firstFrameId: "local-first",
      }),
    );
    expect(value.updateData).toHaveBeenCalledOnce();
    expect(screen.queryByRole("dialog", { name: "选择首帧来源" })).toBeNull();
  });

  it.each(["video", "reference"] as const)(
    "%s 新建草稿显示 15 秒，底栏隐藏提交说明",
    (page) => {
      useStudio.mockReturnValue(studio({ state: createState(page) }));
      render(<VideoPage />);

      expect(screen.getByRole("combobox", { name: "时长" })).toHaveValue("15");
      expect(
        screen.queryByText("提交前确认费用；生成结果进入任务中心。"),
      ).not.toBeInTheDocument();
    },
  );

  it("首帧与有素材的参考预览不随输出比例变化", () => {
    const value = studio({ state: { ...studio().state, page: "video" } });
    useStudio.mockReturnValue(value);
    const view = render(<VideoPage />);
    for (const page of ["video", "reference"] as const) {
      for (const ratio of ["9:16", "16:9", "1:1", "21:9", "4:3", "3:4"]) {
        value.state = {
          ...value.state,
          page,
          draft: { ...value.state.draft, ratio },
        };
        view.rerender(<VideoPage />);
        for (const preview of view.container.querySelectorAll(
          ".creation-video-grid .video-preview",
        )) {
          expect(preview).toHaveStyle({ aspectRatio: "0.5625" });
        }
        expect(
          view.container.querySelector(".creation-preview-media"),
        ).not.toBeNull();
      }
    }
  });

  it("参考预览在选中素材后用实际画面替换空态", () => {
    const value = studio({ state: createState("reference") });
    useStudio.mockReturnValue(value);
    const view = render(<VideoPage />);

    const empty = screen.getByText("还没有参考素材");
    expect(
      empty.closest(".creation-reference-preview-empty"),
    ).toHaveTextContent("上传本机文件或从素材库选择后，这里会实时预览画面");

    const imageUrl = "https://assets.example/reference.jpg";
    value.data.assets = value.data.assets.map((asset) =>
      asset.id === "reference-1" ? { ...asset, url: imageUrl } : asset,
    );
    value.state.draft.referenceIds = ["reference-1"];
    view.rerender(<VideoPage />);
    expect(screen.getByAltText("参考画布")).toHaveAttribute("src", imageUrl);
    expect(empty).not.toBeInTheDocument();

    value.state = { ...value.state, page: "video" };
    view.rerender(<VideoPage />);
    expect(screen.getByText("当前为文生视频")).toBeInTheDocument();
    expect(
      view.container.querySelector(".creation-reference-preview-empty"),
    ).toBeNull();
  });

  it("文图与参考模式共用四个下拉参数并保留生成入口", () => {
    const value = studio({
      state: { ...studio().state, page: "video" },
    });
    useStudio.mockReturnValue(value);
    const view = render(<VideoPage />);

    let grid = view.container.querySelector(".creation-video-grid");
    expect(
      screen.getByRole("combobox", { name: "分辨率" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "时长" })).toHaveValue("8");
    expect(
      screen.getByRole("combobox", { name: "画面比例" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("combobox", { name: "生成数量" }),
    ).toBeInTheDocument();
    expect(grid?.querySelector(":scope > .creation-video-form")).not.toBeNull();
    const controls = grid?.querySelector(":scope > .creation-video-controls");
    expect(controls).not.toBeNull();
    expect(
      within(
        view.container.querySelector(
          ".creation-video-bottom-bar",
        ) as HTMLElement,
      ).getByRole("button", {
        name: "生成视频",
      }),
    ).toBeInTheDocument();
    expect(
      grid?.querySelector(":scope > .creation-video-preview"),
    ).not.toBeNull();

    value.state = { ...value.state, page: "reference" };
    view.rerender(<VideoPage />);
    grid = view.container.querySelector(".creation-video-grid");
    expect(
      screen.getByRole("combobox", { name: "分辨率" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "时长" })).toHaveValue("8");
    expect(
      screen.getByRole("combobox", { name: "画面比例" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("combobox", { name: "生成数量" }),
    ).toBeInTheDocument();
    expect(
      grid?.querySelector(":scope > .creation-video-controls"),
    ).not.toBeNull();
  });

  // 供应商 ratio 契约（2026-09-19 真实付费核对）：图生比例由首帧决定，
  // 文生不支持自动。
  it.each(["video", "reference"] as const)(
    "%s 长档开放时可选 30 秒，隐藏计费说明，切换 2K 时上限回到 15 秒",
    (page) => {
      const value = studio({
        state: {
          ...studio().state,
          page,
          draft: { ...studio().state.draft, duration: 30 },
        },
        videoCapabilitiesStatus: "ready",
        videoCapabilities: {
          ...referenceCapabilities,
          max_output_duration_seconds: 30,
        },
      });
      useStudio.mockReturnValue(value);
      const view = render(<VideoPage />);

      const duration = screen.getByRole("combobox", {
        name: "时长",
      }) as HTMLSelectElement;
      const options = Array.from(duration.options, (option) =>
        Number(option.value),
      );
      expect(options[0]).toBe(4);
      expect(options.at(-1)).toBe(30);
      expect(duration).toHaveValue("30");
      expect(
        screen.queryByText(/长视频档|按输出秒数和生成数量计费/),
      ).not.toBeInTheDocument();
      expect(screen.queryByText(/2\s*倍/)).not.toBeInTheDocument();

      fireEvent.change(screen.getByRole("combobox", { name: "分辨率" }), {
        target: { value: "2K" },
      });
      // 模拟工作区应用分辨率变更，验证控件同时修正草稿时长。
      value.state.draft = { ...value.state.draft, resolution: "2K" };
      view.rerender(<VideoPage />);
      expect(value.patchDraft).toHaveBeenCalledWith({ duration: 15 });
      expect(Number(duration.options[duration.options.length - 1].value)).toBe(
        15,
      );
      expect(screen.queryByText(/长视频档/)).not.toBeInTheDocument();
    },
  );

  it("图生视频画面比例选择器禁用并提示由首帧决定", () => {
    const value = studio({
      state: { ...studio().state, page: "video" },
    });
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    const ratio = screen.getByRole("combobox", { name: "画面比例" });
    expect(ratio).toBeDisabled();
    expect(ratio).toHaveValue("自动");
    expect(
      screen.getByText("图生视频的画面比例随首帧图片走，无需选择。"),
    ).toBeInTheDocument();
  });

  it("文生视频隐藏自动选项，默认展示具体比例", () => {
    const base = studio();
    const value = studio({
      state: {
        ...base.state,
        page: "video",
        draft: { ...base.state.draft, firstFrameId: undefined },
      },
    });
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    const ratio = screen.getByRole("combobox", {
      name: "画面比例",
    }) as HTMLSelectElement;
    expect(ratio).not.toBeDisabled();
    const labels = Array.from(ratio.options).map((option) => option.value);
    expect(labels).not.toContain("自动");
    expect(labels).toContain("16:9");
    expect(ratio).toHaveValue("16:9");
  });

  it("文生视频草稿为自动时选择器回落展示 9:16", () => {
    const base = studio();
    const value = studio({
      state: {
        ...base.state,
        page: "video",
        draft: { ...base.state.draft, firstFrameId: undefined, ratio: "自动" },
      },
    });
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    expect(screen.getByRole("combobox", { name: "画面比例" })).toHaveValue(
      "9:16",
    );
  });

  it("图生视频底部确认栏展示自动而非草稿具体比例", () => {
    const base = studio();
    const value = studio({
      state: {
        ...base.state,
        page: "video",
        // 草稿默认 16:9，但图生实际提交 adaptive，扣费确认处必须诚实。
        draft: { ...base.state.draft, ratio: "16:9" },
      },
    });
    useStudio.mockReturnValue(value);
    const view = render(<VideoPage />);

    const bar = view.container.querySelector(
      ".creation-video-bottom-bar",
    ) as HTMLElement;
    expect(bar).not.toBeNull();
    expect(bar.textContent).toContain("图生视频");
    expect(bar.textContent).toContain("自动");
    expect(bar.textContent).not.toContain("16:9");
  });

  it("参考生视频比例选择器可用且保留自动选项", () => {
    const value = studio({
      state: { ...studio().state, page: "reference" },
    });
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    const ratio = screen.getByRole("combobox", {
      name: "画面比例",
    }) as HTMLSelectElement;
    expect(ratio).not.toBeDisabled();
    const labels = Array.from(ratio.options).map((option) => option.value);
    expect(labels).toContain("自动");
    expect(ratio).toHaveValue("16:9");
  });

  it("上传区域拒绝多文件与禁用态，单文件拖入复用上传链路", async () => {
    const value = studio({
      review: false,
      state: { ...studio().state, page: "reference" },
    });
    useStudio.mockReturnValue(value);
    const view = render(<VideoPage />);
    const file = new File(["image"], "reference.jpg", { type: "image/jpeg" });
    fireEvent.drop(screen.getByRole("button", { name: "上传文件" }), {
      dataTransfer: { files: [file] },
    });
    expect(replicaLive.uploadStudioMaterial).not.toHaveBeenCalled();
    value.videoCapabilities = {
      extended_modes_enabled: true,
      t2v_enabled: true,
      i2v_enabled: true,
      r2v_enabled: true,
      last_frame_enabled: true,
      max_reference_images: 8,
      max_reference_videos: 3,
      max_reference_audios: 3,
      max_quantity: 4,
    };
    view.rerender(<VideoPage />);
    fireEvent.drop(screen.getByRole("button", { name: "上传文件" }), {
      dataTransfer: { files: [file, file] },
    });
    expect(replicaLive.uploadStudioMaterial).not.toHaveBeenCalled();
    expect(value.notify).toHaveBeenCalledWith(
      "请每次添加一个文件，便于核对参考素材编号。",
    );
    replicaLive.uploadStudioMaterial.mockResolvedValue({
      id: "dropped",
      name: "reference.jpg",
      kind: "image",
      group: "参考素材",
      source: "本机上传",
      saved: true,
    });
    fireEvent.drop(screen.getByRole("button", { name: "上传文件" }), {
      dataTransfer: { files: [file] },
    });
    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenCalledWith({
        referenceIds: ["reference-1", "dropped"],
      }),
    );
    expect(replicaLive.uploadStudioMaterial).toHaveBeenCalledTimes(1);
  });

  it("顶部切入 AI 视频不能绕过尚未完成的复刻交接", () => {
    const value = studio();
    value.state = {
      ...value.state,
      page: "video",
      draft: { ...value.state.draft, replicaPreparationPending: true },
    };
    useStudio.mockReturnValue(value);
    render(<VideoPage />);
    expect(screen.getByRole("button", { name: "生成视频" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "返回复刻准备" }));
    expect(value.navigate).toHaveBeenCalledWith("replica");
    expect(value.requestGeneration).not.toHaveBeenCalled();
  });

  it("参考素材接受图片/视频/音频并按类展示", () => {
    const value = studio();
    value.state = {
      ...value.state,
      page: "reference",
      draft: {
        ...value.state.draft,
        referenceIds: ["reference-1", "reference-video", "reference-audio"],
      },
    };
    value.data.assets.push(
      {
        id: "reference-video",
        name: "庭院运镜.mp4",
        kind: "video",
        group: "参考素材",
        source: "素材库",
        saved: true,
      },
      {
        id: "reference-audio",
        name: "环境声.wav",
        kind: "audio",
        group: "参考素材",
        source: "素材库",
        saved: true,
      },
    );
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    // 三类参考素材都按 kind 标签展示，不再被判为无效
    expect(screen.getByText("图片 · 素材库")).toBeInTheDocument();
    expect(screen.getByText("视频 · 素材库")).toBeInTheDocument();
    expect(screen.getByText("音频 · 素材库")).toBeInTheDocument();
    expect(screen.queryByText(/无效素材/)).toBeNull();
    expect(screen.queryByRole("button", { name: "整理参考素材" })).toBeNull();
  });

  it("工作台基准：已授权素材反复预览复用列表地址，关闭后仍保留选择", async () => {
    const value = studio({ review: false });
    value.state.page = "reference";
    const asset = value.data.assets.find((item) => item.id === "reference-1");
    if (!asset) throw new Error("缺少参考图");
    asset.url = "https://media.example/reference.jpg";
    useStudio.mockReturnValue(value);
    let renders = 0;
    render(
      <Profiler id="preview" onRender={() => renders++}>
        <VideoPage />
      </Profiler>,
    );
    const preview = screen.getByRole("button", { name: "预览 乡墅外观.jpg" });
    await measureStudio(
      "reference-preview",
      () => {
        fireEvent.click(preview);
        const dialog = screen.getByRole("dialog", {
          name: "预览 乡墅外观.jpg",
        });
        expect(within(dialog).getByRole("img")).toHaveAttribute(
          "src",
          asset.url,
        );
        fireEvent.click(within(dialog).getByRole("button", { name: "关闭" }));
        expect(screen.queryByRole("dialog")).toBeNull();
      },
      () => ({
        renders,
        signatures: replicaApi.getAssetDownloadUrl.mock.calls.length,
        writes: vi.mocked(value.patchDraft).mock.calls.length,
      }),
    );
    expect(value.state.draft.referenceIds).toEqual(["reference-1"]);
    expect(replicaApi.getAssetDownloadUrl).not.toHaveBeenCalled();
  });

  it("参考素材放在添加区下方，图片视频音频均可单击预览", async () => {
    const value = studio();
    value.state = {
      ...value.state,
      page: "reference",
      draft: {
        ...value.state.draft,
        referenceIds: ["reference-1", "reference-video", "reference-audio"],
      },
    };
    value.data.assets = value.data.assets.map((asset) =>
      asset.id === "reference-1"
        ? { ...asset, url: "https://media.example/reference.jpg" }
        : asset,
    );
    value.data.assets.push(
      {
        id: "reference-video",
        name: "庭院运镜.mp4",
        kind: "video",
        group: "参考素材",
        source: "素材库",
        saved: true,
      },
      {
        id: "reference-audio",
        name: "环境声.wav",
        kind: "audio",
        group: "参考素材",
        source: "素材库",
        saved: true,
      },
    );
    useStudio.mockReturnValue(value);
    const view = render(<VideoPage />);

    const upload = screen.getByRole("button", { name: "上传文件" });
    const firstPreview = screen.getByRole("button", {
      name: "预览 乡墅外观.jpg",
    });
    expect(
      upload.compareDocumentPosition(firstPreview) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();

    fireEvent.click(firstPreview);
    let dialog = screen.getByRole("dialog", { name: "预览 乡墅外观.jpg" });
    expect(
      within(dialog).getByRole("img", { name: "乡墅外观.jpg" }),
    ).toBeVisible();
    fireEvent.click(within(dialog).getByRole("button", { name: "关闭" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    await waitFor(() => expect(document.activeElement).toBe(firstPreview));

    const videoPreview = screen.getByRole("button", {
      name: "预览 庭院运镜.mp4",
    });
    fireEvent.click(videoPreview);
    dialog = screen.getByRole("dialog", { name: "预览 庭院运镜.mp4" });
    await waitFor(() =>
      expect(dialog.querySelector("video")).toHaveAttribute(
        "src",
        "https://signed.example/reference-video.png",
      ),
    );
    fireEvent(dialog, new Event("cancel", { cancelable: true }));
    expect(screen.queryByRole("dialog")).toBeNull();
    await waitFor(() => expect(document.activeElement).toBe(videoPreview));

    fireEvent.click(screen.getByRole("button", { name: "预览 环境声.wav" }));
    dialog = screen.getByRole("dialog", { name: "预览 环境声.wav" });
    await waitFor(() =>
      expect(within(dialog).getByLabelText("环境声.wav")).toHaveAttribute(
        "src",
        "https://signed.example/reference-audio.png",
      ),
    );
    expect(replicaApi.getAssetDownloadUrl).toHaveBeenCalledWith(
      "reference-video",
    );
    expect(replicaApi.getAssetDownloadUrl).toHaveBeenCalledWith(
      "reference-audio",
    );

    view.unmount();
  });

  it("参考素材缩略图：视频取服务端首帧，图片取签名地址，音频只出波形占位", async () => {
    const value = studio({
      videoCapabilities: referenceCapabilities,
    });
    value.state = {
      ...value.state,
      page: "reference",
      draft: {
        ...value.state.draft,
        referenceIds: ["reference-1", "reference-video", "reference-audio"],
      },
    };
    value.data.assets = value.data.assets.map((asset) =>
      asset.id === "reference-1" ? { ...asset, assetId: "asset-image" } : asset,
    );
    value.data.assets.push(
      {
        id: "reference-video",
        assetId: "asset-video",
        name: "庭院运镜.mp4",
        kind: "video",
        group: "参考素材",
        source: "素材库",
        saved: true,
      },
      {
        id: "reference-audio",
        assetId: "asset-audio",
        name: "环境声.wav",
        kind: "audio",
        group: "参考素材",
        source: "素材库",
        saved: true,
      },
    );
    replicaApi.getMaterialBatchPreviews.mockResolvedValue({
      previews: {
        "asset-image": { url: "https://signed.example/asset-image.jpg" },
        "asset-video": { url: "https://signed.example/asset-video.mp4" },
      },
      thumbnails: {
        "asset-video": "https://signed.example/asset-video.thumb.jpg",
      },
    });
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    const videoRow = screen.getByRole("button", { name: "预览 庭院运镜.mp4" });
    await waitFor(() =>
      expect(videoRow.querySelector("img")).toHaveAttribute(
        "src",
        "https://signed.example/asset-video.thumb.jpg",
      ),
    );
    fireEvent.click(videoRow);
    const referenceCanvas = screen.getByLabelText("参考画布");
    expect(referenceCanvas).toHaveAttribute(
      "src",
      "https://signed.example/asset-video.mp4",
    );
    expect(referenceCanvas).toHaveAttribute(
      "poster",
      "https://signed.example/asset-video.thumb.jpg",
    );
    const imageRow = screen.getByRole("button", { name: "预览 乡墅外观.jpg" });
    await waitFor(() =>
      expect(imageRow.querySelector("img")).toHaveAttribute(
        "src",
        "https://signed.example/asset-image.jpg",
      ),
    );
    // 音频不出图像，也不会为它发批量请求
    const audioRow = screen.getByRole("button", { name: "预览 环境声.wav" });
    expect(audioRow.querySelector("img")).toBeNull();
    expect(replicaApi.getMaterialBatchPreviews).toHaveBeenCalledWith(
      "customer-1",
      [
        { id: "asset-image", populate: false },
        { id: "asset-video", populate: false },
      ],
      {},
    );
  });

  it("参考素材缩略图解析失败给出占位与重试入口，重试后恢复", async () => {
    const value = studio({
      videoCapabilities: referenceCapabilities,
    });
    value.state = {
      ...value.state,
      page: "reference",
      draft: {
        ...value.state.draft,
        referenceIds: ["reference-video"],
      },
    };
    value.data.assets.push({
      id: "reference-video",
      assetId: "asset-video",
      name: "庭院运镜.mp4",
      kind: "video",
      group: "参考素材",
      source: "素材库",
      saved: true,
    });
    replicaApi.getMaterialBatchPreviews.mockResolvedValueOnce({
      previews: {},
      thumbnails: {},
    });
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    const videoRow = screen.getByRole("button", { name: "预览 庭院运镜.mp4" });
    await waitFor(() =>
      expect(
        within(videoRow).getByText("缩略图暂不可用，请重试。"),
      ).toBeInTheDocument(),
    );

    replicaApi.getMaterialBatchPreviews.mockResolvedValue({
      previews: {
        "asset-video": { url: "https://signed.example/asset-video.mp4" },
      },
      thumbnails: {
        "asset-video": "https://signed.example/asset-video.thumb.jpg",
      },
    });
    fireEvent.click(
      screen.getByRole("button", { name: "重试 庭院运镜.mp4 的缩略图" }),
    );
    await waitFor(() =>
      expect(videoRow.querySelector("img")).toHaveAttribute(
        "src",
        "https://signed.example/asset-video.thumb.jpg",
      ),
    );
    expect(replicaApi.getMaterialBatchPreviews).toHaveBeenCalledTimes(2);
  });

  it("参考素材列表落在上传输入框下方，计数独立成行", () => {
    const value = studio({
      videoCapabilities: referenceCapabilities,
    });
    value.state = {
      ...value.state,
      page: "reference",
      draft: { ...value.state.draft, referenceIds: ["reference-1"] },
    };
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    const dropzone = screen.getByRole("button", { name: "上传文件" });
    const library = screen.getByRole("button", { name: /从素材库选择/ });
    const preview = screen.getByRole("button", { name: "预览 乡墅外观.jpg" });
    const counter = screen.getByText("参考图 1/8 · 视频 0/3 · 音频 0/3");

    expect(dropzone.parentElement?.contains(library)).toBe(true);
    expect(dropzone.parentElement?.contains(counter)).toBe(true);
    expect(
      dropzone.compareDocumentPosition(counter) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      counter.compareDocumentPosition(library) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      library.compareDocumentPosition(preview) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    // 计数不再挤在按钮文案里
    expect(within(library).queryByText(/参考图 1\/8/)).toBeNull();
  });

  it("参考生视频导入首帧模板时给出可执行的转换入口", () => {
    const value = studio({
      videoCapabilities: referenceCapabilities,
    });
    value.state = {
      ...value.state,
      page: "reference",
      draft: {
        ...value.state.draft,
        referencePrompt: "用@2的人物替换视频@1中的主要角色",
        referenceIds: ["reference-1"],
        promptBindingsStale: true,
        importedPromptContext: {
          route: "text_image",
          duration_seconds: 8,
          mode: "I2VA",
          generation_assets: [{ label: "<Picture 1>", purpose: "first_frame" }],
        },
      },
    };
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    expect(
      screen.getByRole("button", { name: "AI 优化提示词" }),
    ).toHaveTextContent("按当前素材 AI 转换");
    expect(screen.getByRole("alert")).toHaveTextContent(
      "导入模板与当前生成模式不同",
    );
    expect(
      screen.getByText(
        /导入模板：首帧生视频（I2VA）；当前模式：参考生视频（Ref2VA）/,
      ),
    ).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("提示词"), {
      target: { value: "手动改写后的参考提示词" },
    });
    expect(value.patchDraft).toHaveBeenCalledWith({
      referencePrompt: "手动改写后的参考提示词",
      promptEdited: true,
      importedPromptContext: undefined,
    });
  });

  it("两种模式的提示词分仓：参考页只认 referencePrompt，并按结构切换按钮文案", () => {
    const value = studio({ videoCapabilities: referenceCapabilities });
    value.state = {
      ...value.state,
      page: "reference",
      draft: {
        ...value.state.draft,
        prompt: "文/图模式的集成描述",
        referencePrompt: "",
        referenceIds: ["reference-1"],
      },
    };
    useStudio.mockReturnValue(value);
    const view = render(<VideoPage />);

    // 文图那栏的稿子既不能点亮提交，也不能让按钮以为「已经有内容了」。
    expect(screen.getByLabelText("提示词")).toHaveValue("");
    expect(
      screen.getByRole("button", { name: "AI 优化提示词" }),
    ).toBeDisabled();
    expect(screen.getByRole("button", { name: "生成视频" })).toBeDisabled();
    expect(screen.queryByText("六段式（H3 Ref2VA）")).not.toBeInTheDocument();
    expect(
      screen.queryByText(/直接用一句话写需求即可/),
    ).not.toBeInTheDocument();

    value.state = {
      ...value.state,
      draft: { ...value.state.draft, referencePrompt: "用@1的构图替换主体" },
    };
    view.rerender(<VideoPage />);
    expect(screen.getByLabelText("提示词")).toHaveValue("用@1的构图替换主体");
    expect(screen.getByRole("button", { name: "生成视频" })).toBeEnabled();
    expect(
      screen.getByRole("button", { name: "AI 优化提示词" }),
    ).toHaveTextContent("生成标准提示词");

    value.state = {
      ...value.state,
      draft: { ...value.state.draft, referencePrompt: SIX_SECTION_PROMPT },
    };
    view.rerender(<VideoPage />);
    expect(
      screen.queryByText(/已识别为六段式（你手写或从提示词库导入）/),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "AI 优化提示词" }),
    ).toHaveTextContent("AI 优化");
    expect(
      screen.getByRole("region", { name: "结构自检" }),
    ).toBeInTheDocument();
  });

  it("参考音频行的用途留空标「用途待确认」，快捷项对音频单选替换", () => {
    const value = studio({ videoCapabilities: referenceCapabilities });
    value.state = {
      ...value.state,
      page: "reference",
      draft: {
        ...value.state.draft,
        referencePrompt: "人物用@2的音色与@1的运镜",
        referenceIds: ["reference-1", "audio-1"],
      },
    };
    useStudio.mockReturnValue(value);
    const view = render(<VideoPage />);

    const purpose = screen.getByLabelText("建房预算-录音.wav的参考用途");
    expect(purpose).toHaveAttribute(
      "placeholder",
      expect.stringContaining("可留空"),
    );
    expect(screen.getByText("用途待确认")).toBeInTheDocument();
    expect(screen.getByText(/系统不会分析音轨内容/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "音色参考" }));
    expect(value.patchDraft).toHaveBeenCalledWith({
      referencePurposes: { "audio-1": "音色参考" },
    });

    // 音频用途是单选：改选另一项直接替换，而不是拼成「音色参考、节奏参考」。
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        referencePurposes: { "audio-1": "音色参考" },
      },
    };
    view.rerender(<VideoPage />);
    expect(screen.queryByText("用途待确认")).toBeNull();
    expect(screen.getByRole("button", { name: "音色参考" })).toHaveClass(
      "is-on",
    );
    fireEvent.click(screen.getByRole("button", { name: "节奏参考" }));
    expect(value.patchDraft).toHaveBeenLastCalledWith({
      referencePurposes: { "audio-1": "节奏参考" },
    });
  });

  it("参考素材变化后由告警条直达重新生成，生成期间禁用提交", async () => {
    replicaApi.createPromptOptimization.mockReturnValueOnce(
      new Promise(() => {}),
    );
    const value = studio({ videoCapabilities: referenceCapabilities });
    value.state = {
      ...value.state,
      page: "reference",
      draft: {
        ...value.state.draft,
        referencePrompt: "用一句话需求生成的六段式稿",
        referenceIds: ["reference-1"],
        promptBindingsStale: true,
      },
    };
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("参考素材已变化，请核对提示词的素材编号。");
    const regenerate = within(alert).getByRole("button", {
      name: "重新生成标准提示词",
    });
    expect(screen.getByRole("button", { name: "生成视频" })).toBeEnabled();

    fireEvent.click(regenerate);
    await waitFor(() =>
      expect(replicaApi.createPromptOptimization).toHaveBeenCalledOnce(),
    );
    // 编号可能已经错位的稿子不许提交：生成完成前先挡住「生成视频」。
    expect(replicaApi.createPromptOptimization.mock.calls[0][0]).toMatchObject({
      route: "reference",
      prompt_text: "用一句话需求生成的六段式稿",
      references: [{ asset_id: "reference-1", purpose: "unspecified" }],
    });
    expect(regenerate).toBeDisabled();
    expect(screen.getByRole("button", { name: "生成视频" })).toBeDisabled();

    fireEvent.click(
      within(alert).getByRole("button", { name: "我已手动核对" }),
    );
    expect(value.patchDraft).toHaveBeenCalledWith({
      promptBindingsStale: false,
    });
  });

  it.each([
    ["文生视频", undefined],
    ["图生视频", "frame-1"],
  ])("%s可从剪贴板导入分镜脚本并提示 AI 优化", async (_mode, firstFrameId) => {
    const readText = vi
      .fn()
      .mockResolvedValue(
        "镜头编号\t开始(秒)\t结束(秒)\t动作\n镜头 1\t0\t4\t人物走向镜头",
      );
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { readText },
    });
    const value = studio({ review: false });
    value.state = {
      ...value.state,
      page: "video",
      draft: {
        ...value.state.draft,
        firstFrameId,
        prompt: "",
      },
    };
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    expect(screen.getByLabelText("提示词")).toHaveAttribute("rows", "48");
    fireEvent.click(screen.getByRole("button", { name: "导入分镜脚本" }));

    await waitFor(() => expect(readText).toHaveBeenCalledOnce());
    expect(value.patchDraft).toHaveBeenCalledWith({
      prompt: expect.stringMatching(/分镜表[\s\S]+H3[\s\S]+镜头 1\t0\t4/),
      promptEdited: true,
      importedPromptContext: undefined,
      promptBindingsStale: false,
    });
    expect(
      screen.getByRole("button", { name: "AI 优化提示词" }),
    ).toHaveTextContent("AI 优化");
    expect(value.notify).toHaveBeenCalledWith(
      "分镜表已导入，请点击“AI 优化”。",
    );
  });

  it("本机上传视频后立即用本地首帧作为缩略图", async () => {
    replicaLive.readVideoDuration.mockResolvedValue(10);
    replicaLive.readVideoFirstFrame.mockResolvedValue(
      "data:image/jpeg;base64,FRAME",
    );
    replicaLive.uploadStudioMaterial.mockResolvedValue({
      id: "dropped-video",
      name: "庭院.mp4",
      kind: "video",
      group: "参考素材",
      source: "本机上传",
      saved: true,
    });
    const updateData = vi.fn();
    const value = studio({
      review: false,
      updateData,
      videoCapabilities: referenceCapabilities,
    });
    value.state = {
      ...value.state,
      page: "reference",
      draft: { ...value.state.draft, referenceIds: [] },
    };
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    fireEvent.change(screen.getByLabelText("上传参考素材"), {
      target: {
        files: [new File(["video"], "庭院.mp4", { type: "video/mp4" })],
      },
    });

    await waitFor(() => expect(updateData).toHaveBeenCalled());
    const updater = updateData.mock.calls[0]?.[0];
    const next = updater({ ...value.data });
    expect(next.materials[0]).toMatchObject({
      id: "dropped-video",
      poster: "data:image/jpeg;base64,FRAME",
    });
    expect(value.patchDraft).toHaveBeenCalledWith({
      referenceIds: ["dropped-video"],
    });
  });

  it("移除参考素材不会误打开预览", () => {
    const value = studio();
    value.state = { ...value.state, page: "reference" };
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    fireEvent.click(screen.getByRole("button", { name: "移除 乡墅外观.jpg" }));

    expect(value.patchDraft).toHaveBeenCalledWith({ referenceIds: [] });
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("参考素材本机上传对超过 15 秒的视频在发请求前拦截", async () => {
    replicaLive.readVideoDuration.mockResolvedValue(20);
    const value = studio({
      review: false,
      videoCapabilities: {
        extended_modes_enabled: true,
        t2v_enabled: true,
        i2v_enabled: true,
        r2v_enabled: true,
        last_frame_enabled: true,
        max_reference_images: 8,
        max_reference_videos: 3,
        max_reference_audios: 3,
        max_quantity: 4,
      },
      state: {
        ...studio().state,
        page: "reference",
        draft: { ...studio().state.draft, referenceIds: [] },
      },
    });
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    fireEvent.change(screen.getByLabelText("上传参考素材"), {
      target: {
        files: [new File(["video"], "庭院.mp4", { type: "video/mp4" })],
      },
    });

    await waitFor(() =>
      expect(value.notify).toHaveBeenCalledWith(
        "参考视频时长不能超过 15 秒，请裁剪后再上传。",
      ),
    );
    expect(replicaLive.uploadStudioMaterial).not.toHaveBeenCalled();
  });

  it("参考素材本机上传接受不超过 15 秒的视频", async () => {
    replicaLive.readVideoDuration.mockResolvedValue(12);
    replicaLive.uploadStudioMaterial.mockResolvedValue({
      id: "reference-video",
      name: "庭院.mp4",
      kind: "video",
      group: "参考素材",
      source: "本机上传",
      saved: true,
    });
    const value = studio({
      review: false,
      videoCapabilities: {
        extended_modes_enabled: true,
        t2v_enabled: true,
        i2v_enabled: true,
        r2v_enabled: true,
        last_frame_enabled: true,
        max_reference_images: 8,
        max_reference_videos: 3,
        max_reference_audios: 3,
        max_quantity: 4,
      },
      state: {
        ...studio().state,
        page: "reference",
        draft: { ...studio().state.draft, referenceIds: [] },
      },
    });
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    fireEvent.change(screen.getByLabelText("上传参考素材"), {
      target: {
        files: [new File(["video"], "庭院.mp4", { type: "video/mp4" })],
      },
    });

    await waitFor(() =>
      expect(replicaLive.uploadStudioMaterial).toHaveBeenCalledWith(
        expect.any(File),
        { group: "参考素材" },
        expect.any(Function),
      ),
    );
    expect(replicaLive.readVideoDuration).toHaveBeenCalled();
  });

  it("参考素材本机上传对超过 15 秒的音频在发请求前拦截", async () => {
    replicaLive.readAudioDuration.mockResolvedValue(30);
    const value = studio({
      review: false,
      videoCapabilities: {
        extended_modes_enabled: true,
        t2v_enabled: true,
        i2v_enabled: true,
        r2v_enabled: true,
        last_frame_enabled: true,
        max_reference_images: 8,
        max_reference_videos: 3,
        max_reference_audios: 3,
        max_quantity: 4,
      },
      state: {
        ...studio().state,
        page: "reference",
        draft: { ...studio().state.draft, referenceIds: [] },
      },
    });
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    fireEvent.change(screen.getByLabelText("上传参考素材"), {
      target: {
        files: [new File(["audio"], "环境声.mp3", { type: "audio/mpeg" })],
      },
    });

    await waitFor(() =>
      expect(value.notify).toHaveBeenCalledWith(
        "参考音频时长不能超过 15 秒，请裁剪后再上传。",
      ),
    );
    expect(replicaLive.uploadStudioMaterial).not.toHaveBeenCalled();
  });

  it("参考素材本机上传以 reference 用途接受不超过 15 秒的音频", async () => {
    replicaLive.readAudioDuration.mockResolvedValue(10);
    replicaLive.uploadStudioMaterial.mockResolvedValue({
      id: "reference-audio",
      name: "环境声.mp3",
      kind: "audio",
      group: "参考素材",
      source: "本机上传",
      saved: true,
    });
    const value = studio({
      review: false,
      videoCapabilities: {
        extended_modes_enabled: true,
        t2v_enabled: true,
        i2v_enabled: true,
        r2v_enabled: true,
        last_frame_enabled: true,
        max_reference_images: 8,
        max_reference_videos: 3,
        max_reference_audios: 3,
        max_quantity: 4,
      },
      state: {
        ...studio().state,
        page: "reference",
        draft: { ...studio().state.draft, referenceIds: [] },
      },
    });
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    fireEvent.change(screen.getByLabelText("上传参考素材"), {
      target: {
        files: [new File(["audio"], "环境声.mp3", { type: "audio/mpeg" })],
      },
    });

    await waitFor(() =>
      expect(replicaLive.uploadStudioMaterial).toHaveBeenCalledWith(
        expect.any(File),
        { group: "参考素材", audioPurpose: "reference", durationSeconds: 10 },
        expect.any(Function),
      ),
    );
  });

  it("参考素材本机上传对不足 2 秒的音频在发请求前拦截", async () => {
    replicaLive.readAudioDuration.mockResolvedValue(1.2);
    const value = studio({
      review: false,
      videoCapabilities: referenceCapabilities,
      state: {
        ...studio().state,
        page: "reference",
        draft: { ...studio().state.draft, referenceIds: [] },
      },
    });
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    fireEvent.change(screen.getByLabelText("上传参考素材"), {
      target: {
        files: [new File(["audio"], "环境声.wav", { type: "audio/wav" })],
      },
    });

    await waitFor(() =>
      expect(value.notify).toHaveBeenCalledWith(
        "参考音频时长不能短于 2 秒，请更换素材或裁剪后上传。",
      ),
    );
    expect(replicaLive.uploadStudioMaterial).not.toHaveBeenCalled();
  });

  it("参考音频按扩展名放行常见容器，不依赖浏览器给出的 MIME", async () => {
    replicaLive.readAudioDuration.mockResolvedValue(9);
    replicaLive.uploadStudioMaterial.mockResolvedValue({
      id: "reference-wav",
      name: "环境声.m4a",
      kind: "audio",
      group: "参考素材",
      source: "本机上传",
      saved: true,
    });
    const value = studio({
      review: false,
      videoCapabilities: referenceCapabilities,
      state: {
        ...studio().state,
        page: "reference",
        draft: { ...studio().state.draft, referenceIds: [] },
      },
    });
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    fireEvent.change(screen.getByLabelText("上传参考素材"), {
      target: {
        // WebView 对 .m4a 常给出空 MIME，扩展名匹配必须仍然放行。
        files: [new File(["audio"], "环境声.m4a", { type: "" })],
      },
    });

    await waitFor(() =>
      expect(replicaLive.uploadStudioMaterial).toHaveBeenCalledWith(
        expect.any(File),
        { group: "参考素材", audioPurpose: "reference", durationSeconds: 9 },
        expect.any(Function),
      ),
    );
  });

  it("参考音频探测失败时给出可操作提示而不是通用上传失败", async () => {
    replicaLive.readAudioDuration.mockRejectedValue(
      new Error("无法读取音频时长，请重新选择声音文件。"),
    );
    const value = studio({
      review: false,
      videoCapabilities: referenceCapabilities,
      state: {
        ...studio().state,
        page: "reference",
        draft: { ...studio().state.draft, referenceIds: [] },
      },
    });
    useStudio.mockReturnValue(value);
    render(<VideoPage />);

    fireEvent.change(screen.getByLabelText("上传参考素材"), {
      target: {
        files: [new File(["audio"], "环境声.wav", { type: "audio/wav" })],
      },
    });

    await waitFor(() =>
      expect(value.notify).toHaveBeenCalledWith(
        "无法读取音频时长，请重新选择声音文件。",
      ),
    );
    expect(replicaLive.uploadStudioMaterial).not.toHaveBeenCalled();
  });

  it("参考素材上传区显示用量并隐藏重复的静态时长说明", () => {
    const value = studio({ review: false, state: createState("reference") });
    useStudio.mockReturnValue(value);
    const view = render(<VideoPage />);

    expect(
      screen.getByText("参考图 0/8 · 视频 0/3 · 音频 0/3"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/视频、音频单条|参考合计/),
    ).not.toBeInTheDocument();

    value.videoCapabilities = {
      ...referenceCapabilities,
      max_reference_images: 1,
      max_reference_videos: 0,
      max_reference_audios: 0,
    };
    value.state.draft.referenceIds = ["reference-1"];
    view.rerender(<VideoPage />);
    expect(
      screen.getByText("参考图 1/1 · 视频 0/0 · 音频 0/0"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("已达参考素材上限，需移除后才能继续添加。"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "上传文件" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "从素材库选择" })).toBeDisabled();
  });

  it("参考图上传完成时按最新草稿追加而不复活已移除引用", async () => {
    let resolveUpload: ((asset: StudioAsset) => void) | undefined;
    replicaLive.uploadStudioMaterial.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveUpload = resolve;
        }),
    );
    let current = studio({
      review: false,
      videoCapabilities: {
        extended_modes_enabled: true,
        t2v_enabled: true,
        i2v_enabled: true,
        r2v_enabled: true,
        last_frame_enabled: true,
        max_reference_images: 4,
        max_reference_videos: 3,
        max_reference_audios: 3,
        max_quantity: 4,
      },
      state: {
        ...studio().state,
        page: "reference",
        draft: { ...studio().state.draft, referenceIds: ["reference-1"] },
      },
    });
    useStudio.mockImplementation(() => current);
    const view = render(<VideoPage />);

    fireEvent.change(screen.getByLabelText("上传参考素材"), {
      target: {
        files: [new File(["image"], "庭院.jpg", { type: "image/jpeg" })],
      },
    });
    current = {
      ...current,
      state: {
        ...current.state,
        draft: { ...current.state.draft, referenceIds: ["reference-b"] },
      },
      data: {
        ...current.data,
        assets: [
          ...current.data.assets,
          {
            id: "reference-b",
            name: "参考图 B.jpg",
            kind: "image",
            group: "参考素材",
            source: "素材库",
            saved: true,
          },
        ],
      },
    };
    view.rerender(<VideoPage />);
    resolveUpload?.({
      id: "reference-new",
      name: "庭院.jpg",
      kind: "image",
      group: "参考素材",
      source: "本机上传",
      saved: true,
    });

    await waitFor(() =>
      expect(current.patchDraft).toHaveBeenCalledWith({
        referenceIds: ["reference-b", "reference-new"],
      }),
    );
  });

  it("参考图上传期间达到上限时不再回填迟到结果", async () => {
    let resolveUpload: ((asset: StudioAsset) => void) | undefined;
    replicaLive.uploadStudioMaterial.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveUpload = resolve;
        }),
    );
    let current = studio({
      review: false,
      videoCapabilities: {
        extended_modes_enabled: true,
        t2v_enabled: true,
        i2v_enabled: true,
        r2v_enabled: true,
        last_frame_enabled: true,
        max_reference_images: 1,
        max_reference_videos: 3,
        max_reference_audios: 3,
        max_quantity: 4,
      },
      state: {
        ...studio().state,
        page: "reference",
        draft: { ...studio().state.draft, referenceIds: [] },
      },
    });
    useStudio.mockImplementation(() => current);
    const view = render(<VideoPage />);
    fireEvent.change(screen.getByLabelText("上传参考素材"), {
      target: {
        files: [new File(["image"], "迟到.jpg", { type: "image/jpeg" })],
      },
    });
    current = {
      ...current,
      state: {
        ...current.state,
        draft: { ...current.state.draft, referenceIds: ["reference-1"] },
      },
    };
    view.rerender(<VideoPage />);
    vi.mocked(current.patchDraft).mockClear();
    resolveUpload?.({
      id: "reference-late",
      name: "迟到.jpg",
      kind: "image",
      group: "参考素材",
      source: "本机上传",
      saved: true,
    });

    await waitFor(() =>
      expect(current.notify).toHaveBeenCalledWith("当前最多选择 1 张参考图。"),
    );
    expect(current.patchDraft).not.toHaveBeenCalled();
  });

  it("离开参考生视频后忽略仍在上传的参考图", async () => {
    let resolveUpload: ((asset: StudioAsset) => void) | undefined;
    replicaLive.uploadStudioMaterial.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveUpload = resolve;
        }),
    );
    let current = studio({
      review: false,
      videoCapabilities: {
        extended_modes_enabled: true,
        t2v_enabled: true,
        i2v_enabled: true,
        r2v_enabled: true,
        last_frame_enabled: true,
        max_reference_images: 4,
        max_reference_videos: 3,
        max_reference_audios: 3,
        max_quantity: 4,
      },
      state: {
        ...studio().state,
        page: "reference",
        draft: { ...studio().state.draft, referenceIds: [] },
      },
    });
    useStudio.mockImplementation(() => current);
    const view = render(<VideoPage />);
    fireEvent.change(screen.getByLabelText("上传参考素材"), {
      target: {
        files: [new File(["image"], "离开.jpg", { type: "image/jpeg" })],
      },
    });
    current = { ...current, state: { ...current.state, page: "video" } };
    view.rerender(<VideoPage />);
    vi.mocked(current.patchDraft).mockClear();
    resolveUpload?.({
      id: "reference-abandoned",
      name: "离开.jpg",
      kind: "image",
      group: "参考素材",
      source: "本机上传",
      saved: true,
    });
    await Promise.resolve();

    expect(current.patchDraft).not.toHaveBeenCalled();
  });

  it("切换草稿后不把旧草稿仍在上传的参考图写入新草稿", async () => {
    let resolveUpload: ((asset: StudioAsset) => void) | undefined;
    replicaLive.uploadStudioMaterial.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveUpload = resolve;
        }),
    );
    let current = studio({
      review: false,
      videoCapabilities: {
        extended_modes_enabled: true,
        t2v_enabled: true,
        i2v_enabled: true,
        r2v_enabled: true,
        last_frame_enabled: true,
        max_reference_images: 4,
        max_reference_videos: 3,
        max_reference_audios: 3,
        max_quantity: 4,
      },
      state: {
        ...studio().state,
        page: "reference",
        draft: { ...studio().state.draft, referenceIds: [] },
      },
    });
    useStudio.mockImplementation(() => current);
    const view = render(<VideoPage />);
    fireEvent.change(screen.getByLabelText("上传参考素材"), {
      target: {
        files: [new File(["image"], "旧草稿.jpg", { type: "image/jpeg" })],
      },
    });
    current = {
      ...current,
      state: {
        ...current.state,
        draft: { ...current.state.draft, id: "draft-2" },
      },
    };
    view.rerender(<VideoPage />);
    vi.mocked(current.patchDraft).mockClear();
    resolveUpload?.({
      id: "reference-old-draft",
      name: "旧草稿.jpg",
      kind: "image",
      group: "参考素材",
      source: "本机上传",
      saved: true,
    });
    await Promise.resolve();

    expect(current.patchDraft).not.toHaveBeenCalled();
  });

  it("旧音频草稿进入文案页且无模式切换，仍须终稿与已确认声音", () => {
    const value = studio();
    value.state.page = "oral";
    value.state.draft.driverMode = "audio";
    value.state.draft.voiceId = undefined;
    value.state.draft.script.text = "";
    value.state.draft.script.confirmed = false;
    useStudio.mockReturnValue(value);
    const view = render(<OralPage />);

    expect(screen.queryByRole("button", { name: "文案驱动" })).toBeNull();
    expect(screen.queryByRole("button", { name: "已有音频" })).toBeNull();
    expect(screen.queryByRole("button", { name: "选择口播音频" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "完整口播音频" })).toBeNull();
    expect(
      screen.getByRole("heading", { name: "口播文案" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "更换声音" }),
    ).toBeInTheDocument();
    const submit = screen.getByRole("button", { name: "生成口播视频" });
    expect(submit).toBeDisabled();

    value.state.draft.script.text = "新的文案";
    value.state.draft.script.confirmed = true;
    view.rerender(<OralPage />);
    expect(submit).toBeDisabled();
    value.state.draft.voiceId = "voice-1";
    view.rerender(<OralPage />);
    expect(submit).toBeEnabled();
    fireEvent.click(submit);
    expect(value.requestGeneration).toHaveBeenCalledWith("数字人口播");
  });

  it("口播空态去除冗余文案，保留人物信息与选择、创建按钮", () => {
    const value = studio();
    value.state.page = "oral";
    useStudio.mockReturnValue(value);
    const view = render(<OralPage />);
    expect(screen.getByText("张工 · 乡墅设计师")).toBeInTheDocument();

    value.state.draft.ipId = undefined;
    view.rerender(<OralPage />);
    for (const text of [
      "人物 IP",
      "未选择",
      "还没有可用口播分身",
      "请先上传当前人物的真人视频创建分身。",
      /还差：|按上方标记逐项准备即可/,
      "确认预计费用后提交，生成进度可在任务中心查看。",
    ])
      expect(screen.queryByText(text)).toBeNull();
    expect(screen.getByRole("button", { name: "生成口播视频" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "更换 IP" }));
    expect(value.openPicker).toHaveBeenCalledWith("person");
    fireEvent.click(
      screen.getByRole("button", { name: "去人物库制作口播分身" }),
    );
    expect(value.navigate).toHaveBeenCalledWith("person-avatars", {
      returnTo: "oral",
      selectedPersonId: undefined,
    });
  });

  it("文案口播不再把未实现的网感模板表现为可用", () => {
    useStudio.mockReturnValue(studio());
    render(<OralPage />);

    expect(screen.queryByRole("button", { name: "网感模板" })).toBeNull();
    expect(screen.getByText("标准口播")).toBeInTheDocument();
  });

  it("照片分身即使处于就绪状态也不能用于新的口播", () => {
    const value = studio();
    value.data.people[0].avatars[0].origin = "照片制作";
    useStudio.mockReturnValue(value);
    render(<OralPage />);
    expect(screen.getByRole("button", { name: "生成口播视频" })).toBeDisabled();
  });

  it("更换口播IP只打开人物选择器，由统一草稿层执行防串人清理", () => {
    const value = studio({
      state: { ...studio().state, page: "oral" },
    });
    useStudio.mockReturnValue(value);
    render(<OralPage />);
    fireEvent.click(screen.getByRole("button", { name: "更换 IP" }));
    expect(value.openPicker).toHaveBeenCalledWith("person");
  });

  it("文案口播正文只读，修改时返回唯一文案工坊", () => {
    const value = studio({
      state: { ...studio().state, page: "oral" },
    });
    useStudio.mockReturnValue(value);
    render(<OralPage />);
    expect(
      screen.queryByRole("textbox", { name: "口播文案" }),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "去文案工坊修改" }));
    expect(value.navigate).toHaveBeenCalledWith("copy", { returnTo: "oral" });
  });

  it("口播分身名称已含人物名时不重复拼接", () => {
    const value = studio();
    value.data.people[0] = {
      ...value.data.people[0],
      avatars: [
        {
          ...value.data.people[0].avatars[0],
          name: "张工 · 设计室讲解",
        },
      ],
    };
    useStudio.mockReturnValue(value);

    render(<OralPage />);

    expect(screen.getAllByText("张工 · 设计室讲解")).toHaveLength(2);
    expect(screen.queryByText("张工 · 张工 · 设计室讲解")).toBeNull();
  });

  it("补充声音与分身时带入当前IP并返回文案口播", () => {
    const missingVoice = studio();
    missingVoice.state = {
      ...missingVoice.state,
      page: "oral",
      draft: { ...missingVoice.state.draft, voiceId: undefined },
    };
    useStudio.mockReturnValue(missingVoice);
    const view = render(<OralPage />);
    fireEvent.click(screen.getByRole("button", { name: "管理声音" }));
    expect(missingVoice.navigate).toHaveBeenCalledWith("person-voices", {
      returnTo: "oral",
      selectedPersonId: "person-1",
    });

    view.unmount();
    const missingAvatar = studio();
    missingAvatar.state = {
      ...missingAvatar.state,
      page: "oral",
      draft: { ...missingAvatar.state.draft, avatarId: undefined },
    };
    useStudio.mockReturnValue(missingAvatar);
    render(<OralPage />);
    fireEvent.click(
      screen.getByRole("button", { name: "去人物库制作口播分身" }),
    );
    expect(missingAvatar.navigate).toHaveBeenCalledWith("person-avatars", {
      returnTo: "oral",
      selectedPersonId: "person-1",
    });
  });
});

describe("视频复刻（模块①）", () => {
  beforeEach(() => {
    useStudio.mockReset();
    replicaApi.getProject.mockReset().mockResolvedValue(null);
    replicaApi.listReplicaPipelines.mockReset();
    replicaApi.startVideoAnalysis.mockClear();
    replicaApi.getAnalysisTask.mockReset();
    replicaApi.cancelAnalysisTask.mockReset();
    // S10 本地预检会探测参考视频时长：上一个用例残留的「超长」mock 会误拦截
    // 后续上传用例，这里显式清回默认（未设置时探测得 undefined，预检跳过）。
    replicaLive.readVideoDuration.mockReset();
    replicaApi.waitForAnalysisTask.mockReset();
    replicaApi.getLatestProjectShotCards.mockReset();
    replicaApi.getLatestProjectAnalysis.mockReset();
    replicaApi.getLatestGenerationPrompt.mockReset();
    replicaApi.getLatestScriptVersion.mockReset();
    replicaApi.saveGenerationPrompt.mockReset();
    replicaApi.getGenerationPriceQuote.mockReset();
    replicaApi.getLatestProjectShotCards.mockResolvedValue(null);
    replicaApi.getLatestProjectAnalysis.mockResolvedValue({
      id: "av-empty",
      payload: {},
    });
    replicaApi.getLatestGenerationPrompt.mockResolvedValue({
      stale: false,
      stale_reasons: [],
      version: null,
    });
    replicaApi.getLatestScriptVersion.mockResolvedValue({
      stale: false,
      stale_reasons: [],
      version: null,
    });
    replicaApi.getGenerationPriceQuote.mockResolvedValue({
      resolution: "768P",
      duration_seconds: 4,
      quantity: 1,
      unit_price_fen_per_second: 120,
      estimated_seconds: 4,
      estimated_price_fen: 480,
    });
  });

  const shot = {
    shot_id: "s1",
    start_time: 0,
    end_time: 8,
    shot_type: "中景",
    composition: "",
    camera_motion: "推进",
    subject: "院落",
    action: "镜头缓推庭院",
    scene: "乡墅庭院",
    spoken_text: "这栋房子的采光设计",
    transition: "切镜",
  };

  it("项目缺失时即使草稿残留首帧也持续显示前置检查", () => {
    const value = studio({ review: false });
    value.state = {
      ...value.state,
      page: "replica",
      draft: {
        ...value.state.draft,
        projectId: undefined,
        firstFrameId: "frame-1",
      },
    };
    useStudio.mockReturnValue(value);

    render(<ReplicaPage />);

    const checklist = screen.getByRole("region", { name: "生成前检查" });
    expect(checklist).toHaveTextContent("来源视频");
    expect(checklist).toHaveTextContent("请先上传参考视频或选择已有项目");
  });

  it("生成前检查把口播确认计入建议项，与合成控件放开口径一致", async () => {
    // 回归：合成控件在 #165 明确放开（“口播尚未确认时只提醒，不阻止合成最终
    // 提示词”），页面级清单却把它算成硬性「还需完成」——同一件事两处口径相反，
    // 用户先被告知“还差这一项”，进到合成区却发现不确认也能合成。
    const value = replicaStudio();
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        firstFrameId: undefined,
        script: { ...value.state.draft.script, confirmed: false },
      },
    };
    mockAnalysisSuccess();
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);

    // 先等挂载期历史恢复落地，检查项口径才是终态。
    await screen.findByText(/已拆解/);
    const checklist = screen.getByRole("region", { name: "生成前检查" });
    const item = within(checklist).getByText("口播文案").closest("li");
    expect(item).toHaveClass("is-warning");
    expect(checklist).toHaveTextContent("还需完成 2 项 · 1 项建议");
  });

  // 回归：分镜一致性问题此前只在合成时被服务端拦（409），客户可能已经花钱出了
  // 首帧——首帧绑的是旧分镜版本，改完分镜还得重出（2026-12-19 生产截图）。
  it("分镜有待确认事项时，生成前检查列为必完成项并说明先修正再生成", async () => {
    const value = replicaStudio();
    mockAnalysisSuccess({
      consistencyIssues: [
        {
          code: "FACTS_DIRECTION_CONFLICT",
          shot_id: "s1",
          message: "背景人物的位移与方向矛盾",
        },
      ],
    });
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);

    await screen.findByText(/背景人物的位移与方向矛盾/);
    const checklist = screen.getByRole("region", { name: "生成前检查" });
    const item = within(checklist).getByText("分镜确认").closest("li");
    expect(item).toHaveClass("is-blocked");
    expect(checklist).toHaveTextContent(
      "分镜有 1 项待确认（见分镜表上方的“分镜待确认”清单），请逐项修正并保存。",
    );
  });

  it("分镜有待确认事项时不允许付费生成首帧，修正保存后解除", async () => {
    const value = replicaStudio();
    mockAnalysisSuccess({
      consistencyIssues: [
        {
          code: "FACTS_DIRECTION_CONFLICT",
          shot_id: "s1",
          message: "背景人物的位移与方向矛盾",
        },
      ],
    });
    replicaApi.saveShotCards.mockResolvedValue({
      id: "scv-fixed",
      payload: {
        manually_reviewed: true,
        source_analysis_version_id: "av-1",
        shots: [shot],
      },
    });
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);

    await screen.findByText(/背景人物的位移与方向矛盾/);
    fireEvent.click(screen.getByText("stub-确认源画面"));
    const candidate = screen.getByText("stub-确认置换首帧");
    expect(candidate).toHaveAttribute(
      "data-blocked",
      "分镜有 1 项待确认（见分镜表上方的“分镜待确认”清单），请逐项修正并保存。",
    );
    fireEvent.change(screen.getByLabelText("s1 动作"), {
      target: { value: "庭院里的人物向前走" },
    });
    fireEvent.click(screen.getByRole("button", { name: "保存为自定义" }));
    await waitFor(() => expect(candidate).not.toHaveAttribute("data-blocked"));
  });

  it("转人工打开已拆解项目时直接展开分镜表", async () => {
    const value = replicaStudio();
    mockAnalysisSuccess();
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);

    await screen.findByText(/已拆解/);
    expect(
      screen.getByText("展开编辑完整分镜").closest("details"),
    ).toHaveAttribute("open");
  });

  it("位移方向矛盾在保存时自动修正，保存通过后解除首帧生成阻塞", async () => {
    const value = replicaStudio();
    const conflictShot = sampleFactsShot();
    conflictShot.facts.actions[0] = {
      ...conflictShot.facts.actions[0],
      translation: "STATIONARY",
      gait: "WALKING",
      direction: "lateral",
    };
    const conflictIssue = {
      code: "FACTS_DIRECTION_CONFLICT",
      shot_id: "s1",
      message: "主体 讲解者 的场景位移与位移方向相互矛盾。",
    };
    mockAnalysisSuccess({ consistencyIssues: [conflictIssue] });
    replicaApi.getLatestProjectShotCards.mockResolvedValue({
      id: "scv-conflict",
      payload: {
        source_analysis_version_id: "av-1",
        duration_seconds: 8,
        shots: [conflictShot],
        consistency_issues: [conflictIssue],
      },
    });
    replicaApi.saveShotCards.mockResolvedValue({
      id: "scv-repaired",
      payload: {
        source_analysis_version_id: "av-1",
        duration_seconds: 8,
        shots: [conflictShot],
      },
    });
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);

    await screen.findByText(/场景位移与位移方向相互矛盾/);
    fireEvent.click(screen.getByText("stub-确认源画面"));
    const candidate = screen.getByText("stub-确认置换首帧");
    expect(candidate).toHaveAttribute("data-blocked");
    fireEvent.click(screen.getByRole("button", { name: "保存为自定义" }));
    await waitFor(() =>
      expect(replicaApi.saveShotCards).toHaveBeenCalledWith("av-1", [
        expect.objectContaining({
          facts: expect.objectContaining({
            actions: [
              expect.objectContaining({
                subject_id: "p1",
                direction: "in_place",
              }),
            ],
          }),
        }),
      ]),
    );
    await waitFor(() =>
      expect(value.notify).toHaveBeenCalledWith(
        "已自动修正分镜冲突；分镜已保存。",
      ),
    );
    await waitFor(() => expect(candidate).not.toHaveAttribute("data-blocked"));
  });

  it("分镜有待确认事项时合成控件同样拦住，与服务端编译时的规则一致", async () => {
    const value = replicaStudio();
    mockAnalysisSuccess({
      consistencyIssues: [
        {
          code: "FACTS_DIRECTION_CONFLICT",
          shot_id: "s1",
          message: "背景人物的位移与方向矛盾",
        },
      ],
    });
    useStudio.mockReturnValue(value);
    const view = render(<ReplicaPage />);
    await screen.findByText(/背景人物的位移与方向矛盾/);

    value.state.draft = {
      ...value.state.draft,
      firstFrameId: "confirmed-frame",
    };
    view.rerender(<ReplicaPage />);
    expect(
      screen.getByRole("button", { name: "合成最终提示词" }),
    ).toBeDisabled();
    const item = within(screen.getByRole("region", { name: "生成前检查" }))
      .getByText("分镜确认")
      .closest("li");
    expect(item).toHaveClass("is-blocked");
  });

  // 一键复刻在拆解阶段失败时还没把角色写到项目上：转手动要拿这个项目最近一条
  // 一键记录冻结的角色来沿用，以库为准——刷新或隔天从项目列表进来都一样。
  it("项目有一键记录时，把它冻结的角色交给人物选择沿用", async () => {
    const value = replicaStudio();
    replicaApi.listReplicaPipelines.mockResolvedValue({
      items: [
        {
          id: "pipe-1",
          projectId: "project-1",
          characterVersionId: "cv-one-click",
          platform: "douyin",
          videoId: null,
          title: "一键复刻",
          sourceTitle: "参考视频",
          status: "FAILED",
          stage: "analysis",
          createdAt: "2026-12-19T00:00:00Z",
          updatedAt: "2026-12-19T00:00:00Z",
          progress: { step: 1, total: 4, label: "视频拆解" },
        },
      ],
      nextCursor: null,
      total: 1,
    });
    mockAnalysisSuccess();
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);

    const pick = await screen.findByRole("button", { name: "stub-选择人物" });
    expect(replicaApi.listReplicaPipelines).toHaveBeenCalledWith({
      limit: 1,
      projectId: "project-1",
    });
    await waitFor(() =>
      expect(pick).toHaveAttribute("data-preferred", "cv-one-click"),
    );
  });

  it("项目没有一键记录时，人物选择不带沿用版本", async () => {
    const value = replicaStudio();
    mockAnalysisSuccess();
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);

    const pick = await screen.findByRole("button", { name: "stub-选择人物" });
    // 人物面板不等这次查询：先断言它已经挂上，再等查询落地。
    await act(async () => {
      await replicaApi.listReplicaPipelines.mock.results[0]?.value;
    });
    expect(pick).not.toHaveAttribute("data-preferred");
  });

  it("查询一键记录失败时，人物选择照常挂上且不带沿用版本", async () => {
    const value = replicaStudio();
    replicaApi.listReplicaPipelines.mockRejectedValue(
      new Error("复刻任务列表暂不可用"),
    );
    mockAnalysisSuccess();
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);

    const pick = await screen.findByRole("button", { name: "stub-选择人物" });
    await act(async () => {
      await expect(
        replicaApi.listReplicaPipelines.mock.results[0]?.value,
      ).rejects.toThrow();
    });
    expect(pick).not.toHaveAttribute("data-preferred");
  });

  // 审核演示工作台（/review/v1.4）只展示静态样例，不为样例项目号查真实的一键记录。
  it("审核演示模式不查一键记录", () => {
    const value = replicaStudio();
    value.review = true;
    mockAnalysisSuccess();
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);

    expect(replicaApi.listReplicaPipelines).not.toHaveBeenCalled();
  });

  // 与工作台一致，写入后的草稿立即可读，界面随 React 更新重新渲染。
  function mockReplicaWorkspace(value: StudioContextValue) {
    let input = value.state.draft;
    let latest = input;
    const listeners = new Set<() => void>();
    const subscribe = (listener: () => void) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    };
    const readDraft = () => latest;
    const write: StudioContextValue["patchDraft"] = (patch, options) => {
      if (options) value.patchDraft(patch, options);
      else value.patchDraft(patch);
      latest = patchStudioDraft(latest, patch, value.data.people);
      for (const listener of listeners) listener();
    };
    useStudio.mockImplementation(function useReplicaWorkspace() {
      if (input !== value.state.draft) {
        input = value.state.draft;
        latest = input;
      }
      return {
        ...value,
        state: {
          ...value.state,
          draft: useSyncExternalStore(subscribe, readDraft),
        },
        patchDraft: write,
        readDraft,
      };
    });
  }

  function replicaStudio(_legacyStep?: 1 | 3) {
    const value = studio({ review: false });
    value.state = {
      ...value.state,
      page: "replica",
      draft: {
        ...value.state.draft,
        projectId: "project-1",
        sourceAssetId: "asset-1",
        sourceId: "asset-1",
        prompt: "",
      },
    };
    value.data = {
      ...value.data,
      projects: [
        {
          id: "project-1",
          name: "复刻测试项目",
          owner_user_id: "employee_1",
          status: "ACTIVE",
          reference_asset_id: "asset-1",
          reference_upload_status: "READY",
          analysis_status: "READY",
        },
      ],
    };
    return value;
  }

  it("从爆款详情手动复刻的新项目不在首屏，拆解后可选源画面，文案共用补读的参考视频", async () => {
    const value = replicaStudio();
    const project = { ...value.data.projects[0], analysis_status: "NOT_READY" };
    value.data.projects = [];
    const item = {
      platform: "douyin" as const,
      videoId: "viral-1",
      category: "自建房",
      title: "乡墅参考",
      author: "乡墅建房笔记",
      authorAvatar: null,
      verified: false,
      coverUrl: null,
      durationMs: 18_970,
      likes: 2,
      comments: 0,
      shares: 0,
      collects: 0,
      publishedAt: null,
      publishedDisplay: null,
      likeDisplay: null,
      tags: [],
      hasPlayableAudio: true,
      playUrl: null,
      availability: "available" as const,
    };
    const video = studioVideoFromViral(item);
    value.data.videos = [video];
    value.state = { ...createState("viral-detail"), selectedVideoId: video.id };
    replicaApi.openViralVideoDetail.mockResolvedValueOnce({ item });
    replicaApi.createViralImportTask.mockResolvedValueOnce({
      taskId: "import-1",
      status: "SUCCEEDED",
      projectId: project.id,
      sourceAssetId: project.reference_asset_id,
      mediaKind: "video",
      canTranscribe: true,
      canAnalyze: true,
    });
    replicaApi.getProject.mockResolvedValueOnce(project);
    replicaApi.getLatestScriptRewriteTask.mockReset().mockResolvedValue(null);
    replicaApi.rewriteProjectScript
      .mockReset()
      .mockRejectedValue(new Error("模拟服务繁忙"));
    mockAnalysisSuccess();
    replicaApi.getLatestProjectShotCards.mockResolvedValueOnce(null);
    replicaApi.getLatestProjectAnalysis.mockResolvedValueOnce(null);
    function Flow() {
      const [state, setState] = useState(value.state);
      useStudio.mockReturnValue({
        ...value,
        state,
        patchDraft: (patch) =>
          setState((current) => ({
            ...current,
            draft: patchStudioDraft(current.draft, patch),
          })),
        navigate: (page, patch) =>
          setState((current) => navigateStudioState(current, page, patch)),
      });
      return state.page === "viral-detail" ? (
        <ViralDetailPage />
      ) : (
        <ReplicaPage />
      );
    }
    render(<Flow />);
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "手动复刻" })).toBeEnabled(),
    );
    fireEvent.click(screen.getByRole("button", { name: "手动复刻" }));
    await waitFor(() =>
      expect(replicaApi.getLatestProjectShotCards).toHaveBeenCalledWith(
        project.id,
      ),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "启动 AI 拆解" }),
    );
    fireEvent.click(await screen.findByText("stub-确认源画面"));
    expect(screen.getByText("stub-确认置换首帧")).toBeVisible();
    expect(replicaApi.getLatestScriptRewriteTask).toHaveBeenCalledWith(
      project.id,
      null,
      "asset-1",
    );
    fireEvent.click(screen.getByRole("button", { name: "AI 改写" }));
    await waitFor(() =>
      expect(replicaApi.rewriteProjectScript).toHaveBeenCalledWith(
        project.id,
        "这栋房子的采光设计非常好",
        undefined,
        "asset-1",
        expect.any(String),
      ),
    );
    expect(replicaApi.getProject).toHaveBeenCalledTimes(1);
    expect(replicaApi.getLatestProjectShotCards).toHaveBeenCalledTimes(2);
    expect(replicaApi.startVideoAnalysis).toHaveBeenCalledTimes(1);
  });

  it("首屏外的原项目按 ID 补读，失败后可重试，恢复分镜不重拆", async () => {
    const value = replicaStudio();
    const original = value.data.projects[0];
    value.data.projects = [];
    mockAnalysisSuccess();
    replicaApi.getProject
      .mockRejectedValueOnce(new Error("读取原项目失败"))
      .mockResolvedValueOnce(original);
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    fireEvent.click(
      await screen.findByRole("button", { name: "重试读取原项目" }),
    );
    await screen.findByText(/已拆解/);
    expect(replicaApi.getProject).toHaveBeenCalledWith("project-1");
    expect(replicaApi.getProject).toHaveBeenCalledTimes(2);
    expect(replicaApi.getLatestProjectShotCards).toHaveBeenCalledWith(
      "project-1",
    );
    expect(replicaApi.startVideoAnalysis).not.toHaveBeenCalled();
    expect(screen.getByText("stub-确认源画面")).toBeVisible();
  });

  it("切项目后忽略迟到的补读，首屏已有项目无需另取", async () => {
    const value = replicaStudio();
    const original = value.data.projects[0];
    value.data.projects = [];
    let finish!: (project: typeof original) => void;
    replicaApi.getProject.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    mockAnalysisSuccess();
    useStudio.mockReturnValue(value);
    const view = render(<ReplicaPage />);
    expect(replicaApi.getProject).toHaveBeenCalledWith("project-1");
    value.state.draft.projectId = "project-2";
    value.data.projects = [{ ...original, id: "project-2" }];
    view.rerender(<ReplicaPage />);
    await act(async () => finish(original));
    expect(replicaApi.getProject).toHaveBeenCalledTimes(1);
    expect(replicaApi.getLatestProjectShotCards).toHaveBeenCalledTimes(1);
    expect(replicaApi.getLatestProjectShotCards).toHaveBeenCalledWith(
      "project-2",
    );
  });

  it("补读项目后恢复分镜时切换到另一首屏外项目，不让旧结果写回新草稿", async () => {
    const value = replicaStudio();
    const project = value.data.projects[0];
    value.data.projects = [];
    replicaApi.getProject
      .mockResolvedValueOnce(project)
      .mockReturnValueOnce(new Promise(() => {}));
    let finish!: () => void;
    replicaApi.getLatestProjectShotCards.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = () => resolve(null);
      }),
    );
    useStudio.mockReturnValue(value);
    const view = render(<ReplicaPage />);
    await waitFor(() =>
      expect(replicaApi.getLatestProjectShotCards).toHaveBeenCalledWith(
        project.id,
      ),
    );
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        projectId: "project-2",
        sourceAssetId: "asset-2",
      },
    };
    view.rerender(<ReplicaPage />);
    await act(async () => finish());
    expect(value.patchDraft).not.toHaveBeenCalledWith(
      expect.objectContaining({ projectId: project.id }),
    );
  });

  it("直接切换整份草稿时不把上一个项目的拆解版本带入新首帧", async () => {
    const value = replicaStudio();
    mockSavedReplicaVersions();
    mockReplicaWorkspace(value);
    const view = render(<ReplicaPage />);
    await screen.findByText(/已拆解/);
    fireEvent.change(screen.getByLabelText("最终提示词"), {
      target: { value: "项目一的手写稿" },
    });
    let finish!: () => void;
    mockAnalysisSuccess();
    replicaApi.getLatestProjectShotCards.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = () =>
          resolve({
            id: "scv-1",
            payload: { source_analysis_version_id: "av-1", shots: [shot] },
          });
      }),
    );
    value.data.projects.push({
      ...value.data.projects[0],
      id: "project-2",
      reference_asset_id: "asset-2",
    });
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        projectId: "project-2",
        sourceAssetId: "asset-2",
      },
    };
    view.rerender(<ReplicaPage />);
    fireEvent.click(screen.getByText("stub-确认源画面"));
    const submit = screen.getByText("stub-确认置换首帧");
    expect(submit).not.toHaveAttribute("data-analysis");
    expect(submit).not.toHaveAttribute("data-current-shot-card");
    await act(async () => finish());
    expect(submit).toHaveAttribute("data-analysis", "av-1");
    expect(submit).toHaveAttribute("data-current-shot-card", "scv-1");
    expect(screen.getByLabelText("最终提示词")).toHaveValue(
      "保存的复刻 Prompt",
    );
  });

  it("列表内已完成的拆解未读完或读取失败时，不能绕过计费确认直接重拆", async () => {
    const value = replicaStudio();
    value.state.draft.analysisTaskStatus = "SUCCEEDED";
    value.state.draft.analysisTaskId = "completed";
    mockSavedReplicaVersions();
    let fail!: (error: Error) => void;
    replicaApi.getLatestProjectShotCards.mockReturnValueOnce(
      new Promise((_, reject) => {
        fail = reject;
      }),
    );
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    const start = screen.getByRole("button", { name: "启动 AI 拆解" });
    expect(start).toBeDisabled();
    fireEvent.click(start);
    await act(async () => fail(new Error("分镜读取超时")));
    expect(start).toBeDisabled();
    fireEvent.click(start);
    expect(replicaApi.startVideoAnalysis).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "重试读取历史分镜" }));
    const rerun = await screen.findByRole("button", { name: "重新拆解" });
    fireEvent.click(rerun);
    expect(screen.getByRole("dialog", { name: "已有拆解结果" })).toBeVisible();
    expect(replicaApi.startVideoAnalysis).not.toHaveBeenCalled();
  });

  it("原项目分镜未读取完时只阻止开场新生成，读取失败仍可查看候选", async () => {
    const value = replicaStudio();
    mockAnalysisSuccess();
    let rejectRead!: (error: Error) => void;
    replicaApi.getLatestProjectShotCards.mockReturnValueOnce(
      new Promise((_, reject) => {
        rejectRead = reject;
      }),
    );
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    fireEvent.click(await screen.findByText("stub-确认源画面"));
    const candidate = screen.getByText("stub-确认置换首帧");
    expect(candidate).toHaveAttribute("data-blocked");
    await act(async () => rejectRead(new Error("分镜读取失败")));
    expect(candidate).toHaveAttribute("data-blocked");
    fireEvent.click(screen.getByText("stub-切换源画面"));
    expect(candidate).not.toHaveAttribute("data-blocked");
  });

  it("未选择新场景形象时可查看已有候选，人工保存分镜仅绑定开场画面", async () => {
    const value = replicaStudio();
    mockAnalysisSuccess();
    replicaApi.saveShotCards.mockResolvedValue({
      id: "scv-manual",
      payload: {
        manually_reviewed: true,
        source_analysis_version_id: "av-1",
        shots: [shot],
      },
    });
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    await screen.findByText(/已拆解/);
    fireEvent.click(screen.getByText("stub-确认源画面"));
    const candidate = screen.getByText("stub-确认置换首帧");
    expect(candidate).not.toHaveAttribute("data-shot-card");
    expect(candidate).not.toHaveAttribute("data-blocked");
    fireEvent.change(screen.getByLabelText("s1 动作"), {
      target: { value: "庭院里的人物向前走" },
    });
    expect(candidate).toHaveAttribute("data-blocked");
    fireEvent.click(screen.getByRole("button", { name: "保存为自定义" }));
    expect(candidate).toHaveAttribute("data-blocked");
    await waitFor(() =>
      expect(candidate).toHaveAttribute("data-shot-card", "scv-manual"),
    );
    expect(candidate).not.toHaveAttribute("data-blocked");
    fireEvent.click(screen.getByText("stub-切换源画面"));
    expect(candidate).not.toHaveAttribute("data-shot-card");
    expect(value.patchDraft).toHaveBeenCalledWith(
      expect.objectContaining({ sourceFrameTimestampSeconds: 2.5 }),
    );
    fireEvent.click(screen.getByText("stub-未知时间源画面"));
    expect(candidate).not.toHaveAttribute("data-shot-card");
    expect(value.patchDraft).toHaveBeenCalledWith(
      expect.objectContaining({ sourceFrameTimestampSeconds: undefined }),
    );
    expect(replicaApi.selectCharacterReferences).not.toHaveBeenCalled();
  });

  it("恢复分镜问题，保存拒绝显示新问题，修正保存后清除提醒", async () => {
    const value = replicaStudio();
    value.state.storyboardReviewProjectId = "project-1";
    mockAnalysisSuccess({ existingShotCards: true });
    replicaApi.getLatestProjectShotCards.mockResolvedValue({
      id: "scv-conflict",
      payload: {
        source_analysis_version_id: "av-1",
        duration_seconds: 8,
        shots: [shot],
        consistency_issues: [
          {
            code: "MOTION_CONFLICT",
            shot_id: "s1",
            message: "人物运动状态与动作矛盾",
          },
        ],
      },
    });
    replicaApi.saveShotCards.mockRejectedValueOnce(
      Object.assign(new Error("请修正分镜后保存"), {
        consistencyIssues: [
          {
            code: "CAMERA_CONFLICT",
            shot_id: "s1",
            message: "运镜方式仍有冲突",
          },
        ],
      }),
    );
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    expect(
      await screen.findByText(/s1：人物运动状态与动作矛盾/),
    ).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("s1 动作"), {
      target: { value: "人物走向门口" },
    });
    fireEvent.click(screen.getByRole("button", { name: "保存分镜" }));
    expect(await screen.findByText(/s1：运镜方式仍有冲突/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "保存分镜" }));
    await waitFor(() =>
      expect(screen.queryByText(/分镜待确认/)).not.toBeInTheDocument(),
    );
    expect(value.notify).toHaveBeenCalledWith(
      "分镜已保存，自动复刻将在检查通过后继续。",
    );
  });

  it("全片台词待确认时无需改字也可保存核对后的分镜", async () => {
    const value = replicaStudio();
    value.state.storyboardReviewProjectId = "project-1";
    mockAnalysisSuccess();
    replicaApi.getLatestProjectShotCards.mockResolvedValue({
      id: "scv-review",
      payload: {
        source_analysis_version_id: "av-1",
        duration_seconds: 8,
        shots: [shot],
        consistency_issues: [
          {
            code: "SPOKEN_SCRIPT_CONFLICT",
            shot_id: "",
            message: "请核对分段台词与全片文案",
          },
        ],
      },
    });
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    await screen.findByText("请核对分段台词与全片文案");
    const save = screen.getByRole("button", { name: "保存分镜" });
    expect(save).toBeEnabled();
    fireEvent.click(save);
    await waitFor(() =>
      expect(replicaApi.saveShotCards).toHaveBeenCalledWith("av-1", [shot]),
    );
    await waitFor(() =>
      expect(value.notify).toHaveBeenCalledWith(
        "分镜已保存，自动复刻将在检查通过后继续。",
      ),
    );
  });

  function mockAnalysisSuccess(
    options: {
      existingShotCards?: boolean;
      consistencyIssues?: Array<{
        code: string;
        shot_id?: string;
        message: string;
      }>;
    } = {},
  ) {
    replicaApi.startVideoAnalysis.mockResolvedValue({
      id: "task-1",
      status: "RUNNING",
    });
    replicaApi.waitForAnalysisTask.mockResolvedValue({
      id: "task-1",
      status: "SUCCEEDED",
    });
    replicaApi.getLatestProjectShotCards.mockResolvedValue({
      id: options.existingShotCards ? "scv-existing" : "scv-1",
      payload: {
        source_analysis_version_id: "av-1",
        duration_seconds: 8,
        shots: [shot],
        ...(options.consistencyIssues
          ? { consistency_issues: options.consistencyIssues }
          : {}),
      },
    });
    replicaApi.getLatestProjectAnalysis.mockResolvedValue({
      id: "av-1",
      payload: {
        analysis: {
          summary: "庭院复刻",
          duration_seconds: 8,
          original_script: "这栋房子的采光设计非常好",
          shots: [shot],
        },
      },
    });
    replicaApi.saveShotCards.mockResolvedValue({
      id: "scv-1",
      payload: {
        source_analysis_version_id: "av-1",
        duration_seconds: 4,
        shots: [shot],
      },
    });
  }

  it("保存后显示服务端按事实重新派生的分镜，后续复制也使用已保存结果", async () => {
    const value = replicaStudio();
    mockAnalysisSuccess();
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText: vi.fn().mockResolvedValue(undefined) },
    });
    replicaApi.saveShotCards.mockResolvedValue({
      id: "scv-normalized",
      payload: {
        source_analysis_version_id: "av-1",
        duration_seconds: 8,
        shots: [{ ...shot, action: "已按事实同步的行走动作" }],
      },
    });
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    await screen.findByText(/已拆解/);
    fireEvent.change(screen.getByLabelText("s1 动作"), {
      target: { value: "待保存的动作描述" },
    });
    fireEvent.click(screen.getByRole("button", { name: "保存为自定义" }));
    await waitFor(() =>
      expect(screen.getByLabelText("s1 动作")).toHaveValue(
        "已按事实同步的行走动作",
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "复制分镜表" }));
    await waitFor(() =>
      expect(navigator.clipboard.writeText).toHaveBeenCalledWith(
        expect.stringContaining("已按事实同步的行走动作"),
      ),
    );
  });

  it("恢复校对通过的新事实后，人工修改使展示和复制中的旧校对失效，保存保留主体事实", async () => {
    const value = replicaStudio();
    mockAnalysisSuccess();
    const original = sampleFactsShot();
    const savedShot = sampleFactsShot();
    savedShot.facts.actions[0].gait = "RUNNING";
    savedShot.facts.evidence[0].status = "STALE";
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText: vi.fn().mockResolvedValue(undefined) },
    });
    replicaApi.getLatestProjectShotCards.mockResolvedValue({
      id: "scv-facts",
      payload: {
        source_analysis_version_id: "av-1",
        duration_seconds: 4,
        shots: [original],
        source_review: { status: "PASSED", attempted: true, issues: [] },
      },
    });
    replicaApi.saveShotCards.mockResolvedValue({
      id: "scv-facts-edited",
      payload: {
        source_analysis_version_id: "av-1",
        duration_seconds: 4,
        shots: [savedShot],
        source_review: {
          status: "INCOMPLETE",
          attempted: false,
          issues: [
            {
              code: "SOURCE_REVIEW_STALE",
              shot_id: "s1",
              message: "人工修改的动作尚待核对",
            },
          ],
        },
      },
    });
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    await screen.findByText("原片校对已通过");
    fireEvent.change(screen.getByLabelText("s1 p1 步态"), {
      target: { value: "RUNNING" },
    });
    expect(
      screen.getByRole("status", { name: "原片校对状态" }),
    ).toHaveTextContent("分镜已修改");
    fireEvent.click(screen.getByRole("button", { name: "复制分镜表" }));
    await waitFor(() =>
      expect(navigator.clipboard.writeText).toHaveBeenCalled(),
    );
    const copied = vi.mocked(navigator.clipboard.writeText).mock.calls[0][0];
    expect(copied).toContain('"code":"SOURCE_REVIEW_STALE"');
    expect(copied).not.toContain('"status":"PASSED"');
    fireEvent.click(screen.getByRole("button", { name: "保存为自定义" }));
    await waitFor(() =>
      expect(replicaApi.saveShotCards).toHaveBeenCalledWith("av-1", [
        expect.objectContaining({ facts: savedShot.facts }),
      ]),
    );
    expect(
      await screen.findByText("s1：人工修改的动作尚待核对"),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("s1 p1 步态")).toHaveValue("RUNNING");
    expect(original.facts.evidence[0].status).toBe("CURRENT");
  });

  it("损坏初稿可修正当前段结构并提交保存，无需重新拆解", async () => {
    const value = replicaStudio();
    mockAnalysisSuccess();
    const valid = sampleFactsShot();
    replicaApi.getLatestProjectShotCards.mockResolvedValue({
      id: "scv-broken-facts",
      payload: {
        source_analysis_version_id: "av-1",
        duration_seconds: 4,
        shots: [{ ...valid, facts: { broken: "保留初稿" } }],
        consistency_issues: [
          {
            code: "FACTS_SCHEMA_INVALID",
            shot_id: "s1",
            message: "结构化记录需修正",
          },
        ],
      },
    });
    replicaApi.saveShotCards.mockResolvedValue({
      id: "scv-fixed-facts",
      payload: {
        source_analysis_version_id: "av-1",
        duration_seconds: 4,
        shots: [valid],
        consistency_issues: [],
      },
    });
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    await screen.findByText("修正结构化记录");
    fireEvent.click(screen.getByText("修正结构化记录"));
    fireEvent.change(screen.getByLabelText("s1 结构化记录修正"), {
      target: { value: JSON.stringify(valid.facts) },
    });
    fireEvent.click(screen.getByRole("button", { name: "采用修正记录" }));
    fireEvent.click(screen.getByRole("button", { name: "保存为自定义" }));
    await waitFor(() =>
      expect(replicaApi.saveShotCards).toHaveBeenCalledWith("av-1", [
        expect.objectContaining({
          facts: expect.objectContaining({
            schema_version: "storyboard.facts.v1",
            evidence: expect.arrayContaining([
              expect.objectContaining({ status: "STALE" }),
            ]),
          }),
        }),
      ]),
    );
    await waitFor(() =>
      expect(
        screen.queryByText("s1：结构化记录需修正"),
      ).not.toBeInTheDocument(),
    );
    expect(screen.getByLabelText("s1 p1 位移")).toHaveValue("MOVING");
    expect(replicaApi.startVideoAnalysis).not.toHaveBeenCalled();
  });

  it("核对并保存路人动作时主要主体始终不变", async () => {
    const value = replicaStudio();
    mockAnalysisSuccess();
    const original = sampleFactsShot();
    replicaApi.getLatestProjectShotCards.mockResolvedValue({
      id: "scv-two-subjects",
      payload: {
        source_analysis_version_id: "av-1",
        duration_seconds: 4,
        shots: [original],
      },
    });
    const saved = sampleFactsShot();
    saved.facts.actions.push({
      subject_id: "p2",
      translation: "UNKNOWN",
      gait: "UNKNOWN",
      turning: "UNKNOWN",
      gesture: "GESTURING",
      direction: "unknown",
      path: "",
      hand_detail: "",
    });
    replicaApi.saveShotCards.mockResolvedValue({
      id: "scv-bystander-edited",
      payload: {
        source_analysis_version_id: "av-1",
        duration_seconds: 4,
        shots: [saved],
      },
    });
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    await screen.findByLabelText("s1 核对主体");
    fireEvent.change(screen.getByLabelText("s1 核对主体"), {
      target: { value: "p2" },
    });
    expect(screen.getByRole("button", { name: "保存为自定义" })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("s1 p2 局部手势"), {
      target: { value: "GESTURING" },
    });
    expect(screen.getByLabelText("s1 主要主体")).toHaveValue("p1");
    fireEvent.click(screen.getByRole("button", { name: "保存为自定义" }));
    await waitFor(() =>
      expect(replicaApi.saveShotCards).toHaveBeenCalledWith("av-1", [
        expect.objectContaining({
          facts: expect.objectContaining({
            primary_subject_id: "p1",
            actions: saved.facts.actions,
          }),
        }),
      ]),
    );
    expect(screen.getByLabelText("s1 主要主体")).toHaveValue("p1");
  });

  it.each(["分镜修正后的台词", ""])(
    "恢复项目以最新分镜原文为准，包括显式空串：%j",
    async (original) => {
      const value = replicaStudio();
      mockAnalysisSuccess();
      replicaApi.getLatestProjectShotCards.mockResolvedValue({
        id: "scv-reviewed",
        payload: {
          source_analysis_version_id: "av-1",
          duration_seconds: 8,
          original_script: original,
          shots: [{ ...shot, spoken_text: original }],
        },
      });
      useStudio.mockReturnValue(value);
      render(<ReplicaPage />);

      await waitFor(() =>
        expect(value.patchDraft).toHaveBeenCalledWith(
          expect.objectContaining({
            script: expect.objectContaining({ original, text: original }),
          }),
        ),
      );
    },
  );

  it("历史恢复不把旧来源镜头卡混入最新分析的分镜与原文", async () => {
    const value = replicaStudio();
    mockAnalysisSuccess();
    const latestShot = {
      ...shot,
      shot_id: "new-s1",
      action: "最新分析中的动作",
      spoken_text: "最新原文",
    };
    replicaApi.getLatestProjectAnalysis.mockResolvedValue({
      id: "av-new",
      payload: {
        analysis: {
          summary: "最新分析",
          duration_seconds: 8,
          original_script: "最新原文",
          visual_style: "最新风格",
          shots: [latestShot],
          consistency_issues: [
            { code: "NEW_ISSUE", shot_id: "new-s1", message: "请核对新分镜" },
          ],
        },
      },
    });
    replicaApi.getLatestProjectShotCards.mockResolvedValue({
      id: "scv-old",
      payload: {
        source_analysis_version_id: "av-old",
        duration_seconds: 8,
        original_script: "旧卡原文",
        visual_style: "旧卡风格",
        shots: [shot],
        consistency_issues: [
          { code: "OLD_ISSUE", shot_id: "s1", message: "旧卡问题" },
        ],
      },
    });
    const writeText = vi.fn(async (_text: string) => {});
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);

    expect(await screen.findByLabelText("new-s1 动作")).toHaveValue(
      "最新分析中的动作",
    );
    expect(screen.getByText(/请核对新分镜/)).toBeInTheDocument();
    expect(screen.queryByText(/旧卡问题/)).toBeNull();
    expect(screen.queryByText("已保存为自定义 ✓")).toBeNull();
    expect(value.patchDraft).toHaveBeenCalledWith(
      expect.objectContaining({
        script: expect.objectContaining({
          original: "最新原文",
          text: "最新原文",
        }),
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "复制分镜表" }));
    expect(writeText).toHaveBeenCalledWith(expect.stringContaining("最新风格"));
    expect(writeText.mock.calls[0]?.[0]).not.toContain("旧卡风格");
    fireEvent.click(screen.getByRole("button", { name: "保存为自定义" }));
    await waitFor(() =>
      expect(replicaApi.saveShotCards).toHaveBeenCalledWith("av-new", [
        latestShot,
      ]),
    );
  });

  it("拆解完成返回旧来源镜头卡时不写入任何旧卡内容", async () => {
    const value = replicaStudio();
    mockAnalysisSuccess();
    replicaApi.getLatestProjectShotCards
      .mockResolvedValueOnce(null)
      .mockResolvedValue({
        id: "scv-old",
        payload: {
          source_analysis_version_id: "av-old",
          duration_seconds: 8,
          original_script: "旧卡原文",
          shots: [{ ...shot, action: "旧卡动作" }],
          consistency_issues: [{ code: "OLD_ISSUE", message: "旧卡问题" }],
        },
      });
    mockReplicaWorkspace(value);
    render(<ReplicaPage />);
    await waitFor(() =>
      expect(screen.queryByText(/正在读取已保存/)).toBeNull(),
    );
    fireEvent.click(screen.getByRole("button", { name: "启动 AI 拆解" }));
    expect(await screen.findByText(/分镜尚未就绪/)).toBeInTheDocument();
    expect(screen.queryByDisplayValue("旧卡动作")).toBeNull();
    expect(screen.queryByText(/旧卡问题/)).toBeNull();
    expect(value.patchDraft).not.toHaveBeenCalledWith(
      expect.objectContaining({
        script: expect.objectContaining({ original: "旧卡原文" }),
      }),
    );
    expect(value.notify).not.toHaveBeenCalledWith(
      "拆解完成。请确认文案和置换首帧，再合成最终提示词。",
    );
  });

  it.each(["保存时修正的台词", ""])(
    "保存分镜后同步未改写口播，空串不回退旧分析：%j",
    async (original) => {
      const value = replicaStudio();
      value.state.draft.script = {
        ...value.state.draft.script,
        original: "之前的原文",
        text: "之前的原文",
        confirmed: false,
      };
      mockAnalysisSuccess();
      replicaApi.saveShotCards.mockResolvedValue({
        id: "scv-reviewed",
        payload: {
          source_analysis_version_id: "av-1",
          duration_seconds: 8,
          original_script: original,
          shots: [{ ...shot, spoken_text: original }],
        },
      });
      useStudio.mockReturnValue(value);
      render(<ReplicaPage />);
      fireEvent.change(await screen.findByLabelText("s1 原口播"), {
        target: { value: original },
      });
      vi.mocked(value.patchDraft).mockClear();
      fireEvent.click(screen.getByRole("button", { name: "保存为自定义" }));

      await waitFor(() =>
        expect(value.patchDraft).toHaveBeenCalledWith(
          expect.objectContaining({
            script: expect.objectContaining({
              original,
              text: original,
              confirmed: false,
            }),
            scriptEdited: false,
          }),
        ),
      );
    },
  );

  async function prepareFinalReplica() {
    replicaApi.createScriptVersion.mockResolvedValue({ id: "script-final" });
    replicaApi.compileGenerationPrompt.mockResolvedValue({
      id: "prompt-final",
      payload: { prompt_text: "最终新稿" },
    });
    const confirmScript = screen.queryByRole("button", { name: /^确认$/ });
    if (confirmScript) fireEvent.click(confirmScript);
    const compression = screen.queryByLabelText(/内容压缩到/);
    if (compression) fireEvent.click(compression);
    const openingAction = screen.queryByLabelText("开场衔接");
    if (openingAction)
      fireEvent.change(openingAction, {
        target: { value: "从当前确认首帧自然衔接到原视频动作。" },
      });
    fireEvent.click(screen.getByRole("button", { name: "合成最终提示词" }));
    await waitFor(() =>
      expect(replicaApi.compileGenerationPrompt).toHaveBeenCalled(),
    );
    const adopt = screen.queryByRole("button", { name: "采用这份最终稿" });
    if (adopt) fireEvent.click(adopt);
    // ⑧ 就绪徽标与 PromptEditor 状态行都含「已就绪」，这里只要求出现其一。
    await waitFor(() =>
      expect(screen.getAllByText(/已就绪/).length).toBeGreaterThan(0),
    );
  }

  it("合成最终提示词时按草稿的时长逐秒下发，不再折叠成 4 或 15", async () => {
    // 回归：早期 H3 只支持 4/15 两档，前端因此把 4–15 的选择压成
    // `duration <= 9 ? 4 : 15`。PR #160 把契约放开到每秒一档后这个映射就
    // 过期了——默认 8 秒会被悄悄发成 4 秒，用户选 12 秒会变成 15 秒，中间值
    // 永远拿不到。复刻流的取值域仍与源片一致（≤15 秒）；16–30 秒是独立创作
    // 长档专用（output_duration_seconds 契约现为 ge=4, le=30）。
    const value = replicaStudio();
    value.state = {
      ...value.state,
      draft: { ...value.state.draft, duration: 8 },
    };
    mockReplicaWorkspace(value);
    mockAnalysisSuccess();
    render(<ReplicaPage />);
    await screen.findByText(/已拆解/);
    await prepareFinalReplica();

    expect(replicaApi.compileGenerationPrompt).toHaveBeenCalledWith(
      "project-1",
      expect.objectContaining({ output_duration_seconds: 8 }),
    );
  });

  it("768P 长档启用时 20 秒素材按 20 秒编译，不误触压缩门禁", async () => {
    // 回归：终稿编译入口（finalInput）曾漏带时长上限参数，
    // normalizeCustomerDuration 按默认 15 钳制——768P 长档启用后 20 秒素材
    // 会被按 15 秒编译，并误报「源视频长于目标时长」的压缩确认。
    // 终稿编译必须与草稿对齐同源使用 capabilities 推导的上限。
    const value = replicaStudio();
    value.videoCapabilitiesStatus = "ready";
    value.videoCapabilities = {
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
    const longShot = { ...shot, end_time: 20 };
    value.state = {
      ...value.state,
      draft: { ...value.state.draft, duration: 20 },
    };
    replicaApi.startVideoAnalysis.mockResolvedValue({
      id: "task-1",
      status: "RUNNING",
    });
    replicaApi.waitForAnalysisTask.mockResolvedValue({
      id: "task-1",
      status: "SUCCEEDED",
    });
    replicaApi.getLatestProjectShotCards.mockResolvedValue({
      id: "scv-1",
      payload: {
        source_analysis_version_id: "av-1",
        duration_seconds: 20,
        shots: [longShot],
      },
    });
    replicaApi.getLatestProjectAnalysis.mockResolvedValue({
      id: "av-1",
      payload: {
        analysis: {
          summary: "庭院复刻",
          duration_seconds: 20,
          original_script: "这栋房子的采光设计非常好",
          shots: [longShot],
        },
      },
    });
    replicaApi.saveShotCards.mockResolvedValue({
      id: "scv-1",
      payload: {
        source_analysis_version_id: "av-1",
        duration_seconds: 20,
        shots: [longShot],
      },
    });
    mockReplicaWorkspace(value);
    render(<ReplicaPage />);
    await screen.findByText(/已拆解/);
    await prepareFinalReplica();

    expect(replicaApi.compileGenerationPrompt).toHaveBeenCalledWith(
      "project-1",
      expect.objectContaining({ output_duration_seconds: 20 }),
    );
    // 源 20 秒 ≤ 目标 20 秒：压缩确认不应出现。
    expect(screen.queryByLabelText(/内容压缩到/)).toBeNull();
  });

  it("2K 恒 15：20 秒源仍按 15 秒编译并要求压缩确认", async () => {
    // 2K 的 15 秒上限是上游契约，价目启用也不放开；对齐 effect 会把草稿
    // 钳回 15，终稿编译同口径，压缩确认照常出现——这条钉住「2K 不受长档影响」。
    const value = replicaStudio();
    const longShot = { ...shot, end_time: 20 };
    value.state = {
      ...value.state,
      draft: { ...value.state.draft, duration: 20, resolution: "2K" },
    };
    replicaApi.startVideoAnalysis.mockResolvedValue({
      id: "task-1",
      status: "RUNNING",
    });
    replicaApi.waitForAnalysisTask.mockResolvedValue({
      id: "task-1",
      status: "SUCCEEDED",
    });
    replicaApi.getLatestProjectShotCards.mockResolvedValue({
      id: "scv-1",
      payload: {
        source_analysis_version_id: "av-1",
        duration_seconds: 20,
        shots: [longShot],
      },
    });
    replicaApi.getLatestProjectAnalysis.mockResolvedValue({
      id: "av-1",
      payload: {
        analysis: {
          summary: "庭院复刻",
          duration_seconds: 20,
          original_script: "这栋房子的采光设计非常好",
          shots: [longShot],
        },
      },
    });
    replicaApi.saveShotCards.mockResolvedValue({
      id: "scv-1",
      payload: {
        source_analysis_version_id: "av-1",
        duration_seconds: 20,
        shots: [longShot],
      },
    });
    mockReplicaWorkspace(value);
    render(<ReplicaPage />);
    await screen.findByText(/已拆解/);
    await prepareFinalReplica();

    expect(replicaApi.compileGenerationPrompt).toHaveBeenCalledWith(
      "project-1",
      expect.objectContaining({ output_duration_seconds: 15 }),
    );
  });

  it("离开内容配置后迟到拆解回执不写入当前草稿", async () => {
    const value = replicaStudio();
    mockAnalysisSuccess();
    let finish!: (result: unknown) => void;
    replicaApi.waitForAnalysisTask.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    useStudio.mockReturnValue(value);
    const view = render(<ReplicaPage />);
    await screen.findByRole("button", { name: "重新拆解" });
    fireEvent.click(screen.getByRole("button", { name: "重新拆解" }));
    // 已有拆解结果：先弹去重确认，弹窗内选「重新拆解」才真正发起。
    const dedupe = await screen.findByRole("dialog", {
      name: "已有拆解结果",
    });
    fireEvent.click(within(dedupe).getByRole("button", { name: "重新拆解" }));
    await waitFor(() => expect(finish).toBeDefined());
    view.unmount();
    vi.mocked(value.patchDraft).mockClear();
    finish({ id: "task-1", status: "SUCCEEDED" });
    await Promise.resolve();
    await Promise.resolve();
    expect(value.patchDraft).not.toHaveBeenCalled();
  });

  it("拆解遇到积分不足时打开钱包侧栏，不让用户自己找充值入口", async () => {
    const value = replicaStudio();
    replicaApi.startVideoAnalysis.mockRejectedValueOnce(
      Object.assign(new Error("积分不足，本次需要 5 积分。"), {
        code: "INSUFFICIENT_CREDITS",
      }),
    );
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    fireEvent.click(screen.getByRole("button", { name: "启动 AI 拆解" }));

    // 服务端文案原样透传，用户看得到还差多少。
    await waitFor(() =>
      expect(value.notify).toHaveBeenCalledWith("积分不足，本次需要 5 积分。"),
    );
    expect(value.openLive).toHaveBeenCalledWith("wallet");
    expect(screen.getByRole("alert")).toHaveTextContent(
      "积分不足，本次需要 5 积分。",
    );
  });

  it("先显示参考视频时长，按任务状态推进并一起显示镜头数、时间和分镜", async () => {
    const value = replicaStudio();
    value.state.draft = {
      ...createState("replica").draft,
      projectId: "project-1",
      sourceAssetId: "asset-1",
    };
    value.data.projects[0].analysis_status = "NOT_READY";
    replicaApi.resolveMaterials.mockResolvedValueOnce({
      items: [{ asset_id: "asset-1", duration_seconds: 12.4 }],
    });
    replicaApi.startVideoAnalysis.mockResolvedValueOnce({
      id: "task-wait",
      status: "PENDING",
    });
    let publishStatus!: (task: { id: string; status: string }) => void;
    let completeTask!: (task: unknown) => void;
    replicaApi.waitForAnalysisTask.mockImplementationOnce(
      (_id, update) =>
        new Promise((resolve) => {
          publishStatus = update;
          completeTask = resolve;
        }),
    );
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);

    expect(await screen.findByText("12.4 秒")).toBeInTheDocument();
    expect(screen.getByText("先完成视频拆解")).toBeInTheDocument();
    expect(screen.queryByRole("textbox", { name: "口播文案" })).toBeNull();
    expect(replicaApi.startVideoAnalysis).not.toHaveBeenCalled();

    const createdAt = "2026-11-25T04:30:00Z";
    replicaApi.getLatestProjectAnalysis.mockResolvedValueOnce({
      id: "fresh-analysis",
      created_at: createdAt,
      payload: {},
    });
    let deliverShots!: (version: unknown) => void;
    replicaApi.getLatestProjectShotCards.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          deliverShots = resolve;
        }),
    );
    fireEvent.click(screen.getByRole("button", { name: "启动 AI 拆解" }));
    const progress = screen.getByRole("progressbar", { name: "拆解进度" });
    await screen.findByText("拆解任务已排队，等待开始");
    expect(progress).toHaveAttribute("aria-valuenow", "0");
    expect(screen.getByRole("timer")).toHaveTextContent("已等待");

    act(() => publishStatus({ id: "task-wait", status: "RUNNING" }));
    expect(progress).toHaveAttribute("aria-valuenow", "1");
    expect(progress).toHaveAttribute(
      "aria-valuetext",
      "正在分析视频画面与口播",
    );
    expect(screen.getByText("等待视频拆解完成")).toBeInTheDocument();

    await act(async () =>
      completeTask({ id: "task-wait", status: "SUCCEEDED" }),
    );
    expect(progress).toHaveAttribute("aria-valuenow", "2");
    expect(screen.getByText("12.4 秒")).toBeInTheDocument();
    expect(screen.getByText("等待结果")).toBeInTheDocument();
    expect(screen.getByText("完成后更新")).toBeInTheDocument();
    expect(screen.queryByTitle(createdAt)).toBeNull();
    expect(screen.queryByText(/分镜表 ·/)).toBeNull();

    await act(async () =>
      deliverShots({
        id: "fresh-shots",
        payload: {
          source_analysis_version_id: "fresh-analysis",
          shots: [shot],
        },
      }),
    );
    expect(progress).toHaveAttribute("aria-valuenow", "3");
    expect(screen.getByText("1 个")).toBeInTheDocument();
    expect(screen.getByTitle(createdAt)).toBeInTheDocument();
    expect(screen.getByText(/分镜表 · 1 个镜头/)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "stub-选择人物" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("textbox", { name: "口播文案" }),
    ).toBeInTheDocument();
    expect(replicaApi.startVideoAnalysis).toHaveBeenCalledTimes(1);
  });

  it("拆解的其他失败不打开钱包侧栏", async () => {
    const value = replicaStudio();
    replicaApi.startVideoAnalysis.mockRejectedValueOnce(
      new Error("来源视频已失效，请重新上传"),
    );
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    fireEvent.click(screen.getByRole("button", { name: "启动 AI 拆解" }));

    await waitFor(() =>
      expect(value.notify).toHaveBeenCalledWith("来源视频已失效，请重新上传"),
    );
    expect(value.openLive).not.toHaveBeenCalled();
  });

  it("拆解失败卡片带「任务编号 + 问题编号」，客服可直查", async () => {
    // P1-4：用户报障时只拿得出这两串号；卡片必须自带，不能让人先反查日志。
    const value = replicaStudio();
    replicaApi.startVideoAnalysis.mockResolvedValueOnce({
      id: "task-ref",
      status: "PENDING",
    });
    replicaApi.waitForAnalysisTask.mockRejectedValueOnce(
      Object.assign(new Error("视频拆解失败，请稍后重新拆解。"), {
        code: "ANALYSIS_PROVIDER_FAILED",
        taskId: "task-ref",
        requestId: "req-support-42",
      }),
    );
    replicaApi.getAnalysisTask.mockResolvedValue({
      id: "task-ref",
      status: "FAILED",
    });
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    fireEvent.click(screen.getByRole("button", { name: "启动 AI 拆解" }));

    const expected =
      "视频拆解失败，请稍后重新拆解。（任务编号：task-ref；问题编号：req-support-42）";
    await waitFor(() => expect(value.notify).toHaveBeenCalledWith(expected));
    expect(screen.getByRole("alert")).toHaveTextContent(expected);
  });

  it("拆解已完成但没有分镜时，重新拆解强制新建任务而不复用旧任务", async () => {
    // 回归：视频过短 / 无有效镜头时任务 SUCCEEDED 却不落分镜。旧逻辑把
    // 「重新拆解」判定为复用已完成的旧任务（getAnalysisTask），用户既拿不到
    // 分镜、也点不动第二次拆解，陷入死循环；现在只有任务仍在排队 / 运行中
    // 才复用，其余情况一律带 force 新建。
    const value = replicaStudio();
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        analysisTaskId: "task-done",
        analysisTaskStatus: "SUCCEEDED",
      },
    };
    mockAnalysisSuccess();
    replicaApi.getLatestProjectShotCards.mockResolvedValue({
      id: "scv-empty",
      payload: {
        source_analysis_version_id: "av-1",
        duration_seconds: 8,
        shots: [],
      },
    });
    replicaApi.getLatestProjectAnalysis.mockResolvedValue({
      id: "av-1",
      payload: {
        analysis: {
          summary: "",
          duration_seconds: 8,
          original_script: "",
          shots: [],
        },
      },
    });
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    fireEvent.click(
      await screen.findByRole("button", { name: "启动 AI 拆解" }),
    );

    await waitFor(() =>
      expect(replicaApi.startVideoAnalysis).toHaveBeenCalledWith(
        "project-1",
        "asset-1",
        undefined,
        true,
      ),
    );
    await waitFor(() =>
      expect(value.notify).toHaveBeenCalledWith(
        "拆解完成。请确认文案和置换首帧，再合成最终提示词。",
      ),
    );
    expect(replicaApi.getAnalysisTask).not.toHaveBeenCalled();
  });

  it("首帧置换前显示短提示，选定首帧后在同页展示最终合成", async () => {
    const value = replicaStudio();
    value.state.draft.firstFrameId = undefined;
    mockAnalysisSuccess();
    useStudio.mockReturnValue(value);
    const view = render(<ReplicaPage />);
    fireEvent.click(screen.getByRole("button", { name: "启动 AI 拆解" }));
    await screen.findAllByDisplayValue(/院落/);
    expect(
      screen.getByRole("heading", { name: "2 首帧置换" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "合成最终提示词" })).toBeNull();
    expect(screen.queryByLabelText("最终提示词")).toBeNull();
    expect(
      screen.getByText("请先完成首帧置换并选定图片，再合成最终提示词。"),
    ).toBeInTheDocument();
    value.state.draft = {
      ...value.state.draft,
      firstFrameId: "confirmed-frame",
    };
    view.rerender(<ReplicaPage />);
    expect(
      screen.getByRole("button", { name: "合成最终提示词" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "存入我的提示词" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "去 AI 视频创作" }),
    ).toBeDisabled();
  });

  it("切项目后忽略迟到的分镜保存", async () => {
    const value = replicaStudio();
    mockSavedReplicaVersions();
    let finishSave: ((value: { id: string }) => void) | undefined;
    replicaApi.saveShotCards.mockImplementation(
      () =>
        new Promise((resolve) => {
          finishSave = resolve;
        }),
    );
    useStudio.mockReturnValue(value);
    const view = render(<ReplicaPage />);
    const action = await screen.findByLabelText("s1 动作");
    fireEvent.change(action, { target: { value: "新动作" } });

    fireEvent.click(screen.getByRole("button", { name: "保存为自定义" }));
    value.state = {
      ...value.state,
      draft: { ...value.state.draft, projectId: "project-2" },
    };
    value.data.projects.push({
      ...value.data.projects[0],
      id: "project-2",
      name: "项目 2",
    });
    view.rerender(<ReplicaPage />);
    finishSave?.({ id: "late-shot-version" });
    await Promise.resolve();
    expect(value.notify).not.toHaveBeenCalledWith("分镜已保存。");
  });

  it("分镜有未保存修改时重新拆解先确认，取消则不发起", async () => {
    // 回归：重新拆解完成会整体 setShots 覆盖分镜表并清掉 dirty，本地手改的
    // 镜头（动作、口播等）会被静默替换；点击入口此前不看 shotsDirty。
    const value = replicaStudio();
    mockSavedReplicaVersions();
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(false);
    replicaApi.startVideoAnalysis.mockResolvedValue({
      id: "task-1",
      status: "RUNNING",
    });
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    await screen.findByText("已保存为自定义 ✓");
    fireEvent.change(screen.getByLabelText("s1 动作"), {
      target: { value: "本地改动的动作" },
    });

    // 已有拆解结果：去重弹窗先拦一道；弹窗内「重新拆解」后才轮到 S9 确认。
    fireEvent.click(screen.getByRole("button", { name: "重新拆解" }));
    const dedupeDialog = await screen.findByRole("dialog", {
      name: "已有拆解结果",
    });
    fireEvent.click(
      within(dedupeDialog).getByRole("button", { name: "重新拆解" }),
    );

    expect(confirmSpy).toHaveBeenCalledWith(expect.stringContaining("未保存"));
    expect(replicaApi.startVideoAnalysis).not.toHaveBeenCalled();
    // 取消后编辑原样保留，分镜没有被清空。
    expect(screen.getByLabelText("s1 动作")).toHaveValue("本地改动的动作");
  });

  it("确认放弃未保存修改后照常发起重新拆解", async () => {
    const value = replicaStudio();
    mockSavedReplicaVersions();
    vi.spyOn(window, "confirm").mockReturnValue(true);
    replicaApi.startVideoAnalysis.mockResolvedValue({
      id: "task-1",
      status: "RUNNING",
    });
    replicaApi.waitForAnalysisTask.mockResolvedValue({
      id: "task-1",
      status: "SUCCEEDED",
    });
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    await screen.findByText("已保存为自定义 ✓");
    fireEvent.change(screen.getByLabelText("s1 动作"), {
      target: { value: "本地改动的动作" },
    });

    // 已有拆解结果：去重弹窗先拦一道；弹窗内「重新拆解」后才轮到 S9 确认。
    fireEvent.click(screen.getByRole("button", { name: "重新拆解" }));
    const dedupeDialog = await screen.findByRole("dialog", {
      name: "已有拆解结果",
    });
    fireEvent.click(
      within(dedupeDialog).getByRole("button", { name: "重新拆解" }),
    );

    expect(window.confirm).toHaveBeenCalledWith(
      expect.stringContaining("未保存"),
    );
    await waitFor(() =>
      expect(replicaApi.startVideoAnalysis).toHaveBeenCalled(),
    );
    // 确认继续后流程照常走完：拆解结果覆盖分镜并回到「已保存」态。
    await screen.findByText("已保存为自定义 ✓");
  });

  it("重拆解尚未完成时不允许从旧分镜的非开场帧出图", async () => {
    const value = replicaStudio();
    mockSavedReplicaVersions();
    replicaApi.startVideoAnalysis.mockResolvedValue({
      id: "task-1",
      status: "RUNNING",
    });
    let finish!: (result: unknown) => void;
    replicaApi.waitForAnalysisTask.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    await screen.findByText("已保存为自定义 ✓");
    fireEvent.click(screen.getByText("stub-切换源画面"));
    expect(screen.getByText("stub-确认置换首帧")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "重新拆解" }));
    const dialog = await screen.findByRole("dialog", { name: "已有拆解结果" });
    fireEvent.click(within(dialog).getByRole("button", { name: "重新拆解" }));
    await waitFor(() => expect(finish).toBeDefined());
    const submit = screen.getByText("stub-确认置换首帧");
    expect(submit).toHaveAttribute(
      "data-blocked",
      expect.stringContaining("拆解"),
    );
    finish({ id: "task-1", status: "SUCCEEDED" });
    await waitFor(() => expect(submit).not.toHaveAttribute("data-blocked"));
  });

  it("同项目恢复整稿后重新拆解保留新手写稿", async () => {
    const value = replicaStudio();
    mockSavedReplicaVersions();
    mockReplicaWorkspace(value);
    const view = render(<ReplicaPage />);
    await screen.findByDisplayValue("保存的复刻 Prompt");
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        prompt: "同项目手写替换稿",
        promptEdited: true,
      },
    };
    view.rerender(<ReplicaPage />);
    mockAnalysisSuccess();
    fireEvent.click(screen.getByRole("button", { name: "重新拆解" }));
    const dialog = await screen.findByRole("dialog", { name: "已有拆解结果" });
    fireEvent.click(within(dialog).getByRole("button", { name: "重新拆解" }));
    await waitFor(() =>
      expect(value.notify).toHaveBeenCalledWith(
        expect.stringContaining("拆解完成"),
      ),
    );
    expect(value.patchDraft).not.toHaveBeenCalledWith(
      expect.objectContaining({ prompt: "" }),
    );
    expect(screen.getByLabelText("最终提示词")).toHaveValue("同项目手写替换稿");
  });

  it("重拆解切换版本时保留原取帧位置，撤销旧确认和旧合成稿，非开场也传入当前版本", async () => {
    const value = replicaStudio();
    mockSavedReplicaVersions();
    mockReplicaWorkspace(value);
    render(<ReplicaPage />);
    await screen.findByDisplayValue("保存的复刻 Prompt");
    fireEvent.click(screen.getByText("stub-切换源画面"));
    expect(value.patchDraft).toHaveBeenCalledWith(
      expect.objectContaining({ sourceFrameTimestampSeconds: 2.5 }),
    );
    fireEvent.click(screen.getByText("stub-确认置换首帧"));
    expect(screen.getByText("首帧已确认")).toBeVisible();
    vi.mocked(value.patchDraft).mockClear();
    mockAnalysisSuccess();
    fireEvent.click(screen.getByRole("button", { name: "重新拆解" }));
    const dialog = await screen.findByRole("dialog", { name: "已有拆解结果" });
    expect(dialog).toHaveTextContent("建议优先复用现有结果");
    expect(dialog).toHaveTextContent("重新拆解将按实际调用计费");
    expect(dialog).toHaveTextContent("已生成的首帧可在核对后复用");
    fireEvent.click(within(dialog).getByRole("button", { name: "重新拆解" }));
    await waitFor(() =>
      expect(value.notify).toHaveBeenCalledWith(
        expect.stringContaining("拆解完成"),
      ),
    );
    const submit = screen.getByText("stub-确认置换首帧");
    expect(submit).toHaveAttribute("data-analysis", "av-1");
    expect(submit).toHaveAttribute("data-current-shot-card", "scv-1");
    expect(submit).not.toHaveAttribute("data-shot-card");
    await waitFor(() => expect(screen.queryByText("首帧已确认")).toBeNull());
    expect(screen.queryByDisplayValue("保存的复刻 Prompt")).toBeNull();
    expect(value.patchDraft).toHaveBeenCalledWith(
      expect.objectContaining({
        firstFrameId: undefined,
        firstFrameSelectionVersionId: undefined,
        frameConfirmed: false,
      }),
    );
    expect(value.patchDraft).toHaveBeenCalledWith(
      expect.objectContaining({ finalSnapshot: undefined }),
    );
  });

  it("重新拆解成功但分镜读取失败时撤销旧稿，重试只读取结果", async () => {
    const value = replicaStudio();
    mockSavedReplicaVersions();
    mockReplicaWorkspace(value);
    render(<ReplicaPage />);
    await screen.findByDisplayValue("保存的复刻 Prompt");
    fireEvent.click(screen.getByText("stub-确认源画面"));
    fireEvent.click(screen.getByText("stub-确认置换首帧"));
    mockAnalysisSuccess();
    replicaApi.getLatestProjectShotCards.mockRejectedValueOnce(
      new Error("读取超时"),
    );
    fireEvent.click(screen.getByRole("button", { name: "重新拆解" }));
    const dialog = await screen.findByRole("dialog", { name: "已有拆解结果" });
    fireEvent.click(within(dialog).getByRole("button", { name: "重新拆解" }));
    await screen.findByText(/分镜尚未就绪/);
    expect(screen.queryByDisplayValue("保存的复刻 Prompt")).toBeNull();
    expect(value.patchDraft).toHaveBeenCalledWith(
      expect.objectContaining({
        firstFrameId: undefined,
        frameConfirmed: false,
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "重新读取拆解结果" }));
    await waitFor(() =>
      expect(value.notify).toHaveBeenCalledWith(
        expect.stringContaining("拆解完成"),
      ),
    );
    expect(replicaApi.startVideoAnalysis).toHaveBeenCalledTimes(1);
  });

  it("接回同一次已完成拆解保留已确认首帧和终稿，不另建任务", async () => {
    const value = replicaStudio();
    value.state.draft.analysisTaskId = "task-1";
    value.state.draft.analysisTaskStatus = "RUNNING";
    mockAnalysisSuccess();
    mockSavedReplicaVersions();
    replicaApi.getAnalysisTask.mockResolvedValue({
      id: "task-1",
      status: "RUNNING",
    });
    let finish!: () => void;
    replicaApi.waitForAnalysisTask.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = () => resolve({ id: "task-1", status: "SUCCEEDED" });
      }),
    );
    mockReplicaWorkspace(value);
    render(<ReplicaPage />);
    await waitFor(() =>
      expect(replicaApi.waitForAnalysisTask).toHaveBeenCalled(),
    );
    fireEvent.click(screen.getByText("stub-确认源画面"));
    fireEvent.click(screen.getByText("stub-确认置换首帧"));
    vi.mocked(value.patchDraft).mockClear();
    await act(async () => finish());
    expect(screen.getByText("首帧已确认")).toBeVisible();
    expect(screen.getByLabelText("最终提示词")).toHaveValue(
      "保存的复刻 Prompt",
    );
    expect(value.patchDraft).not.toHaveBeenCalledWith(
      expect.objectContaining({ finalSnapshot: undefined }),
    );
    expect(replicaApi.startVideoAnalysis).not.toHaveBeenCalled();
  });

  it("手写终稿修改开场衔接后再重拆解，保留手写正文", async () => {
    const value = replicaStudio();
    mockSavedReplicaVersions();
    mockReplicaWorkspace(value);
    render(<ReplicaPage />);
    await screen.findByDisplayValue("保存的复刻 Prompt");
    fireEvent.change(screen.getByLabelText("最终提示词"), {
      target: { value: "手工编辑的终稿" },
    });
    fireEvent.change(screen.getByLabelText("开场衔接"), {
      target: { value: "拉近镜头" },
    });
    mockAnalysisSuccess();
    fireEvent.click(screen.getByRole("button", { name: "重新拆解" }));
    const dialog = await screen.findByRole("dialog", { name: "已有拆解结果" });
    fireEvent.click(within(dialog).getByRole("button", { name: "重新拆解" }));
    await waitFor(() =>
      expect(value.notify).toHaveBeenCalledWith(
        expect.stringContaining("拆解完成"),
      ),
    );
    expect(screen.getByLabelText("最终提示词")).toHaveValue("手工编辑的终稿");
  });

  it("重取帧和付费出图互斥，出图结束后允许换帧和重新拆解", async () => {
    const value = replicaStudio();
    mockSavedReplicaVersions();
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    await screen.findByText("已保存为自定义 ✓");
    const refresh = screen.getByText("stub-开始取帧");
    const change = screen.getByText("stub-切换源画面");
    const analyze = screen.getByRole("button", { name: "重新拆解" });
    fireEvent.click(change);
    const submit = screen.getByText("stub-确认置换首帧");
    fireEvent.click(refresh);
    expect(submit).toHaveAttribute(
      "data-blocked",
      expect.stringContaining("源画面"),
    );
    fireEvent.click(screen.getByText("stub-结束取帧"));
    expect(submit).not.toHaveAttribute("data-blocked");
    fireEvent.click(screen.getByText("stub-开始出图"));
    expect(refresh).toBeDisabled();
    expect(change).toBeDisabled();
    expect(analyze).toBeDisabled();
    fireEvent.click(screen.getByText("stub-结束出图"));
    expect(refresh).toBeEnabled();
    expect(change).toBeEnabled();
    expect(analyze).toBeEnabled();
  });

  it("分镜没有未保存修改时重新拆解不弹确认", async () => {
    const value = replicaStudio();
    mockSavedReplicaVersions();
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(false);
    replicaApi.startVideoAnalysis.mockResolvedValue({
      id: "task-1",
      status: "RUNNING",
    });
    replicaApi.waitForAnalysisTask.mockResolvedValue({
      id: "task-1",
      status: "SUCCEEDED",
    });
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    await screen.findByText("已保存为自定义 ✓");

    fireEvent.click(screen.getByRole("button", { name: "重新拆解" }));
    // 已有拆解结果：去重弹窗先拦一道，弹窗内「重新拆解」直接发起。
    const dedupeDialog = await screen.findByRole("dialog", {
      name: "已有拆解结果",
    });
    fireEvent.click(
      within(dedupeDialog).getByRole("button", { name: "重新拆解" }),
    );

    await waitFor(() =>
      expect(replicaApi.startVideoAnalysis).toHaveBeenCalled(),
    );
    expect(confirmSpy).not.toHaveBeenCalled();
  });

  function mockSavedReplicaVersions() {
    replicaApi.getLatestProjectShotCards.mockResolvedValue({
      id: "scv-saved",
      payload: {
        source_analysis_version_id: "av-saved",
        duration_seconds: 4,
        shots: [shot],
      },
    });
    replicaApi.getLatestProjectAnalysis.mockResolvedValue({
      id: "av-saved",
      payload: {
        analysis: {
          original_script: "保存的分析原文",
          shots: [shot],
        },
      },
    });
    replicaApi.getLatestGenerationPrompt.mockResolvedValue({
      stale: false,
      stale_reasons: [],
      version: {
        id: "prompt-saved",
        version_number: 4,
        payload: { prompt_text: "保存的复刻 Prompt" },
      },
    });
    replicaApi.getLatestScriptVersion.mockResolvedValue({
      stale: false,
      stale_reasons: [],
      version: {
        id: "script-saved",
        version_number: 3,
        payload: { full_text: "保存的二创终稿" },
      },
    });
  }

  it.each([
    ["旧版合成稿", ""],
    ["手工保留的文案", "手工保留的文案"],
  ])(
    "重新进入时分镜版本已更新，作废旧快照并区分合成与手写内容（%s）",
    async (prompt, expected) => {
      const value = replicaStudio();
      mockAnalysisSuccess();
      value.state.draft = {
        ...value.state.draft,
        prompt,
        promptEdited: true,
        finalSnapshot: {
          inputKey: "old",
          versionId: "prompt-old",
          scriptVersionId: "script-old",
          shotCardVersionId: "scv-old",
          promptVersion: {
            id: "prompt-old",
            project_id: "project-1",
            asset_id: null,
            kind: "prompt",
            version_number: 1,
            created_by_user_id: "customer-1",
            created_at: "2026-11-20T00:00:00Z",
            payload: { prompt_text: "旧版合成稿" },
          },
        },
      };
      mockReplicaWorkspace(value);
      render(<ReplicaPage />);
      await screen.findByText(/已拆解/);
      expect(value.patchDraft).toHaveBeenCalledWith(
        expect.objectContaining({ finalSnapshot: undefined }),
      );
      expect(screen.getByLabelText("最终提示词")).toHaveValue(expected);
      expect(replicaApi.startVideoAnalysis).not.toHaveBeenCalled();
    },
  );

  it("恢复有效终稿草稿时不会把快照清空写回，真实修改开场才失效", async () => {
    const value = replicaStudio();
    mockSavedReplicaVersions();
    replicaApi.getLatestGenerationPrompt.mockRejectedValue(
      new Error("历史提示词暂不可用"),
    );
    const input = {
      projectId: "project-1",
      scriptText: value.state.draft.script.text,
      firstFrameAssetId: "frame-1",
      duration: 8,
      resolution: "768P" as const,
      ratio: "16:9" as const,
      shotCardVersionId: "scv-saved",
    };
    const openingAction = "先停顿看向镜头，再继续介绍庭院。";
    value.state.draft = {
      ...value.state.draft,
      sourceFrameTimestampSeconds: 1.6,
      prompt: "草稿中已确认的最终提示词",
      promptEdited: true,
      scriptEdited: true,
      finalSnapshot: {
        inputKey: replicaInputKey(input),
        versionId: "draft-final",
        scriptVersionId: "draft-script",
        shotCardVersionId: "scv-saved",
        promptVersion: {
          id: "draft-final",
          project_id: "project-1",
          asset_id: null,
          kind: "prompt",
          version_number: 1,
          created_by_user_id: "customer-1",
          created_at: "2026-11-20T00:00:00Z",
          payload: {
            opening_action: openingAction,
            timeline_policy: "preserve",
          },
        },
      },
    };
    mockReplicaWorkspace(value);
    render(<ReplicaPage />);

    await screen.findByText("已保存为自定义 ✓");
    expect(screen.getByLabelText("最终提示词")).toHaveValue(
      "草稿中已确认的最终提示词",
    );
    expect(screen.getByLabelText("开场衔接")).toHaveValue(openingAction);
    expect(screen.getByText(/^已就绪/)).toBeInTheDocument();
    expect(value.patchDraft).not.toHaveBeenCalledWith(
      expect.objectContaining({ finalSnapshot: undefined }),
    );

    fireEvent.change(screen.getByLabelText("开场衔接"), {
      target: { value: "改为先转身，再面向镜头介绍。" },
    });
    expect(value.patchDraft).toHaveBeenCalledWith({ finalSnapshot: undefined });
    expect(screen.getByText(/^待合成/)).toBeInTheDocument();
  });

  // 第一镜头不足 1 秒时，1 秒内却已到第二镜头的画面在服务端合成时同样要求开场衔接。
  // 页面把第一镜头时间窗交给最后一步按同一规则判断，客户不必先被拦一次才看到输入框。
  it("第一镜头不足 1 秒时，1 秒内却不在第一镜头的选帧提前显示开场衔接", async () => {
    const value = replicaStudio();
    const shortOpening = { ...shot, end_time: 0.5 };
    const secondShot = {
      ...shot,
      shot_id: "s2",
      start_time: 0.5,
      end_time: 8,
    };
    replicaApi.getLatestProjectShotCards.mockResolvedValue({
      id: "scv-saved",
      payload: {
        source_analysis_version_id: "av-saved",
        duration_seconds: 4,
        shots: [shortOpening, secondShot],
      },
    });
    replicaApi.getLatestProjectAnalysis.mockResolvedValue({
      id: "av-saved",
      payload: {
        analysis: {
          original_script: "保存的分析原文",
          shots: [shortOpening, secondShot],
        },
      },
    });
    value.state.draft = {
      ...value.state.draft,
      sourceFrameTimestampSeconds: 0.8,
    };
    mockReplicaWorkspace(value);
    render(<ReplicaPage />);

    await screen.findByText("已保存为自定义 ✓");
    // 分镜表到达后输入框才从「可选」变成必填，默认衔接由随后的效果填入，等它落地。
    await waitFor(() =>
      expect(screen.getByLabelText("开场衔接")).toHaveValue(
        DEFAULT_OPENING_ACTION,
      ),
    );
    expect(screen.queryByLabelText("开场衔接（可选）")).toBeNull();
  });

  it("旧指纹终稿草稿恢复历史选择时保留选中版本和人工正文", async () => {
    const value = replicaStudio();
    mockSavedReplicaVersions();
    const input = {
      projectId: "project-1",
      scriptText: value.state.draft.script.text,
      firstFrameAssetId: "frame-1",
      duration: 4,
      resolution: "768P" as const,
      ratio: "16:9" as const,
      shotCardVersionId: "scv-saved",
    };
    const finalSnapshot = {
      inputKey: replicaInputKey(input),
      versionId: "draft-final",
      scriptVersionId: "draft-script",
      shotCardVersionId: "scv-saved",
    };
    const promptVersion = {
      id: "draft-final",
      project_id: "project-1",
      asset_id: null,
      kind: "prompt",
      version_number: 1,
      created_by_user_id: "customer-1",
      created_at: "2026-11-20T00:00:00Z",
      payload: {
        final_composition: true,
        prompt_text: "服务端保存的正文",
        confirmed_script_text: input.scriptText,
        first_frame_asset_id: input.firstFrameAssetId,
        output_duration_seconds: input.duration,
        resolution: input.resolution,
        ratio: input.ratio,
        shot_card_version_id: finalSnapshot.shotCardVersionId,
        script_version_id: finalSnapshot.scriptVersionId,
        opening_action: "历史保存为先停顿看向镜头，再继续介绍。",
        timeline_policy: "scale_confirmed",
      },
    };
    replicaApi.getLatestGenerationPrompt.mockResolvedValue({
      stale: false,
      stale_reasons: [],
      version: promptVersion,
    });
    value.state.draft = {
      ...value.state.draft,
      duration: 4,
      sourceFrameTimestampSeconds: 1.6,
      prompt: "草稿中继续修改的最终提示词",
      promptEdited: true,
      scriptEdited: true,
      finalSnapshot,
    };
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);

    await waitFor(() =>
      expect(screen.getByLabelText("开场衔接")).toHaveValue(
        promptVersion.payload.opening_action,
      ),
    );
    expect(screen.getByLabelText("将 8.0 秒内容压缩到 4 秒")).toBeChecked();
    expect(screen.getByLabelText("最终提示词")).toHaveValue(
      "草稿中继续修改的最终提示词",
    );
    expect(screen.getByText(/^已就绪/)).toBeInTheDocument();
    expect(value.patchDraft).not.toHaveBeenCalledWith(
      expect.objectContaining({ finalSnapshot: expect.anything() }),
    );
    expect(value.patchDraft).not.toHaveBeenCalledWith(
      expect.objectContaining({ finalSnapshot: undefined }),
    );

    // 仅恢复选择不能把手写正文标成编译稿，否则下次分镜保存会把正文清空。
    replicaApi.saveShotCards.mockResolvedValue({ id: "scv-edited" });
    fireEvent.change(screen.getByLabelText("s1 动作"), {
      target: { value: "修改后继续缓推庭院" },
    });
    fireEvent.click(screen.getByRole("button", { name: "保存为自定义" }));
    await waitFor(() =>
      expect(value.notify).toHaveBeenCalledWith("分镜已保存。"),
    );
    expect(screen.getByLabelText("最终提示词")).toHaveValue(
      "草稿中继续修改的最终提示词",
    );
  });

  it("完整草稿直接切换项目后恢复该项目的开场与时间线选择", async () => {
    const value = replicaStudio();
    mockSavedReplicaVersions();
    const createdAt = "2026-11-25T04:30:00Z";
    replicaApi.getLatestProjectAnalysis.mockResolvedValueOnce({
      id: "av-saved",
      created_at: createdAt,
      payload: {},
    });
    replicaApi.getLatestGenerationPrompt.mockRejectedValue(
      new Error("历史提示词暂不可用"),
    );
    function savedDraft(
      projectId: string,
      openingAction: string,
      timelinePolicy: "preserve" | "scale_confirmed",
    ): StudioContextValue["state"]["draft"] {
      return {
        ...value.state.draft,
        projectId,
        duration: 4,
        sourceFrameTimestampSeconds: 1.6,
        prompt: `${projectId} 保存的正文`,
        promptEdited: true,
        scriptEdited: true,
        finalSnapshot: {
          inputKey: replicaInputKey({
            projectId,
            scriptText: value.state.draft.script.text,
            firstFrameAssetId: "frame-1",
            duration: 4,
            resolution: "768P",
            ratio: "16:9",
            shotCardVersionId: "scv-saved",
          }),
          versionId: `${projectId}-final`,
          scriptVersionId: `${projectId}-script`,
          shotCardVersionId: "scv-saved",
          promptVersion: {
            id: `${projectId}-final`,
            project_id: projectId,
            asset_id: null,
            kind: "prompt",
            version_number: 1,
            created_by_user_id: "customer-1",
            created_at: "2026-11-20T00:00:00Z",
            payload: {
              opening_action: openingAction,
              timeline_policy: timelinePolicy,
            },
          },
        },
      };
    }
    value.state.draft = savedDraft(
      "project-1",
      "项目甲保存的开场动作。",
      "scale_confirmed",
    );
    useStudio.mockReturnValue(value);
    const view = render(<ReplicaPage />);
    await screen.findByText("已保存为自定义 ✓");
    expect(screen.getByLabelText("开场衔接")).toHaveValue(
      "项目甲保存的开场动作。",
    );
    expect(screen.getByLabelText("将 8.0 秒内容压缩到 4 秒")).toBeChecked();
    expect(screen.getByTitle(createdAt)).toBeInTheDocument();

    value.data.projects.push({
      ...value.data.projects[0],
      id: "project-2",
      name: "项目乙",
    });
    // 模拟 acceptPendingRestore 整体替换草稿，首帧始终非空，不经过清空项目入口。
    value.state = {
      ...value.state,
      draft: savedDraft("project-2", "项目乙保存的开场动作。", "preserve"),
    };
    view.rerender(<ReplicaPage />);

    await waitFor(() =>
      expect(screen.getByLabelText("开场衔接")).toHaveValue(
        "项目乙保存的开场动作。",
      ),
    );
    expect(screen.getByLabelText("将 8.0 秒内容压缩到 4 秒")).not.toBeChecked();
    expect(screen.queryByTitle(createdAt)).toBeNull();
    expect(screen.getByLabelText("最终提示词")).toHaveValue(
      "project-2 保存的正文",
    );
    expect(screen.getByText(/^已就绪/)).toBeInTheDocument();
    expect(value.patchDraft).not.toHaveBeenCalledWith(
      expect.objectContaining({ finalSnapshot: undefined }),
    );
  });

  it("复刻工作台编辑终稿不重取分镜、不发起拆解或保存", async () => {
    replicaApi.saveShotCards.mockClear();
    const value = replicaStudio();
    mockSavedReplicaVersions();
    let reads = 0;
    const shots = Array.from({ length: 24 }, (_, i) => ({
      ...shot,
      shot_id: `shot-${i}`,
      start_time: i,
      end_time: i + 1,
      get composition() {
        reads++;
        return "全景，主体在左侧，背景为庭院";
      },
    }));
    replicaApi.getLatestProjectShotCards.mockResolvedValue({
      id: "scv-saved",
      payload: {
        source_analysis_version_id: "av-saved",
        duration_seconds: 24,
        shots,
      },
    });
    mockReplicaWorkspace(value);
    render(<ReplicaPage />);
    const input = await screen.findByDisplayValue("保存的复刻 Prompt");
    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenCalledWith({ duration: 15 }),
    );
    await measureStudio(
      "storyboard-24",
      (i) => {
        fireEvent.change(input, { target: { value: `复刻终稿 ${i}` } });
      },
      () => ({
        reads,
        writes: vi.mocked(value.patchDraft).mock.calls.length,
        loads: replicaApi.getLatestProjectShotCards.mock.calls.length,
      }),
    );
    expect((input as HTMLTextAreaElement).value).toMatch(/^复刻终稿/);
    expect(value.patchDraft).toHaveBeenLastCalledWith({
      prompt: (input as HTMLTextAreaElement).value,
      promptEdited: true,
    });
    expect(replicaApi.getLatestProjectShotCards).toHaveBeenCalledTimes(1);
    expect(replicaApi.startVideoAnalysis).not.toHaveBeenCalled();
    expect(replicaApi.saveShotCards).not.toHaveBeenCalled();
  });

  it.each(["文案", "提示词"])(
    "历史%s读取失败且分镜迟到，编辑后再清空以工作台最后一次写入为准",
    async (failed) => {
      const value = replicaStudio();
      mockSavedReplicaVersions();
      let resolveShots!: (value: unknown) => void;
      replicaApi.getLatestProjectShotCards.mockReturnValue(
        new Promise((resolve) => {
          resolveShots = resolve;
        }),
      );
      const read =
        failed === "文案"
          ? replicaApi.getLatestScriptVersion
          : replicaApi.getLatestGenerationPrompt;
      read.mockRejectedValue(new Error("历史内容暂不可用"));
      mockReplicaWorkspace(value);
      render(<ReplicaPage />);
      const input = await screen.findByLabelText("最终提示词");
      fireEvent.change(input, { target: { value: "本地新稿" } });
      fireEvent.change(input, { target: { value: "" } });
      resolveShots({
        id: "scv-saved",
        payload: { source_analysis_version_id: "av-saved", shots: [shot] },
      });
      await screen.findByText(/部分历史内容读取失败/);
      expect(input).toHaveValue("");
      expect(value.patchDraft).toHaveBeenLastCalledWith(
        expect.objectContaining({ prompt: "", promptEdited: true }),
      );
      expect(replicaApi.startVideoAnalysis).not.toHaveBeenCalled();
      expect(value.requestGeneration).not.toHaveBeenCalled();
    },
  );

  it("返回复刻页时自动恢复分镜、脚本与 Prompt，不重新发起拆解", async () => {
    const value = replicaStudio(3);
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        prompt: "",
        script: { ...value.state.draft.script, text: "", confirmed: false },
      },
    };
    mockSavedReplicaVersions();
    mockReplicaWorkspace(value);
    render(<ReplicaPage />);

    await waitFor(() => expect(value.patchDraft).toHaveBeenCalled());
    expect(screen.getByLabelText("最终提示词")).toHaveValue(
      "保存的复刻 Prompt",
    );
    expect(screen.queryByLabelText("复刻单条时长")).toBeNull();
    expect(screen.queryByLabelText("复刻生成数量")).toBeNull();
    expect(value.patchDraft).toHaveBeenCalledWith(
      expect.objectContaining({
        prompt: "保存的复刻 Prompt",
        script: expect.objectContaining({
          id: "script-saved",
          text: "保存的二创终稿",
          version: 3,
        }),
      }),
    );
    expect(replicaApi.startVideoAnalysis).not.toHaveBeenCalled();
  });

  it("返回复刻页时保留当前项目未保存的工作区草稿", async () => {
    const value = replicaStudio(3);
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        prompt: "尚未保存的 Prompt 编辑",
        promptEdited: true,
        script: {
          ...value.state.draft.script,
          text: "尚未保存的文案编辑",
          version: 7,
        },
        scriptEdited: true,
      },
    };
    mockSavedReplicaVersions();
    mockReplicaWorkspace(value);
    render(<ReplicaPage />);

    await waitFor(() => expect(value.patchDraft).toHaveBeenCalled());
    expect(screen.getByLabelText("最终提示词")).toHaveValue(
      "尚未保存的 Prompt 编辑",
    );
    expect(value.patchDraft).toHaveBeenCalledWith(
      expect.objectContaining({
        prompt: "尚未保存的 Prompt 编辑",
        script: expect.objectContaining({
          text: "尚未保存的文案编辑",
          version: 7,
        }),
      }),
    );
  });

  it("StrictMode 重放 effect 后仍能完成首次版本恢复", async () => {
    const value = replicaStudio(3);
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        prompt: "",
        script: { ...value.state.draft.script, text: "", confirmed: false },
      },
    };
    mockSavedReplicaVersions();
    useStudio.mockReturnValue(value);
    render(
      <StrictMode>
        <ReplicaPage />
      </StrictMode>,
    );

    await waitFor(() => expect(value.patchDraft).toHaveBeenCalled());
    expect(replicaApi.getLatestProjectShotCards).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(/正在读取已保存/)).toBeNull();
  });

  it("恢复完成后主动清空 Prompt 保留空草稿", async () => {
    const value = replicaStudio(3);
    value.state = {
      ...value.state,
      draft: { ...value.state.draft, prompt: "" },
    };
    mockSavedReplicaVersions();
    mockReplicaWorkspace(value);
    render(<ReplicaPage />);

    const textarea = await screen.findByLabelText("最终提示词");
    fireEvent.change(textarea, { target: { value: "加载期间的编辑" } });
    fireEvent.change(textarea, { target: { value: "" } });
    await waitFor(() =>
      expect(replicaApi.getLatestGenerationPrompt).toHaveBeenCalled(),
    );
    expect(textarea).toHaveValue("");
    expect(value.patchDraft).toHaveBeenLastCalledWith(
      expect.objectContaining({ prompt: "", promptEdited: true }),
    );
  });

  it("主动清空 Prompt 后离页再返回仍保留空草稿", async () => {
    const first = replicaStudio(3);
    mockSavedReplicaVersions();
    mockReplicaWorkspace(first);
    const firstView = render(<ReplicaPage />);
    const textarea = await screen.findByLabelText("最终提示词");
    fireEvent.change(textarea, { target: { value: "准备清空" } });
    fireEvent.change(textarea, { target: { value: "" } });
    expect(first.patchDraft).toHaveBeenLastCalledWith({
      prompt: "",
      promptEdited: true,
    });
    firstView.unmount();

    const reopened = replicaStudio(3);
    reopened.state = {
      ...reopened.state,
      draft: {
        ...reopened.state.draft,
        prompt: "",
        promptEdited: true,
      },
    };
    mockSavedReplicaVersions();
    mockReplicaWorkspace(reopened);
    render(<ReplicaPage />);

    await waitFor(() => expect(reopened.patchDraft).toHaveBeenCalled());
    expect(screen.getByLabelText("最终提示词")).toHaveValue("");
    expect(reopened.patchDraft).toHaveBeenCalledWith(
      expect.objectContaining({ prompt: "", promptEdited: true }),
    );
  });

  it("同项目本地文案保留标题、来源原文和主动清空内容", async () => {
    const value = replicaStudio();
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        script: {
          ...value.state.draft.script,
          title: "本地改过的作品名",
          original: "音频提取的来源原文",
          text: "",
          version: 9,
        },
        scriptEdited: true,
      },
    };
    mockSavedReplicaVersions();
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);

    await waitFor(() => expect(value.patchDraft).toHaveBeenCalled());
    expect(value.patchDraft).toHaveBeenCalledWith(
      expect.objectContaining({
        script: expect.objectContaining({
          title: "本地改过的作品名",
          original: "音频提取的来源原文",
          text: "",
          version: 9,
        }),
        scriptEdited: true,
      }),
    );
  });

  it("空态挂载后云端编辑稿迟到，版本恢复不覆盖云端 Prompt", async () => {
    const initial = replicaStudio(3);
    initial.state = {
      ...initial.state,
      draft: { ...initial.state.draft, prompt: "", promptEdited: false },
    };
    let current = initial;
    let resolveShots:
      | ((
          value: Awaited<
            ReturnType<typeof replicaApi.getLatestProjectShotCards>
          >,
        ) => void)
      | undefined;
    mockSavedReplicaVersions();
    replicaApi.getLatestProjectShotCards.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveShots = resolve;
        }),
    );
    useStudio.mockImplementation(() => current);
    const view = render(<ReplicaPage />);

    current = {
      ...initial,
      state: {
        ...initial.state,
        draft: {
          ...initial.state.draft,
          prompt: "云端迟到的本地编辑稿",
          promptEdited: true,
        },
      },
    };
    view.rerender(<ReplicaPage />);
    resolveShots?.({
      id: "scv-cloud-late",
      payload: {
        source_analysis_version_id: "av-saved",
        duration_seconds: 8,
        shots: [shot],
      },
    });

    await waitFor(() => expect(current.patchDraft).toHaveBeenCalled());
    expect(screen.getByLabelText("最终提示词")).toHaveValue(
      "云端迟到的本地编辑稿",
    );
    expect(current.patchDraft).toHaveBeenCalledWith(
      expect.objectContaining({
        prompt: "云端迟到的本地编辑稿",
        promptEdited: true,
      }),
    );
  });

  it("项目尚无分析版本时按空态恢复，不显示读取失败", async () => {
    const value = replicaStudio();
    const notFound = Object.assign(
      new Error("Project has no analysis version."),
      {
        status: 404,
        code: "ANALYSIS_NOT_FOUND",
      },
    );
    replicaApi.getLatestProjectAnalysis.mockRejectedValue(notFound);
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);

    await waitFor(() =>
      expect(replicaApi.getLatestProjectAnalysis).toHaveBeenCalledWith(
        "project-1",
      ),
    );
    expect(screen.queryByRole("alert")).toBeNull();
    expect(
      screen.getByRole("button", { name: "启动 AI 拆解" }),
    ).toBeInTheDocument();
  });

  it("恢复失败时显示重试，重试成功后载入原版本", async () => {
    const value = replicaStudio();
    replicaApi.getLatestProjectShotCards
      .mockRejectedValueOnce(new Error("读取超时"))
      .mockResolvedValueOnce({
        id: "scv-retry",
        payload: {
          source_analysis_version_id: "av-retry",
          duration_seconds: 8,
          shots: [shot],
        },
      });
    replicaApi.getLatestProjectAnalysis.mockResolvedValue({
      id: "av-retry",
      payload: { analysis: { original_script: "重试恢复", shots: [shot] } },
    });
    replicaApi.getLatestGenerationPrompt.mockResolvedValue({
      stale: true,
      stale_reasons: ["shot cards changed"],
      version: null,
    });
    replicaApi.getLatestScriptVersion.mockResolvedValue({
      stale: true,
      stale_reasons: ["analysis changed"],
      version: null,
    });
    mockReplicaWorkspace(value);
    render(<ReplicaPage />);

    expect(await screen.findByText(/读取超时/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "重试读取历史分镜" }));

    expect((await screen.findAllByDisplayValue(/院落/)).length).toBeGreaterThan(
      0,
    );
    expect(replicaApi.getLatestProjectShotCards).toHaveBeenCalledTimes(2);
    expect(replicaApi.startVideoAnalysis).not.toHaveBeenCalled();
  });

  it("单个历史接口读取失败时仍展示分镜，并可重试补齐", async () => {
    const value = replicaStudio();
    mockSavedReplicaVersions();
    // S14：提示词接口失败不应连累分镜、文案与拆解分析的恢复。
    replicaApi.getLatestGenerationPrompt.mockRejectedValueOnce(
      new Error("读取视频生成提示词失败（500）"),
    );
    mockReplicaWorkspace(value);
    render(<ReplicaPage />);

    expect((await screen.findAllByDisplayValue(/院落/)).length).toBeGreaterThan(
      0,
    );
    expect(screen.getByLabelText("最终提示词")).toHaveValue("");
    expect(
      await screen.findByText(/部分历史内容读取失败（视频生成提示词）/),
    ).toBeInTheDocument();

    // 重试补齐失败项：提示词恢复为已保存版本，局部失败提示消失。
    fireEvent.click(screen.getByRole("button", { name: "重试读取历史分镜" }));
    await waitFor(() =>
      expect(screen.getByLabelText("最终提示词")).toHaveValue(
        "保存的复刻 Prompt",
      ),
    );
    expect(screen.queryByText(/部分历史内容读取失败/)).toBeNull();
  });

  it("拆解分析读取失败时仍展示已保存的分镜与文案", async () => {
    const value = replicaStudio();
    mockSavedReplicaVersions();
    replicaApi.getLatestProjectAnalysis.mockRejectedValueOnce(
      new Error("读取视频拆解失败（500）"),
    );
    mockReplicaWorkspace(value);
    render(<ReplicaPage />);

    expect((await screen.findAllByDisplayValue(/院落/)).length).toBeGreaterThan(
      0,
    );
    expect(
      await screen.findByText(/部分历史内容读取失败（视频拆解）/),
    ).toBeInTheDocument();
    // 拆解失败只影响“原文案”字段：二创文案仍按已保存版本恢复。
    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenCalledWith(
        expect.objectContaining({
          script: expect.objectContaining({ text: "保存的二创终稿" }),
        }),
      ),
    );
  });

  async function openReplicaAndAnalyze(
    options: { existingShotCards?: boolean } = {},
  ) {
    const value = replicaStudio();
    mockAnalysisSuccess(options);
    mockReplicaWorkspace(value);
    const view = render(<ReplicaPage />);
    fireEvent.click(screen.getByRole("button", { name: "启动 AI 拆解" }));
    await screen.findAllByDisplayValue(/院落/);
    view.rerender(<ReplicaPage />);
    return value;
  }

  it("同页替换为空草稿后从项目编辑返回导入入口", async () => {
    const value = replicaStudio();
    mockSavedReplicaVersions();
    mockReplicaWorkspace(value);
    const view = render(<ReplicaPage />);
    await screen.findByText(/已拆解/);
    value.state = createState("replica");
    view.rerender(<ReplicaPage />);
    expect(screen.getByText("先导入参考视频")).toBeVisible();
    expect(screen.queryByRole("button", { name: "启动 AI 拆解" })).toBeNull();
    expect(replicaApi.startVideoAnalysis).not.toHaveBeenCalled();
  });

  it("上传参考视频后将来源和已测量的时长写入草稿", async () => {
    const value = studio({ review: false });
    value.state = {
      ...value.state,
      page: "replica",
      draft: {
        ...value.state.draft,
        projectId: undefined,
        sourceId: undefined,
      },
    };
    value.data = { ...value.data, projects: [] };
    replicaLive.uploadWorkbenchSourceVideo.mockResolvedValue({
      projectId: "project-upload-1",
      assetId: "asset-upload-1",
      durationSeconds: 11.7,
      project: {
        id: "project-upload-1",
        owner_user_id: "user-1",
        name: "a",
        status: "DRAFT",
        reference_asset_id: "asset-upload-1",
        reference_upload_status: "READY",
        analysis_status: "NOT_READY",
      },
      asset: {
        id: "asset-upload-1",
        name: "a · 来源视频",
        kind: "video",
        group: "a",
        source: "项目上传",
        saved: true,
      },
    });
    mockReplicaWorkspace(value);
    render(<ReplicaPage />);

    fireEvent.click(screen.getByRole("button", { name: "上传参考视频" }));
    const input = document.querySelector(
      'input[type="file"]',
    ) as HTMLInputElement;
    expect(input).not.toBeNull();
    Object.defineProperty(input, "files", { value: [new File([], "a.mp4")] });
    fireEvent.change(input);

    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenCalledWith(
        expect.objectContaining({
          projectId: "project-upload-1",
          sourceId: "asset-upload-1",
          sourceAssetId: "asset-upload-1",
          sourceDurationSeconds: 11.7,
          prompt: "",
          script: expect.objectContaining({ text: "" }),
        }),
      ),
    );
    expect(value.updateData).toHaveBeenCalledOnce();
    const update = vi.mocked(value.updateData).mock.calls[0][0];
    const updated = update(value.data);
    expect(updated.projects).toContainEqual(
      expect.objectContaining({ id: "project-upload-1" }),
    );
    expect(updated.assets).toContainEqual(
      expect.objectContaining({ id: "asset-upload-1" }),
    );
    expect(screen.queryByText("先导入参考视频")).toBeNull();
    expect(
      screen.getByRole("button", { name: "启动 AI 拆解" }),
    ).toBeInTheDocument();
  });

  /** 空项目复刻页：只显示「上传参考视频」入口，用于上传本地预检用例。 */
  function openReplicaUpload() {
    const value = studio({ review: false });
    value.state = {
      ...value.state,
      page: "replica",
      draft: {
        ...value.state.draft,
        projectId: undefined,
        sourceId: undefined,
      },
    };
    value.data = { ...value.data, projects: [] };
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    return value;
  }

  /** 注入一个本地文件并触发上传 input 的 change。 */
  function pickUploadFile(name: string, size?: number) {
    fireEvent.click(screen.getByRole("button", { name: "上传参考视频" }));
    const input = document.querySelector(
      'input[type="file"]',
    ) as HTMLInputElement;
    const file = new File([], name);
    if (size !== undefined)
      Object.defineProperty(file, "size", { value: size });
    Object.defineProperty(input, "files", { value: [file] });
    fireEvent.change(input);
  }

  it("上传本地预检：超过 200 MB 的参考视频直接拦截，不发上传请求", async () => {
    // 回归：超过服务端 MAX_UPLOAD_BYTES(200MB) 的文件此前要整段传完、服务端
    // ffprobe 后才被拒绝，白付一次大文件传输。选文件后本地立即拦截。
    const value = openReplicaUpload();
    replicaLive.uploadWorkbenchSourceVideo.mockClear();

    pickUploadFile("big.mp4", 200 * 1024 * 1024 + 1);

    await waitFor(() =>
      expect(value.notify).toHaveBeenCalledWith(
        "参考视频不能超过 200 MB，请压缩后再上传。",
      ),
    );
    expect(replicaLive.uploadWorkbenchSourceVideo).not.toHaveBeenCalled();
    // 大小已能判定超限就不必再探测媒体元数据。
    expect(replicaLive.readVideoDuration).not.toHaveBeenCalled();
  });

  it("上传本地预检：超过 30 秒的参考视频选完文件就拦截", async () => {
    const value = openReplicaUpload();
    replicaLive.uploadWorkbenchSourceVideo.mockClear();
    replicaLive.readVideoDuration.mockResolvedValue(45);

    pickUploadFile("long.mp4");

    await waitFor(() =>
      expect(value.notify).toHaveBeenCalledWith(
        "参考视频时长不能超过 30 秒，请裁剪后再上传。",
      ),
    );
    expect(replicaLive.uploadWorkbenchSourceVideo).not.toHaveBeenCalled();
  });

  it("上传本地预检：16–30 秒的参考视频放行（复刻链路已支持到 30 秒）", async () => {
    const value = openReplicaUpload();
    replicaLive.uploadWorkbenchSourceVideo.mockClear();
    replicaLive.readVideoDuration.mockResolvedValue(20);

    pickUploadFile("long.mp4");

    await waitFor(() =>
      expect(replicaLive.uploadWorkbenchSourceVideo).toHaveBeenCalled(),
    );
    expect(value.notify).not.toHaveBeenCalledWith(
      "参考视频时长不能超过 30 秒，请裁剪后再上传。",
    );
  });

  it("上传本地预检：少于 4 秒的参考视频同样拦截", async () => {
    const value = openReplicaUpload();
    replicaLive.uploadWorkbenchSourceVideo.mockClear();
    replicaLive.readVideoDuration.mockResolvedValue(2);

    pickUploadFile("short.mp4");

    await waitFor(() =>
      expect(value.notify).toHaveBeenCalledWith(
        "参考视频时长不能少于 4 秒，请更换素材。",
      ),
    );
    expect(replicaLive.uploadWorkbenchSourceVideo).not.toHaveBeenCalled();
  });

  it("上传本地预检：15.05 秒在服务端取整容差内，不误拦", async () => {
    // media.py validate_duration 放行 MAX+0.1=15.1：取整后的边角素材服务端可收，
    // 本地预检不能比服务端更严（与 media.py 同源需含 DURATION_ROUNDING_TOLERANCE）。
    const value = openReplicaUpload();
    replicaLive.uploadWorkbenchSourceVideo.mockClear();
    replicaLive.readVideoDuration.mockResolvedValue(15.05);
    replicaLive.uploadWorkbenchSourceVideo.mockResolvedValue({
      projectId: "project-upload-tol",
      assetId: "asset-upload-tol",
    });

    pickUploadFile("borderline.mp4");

    await waitFor(() =>
      expect(replicaLive.uploadWorkbenchSourceVideo).toHaveBeenCalled(),
    );
    expect(value.notify).not.toHaveBeenCalledWith(
      expect.stringContaining("不能超过"),
    );
  });

  it("上传本地预检：3.95 秒在服务端取整容差内，不误拦", async () => {
    const value = openReplicaUpload();
    replicaLive.uploadWorkbenchSourceVideo.mockClear();
    replicaLive.readVideoDuration.mockResolvedValue(3.95);
    replicaLive.uploadWorkbenchSourceVideo.mockResolvedValue({
      projectId: "project-upload-tol-2",
      assetId: "asset-upload-tol-2",
    });

    pickUploadFile("borderline-short.mp4");

    await waitFor(() =>
      expect(replicaLive.uploadWorkbenchSourceVideo).toHaveBeenCalled(),
    );
    expect(value.notify).not.toHaveBeenCalledWith(
      expect.stringContaining("不能少于"),
    );
  });

  it("本地时长探测失败时放行上传，由服务端兜底校验", async () => {
    const value = openReplicaUpload();
    replicaLive.uploadWorkbenchSourceVideo.mockClear();
    replicaLive.readVideoDuration.mockRejectedValue(
      new Error("无法读取视频时长"),
    );
    replicaLive.uploadWorkbenchSourceVideo.mockResolvedValue({
      projectId: "project-upload-1",
      assetId: "asset-upload-1",
    });

    pickUploadFile("unknown.mp4");

    await waitFor(() =>
      expect(replicaLive.uploadWorkbenchSourceVideo).toHaveBeenCalled(),
    );
    expect(value.notify).not.toHaveBeenCalledWith(
      expect.stringContaining("不能超过"),
    );
    expect(value.notify).not.toHaveBeenCalledWith(
      expect.stringContaining("不能少于"),
    );
  });

  it("上传进度通知按整十档节流，不让每个进度事件触发全树重渲染", async () => {
    // 回归：XHR 进度事件可达每秒数十次，逐条 notify 会把整棵树拖进重渲染。
    const value = openReplicaUpload();
    replicaLive.uploadWorkbenchSourceVideo.mockClear();
    replicaLive.readVideoDuration.mockResolvedValue(8);
    replicaLive.uploadWorkbenchSourceVideo.mockImplementation(
      async (_file: File, onProgress: (percent: number) => void) => {
        for (let percent = 1; percent <= 100; percent += 1) onProgress(percent);
        return { projectId: "project-upload-1", assetId: "asset-upload-1" };
      },
    );

    pickUploadFile("progress.mp4");

    await waitFor(() =>
      expect(replicaLive.uploadWorkbenchSourceVideo).toHaveBeenCalled(),
    );
    const progressNotices = vi
      .mocked(value.notify)
      .mock.calls.map(([message]) => message)
      .filter((message) => message.startsWith("参考视频上传中"));
    // 100 个进度事件此前逐条通知；现在只保留 0/10/…/100 共 11 个档位。
    expect(progressNotices).toHaveLength(11);
    expect(progressNotices.at(-1)).toBe("参考视频上传中 100%");
  });

  it("上传 B 项目时清空 A 项目的 Prompt，并阻止重渲染重启 A 的恢复", async () => {
    const initial = replicaStudio();
    initial.state = {
      ...initial.state,
      draft: {
        ...initial.state.draft,
        prompt: "A 项目的 Prompt",
        script: { ...initial.state.draft.script, text: "A 项目的文案" },
      },
    };
    let current = initial;
    let resolveRestore:
      | ((
          value: Awaited<
            ReturnType<typeof replicaApi.getLatestProjectShotCards>
          >,
        ) => void)
      | undefined;
    let resolveUpload:
      | ((
          value: Awaited<
            ReturnType<typeof replicaLive.uploadWorkbenchSourceVideo>
          >,
        ) => void)
      | undefined;
    replicaApi.getLatestProjectShotCards.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveRestore = resolve;
        }),
    );
    replicaLive.uploadWorkbenchSourceVideo.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveUpload = resolve;
        }),
    );
    useStudio.mockImplementation(() => current);
    const view = render(<ReplicaPage />);
    expect(replicaApi.getLatestProjectShotCards).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "更换来源视频" }));
    const input = document.querySelector(
      'input[type="file"]',
    ) as HTMLInputElement;
    Object.defineProperty(input, "files", { value: [new File([], "b.mp4")] });
    fireEvent.change(input);
    // S10：上传前先做本地预检（异步探测时长），等上传真正发起再切换渲染。
    await waitFor(() => expect(resolveUpload).toBeDefined());

    current = { ...initial, patchDraft: vi.fn() };
    view.rerender(<ReplicaPage />);
    expect(replicaApi.getLatestProjectShotCards).toHaveBeenCalledTimes(1);

    resolveUpload?.({ projectId: "project-b", assetId: "asset-b" });
    await waitFor(() =>
      expect(initial.patchDraft).toHaveBeenCalledWith(
        expect.objectContaining({
          projectId: "project-b",
          prompt: "",
          script: expect.objectContaining({ text: "" }),
        }),
      ),
    );
    resolveRestore?.({
      id: "scv-a-late",
      payload: {
        source_analysis_version_id: "av-a",
        duration_seconds: 8,
        shots: [shot],
      },
    });
    await Promise.resolve();

    expect(current.patchDraft).not.toHaveBeenCalledWith(
      expect.objectContaining({ projectId: "project-1" }),
    );
    expect(initial.patchDraft).toHaveBeenCalledWith(
      expect.objectContaining({ prompt: "" }),
    );
  });

  it("选择已有项目后忽略仍在上传的旧来源", async () => {
    const value = studio({ review: false });
    value.state = {
      ...value.state,
      page: "replica",
      draft: {
        ...value.state.draft,
        projectId: undefined,
        sourceId: undefined,
      },
    };
    value.data = {
      ...value.data,
      projects: [
        {
          id: "project-1",
          owner_user_id: "user-1",
          name: "已有项目",
          status: "READY",
          reference_asset_id: "asset-1",
          reference_upload_status: "READY",
          analysis_status: "READY",
        },
      ],
    };
    let resolveUpload:
      | ((value: { projectId: string; assetId: string }) => void)
      | undefined;
    replicaLive.uploadWorkbenchSourceVideo.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveUpload = resolve;
        }),
    );
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);

    fireEvent.click(screen.getByRole("button", { name: "上传参考视频" }));
    const input = document.querySelector(
      'input[type="file"]',
    ) as HTMLInputElement;
    Object.defineProperty(input, "files", { value: [new File([], "a.mp4")] });
    fireEvent.change(input);
    // S10：预检（异步探测时长）完成后上传才真正发起；等发起了再切项目，
    // 才能验证 abort 落在本次上传信号上、回执被会话号作废。
    await waitFor(() => expect(resolveUpload).toBeDefined());
    fireEvent.change(screen.getByLabelText("选择已有项目"), {
      target: { value: "project-1" },
    });

    expect(
      replicaLive.uploadWorkbenchSourceVideo.mock.calls.at(-1)?.[2]?.aborted,
    ).toBe(true);
    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenCalledWith(
        expect.objectContaining({
          projectId: "project-1",
          sourceId: "asset-1",
          sourceAssetId: "asset-1",
        }),
      ),
    );

    resolveUpload?.({ projectId: "late-project", assetId: "late-asset" });
    await Promise.resolve();
    expect(value.patchDraft).not.toHaveBeenCalledWith(
      expect.objectContaining({ projectId: "late-project" }),
    );
  });

  it("上传本地预检期间切换到已有项目，放弃这次上传不发请求", async () => {
    // 回归：预检是异步的（探测时长），期间用户可能已改选已有项目——预检
    // 完成后不能再启动上传，晚到的回执也不得覆盖用户的新选择。
    const value = studio({ review: false });
    value.state = {
      ...value.state,
      page: "replica",
      draft: {
        ...value.state.draft,
        projectId: undefined,
        sourceId: undefined,
      },
    };
    value.data = {
      ...value.data,
      projects: [
        {
          id: "project-1",
          owner_user_id: "user-1",
          name: "已有项目",
          status: "READY",
          reference_asset_id: "asset-1",
          reference_upload_status: "READY",
          analysis_status: "READY",
        },
      ],
    };
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);
    replicaLive.uploadWorkbenchSourceVideo.mockClear();

    fireEvent.click(screen.getByRole("button", { name: "上传参考视频" }));
    const input = document.querySelector(
      'input[type="file"]',
    ) as HTMLInputElement;
    Object.defineProperty(input, "files", { value: [new File([], "a.mp4")] });
    fireEvent.change(input);
    fireEvent.change(screen.getByLabelText("选择已有项目"), {
      target: { value: "project-1" },
    });

    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenCalledWith(
        expect.objectContaining({ projectId: "project-1" }),
      ),
    );
    // 预检完成（微任务）及后续宏任务后，上传都不应启动。
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(replicaLive.uploadWorkbenchSourceVideo).not.toHaveBeenCalled();
  });

  it("换源上传成功后取消旧的运行中拆解任务，再绑定新项目", async () => {
    const value = replicaStudio();
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        analysisTaskId: "task-old",
        analysisTaskStatus: "RUNNING",
      },
    };
    // S8：挂载即自动接回在途任务；换源正是发生在这份忙碌态下的取消式出口。
    replicaApi.getAnalysisTask.mockResolvedValue({
      id: "task-old",
      status: "RUNNING",
    });
    replicaApi.waitForAnalysisTask.mockImplementation(
      () => new Promise(() => {}),
    );
    replicaLive.uploadWorkbenchSourceVideo.mockResolvedValue({
      projectId: "project-upload-2",
      assetId: "asset-upload-2",
    });
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);

    fireEvent.click(screen.getByRole("button", { name: "更换来源视频" }));
    const input = document.querySelector(
      'input[type="file"]',
    ) as HTMLInputElement;
    Object.defineProperty(input, "files", { value: [new File([], "b.mp4")] });
    fireEvent.change(input);

    await waitFor(() =>
      expect(replicaApi.cancelAnalysisTask).toHaveBeenCalledWith("task-old"),
    );
    expect(value.patchDraft).toHaveBeenCalledWith(
      expect.objectContaining({
        projectId: "project-upload-2",
        analysisTaskId: undefined,
        analysisTaskStatus: undefined,
      }),
    );
  });

  it("旧任务已是终态时换源不调用取消", async () => {
    const value = replicaStudio();
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        analysisTaskId: "task-done",
        analysisTaskStatus: "SUCCEEDED",
      },
    };
    replicaLive.uploadWorkbenchSourceVideo.mockResolvedValue({
      projectId: "project-upload-3",
      assetId: "asset-upload-3",
    });
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);

    fireEvent.click(screen.getByRole("button", { name: "更换来源视频" }));
    const input = document.querySelector(
      'input[type="file"]',
    ) as HTMLInputElement;
    Object.defineProperty(input, "files", { value: [new File([], "c.mp4")] });
    fireEvent.change(input);

    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenCalledWith(
        expect.objectContaining({ projectId: "project-upload-3" }),
      ),
    );
    expect(replicaApi.cancelAnalysisTask).not.toHaveBeenCalled();
  });

  it("取消旧任务失败不阻断换源", async () => {
    const value = replicaStudio();
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        analysisTaskId: "task-old",
        analysisTaskStatus: "PENDING",
      },
    };
    // S8：挂载即自动接回在途任务，换源是在这份忙碌态下发生的。
    replicaApi.getAnalysisTask.mockResolvedValue({
      id: "task-old",
      status: "PENDING",
    });
    replicaApi.waitForAnalysisTask.mockImplementation(
      () => new Promise(() => {}),
    );
    replicaApi.cancelAnalysisTask.mockRejectedValue(new Error("网络错误"));
    replicaLive.uploadWorkbenchSourceVideo.mockResolvedValue({
      projectId: "project-upload-4",
      assetId: "asset-upload-4",
    });
    mockReplicaWorkspace(value);
    render(<ReplicaPage />);

    fireEvent.click(screen.getByRole("button", { name: "更换来源视频" }));
    const input = document.querySelector(
      'input[type="file"]',
    ) as HTMLInputElement;
    Object.defineProperty(input, "files", { value: [new File([], "d.mp4")] });
    fireEvent.change(input);

    await waitFor(() =>
      expect(replicaApi.cancelAnalysisTask).toHaveBeenCalledWith("task-old"),
    );
    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenCalledWith(
        expect.objectContaining({ projectId: "project-upload-4" }),
      ),
    );
    expect(
      screen.getByText(/取消结果未确认，旧拆解任务可能仍在进行/),
    ).toBeInTheDocument();
  });

  it.each([
    [
      "cancelled",
      { status: "FAILED", error_code: "ANALYSIS_TASK_CANCELLED" },
      "云端已确认取消旧拆解任务",
    ],
    ["completed", { status: "SUCCEEDED" }, "旧拆解任务已完成，未取消"],
    [
      "failed",
      { status: "FAILED", error_code: "OTHER_FAILURE" },
      "旧拆解任务已失败结束，并非本次取消",
    ],
    ["running", { status: "RUNNING" }, "尚未确认取消，旧拆解任务可能仍在进行"],
    ["network", null, "取消结果未确认，旧拆解任务可能仍在进行"],
  ])("重置页面分别呈现云端取消结果：%s", async (_kind, result, message) => {
    const value = replicaStudio();
    value.state.draft.analysisTaskId = "task-reset";
    value.state.draft.analysisTaskStatus = "RUNNING";
    replicaApi.getAnalysisTask.mockResolvedValue({
      id: "task-reset",
      status: "RUNNING",
    });
    replicaApi.waitForAnalysisTask.mockImplementation(
      () => new Promise(() => {}),
    );
    let settle: (() => void) | undefined;
    replicaApi.cancelAnalysisTask.mockImplementation(
      () =>
        new Promise((resolve, reject) => {
          settle = () =>
            result ? resolve(result) : reject(new Error("offline"));
        }),
    );
    mockReplicaWorkspace(value);
    render(<ReplicaPage />);
    fireEvent.click(screen.getByRole("button", { name: "开始新的复刻" }));
    expect(
      screen.getByText(/正在请求取消旧拆解任务，尚未确认受理/),
    ).toBeInTheDocument();
    expect(value.patchDraft).toHaveBeenCalledWith(
      expect.objectContaining({ projectId: undefined }),
    );
    settle?.();
    await waitFor(() =>
      expect(screen.getByText(new RegExp(String(message)))).toBeInTheDocument(),
    );
    expect(value.notify).toHaveBeenCalledWith(
      expect.stringContaining("原项目和任务记录仍保留"),
    );
    expect(replicaApi.cancelAnalysisTask).toHaveBeenCalledTimes(1);
  });

  it.each(["草稿", "项目记录"])(
    "重开页面时自动接回%s里的在途拆解任务",
    async (origin) => {
      const value = replicaStudio();
      if (origin === "草稿") {
        value.state.draft.analysisTaskId = "task-live";
        value.state.draft.analysisTaskStatus = "RUNNING";
      } else {
        value.data.projects[0].analysis_status = "PENDING";
        value.data.projects[0].analysis_task_id = "task-live";
      }
      // 上一版的历史分镜仍在：接回不能被它误判成「显式重跑」而新建任务。
      mockAnalysisSuccess({ existingShotCards: true });
      replicaApi.getAnalysisTask.mockResolvedValue({
        id: "task-live",
        status: "RUNNING",
        created_at: new Date().toISOString(),
      });
      let finish!: (task: { id: string; status: string }) => void;
      replicaApi.waitForAnalysisTask.mockImplementation(
        () =>
          new Promise((resolve) => {
            finish = resolve;
          }),
      );
      mockReplicaWorkspace(value);
      render(<ReplicaPage />);

      // 自动进入进度态：复用原任务，不再退回「启动 AI 拆解」。
      expect(
        await screen.findByText(/正在分析视频画面与口播/),
      ).toBeInTheDocument();
      expect(replicaApi.getAnalysisTask).toHaveBeenCalledWith("task-live");
      expect(replicaApi.startVideoAnalysis).not.toHaveBeenCalled();

      // 任务完成后落在同一条完成路径上。
      finish({ id: "task-live", status: "SUCCEEDED" });
      await waitFor(() =>
        expect(value.notify).toHaveBeenCalledWith(
          "拆解完成。请确认文案和置换首帧，再合成最终提示词。",
        ),
      );
    },
  );

  it("自动接回在途任务前先落挂载期历史恢复，不把在途恢复静默作废", async () => {
    // 回归：自动接回 effect 与历史恢复 effect 同批执行，守卫只读 state 会放行
    // 接回，startAnalysis 前进 restoreOperationRef 后，在途恢复在 allSettled
    // 落地时被静默丢弃——历史分镜 / 提示词 / 文案与 S14 局部失败提示全部落空。
    const value = replicaStudio();
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        analysisTaskId: "task-live",
        analysisTaskStatus: "RUNNING",
      },
    };
    mockAnalysisSuccess({ existingShotCards: true });
    replicaApi.getAnalysisTask.mockResolvedValue({
      id: "task-live",
      status: "RUNNING",
      created_at: new Date().toISOString(),
    });
    replicaApi.waitForAnalysisTask.mockImplementation(
      () => new Promise(() => {}),
    );
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);

    // 恢复先落地：草稿按历史回填（restore 专属的 patchDraft 形状）。
    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenCalledWith(
        expect.objectContaining({
          projectId: "project-1",
          sourceAssetId: "asset-1",
          script: expect.objectContaining({
            original: "这栋房子的采光设计非常好",
          }),
        }),
      ),
    );
    // 恢复结束后接回照常开始：复用原任务，不新建。
    expect(
      await screen.findByText(/正在分析视频画面与口播/),
    ).toBeInTheDocument();
    expect(replicaApi.getAnalysisTask).toHaveBeenCalledWith("task-live");
    expect(replicaApi.startVideoAnalysis).not.toHaveBeenCalled();
  });

  it("草稿里的拆解任务已是终态时重开页面不自动接回", async () => {
    const value = replicaStudio();
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        analysisTaskId: "task-done",
        analysisTaskStatus: "SUCCEEDED",
      },
    };
    mockAnalysisSuccess();
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);

    // 等挂载期的历史恢复落地，再确认没有自动接回。
    await screen.findByText(/已拆解/);
    expect(replicaApi.getAnalysisTask).not.toHaveBeenCalled();
    expect(replicaApi.startVideoAnalysis).not.toHaveBeenCalled();
  });

  it("只读账号重开页面不自动接回在途拆解任务", async () => {
    const value = replicaStudio();
    value.user = { ...value.user, role: "auditor" };
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        analysisTaskId: "task-live",
        analysisTaskStatus: "RUNNING",
      },
    };
    mockAnalysisSuccess();
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);

    await screen.findByText(/已拆解/);
    expect(replicaApi.getAnalysisTask).not.toHaveBeenCalled();
  });

  it("自动接回期间换源仍可用，并取消在途任务、释放忙碌态", async () => {
    const value = replicaStudio();
    value.state = {
      ...value.state,
      draft: {
        ...value.state.draft,
        analysisTaskId: "task-live",
        analysisTaskStatus: "RUNNING",
      },
    };
    mockAnalysisSuccess();
    replicaApi.getAnalysisTask.mockResolvedValue({
      id: "task-live",
      status: "RUNNING",
      created_at: new Date().toISOString(),
    });
    replicaApi.waitForAnalysisTask.mockImplementation(
      () => new Promise(() => {}),
    );
    replicaLive.uploadWorkbenchSourceVideo.mockResolvedValue({
      projectId: "project-upload-9",
      assetId: "asset-upload-9",
    });
    useStudio.mockReturnValue(value);
    render(<ReplicaPage />);

    expect(
      await screen.findByText(/正在分析视频画面与口播/),
    ).toBeInTheDocument();
    // 拆解按钮防重复提交仍禁用；换源 / 重来是取消式出口，不能被忙碌态锁死。
    expect(
      screen.getByRole("button", { name: "AI 拆解进行中…" }),
    ).toBeDisabled();
    expect(screen.getByRole("button", { name: "更换来源视频" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "开始新的复刻" })).toBeEnabled();

    fireEvent.click(screen.getByRole("button", { name: "更换来源视频" }));
    const input = document.querySelector(
      'input[type="file"]',
    ) as HTMLInputElement;
    Object.defineProperty(input, "files", { value: [new File([], "f.mp4")] });
    fireEvent.change(input);

    await waitFor(() =>
      expect(replicaApi.cancelAnalysisTask).toHaveBeenCalledWith("task-live"),
    );
    // 换源接管后旧会话立即收工：旧任务轮询收尾（可能很久）不再占着忙碌态。
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "启动 AI 拆解" }),
      ).toBeEnabled(),
    );
  });

  it("拆解只保存事实，最终提示词等待确认首帧和文案", async () => {
    await openReplicaAndAnalyze();
    expect(screen.getByLabelText("最终提示词")).toHaveValue("");
    expect(
      screen.getByRole("button", { name: "去 AI 视频创作" }),
    ).toBeDisabled();
    expect(replicaLive.runReplicaGeneration).not.toHaveBeenCalled();
  });

  it("可以复制拆解后的完整分镜表", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    const value = await openReplicaAndAnalyze();

    fireEvent.click(screen.getByRole("button", { name: "复制分镜表" }));

    await waitFor(() => expect(writeText).toHaveBeenCalledOnce());
    expect(writeText.mock.calls[0]?.[0]).toContain(
      "镜头编号\t开始(秒)\t结束(秒)",
    );
    expect(writeText.mock.calls[0]?.[0]).toContain("s1\t0\t8");
    expect(value.notify).toHaveBeenCalledWith(
      "分镜表已复制，可直接粘贴到 Excel 或在线表格。",
    );
  });

  it("编辑后的 Prompt 可保存为用户自定义提示词", async () => {
    const value = await openReplicaAndAnalyze();
    replicaApi.saveGenerationPrompt.mockResolvedValue({ id: "sp-1" });

    const textarea = screen.getByLabelText("最终提示词");
    fireEvent.change(textarea, { target: { value: "我改过的复刻提示词" } });
    fireEvent.click(screen.getByRole("button", { name: "保存为自定义提示词" }));
    fireEvent.change(screen.getByLabelText("自定义提示词名称"), {
      target: { value: "我的复刻" },
    });
    fireEvent.click(screen.getByRole("button", { name: "确认保存" }));

    await waitFor(() =>
      expect(replicaApi.saveGenerationPrompt).toHaveBeenCalledWith(
        "project-1",
        expect.objectContaining({
          name: "我的复刻",
          prompt_text: "我改过的复刻提示词",
        }),
      ),
    );
    expect(value.notify).toHaveBeenCalledWith(
      expect.stringContaining("我的提示词"),
    );
  });

  it("保存 A 期间继续编辑 B，A 的迟到响应不清除 B 的编辑标记", async () => {
    const value = replicaStudio(3);
    mockSavedReplicaVersions();
    let resolveSave: ((value: { id: string }) => void) | undefined;
    replicaApi.saveGenerationPrompt.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveSave = resolve;
        }),
    );
    mockReplicaWorkspace(value);
    render(<ReplicaPage />);

    const textarea = await screen.findByLabelText("最终提示词");
    fireEvent.change(textarea, { target: { value: "准备保存的 A" } });
    fireEvent.click(screen.getByRole("button", { name: "保存为自定义提示词" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存" }));
    fireEvent.change(textarea, { target: { value: "继续编辑的 B" } });
    resolveSave?.({ id: "prompt-a" });

    await waitFor(() =>
      expect(value.notify).toHaveBeenCalledWith(
        "提交时的 Prompt 已保存，当前修改仍需再次保存。",
      ),
    );
    expect(value.patchDraft).not.toHaveBeenCalledWith({ promptEdited: false });
    expect(textarea).toHaveValue("继续编辑的 B");
  });

  it("新 Prompt 保存成功后保留当前编辑内容", async () => {
    const value = replicaStudio(3);
    mockSavedReplicaVersions();
    replicaApi.saveGenerationPrompt.mockResolvedValue({ id: "prompt-new" });
    mockReplicaWorkspace(value);
    render(<ReplicaPage />);

    const textarea = await screen.findByLabelText("最终提示词");
    fireEvent.change(textarea, { target: { value: "刚保存的新 Prompt" } });
    fireEvent.click(screen.getByRole("button", { name: "保存为自定义提示词" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存" }));
    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenCalledWith({
        prompt: "刚保存的新 Prompt",
        promptEdited: true,
      }),
    );

    await waitFor(() => expect(value.patchDraft).toHaveBeenCalled());
    expect(textarea).toHaveValue("刚保存的新 Prompt");
    expect(value.patchDraft).toHaveBeenLastCalledWith(
      expect.objectContaining({
        prompt: "刚保存的新 Prompt",
        promptEdited: true,
      }),
    );
    expect(screen.queryByText(/正在读取已保存/)).toBeNull();
  });

  it("保存响应在切换项目后返回，不清除新项目编辑标记", async () => {
    const value = replicaStudio(3);
    mockSavedReplicaVersions();
    let resolveSave: ((value: { id: string }) => void) | undefined;
    replicaApi.saveGenerationPrompt.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveSave = resolve;
        }),
    );
    mockReplicaWorkspace(value);
    const view = render(<ReplicaPage />);

    await screen.findByDisplayValue("保存的复刻 Prompt");
    fireEvent.click(screen.getByRole("button", { name: "保存为自定义提示词" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存" }));
    Object.assign(value, {
      state: {
        ...value.state,
        draft: { ...value.state.draft, projectId: "project-2" },
      },
      data: {
        ...value.data,
        projects: [
          ...value.data.projects,
          {
            ...value.data.projects[0],
            id: "project-2",
            name: "第二项目",
            reference_asset_id: "asset-2",
          },
        ],
      },
    });
    view.rerender(<ReplicaPage />);
    await waitFor(() =>
      expect(value.patchDraft).toHaveBeenCalledWith(
        expect.objectContaining({ projectId: "project-2" }),
      ),
    );
    expect(replicaApi.saveGenerationPrompt).toHaveBeenCalledWith(
      "project-1",
      expect.objectContaining({ prompt_text: "保存的复刻 Prompt" }),
    );
    vi.mocked(value.patchDraft).mockClear();
    vi.mocked(value.notify).mockClear();
    await act(async () => resolveSave?.({ id: "prompt-a" }));
    expect(value.patchDraft).not.toHaveBeenCalled();
    expect(value.notify).not.toHaveBeenCalled();
  });

  it("保存响应在页面卸载后返回，不再修改工作区标记", async () => {
    const value = replicaStudio(3);
    mockSavedReplicaVersions();
    let resolveSave: ((value: { id: string }) => void) | undefined;
    replicaApi.saveGenerationPrompt.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveSave = resolve;
        }),
    );
    mockReplicaWorkspace(value);
    const view = render(<ReplicaPage />);

    await screen.findByDisplayValue("保存的复刻 Prompt");
    fireEvent.click(screen.getByRole("button", { name: "保存为自定义提示词" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存" }));
    view.unmount();
    expect(replicaApi.saveGenerationPrompt).toHaveBeenCalledWith(
      "project-1",
      expect.objectContaining({ prompt_text: "保存的复刻 Prompt" }),
    );
    vi.mocked(value.patchDraft).mockClear();
    vi.mocked(value.notify).mockClear();
    await act(async () => resolveSave?.({ id: "prompt-a" }));
    expect(value.patchDraft).not.toHaveBeenCalled();
    expect(value.notify).not.toHaveBeenCalledWith(
      expect.stringContaining("已保存到我的提示词"),
    );
  });

  it("存入我的提示词：一键直存并使用默认命名", async () => {
    await openReplicaAndAnalyze();
    await prepareFinalReplica();
    replicaApi.saveGenerationPrompt.mockResolvedValue({ id: "sp-2" });

    fireEvent.click(screen.getByRole("button", { name: "存入我的提示词" }));

    await waitFor(() =>
      expect(replicaApi.saveGenerationPrompt).toHaveBeenCalledWith(
        "project-1",
        expect.objectContaining({
          name: expect.stringContaining("复刻提示词"),
          prompt_text: "最终新稿",
        }),
      ),
    );
  });

  it("去 AI 视频创作：带入最终提示词、立即持久化并切换页面", async () => {
    const value = await openReplicaAndAnalyze();
    await prepareFinalReplica();

    fireEvent.click(screen.getByRole("button", { name: "去 AI 视频创作" }));

    expect(value.patchDraft).toHaveBeenCalledWith(
      expect.objectContaining({ prompt: "最终新稿" }),
      { persistNow: true },
    );
    expect(value.navigate).toHaveBeenCalledWith("video");
  });

  it("审计员人物替换链路只读且不自动写入参考选择", async () => {
    const value = studio({ review: false });
    value.state = {
      ...value.state,
      page: "replacement",
      draft: { ...value.state.draft, projectId: "project-1" },
    };
    value.data = {
      ...value.data,
      projects: [
        {
          id: "project-1",
          name: "只读替换项目",
          owner_user_id: "auditor-1",
          status: "ACTIVE",
          reference_asset_id: "asset-1",
          reference_upload_status: "READY",
          analysis_status: "READY",
        },
      ],
    };
    value.user = {
      id: value.user.id,
      username: value.user.username,
      display_name: "审计员",
      role: "auditor",
    };
    useStudio.mockReturnValue(value);
    render(<ReplacementPage />);

    expect(
      screen.getByRole("button", { name: "stub-选择人物" }),
    ).toHaveAttribute("data-read-only", "true");
    expect(
      screen.getByRole("button", { name: "stub-确认源画面" }),
    ).toHaveAttribute("data-read-only", "true");
    vi.mocked(value.patchDraft).mockClear();
    fireEvent.click(screen.getByRole("button", { name: "stub-选择人物" }));
    fireEvent.click(screen.getByRole("button", { name: "stub-确认源画面" }));
    fireEvent.click(
      await screen.findByRole("button", { name: "stub-确认置换首帧" }),
    );
    expect(
      screen.getByRole("heading", { name: "3 文案与生成" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /下一步/ })).toBeNull();
    expect(value.patchDraft).not.toHaveBeenCalledWith(
      expect.objectContaining({ firstFrameId: expect.any(String) }),
    );
    expect(replicaApi.selectCharacterReferences).not.toHaveBeenCalled();
  });

  it("审计员不能从空人物替换页切换项目", () => {
    const value = studio({
      review: false,
      user: {
        id: "auditor-1",
        username: "auditor-1",
        display_name: "审计员",
        role: "auditor",
      },
    });
    value.state = {
      ...value.state,
      page: "replacement",
      draft: { ...value.state.draft, projectId: undefined },
    };
    value.data = {
      ...value.data,
      projects: [
        {
          id: "project-1",
          name: "可查看项目",
          owner_user_id: "auditor-1",
          status: "ACTIVE",
          reference_asset_id: "asset-1",
          reference_upload_status: "READY",
          analysis_status: "READY",
        },
      ],
    };
    useStudio.mockReturnValue(value);
    render(<ReplacementPage />);

    const selector = screen.getByLabelText("选择已有项目");
    expect(selector).toBeDisabled();
    fireEvent.change(selector, { target: { value: "project-1" } });
    expect(value.patchDraft).not.toHaveBeenCalled();
  });

  it("切换为审计员后保留已恢复的人物与首帧展示", async () => {
    replicaApi.selectCharacterReferences.mockResolvedValue({
      id: "reference-selection-1",
    });
    const value = studio({ review: false });
    value.state = {
      ...value.state,
      page: "replacement",
      draft: { ...value.state.draft, projectId: "project-1" },
    };
    value.data = {
      ...value.data,
      projects: [
        {
          id: "project-1",
          name: "角色切换项目",
          owner_user_id: "customer-1",
          status: "ACTIVE",
          reference_asset_id: "asset-1",
          reference_upload_status: "READY",
          analysis_status: "READY",
        },
      ],
    };
    useStudio.mockReturnValue(value);
    const view = render(<ReplacementPage />);
    fireEvent.click(screen.getByRole("button", { name: "stub-选择人物" }));
    fireEvent.click(screen.getByRole("button", { name: "stub-确认源画面" }));
    await screen.findByRole("button", { name: "stub-确认置换首帧" });

    value.user = {
      id: "auditor-1",
      username: "auditor-1",
      display_name: "审计员",
      role: "auditor",
    };
    vi.mocked(value.patchDraft).mockClear();
    replicaApi.selectCharacterReferences.mockClear();
    view.rerender(<ReplacementPage />);

    expect(
      screen.getByRole("button", { name: "stub-确认置换首帧" }),
    ).toHaveAttribute("data-read-only", "true");
    expect(value.patchDraft).not.toHaveBeenCalled();
    expect(replicaApi.selectCharacterReferences).not.toHaveBeenCalled();
  });
});

interface ScannedCssRule {
  selector: string;
  body: string;
  /** 外层 @media 条件（形如 "@media (max-width: 900px)"），顶层规则为 null。 */
  media: string | null;
}

/** 极简 CSS 扫描：只覆盖 creation.css 用到的形态（顶层规则 + 一层 @media 嵌套）。 */
function scanCssRules(source: string): ScannedCssRule[] {
  const rules: ScannedCssRule[] = [];
  const mediaStack: string[] = [];
  let index = 0;
  while (index < source.length) {
    const brace = source.indexOf("{", index);
    const close = source.indexOf("}", index);
    if (close !== -1 && (brace === -1 || close < brace)) {
      // 收尾括号先出现：关闭最近的 @media 块。
      mediaStack.pop();
      index = close + 1;
      continue;
    }
    if (brace === -1) break;
    const head = source.slice(index, brace).trim();
    if (head.startsWith("@")) {
      mediaStack.push(head);
      index = brace + 1;
      continue;
    }
    const bodyEnd = source.indexOf("}", brace);
    if (bodyEnd === -1) break;
    if (head) {
      rules.push({
        selector: head,
        body: source.slice(brace + 1, bodyEnd),
        media: mediaStack.at(-1) ?? null,
      });
    }
    index = bodyEnd + 1;
  }
  return rules;
}

/** @media 条件在指定视口宽度下是否生效；识别不了的按生效处理（宁严勿漏）。 */
function mediaApplies(condition: string | null, viewport: number): boolean {
  if (!condition) return true;
  const max = /max-width:\s*([\d.]+)px/.exec(condition);
  if (max) return viewport <= Number(max[1]);
  const min = /min-width:\s*([\d.]+)px/.exec(condition);
  if (min) return viewport >= Number(min[1]);
  return true;
}

/**
 * 复算层叠胜负：媒体查询不加特异性，基础规则与 @media 里的规则同特异性，
 * 谁在源文件里靠后谁生效。返回指定视口下以 classNames 为类名的元素最终
 * 生效的 grid-template-columns（只认精确类名选择器，不含后代/组合选择器）。
 */
function resolveGridTemplate(
  css: string,
  viewport: number,
  classNames: string[],
): string | null {
  const wanted = new Set(classNames.map((name) => `.${name}`));
  let winner: string | null = null;
  for (const rule of scanCssRules(css)) {
    if (!mediaApplies(rule.media, viewport)) continue;
    const selectors = rule.selector.split(",").map((part) => part.trim());
    if (!selectors.some((selector) => wanted.has(selector))) continue;
    const value = /grid-template-columns:\s*([^;]+);/.exec(rule.body)?.[1];
    if (value) winner = value.trim();
  }
  return winner;
}

describe("creation.css 布局契约（复刻页）", () => {
  // jsdom 不评估 @media，媒体查询下的层叠胜负只能回到源文件层面复算。
  const css = readFileSync("src/studio/creation.css", "utf8").replace(
    /\/\*[\s\S]*?\*\//g,
    "",
  );

  it("882 视口下媒体行降级单列：两列模板只在 ≥901px 生效", () => {
    // 回归：两列模板曾无条件写在 ≤900px 降级规则之后，同特异性下把降级整条
    // 覆盖——882 视口下媒体行仍是两列（245+348），媒体缩到 204×362。
    expect(resolveGridTemplate(css, 882, ["media-row"])).toBe("1fr");
    expect(
      resolveGridTemplate(css, 882, ["media-row", "media-row--scene"]),
    ).toBe("1fr");
    // 边界两侧：900 属降级，901 回桌面两列。
    expect(resolveGridTemplate(css, 900, ["media-row"])).toBe("1fr");
    expect(resolveGridTemplate(css, 901, ["media-row"])).toBe(
      "var(--media-col, 240px) minmax(0, 1fr)",
    );
  });

  it("桌面视口保持比例驱动两列，场景行右列上限 700px 优先", () => {
    expect(resolveGridTemplate(css, 1440, ["media-row"])).toBe(
      "var(--media-col, 240px) minmax(0, 1fr)",
    );
    expect(
      resolveGridTemplate(css, 1440, ["media-row", "media-row--scene"]),
    ).toBe("var(--media-col, 240px) minmax(0, 700px)");
  });

  it("场景形象图 cover 裁切时朝上取景，极端竖长素材不再只剩中段", () => {
    // 515×1378 的素材盖到 9:16 要藏 33.6% 高度：默认 50% 50% 上下等分，
    // 可见窗口容易落在纯色中段；向上取景保住人像上半身。
    expect(css).toMatch(
      /\.creation-replica \.media-row--scene \.flow-character-row__preview\s*\{[^}]*object-position:\s*center 25%;/,
    );
  });
});
