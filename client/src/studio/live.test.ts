import { beforeEach, describe, expect, it, vi } from "vitest";
import type {
  CurrentUser,
  GenerationBatch,
  GenerationBatchListPage,
  GenerationTask,
  MaterialItem,
  MaterialUploadIntent,
  OralAvatarRecord,
  OralTaskRecord,
  OralVoiceRecord,
  Project,
  ReplicaPipelineListPage,
  SimpleLibraryEntry,
  SimpleSceneLook,
  StudioStats,
  ViralVideoItem,
} from "../api";
import { measureStudio } from "../test/measureStudio";
import * as live from "./live";
import { createDraft } from "./state";

const api = vi.hoisted(() => ({
  archiveGenerationTask: vi.fn(),
  compileGenerationPrompt: vi.fn(),
  createGenerationBatch: vi.fn(),
  createProject: vi.fn(),
  createScriptVersion: vi.fn(),
  createScriptFromAudioTask: vi.fn(),
  createVideoUploadIntent: vi.fn(),
  getScriptFromAudioTask: vi.fn(),
  getLatestScriptFromAudioTask: vi.fn(),
  completeMaterialUpload: vi.fn(),
  completeVideoUpload: vi.fn(),
  defaultBatchProvider: vi.fn(async () => "metaso"),
  lockGenerationPrompt: vi.fn(),
  reviseGenerationPrompt: vi.fn(),
  createGenerationResultPreviewUrl: vi.fn(),
  createGenerationTaskPreviewUrl: vi.fn(),
  createMaterialUploadIntent: vi.fn(),
  downloadMaterialAsset: vi.fn(),
  getAssetDownloadUrl: vi.fn(),
  getCachedCharacterAssetUrl: vi.fn(),
  getGenerationBatch: vi.fn(),
  getOralTask: vi.fn(),
  getLatestProjectAnalysis: vi.fn(),
  getLatestProjectShotCards: vi.fn(),
  getStudioDraft: vi.fn(),
  deleteStudioDraft: vi.fn(),
  deleteProject: vi.fn(),
  listStudioSavedScripts: vi.fn(),
  saveStudioSavedScript: vi.fn(),
  getStudioAnalytics: vi.fn(async () => null),
  getStudioStats: vi.fn<() => Promise<StudioStats | null>>(async () => null),
  getLatestScriptVersion: vi.fn(),
  listCharacterSceneLooks: vi.fn(),
  listCharacterSceneLooksPage: vi.fn(),
  listGenerationBatches: vi.fn(),
  listReplicaPipelines: vi.fn<() => Promise<ReplicaPipelineListPage>>(
    async () => ({
      items: [],
      nextCursor: null,
      total: 0,
    }),
  ),
  listMaterials: vi.fn(),
  listOralAvatars: vi.fn<() => Promise<OralAvatarRecord[]>>(async () => []),
  listOralTasks: vi.fn<() => Promise<OralTaskRecord[]>>(async () => []),
  listOralTasksPage: vi.fn(),
  listOralVoices: vi.fn<() => Promise<OralVoiceRecord[]>>(async () => []),
  listViralVideos: vi.fn(),
  listProjects: vi.fn(),
  listSimpleCharacterLibrary: vi.fn(),
  listSimpleCharacterLibraryPage: vi.fn(),
  readAnalysisPayload: vi.fn(),
  putMaterial: vi.fn(),
  cancelGenerationBatch: vi.fn(),
  cancelOralTask: vi.fn(),
  cancelReplicaPipeline: vi.fn(),
  capturePromptSession: vi.fn<() => () => boolean>(() => () => true),
  deleteGenerationBatch: vi.fn(),
  deleteOralTask: vi.fn(),
  retryOralTaskArchive: vi.fn(),
  renameReplicaPipeline: vi.fn(),
  fetchReplicaPipeline: vi.fn(),
  resolveMaterials: vi.fn(),
  uploadMaterial: vi.fn(),
  uploadReferenceVideo: vi.fn(),
}));

vi.mock("../api", () => api);

import {
  batchFixture,
  oralFixture,
  replicaFixture,
  taskFactsFixture,
} from "../test/studioTaskFacts";
import {
  cancelStudioTask,
  discardCloudDraft,
  downloadStudioTaskResult,
  loadCloudDraft,
  loadDraftMaterials,
  loadMoreGenerationTasks,
  loadMoreOralTasks,
  loadMorePeople,
  loadMoreReplicaTasks,
  loadPeopleEntries,
  loadPersonAssets,
  loadProjectDraft,
  loadStudioData,
  loadStudioTaskDetail,
  loadTaskPreview,
  publishScriptVersion,
  refreshStaleTasks,
  reloadTasks,
  removeStudioGenerationTask,
  renameStudioGenerationTask,
  retryStudioTask,
  selectTasks,
  studioTaskStatus,
  type TaskDetail,
} from "./live";
import { mergeTaskPages } from "./taskResults";
import type { StudioStore, StudioTask, TaskFacts } from "./types";

function taskStore(taskFacts: TaskFacts): StudioStore {
  return {
    people: [],
    assets: [],
    materials: [],
    videos: [],
    projects: [],
    errors: [],
    loading: false,
    stats: null,
    taskFacts,
  };
}

describe("studioTaskStatus（FIX-01 批次展示态）", () => {
  const progress = (counts: Record<string, number>) => ({
    total_count: 4,
    terminal_count: 4,
    progress_percent: 100,
    counts,
  });

  it("部分成功、其余失败 → 部分完成；全部失败 → 失败", () => {
    expect(
      studioTaskStatus({
        status: "COMPLETED_WITH_FAILURES",
        progress: progress({ succeeded: 3, failed: 1, needs_attention: 0 }),
      }),
    ).toBe("partial");
    expect(
      studioTaskStatus({
        status: "COMPLETED_WITH_FAILURES",
        progress: progress({ succeeded: 0, failed: 4, needs_attention: 0 }),
      }),
    ).toBe("failed");
  });

  it("提交结果不确定 / 成片未入库的批次是待核对，不是失败", () => {
    expect(
      studioTaskStatus({
        status: "NEEDS_ATTENTION",
        progress: progress({ succeeded: 2, needs_attention: 1 }),
      }),
    ).toBe("uncertain");
    // 旧服务端只给 needs_attention_count 时同样识别。
    expect(
      studioTaskStatus({
        status: "RUNNING",
        progress: progress({}),
        needs_attention_count: 1,
      }),
    ).toBe("uncertain");
  });

  it("运行中的批次里有子任务失败，仍按服务端状态显示生成中", () => {
    expect(
      studioTaskStatus({
        status: "RUNNING",
        progress: progress({ running: 2, failed: 1, needs_attention: 0 }),
      }),
    ).toBe("running");
    expect(studioTaskStatus({ status: "QUEUED", progress: progress({}) })).toBe(
      "queued",
    );
    expect(
      studioTaskStatus({ status: "SUCCEEDED", progress: progress({}) }),
    ).toBe("completed");
    expect(
      studioTaskStatus({ status: "CANCELLED", progress: progress({}) }),
    ).toBe("cancelled");
  });
});

describe("一键复刻任务进入统一任务列表", () => {
  it("翻页重复主任务按最新绑定更新，旧批次不补新批次的成片与费用", async () => {
    const pipeline = (await api.listReplicaPipelines()).items[0];
    const [previous] = await reloadTaskRows(user);
    const latest = {
      ...previous,
      batchId: "batch-2",
      status: "queued" as const,
    };
    const old = {
      ...previous,
      batchId: "batch-1",
      resultId: "old-result",
      credits: { charged: 10, refunded: 0 },
    };
    expect(mergeTaskPages([old, latest], "history")).toEqual([latest]);
    const oldBatch: StudioTask = {
      ...old,
      id: "batch-1",
      backendKind: "generation_batch",
    };
    expect(mergeTaskPages([old, oldBatch, latest], "history")).toEqual([
      oldBatch,
      latest,
    ]);
    expect(latest.id).toBe(pipeline.id);
  });

  it("服务端收回项目访问后，列表和轮询都清除失效来源与首帧", async () => {
    const page = await api.listReplicaPipelines();
    const pipeline = page.items[0];
    const [previous] = await reloadTaskRows(user);
    api.listReplicaPipelines.mockResolvedValue({
      ...page,
      items: [{ ...pipeline, projectId: null, firstFrame: undefined }],
    });
    const next = await reloadTaskRows(user);
    const merged = poll(
      [{ ...previous, sourceAssetId: "source", sourceFrameAssetId: "frame" }],
      next,
    );
    expect(merged[0].projectId).toBeNull();
    expect(merged[0].sourceAssetId).toBeUndefined();
    expect(merged[0].sourceFrameAssetId).toBeUndefined();
    expect(merged[0].firstFrame).toBeUndefined();
  });

  beforeEach(() => {
    vi.resetAllMocks();
    api.listGenerationBatches.mockResolvedValue({ ...batchPage, items: [] });
    api.listOralTasksPage.mockResolvedValue({ items: [], total: 0 });
    api.listReplicaPipelines.mockResolvedValue({
      items: [
        {
          id: "pipe-1",
          projectId: "project-1",
          platform: "wechat_channels",
          videoId: "video-1",
          title: "一家四口参观双层乡墅",
          sourceTitle: "一家四口参观双层乡墅",
          status: "FIRST_FRAMING",
          stage: "first_frame",
          createdAt: "2026-12-03T14:55:39Z",
          updatedAt: "2026-12-03T15:10:56Z",
          coverUrl: "/media/viral-cover.jpg",
          progress: { step: 3, total: 5, label: "质检人物首帧" },
          firstFrame: {
            substage: "candidates",
            generatedCount: 3,
            checkedCount: 2,
            passedCount: 0,
            candidates: ["frame-1", "frame-2", "frame-3"].map((assetId) => ({
              assetId,
              state: "unchecked",
              issueCodes: [],
              issues: [],
            })),
          },
        },
      ],
      nextCursor: null,
      total: 1,
    });
  });

  it.each(["批次页缺项", "批次页失败"])(
    "复刻重做后%s，主任务新绑定不能沿用旧成片和费用",
    async (mode) => {
      const page = await api.listReplicaPipelines();
      const pipeline = page.items[0];
      const batch = batchPage.items[0];
      if (!pipeline || !batch) throw new Error("历史任务样本缺失");
      api.listReplicaPipelines.mockResolvedValue({
        ...page,
        items: [{ ...pipeline, batchId: "batch-2" }],
      });
      if (mode === "批次页失败")
        api.listGenerationBatches.mockRejectedValue(new Error("批次暂不可用"));
      const previous: StudioTask = {
        id: pipeline.id,
        backendKind: "replica_pipeline",
        backendId: pipeline.id,
        title: pipeline.title,
        type: "视频复刻",
        submitted: pipeline.createdAt,
        status: "completed",
        progressTotal: 5,
        batchId: batch.id,
        resultId: "result-1",
        credits: { charged: 6, refunded: 2 },
        feeSummary: { settledCredits: 6, reservedCredits: 0, newCredits: 0 },
        deliverableCount: 1,
        quantity: 1,
      };
      const [current] = poll([previous], await reloadTaskRows(user));
      expect(current?.batchId).toBe("batch-2");
      expect(current?.resultId).toBeUndefined();
      expect(current?.credits).toBeUndefined();
      expect(current?.feeSummary).toBeUndefined();
      expect(current?.deliverableCount).toBeUndefined();
      expect(current?.quantity).toBeUndefined();
    },
  );

  it.each(["batch-2", undefined])(
    "复刻重做的翻页补刷切换批次至 %s 时不带回原批次的成片和费用",
    async (batchId) => {
      const pipeline = (await api.listReplicaPipelines()).items[0];
      if (!pipeline) throw new Error("历史任务样本缺失");
      const previous: StudioTask = {
        id: pipeline.id,
        backendKind: "replica_pipeline",
        backendId: pipeline.id,
        title: pipeline.title,
        type: "视频复刻",
        submitted: pipeline.createdAt,
        status: "running",
        progressTotal: 5,
        batchId: "batch-1",
        resultId: "result-1",
        credits: { charged: 6, refunded: 2 },
        feeSummary: { settledCredits: 6, reservedCredits: 0, newCredits: 0 },
        deliverableCount: 1,
        quantity: 1,
      };
      api.fetchReplicaPipeline.mockResolvedValue({
        ...pipeline,
        batchId,
        awaitingSince: null,
      });
      api.getGenerationBatch.mockResolvedValue(
        generationBatch([], { id: "batch-2" }),
      );
      const refreshed = await refreshStaleTasks([previous], []);
      const [detail] = refreshed.map(live.detailTask);
      expect(detail).toBeDefined();
      expect(detail?.batchId).toBe(batchId);
      expect(detail?.resultId).toBeUndefined();
      expect(detail?.credits).toBeUndefined();
      expect(detail?.feeSummary).toBeUndefined();
      expect(
        refreshDetails([previous], refreshed)[0]?.resultId,
      ).toBeUndefined();
    },
  );

  it("复刻重做后主任务页失败，异批成片不能写入已确认的绑定", async () => {
    const page = await api.listReplicaPipelines();
    const pipeline = page.items[0];
    const batch = batchPage.items[0];
    if (!pipeline || !batch) throw new Error("历史任务样本缺失");
    const linked = {
      ...batch,
      id: "batch-2",
      replica_pipeline_id: pipeline.id,
      tasks: [generationTask({ result_asset_id: "result-2" })],
      credits: { charged_credits: 20, refunded_credits: 0 },
    };
    api.listGenerationBatches.mockResolvedValue({
      ...batchPage,
      items: [linked],
    });
    api.listReplicaPipelines.mockRejectedValue(new Error("主任务暂不可用"));
    const previous: StudioTask = {
      id: pipeline.id,
      backendKind: "replica_pipeline",
      backendId: pipeline.id,
      title: pipeline.title,
      type: "视频复刻",
      submitted: pipeline.createdAt,
      status: "completed",
      progressTotal: 5,
      batchId: batch.id,
      resultId: "result-1",
      credits: { charged: 6, refunded: 2 },
      feeSummary: { settledCredits: 6, reservedCredits: 0, newCredits: 0 },
      deliverableCount: 1,
      quantity: 1,
    };
    const [stub] = await reloadTaskRows(user);
    if (!stub) throw new Error("关联批次缺失");
    expect(stub).toMatchObject({
      batchId: "batch-2",
      resultId: "result-2",
      credits: { charged: 20, refunded: 0 },
    });
    expect(poll([previous], [stub])).toEqual([
      expect.objectContaining({ ...previous, syncUnavailable: true }),
    ]);
    const confirmed = {
      ...previous,
      batchId: "batch-2",
      resultId: "result-2",
      credits: { charged: 20, refunded: 0 },
    };
    const older = {
      ...stub,
      batchId: batch.id,
      resultId: "result-1",
      credits: previous.credits,
    };
    expect(poll([confirmed], [older])).toEqual([
      expect.objectContaining({ ...confirmed, syncUnavailable: true }),
    ]);
  });

  it("历史回放：复刻状态待核对、取数中断、退款落账、恢复后过期", async () => {
    const page = await api.listReplicaPipelines();
    const pipeline = page.items[0];
    const batch = batchPage.items[0];
    if (!pipeline || !batch) throw new Error("历史任务样本缺失");
    const old = {
      ...pipeline,
      batchId: batch.id,
      status: "GENERATING",
      reviewState: "submission_uncertain",
    };
    const linked = { ...batch, replica_pipeline_id: pipeline.id };
    api.listReplicaPipelines
      .mockResolvedValueOnce({ ...page, items: [old] })
      .mockRejectedValueOnce(new Error("暂未同步"))
      .mockResolvedValueOnce({
        ...page,
        items: [{ ...old, status: "EXPIRED" }],
      });
    api.listGenerationBatches
      .mockResolvedValueOnce({ ...batchPage, items: [linked] })
      .mockResolvedValue({
        ...batchPage,
        items: [
          {
            ...linked,
            status: "COMPLETED_WITH_FAILURES",
            credits: { charged_credits: 6, refunded_credits: 2 },
            progress: { ...batch.progress, counts: { succeeded: 1 } },
          },
        ],
      });
    const start = {
      taskFacts: (await live.reloadTasks(user)).taskFacts,
    } as StudioStore;
    const initial = selectTasks(start.taskFacts);
    expect(initial).toHaveLength(1);
    expect(initial[0]).toMatchObject({
      status: "uncertain",
      submissionUncertain: true,
      progressLabel: "成片结果待核对",
      deliverableCount: 0,
    });
    const stopped = live.mergeTaskPoll(
      start,
      start,
      await live.reloadTasks(user),
    );
    const interrupted = selectTasks(stopped.taskFacts);
    expect(interrupted).toEqual([
      {
        ...initial[0],
        syncUnavailable: true,
        deliverableCount: 1,
        credits: { charged: 6, refunded: 2 },
      },
    ]);
    const expired = selectTasks(
      live.mergeTaskPoll(stopped, stopped, await live.reloadTasks(user))
        .taskFacts,
    );
    expect(expired).toHaveLength(1);
    expect(expired[0]).toMatchObject({
      status: "failed",
      backendStatus: "EXPIRED",
      submissionUncertain: false,
      progressLabel: pipeline.progress.label,
      deliverableCount: 1,
      credits: { charged: 6, refunded: 2 },
    });
    // 首屏列表未返回同步标记时沿用历史值，过期终态不再补刷。
    expect(expired[0].syncUnavailable).toBe(true);
    expect(await refreshStaleTasks(expired, [])).toEqual([]);
    expect(api.fetchReplicaPipeline).not.toHaveBeenCalled();
  });

  it("轮询三路失败原样抛出批次错误，口播失败时保留成功批次", async () => {
    const failure = new Error("批次不可用");
    api.listGenerationBatches
      .mockRejectedValueOnce(failure)
      .mockResolvedValue(batchPage);
    api.listReplicaPipelines.mockRejectedValue(new Error("复刻不可用"));
    api.listOralTasksPage.mockRejectedValue(new Error("口播不可用"));
    await expect(reloadTaskRows(user)).rejects.toBe(failure);
    const tasks = await reloadTaskRows(user);
    expect(tasks).toHaveLength(1);
    expect(tasks[0]).toMatchObject({ id: "batch-1", status: "running" });
    expect(api.listGenerationBatches).toHaveBeenCalledTimes(2);
    expect(api.listReplicaPipelines).toHaveBeenCalledTimes(2);
    expect(api.listOralTasksPage).toHaveBeenCalledTimes(2);
  });

  it("尚未创建成片批次也立即显示原视频标题和首帧进度", async () => {
    const [task] = await reloadTaskRows(user);

    expect(task).toEqual(
      expect.objectContaining({
        id: "pipe-1",
        backendKind: "replica_pipeline",
        title: "一家四口参观双层乡墅",
        type: "视频复刻",
        status: "running",
        progressLabel: "质检人物首帧",
        sourceLabel: "视频号",
        poster: "/media/viral-cover.jpg",
        firstFrame: expect.objectContaining({
          generatedCount: 3,
          checkedCount: 2,
          candidateAssetIds: ["frame-1", "frame-2", "frame-3"],
        }),
      }),
    );
  });

  it("轮到客户操作的复刻带待办标记：状态仍是进行中，不混进「待核对」", async () => {
    const page = await api.listReplicaPipelines();
    const pipeline = page.items[0];
    if (!pipeline?.firstFrame) throw new Error("测试首帧缺失");
    api.listReplicaPipelines.mockResolvedValue({
      ...page,
      items: [
        {
          ...pipeline,
          status: "FIRST_FRAMING",
          needsAction: "first_frame_choice",
          firstFrame: {
            ...pipeline.firstFrame,
            autoRetryStopped: "STRUCTURAL_QUALITY_FAILURE",
          },
        },
      ],
    });

    const [task] = await reloadTaskRows(user);
    expect(task).toMatchObject({
      status: "running",
      submissionUncertain: false,
      pendingAction: "first_frame_choice",
      // 任务详情内嵌的处理卡片按这两个字段找回在途任务。
      sourcePlatform: pipeline.platform,
      sourceVideoId: pipeline.videoId ?? undefined,
      firstFrame: { autoRetryStopped: "STRUCTURAL_QUALITY_FAILURE" },
    });
  });

  it("本地上传的复刻只带素材编号，不把素材号当成平台原视频号", async () => {
    const page = await api.listReplicaPipelines();
    const pipeline = page.items[0];
    api.listReplicaPipelines.mockResolvedValue({
      ...page,
      items: [
        {
          ...pipeline,
          platform: "upload",
          videoId: "uploaded-asset-1",
        },
      ],
    });

    const [task] = await reloadTaskRows(user);
    expect(task).toMatchObject({
      sourcePlatform: "upload",
      sourceAssetId: "uploaded-asset-1",
    });
    expect(task.sourceVideoId).toBeUndefined();
  });

  it.each([
    ["FIRST_FRAMING", "首帧结果待核对"],
    ["GENERATING", "成片结果待核对"],
    ["NEEDS_REVIEW", "成片结果待核对"],
  ])("%s 提交回执不明时进入待处理并保留真实进度", async (status, label) => {
    const page = await api.listReplicaPipelines();
    const pipeline = page.items[0];
    if (!pipeline?.firstFrame) throw new Error("测试首帧缺失");
    api.listReplicaPipelines.mockResolvedValue({
      ...page,
      items: [
        {
          ...pipeline,
          status,
          ...(status === "FIRST_FRAMING"
            ? {
                firstFrame: {
                  ...pipeline.firstFrame,
                  reviewState: "submission_uncertain",
                },
              }
            : { reviewState: "submission_uncertain" }),
        },
      ],
    });

    const [task] = await reloadTaskRows(user);
    expect(task).toMatchObject({
      status: "uncertain",
      progressLabel: label,
      firstFrame: { checkedCount: 2, generatedCount: 3 },
    });
    expect(task?.retryAction).toBeUndefined();
  });

  it("旧详情的成片回执只在生成期间标为待核对，终态不回退", async () => {
    const pipeline = (await api.listReplicaPipelines()).items[0];
    api.fetchReplicaPipeline
      .mockResolvedValueOnce({
        ...pipeline,
        status: "GENERATING",
        stageDetail: { uncertain: true },
      })
      .mockResolvedValueOnce({
        ...pipeline,
        status: "DELIVERED",
        stageDetail: { uncertain: true },
      });
    await expect(
      loadDetail("replica_pipeline", "pipe-1"),
    ).resolves.toMatchObject({
      status: "uncertain",
      progressLabel: "成片结果待核对",
    });
    await expect(
      loadDetail("replica_pipeline", "pipe-1"),
    ).resolves.toMatchObject({
      status: "completed",
    });
  });

  it("关联成片批次后合并为同一行并沿用原视频标题", async () => {
    const batch = batchPage.items[0];
    if (!batch) throw new Error("测试批次缺失");
    api.listGenerationBatches.mockResolvedValue({
      ...batchPage,
      items: [{ ...batch, id: "batch-1", display_name: "视频复刻" }],
    });
    api.listReplicaPipelines.mockResolvedValue({
      items: [
        {
          ...(await api.listReplicaPipelines()).items[0],
          batchId: "batch-1",
          status: "GENERATING",
          progress: { step: 4, total: 5, label: "生成视频" },
        },
      ],
      nextCursor: null,
      total: 1,
    });

    const tasks = await reloadTaskRows(user);

    expect(tasks).toHaveLength(1);
    expect(tasks[0]).toEqual(
      expect.objectContaining({
        id: "pipe-1",
        batchId: "batch-1",
        title: "一家四口参观双层乡墅",
        progressLabel: "生成视频",
      }),
    );
  });

  it("历史复刻按批次数量回填，首屏排序保留同一时刻的原始顺序", async () => {
    const page = await api.listReplicaPipelines();
    const original = page.items[0];
    const batch = batchPage.items[0];
    if (!original || !batch) throw new Error("历史任务样本缺失");
    const pipeline = { ...original, batchId: batch.id, quantity: undefined };
    const linked = { ...batch, replica_pipeline_id: pipeline.id };
    const other = {
      ...batch,
      id: "a-ordinary",
      creation_kind: "independent",
      created_at: pipeline.createdAt,
    };
    api.listReplicaPipelines.mockResolvedValue({ ...page, items: [pipeline] });
    api.listGenerationBatches.mockResolvedValue({
      ...batchPage,
      items: [other, linked],
    });
    api.fetchReplicaPipeline.mockResolvedValue({
      ...pipeline,
      awaitingSince: null,
    });
    api.getGenerationBatch.mockResolvedValue(
      generationBatch([], { quantity: 2 }),
    );

    const tasks = await reloadTaskRows(user);
    expect(tasks.map((task) => task.id)).toEqual([pipeline.id, other.id]);
    expect(tasks[0]).toMatchObject({
      createdByUserId: batch.created_by_user_id,
      quantity: 2,
      progressTotal: pipeline.progress.total,
    });
    const detail = await loadDetail("replica_pipeline", pipeline.id);
    expect(detail.quantity).toBe(2);
    const [stub, canonical] = await Promise.all([
      loadMoreGenerationTasks("batch-next"),
      loadMoreReplicaTasks("replica-next"),
    ]);
    expect(selectTasks({ batches: stub.batches })[1]).toMatchObject({
      id: pipeline.id,
      batchId: batch.id,
    });
    expect(canonical.items[0]).toMatchObject({
      id: pipeline.id,
      quantity: undefined,
    });
  });

  it("列表和详情都保留复刻重做许可与恢复数量，批次快照不会覆盖主任务", async () => {
    const page = await api.listReplicaPipelines();
    const original = page.items[0];
    if (!original) throw new Error("测试复刻任务缺失");
    const pipeline = {
      ...original,
      batchId: "batch-1",
      status: "NEEDS_REVIEW_SETTLED",
      deliverableCount: 1,
      quantity: 1,
      canRegenerate: false,
    };
    api.listReplicaPipelines.mockResolvedValue({ ...page, items: [pipeline] });
    api.listGenerationBatches.mockResolvedValue(batchPage);
    api.fetchReplicaPipeline.mockResolvedValue({
      ...pipeline,
      awaitingSince: null,
    });
    api.getGenerationBatch.mockResolvedValue(
      generationBatch([], { quantity: 2 }),
    );
    const [listed] = await reloadTaskRows(user);
    const detail = await loadDetail("replica_pipeline", pipeline.id);
    for (const task of [listed, detail])
      expect(task).toMatchObject({
        canRegenerate: false,
        deliverableCount: 1,
        quantity: 1,
      });
  });

  it("详情只采纳同批交付快照，旧服务或批次错配时仍取原批次", async () => {
    const pipeline = (await api.listReplicaPipelines()).items[0];
    if (!pipeline) throw new Error("测试复刻任务缺失");
    const batch = generationBatch([], { quantity: 2 });
    const delivery = {
      id: batch.id,
      quantity: 2,
      progress: batch.progress,
      credits: { charged_credits: 8, refunded_credits: 3 },
      tasks: ["old", "current"].map((id) => ({
        status: "SUCCEEDED",
        result_asset_id: id,
        direct_result_available: false,
        superseded_by_task_id: id === "old" ? "current" : null,
      })),
    };
    const detail = {
      ...pipeline,
      batchId: batch.id,
      awaitingSince: null,
      quantity: 1,
      delivery,
    };
    api.fetchReplicaPipeline.mockResolvedValue(detail);
    api.getGenerationBatch.mockClear().mockResolvedValue(batch);
    const load = () => loadDetail("replica_pipeline", pipeline.id);
    expect(await load()).toMatchObject({
      quantity: 1,
      resultId: "current",
      credits: { charged: 8, refunded: 3 },
    });
    expect(api.getGenerationBatch).not.toHaveBeenCalled();
    for (const fallback of [undefined, { ...delivery, id: "other" }]) {
      api.fetchReplicaPipeline.mockResolvedValue({
        ...detail,
        delivery: fallback,
      });
      expect((await load()).resultId).toBeUndefined();
    }
    expect(api.getGenerationBatch.mock.calls).toEqual([[batch.id], [batch.id]]);
  });

  it("复刻列表暂不可用时仍用批次关联号保持同一主任务", async () => {
    const batch = batchPage.items[0];
    if (!batch) throw new Error("测试批次缺失");
    api.listGenerationBatches.mockResolvedValue({
      ...batchPage,
      items: [
        {
          ...batch,
          id: "batch-1",
          replica_pipeline_id: "pipe-1",
          creation_kind: "replica",
          display_name: "一家四口参观双层乡墅",
        },
      ],
    });
    api.listReplicaPipelines.mockRejectedValue(new Error("暂未同步"));

    const tasks = await reloadTaskRows(user);

    expect(tasks).toHaveLength(1);
    expect(tasks[0]).toEqual(
      expect.objectContaining({
        id: "pipe-1",
        backendKind: "replica_pipeline",
        backendId: "pipe-1",
        batchId: "batch-1",
        title: "一家四口参观双层乡墅",
        syncUnavailable: true,
      }),
    );
  });

  it("尚无成片批次时复刻取数失败保留旧行并标记真实同步异常", async () => {
    api.listGenerationBatches.mockResolvedValue({ ...batchPage, items: [] });
    api.listReplicaPipelines.mockRejectedValue(new Error("网络中断"));
    const previous: StudioTask = {
      id: "pipe-no-batch",
      backendKind: "replica_pipeline",
      backendId: "pipe-no-batch",
      projectId: "project-1",
      title: "无批次的首帧任务",
      type: "视频复刻",
      status: "running",
      submitted: "2026-12-03T14:55:39Z",
      updatedAt: "2026-12-03T15:10:56Z",
    };

    const store = {
      taskFacts: { replicas: [replicaFixture(previous)] },
    } as StudioStore;
    expect(
      selectTasks(
        live.mergeTaskPoll(store, store, await reloadTasks(user)).taskFacts,
      ),
    ).toEqual([
      expect.objectContaining({ ...previous, syncUnavailable: true }),
    ]);
  });

  it("复刻改名只更新标题并保留当前进度和候选", async () => {
    const current: StudioTask = {
      id: "pipe-rename",
      backendKind: "replica_pipeline",
      backendId: "pipe-rename",
      title: "原视频标题",
      type: "视频复刻",
      status: "running",
      submitted: "2026-12-03T14:55:39Z",
      progressLabel: "准备人物首帧",
      firstFrame: {
        generatedCount: 3,
        checkedCount: 2,
        passedCount: 0,
      },
    };
    api.renameReplicaPipeline.mockResolvedValue({
      id: "pipe-rename",
      title: "客户改名",
    });

    await expect(
      renameStudioGenerationTask(current, "  客户改名  "),
    ).resolves.toEqual({ ...current, title: "客户改名" });
    expect(api.renameReplicaPipeline).toHaveBeenCalledWith(
      "pipe-rename",
      "客户改名",
    );
  });
});

describe("loadPeopleEntries 并发加载（FIX-16）", () => {
  it("所有人物的签名地址请求同时发出，结果仍按原顺序组装", async () => {
    vi.resetAllMocks();
    api.listOralAvatars.mockResolvedValue([]);
    api.listOralVoices.mockResolvedValue([]);
    const resolvers: Array<(value: { url: string }) => void> = [];
    api.getCachedCharacterAssetUrl.mockImplementation(
      () =>
        new Promise<{ url: string }>((resolve) => {
          resolvers.push(resolve);
        }),
    );
    const entry = (id: string) =>
      ({
        identity_id: id,
        display_name: `人物${id}`,
        role: "",
        views: [{ asset_id: `face-${id}`, view_type: "FRONT_FACE" }],
        contact_sheet_asset_id: null,
        status: "PUBLISHED",
        scene_look_count: 0,
      }) as unknown as SimpleLibraryEntry;

    const loading = loadPeopleEntries(
      [entry("a"), entry("b"), entry("c")],
      null,
      3,
    );
    // 串行实现下这里只会发出 1 个请求（要等第一个人物完成才轮到下一个）。
    await vi.waitFor(() => expect(resolvers).toHaveLength(3));
    for (const [index, resolve] of resolvers.entries()) {
      resolve({ url: `/signed/${index}` });
    }
    const result = await loading;
    expect(result.people.map((person) => person.id)).toEqual(["a", "b", "c"]);
    expect(result.people.map((person) => person.portraitAssetId)).toEqual([
      "face-a",
      "face-b",
      "face-c",
    ]);
    expect(result.errors).toEqual([]);
  });

  it("保留实际封面资产以便局部恢复，正脸优先且签名失败也不丢资产号", async () => {
    vi.resetAllMocks();
    api.listOralAvatars.mockResolvedValue([]);
    api.listOralVoices.mockResolvedValue([]);
    api.getCachedCharacterAssetUrl.mockImplementation(async (id: string) => {
      if (id === "front") throw new Error("签名暂不可读");
      return { url: `/signed/${id}` };
    });
    const entry = (id: string, views: SimpleLibraryEntry["views"]) =>
      ({
        identity_id: id,
        display_name: id,
        role: "",
        views,
        contact_sheet_asset_id: null,
        status: "PUBLISHED",
        scene_look_count: 0,
      }) as unknown as SimpleLibraryEntry;
    const result = await loadPeopleEntries(
      [
        entry("front-person", [
          { asset_id: "side", view_type: "LEFT_SIDE" },
          { asset_id: "front", view_type: "FRONT_FACE" },
        ]),
        entry("side-person", [
          { asset_id: "side-fallback", view_type: "LEFT_SIDE" },
        ]),
        entry("no-photo", []),
      ],
      null,
      3,
    );
    expect(result.people.map((person) => person.portraitAssetId)).toEqual([
      "front",
      "side-fallback",
      undefined,
    ]);
    expect(result.people[0].portrait).toBeUndefined();
    expect(result.people[1].portrait).toBe("/signed/side-fallback");
    expect(api.getCachedCharacterAssetUrl.mock.calls.map(([id]) => id)).toEqual(
      ["front", "side-fallback"],
    );
  });
});

describe("任务轮询补刷与合并（FIX-07）", () => {
  const base: StudioTask = {
    id: "batch-old",
    backendKind: "generation_batch",
    backendId: "batch-old",
    batchId: "batch-old",
    title: "翻页加载的旧任务",
    type: "视频生成",
    status: "running",
    submitted: "2026-09-01T10:00:00Z",
    createdByUserId: "user-1",
  };

  it("历史按实际时刻排序，同刻按 ID 排序，未冻结的行变更时间后重新排序", () => {
    const fixed = Object.freeze({ ...base, id: "b" });
    const edit = { ...base, id: "a", submitted: "2026-09-01T18:00:00+08:00" };
    const unknown = Object.freeze({ ...base, id: "c", submitted: "—" });
    const rows = [fixed, unknown, edit];
    expect(mergeTaskPages(rows, "initial")).toEqual([fixed, edit, unknown]);
    expect(mergeTaskPages(rows, "history")).toEqual([edit, fixed, unknown]);
    edit.submitted = "2026-09-01T09:00:00Z";
    expect(mergeTaskPages(rows, "history")).toEqual([fixed, edit, unknown]);
  });

  it("同一批冻结的历史行再次排序时不再解析提交时间", () => {
    const rows = [
      Object.freeze({ ...base }),
      Object.freeze({
        ...base,
        id: "later",
        submitted: "2026-09-02T10:00:00Z",
      }),
    ];
    const first = mergeTaskPages(rows, "history");
    const parse = vi.spyOn(Date, "parse");
    try {
      const second = mergeTaskPages(rows, "history");
      expect(parse).not.toHaveBeenCalled();
      expect(second).toEqual(first);
    } finally {
      parse.mockRestore();
    }
  });

  it("只补刷第一页之外仍在进行中的任务，终态任务不再请求", async () => {
    const oralRunning: StudioTask = {
      ...base,
      id: "oral-deep-2",
      backendKind: "oral_task",
      backendId: "deep-2",
      batchId: undefined,
      type: "数字人口播",
    };
    const finished: StudioTask = {
      ...oralRunning,
      id: "oral-done",
      backendId: "done",
      status: "completed",
    };
    api.getOralTask.mockReset();
    api.getOralTask.mockResolvedValue({
      id: "deep-2",
      status: "SUCCEEDED",
      title: "翻页加载的旧任务",
      mode: "TTS",
      identity_id: "person-1",
      avatar_id: "avatar-1",
      voice_id: "voice-1",
      script_text: "正文",
      audio_asset_id: null,
      result_asset_id: "oral-result",
      duration_sec: 30,
      estimated_cost_fen: 100,
      created_at: "2026-09-08T00:00:00Z",
      updated_at: "2026-09-08T00:01:00Z",
    } satisfies OralTaskRecord);
    const refreshed = await refreshStaleTasks([oralRunning, finished], []);
    expect(api.getOralTask).toHaveBeenCalledExactlyOnceWith("deep-2");
    expect(refreshDetails([oralRunning, finished], refreshed)).toEqual([
      expect.objectContaining({
        id: "oral-deep-2",
        status: "completed",
        submitted: base.submitted,
      }),
    ]);
  });

  it("工作台基准：补刷十条，忽略已刷新、无来源、终态及单条读取失败", async () => {
    const history: StudioTask[] = Array.from({ length: 2000 }, (_, i) => ({
      ...base,
      id: `batch-${i}`,
      backendId: `batch-${i}`,
      batchId: `batch-${i}`,
      status: i === 3 ? "uncertain" : "running",
    }));
    history[1].backendKind = undefined;
    history[2].status = "failed";
    api.getGenerationBatch
      .mockReset()
      .mockImplementation(async (id: string) => {
        if (id === "batch-4") throw new Error("详情暂不可用");
        return generationBatch([], { id, status: "FAILED" });
      });
    let details: TaskDetail[] = [];
    await measureStudio(
      "stale-2000",
      async () => {
        details = await refreshStaleTasks(history, [history[0]]);
      },
      () => ({ details: api.getGenerationBatch.mock.calls.length }),
    );
    expect(
      api.getGenerationBatch.mock.calls.slice(-10).map(([id]) => id),
    ).toEqual(history.slice(3, 13).map((task) => task.id));
    const refreshed = refreshDetails(history, details);
    expect(refreshed.map((task) => task?.id)).toEqual(
      history
        .slice(3, 13)
        .filter((task) => task.id !== "batch-4")
        .map((task) => task.id),
    );
    for (const task of refreshed)
      expect(task).toMatchObject({
        status: "failed",
        submitted: base.submitted,
        createdByUserId: base.createdByUserId,
      });
    api.getGenerationBatch.mockReset();
  });

  it.each([40, 2000])(
    "工作台基准：%i 条历史任务刷新保持顺序和退款变化",
    async (size) => {
      const previous = Array.from({ length: size }, (_, i) => ({
        ...base,
        id: `b${i}`,
        batchId: `b${i}`,
        backendId: `b${i}`,
      }));
      const refreshed = previous.slice(0, 20).map((task) => ({ ...task }));
      const store = { taskFacts: taskFactsFixture(previous) } as StudioStore;
      const page = {
        taskFacts: taskFactsFixture(refreshed),
        errors: [],
        pagination: {
          generationTasks: { nextCursor: null, total: 20 },
          replicaTasks: { nextCursor: null, total: 0 },
          oralTasks: { loaded: 0, total: 0 },
        },
      };
      const initial = selectTasks(store.taskFacts);
      let merged = store;
      await measureStudio(
        `poll-${size}`,
        () => {
          for (let i = 0; i < 50; i++)
            merged = live.mergeTaskPoll(store, store, page);
        },
        () => ({}),
      );
      expect(merged).toBe(store);
      expect(selectTasks(merged.taskFacts)).toEqual(initial);
      const refund = { ...refreshed[0], credits: { charged: 8, refunded: 8 } };
      const changed = selectTasks(
        live.mergeTaskPoll(store, store, {
          ...page,
          taskFacts: { batches: [batchFixture(refund)] },
        }).taskFacts,
      );
      expect(changed[0]).toMatchObject(refund);
      expect(changed).not.toEqual(initial);
      expect(previous[0].credits).toBeUndefined();
    },
  );

  it("首屏单项变化时保留历史行，退款和任务归属按最新事实展示", () => {
    const batches = Array.from({ length: 2000 }, (_, i) =>
      batchFixture({
        ...base,
        id: `b${i}`,
        credits: { charged: 8, refunded: 0 },
      }),
    );
    const store = taskStore({ batches });
    const before = selectTasks(store.taskFacts);
    const firstPage = structuredClone(batches.slice(0, 20));
    firstPage[0].display_name = "新名称";
    firstPage[0].credits = { charged_credits: 8, refunded_credits: 2 };
    const changed = live.mergeTaskPoll({ ...store, tasks: before }, store, {
      taskFacts: { batches: firstPage },
      pagination: undefined,
    });
    const after = selectTasks(changed.taskFacts);
    expect(after.map((row) => row.id)).toEqual(before.map((row) => row.id));
    expect(after[0]).toMatchObject({
      title: "新名称",
      credits: { charged: 8, refunded: 2 },
    });
    expect(before[0].credits?.refunded).toBe(0);
    const reassigned = selectTasks({
      batches: [{ ...batches[0], created_by_user_id: "user-2" }],
    });
    expect(reassigned[0].createdByUserId).toBe("user-2");
    expect(reassigned[0].title).toBe(base.title);
    expect(changed.taskFacts?.batches?.[1]).toBe(firstPage[1]);
    expect(
      after.slice(20).every((row, index) => row === before[index + 20]),
    ).toBe(true);
    expect(Object.isFrozen(after[20])).toBe(true);
    expect(Object.isFrozen(after[20].credits)).toBe(true);
    const edited = live.applyTaskEdit(changed, after[0], { title: "手动改名" });
    const renamed = selectTasks(edited.taskFacts);
    expect(renamed[0].title).toBe("手动改名");
    expect(renamed[20]).toBe(after[20]);
    expect(after[0].title).toBe("新名称");
  });

  it("复刻断联只影响当前投影，恢复后不残留上轮标记", () => {
    const batch = { ...batchFixture(base), replica_pipeline_id: "replica-1" };
    const facts = { batches: [batch] };
    const connected = selectTasks(facts);
    const offline = selectTasks({ ...facts, replicaUnavailable: true });
    expect(offline[0].syncUnavailable).toBe(true);
    expect(connected[0].syncUnavailable).toBeUndefined();
    expect(selectTasks(facts)[0].syncUnavailable).toBeUndefined();
  });

  it("同一批次的预览覆盖受当前生成任务约束，替换成片后撤销旧覆盖", () => {
    const batch = batchFixture({ ...base, resultId: "original" });
    const previews = {
      [batch.id]: {
        batchId: batch.id,
        previous: "original",
        resultId: "preview",
        generationTaskId: "task-1",
      },
    };
    const facts = {
      batches: [{ ...batch, tasks: [{ ...batch.tasks[0], id: "task-1" }] }],
    };
    expect(selectTasks({ ...facts, previews })[0].resultId).toBe("preview");
    expect(selectTasks(facts)[0].resultId).toBe("original");
    const updated = { ...batch, tasks: [{ ...batch.tasks[0], id: "task-2" }] };
    expect(selectTasks({ batches: [updated], previews })[0].resultId).toBe(
      "original",
    );
  });

  it("合并时原位更新并保持排序，新任务放最前", () => {
    const second: StudioTask = { ...base, id: "batch-2", title: "第二条" };
    const fresh: StudioTask = { ...base, id: "batch-new", title: "新任务" };
    const merged = poll(
      [base, second],
      [{ ...second, status: "completed" }, fresh],
    );
    expect(merged.map((task) => [task.id, task.status])).toEqual([
      ["batch-new", "running"],
      ["batch-old", "running"],
      ["batch-2", "completed"],
    ]);
  });

  it("复刻取数失败时批次 stub 只补成片，不覆盖旧的真实阶段与首帧子进度", () => {
    const previous: StudioTask = {
      ...base,
      id: "pipeline-sync",
      backendKind: "replica_pipeline",
      backendId: "pipeline-sync",
      batchId: "batch-sync",
      type: "视频复刻",
      title: "原视频标题",
      progressLabel: "质检人物首帧",
      progressStep: 3,
      progressTotal: 5,
      firstFrame: { generatedCount: 3, checkedCount: 1, passedCount: 1 },
    };
    const linkedBatchStub: StudioTask = {
      ...base,
      id: previous.id,
      backendKind: "replica_pipeline",
      backendId: previous.id,
      batchId: previous.batchId,
      title: "批次内部名",
      deliverableCount: 1,
      resultId: "result-sync",
      syncUnavailable: true,
    };

    expect(poll([previous], [linkedBatchStub])).toEqual([
      expect.objectContaining({
        title: "原视频标题",
        progressStep: 3,
        firstFrame: expect.objectContaining({ checkedCount: 1 }),
        deliverableCount: 1,
        resultId: "result-sync",
        syncUnavailable: true,
      }),
    ]);
  });

  it("历史任务跨页重复时都能更新，旧任务保留来源和首帧", () => {
    const old: StudioTask = {
      ...base,
      backendKind: "replica_pipeline",
      progressTotal: 5,
      sourceAssetId: "source",
      sourceFrameAssetId: "frame",
    };
    const fresh: StudioTask = {
      ...base,
      backendKind: "replica_pipeline",
      progressTotal: 5,
      status: "completed",
      resultId: "result",
    };
    const incoming = { ...base, id: "new", batchId: "new" };
    expect(poll([old, old], [fresh, incoming])).toEqual([
      expect.objectContaining({ id: incoming.id }),
      expect.objectContaining({
        id: old.id,
        sourceAssetId: "source",
        sourceFrameAssetId: "frame",
        resultId: "result",
        status: "completed",
      }),
    ]);
  });

  it("复刻主任务出现后移除关联批次的重复行", () => {
    const batch: StudioTask = {
      ...base,
      id: "batch-replica",
      backendKind: "generation_batch",
      backendId: "batch-replica",
      batchId: "batch-replica",
      type: "视频复刻",
    };
    const pipeline: StudioTask = {
      ...base,
      id: "pipeline-replica",
      backendKind: "replica_pipeline",
      backendId: "pipeline-replica",
      batchId: "batch-replica",
      type: "视频复刻",
      title: "原视频标题",
      progressTotal: 5,
    };

    expect(poll([batch], [pipeline])).toEqual([
      expect.objectContaining({
        id: pipeline.id,
        title: pipeline.title,
        batchId: batch.id,
      }),
    ]);
  });
});

it("轮询比较原始首屏，保持无变化引用并识别项目、交付、退款与重做变化", () => {
  const batch = batchPage.items[0];
  const replica = replicaFixture({
    id: "replica",
    title: "复刻",
    type: "视频复刻",
    status: "running",
    submitted: batch.created_at,
    batchId: batch.id,
  });
  const store = taskStore({ batches: [batch], replicas: [replica] });
  const poll = (nextBatch = batch, nextReplica = replica) =>
    live.mergeTaskPoll(store, store, {
      taskFacts: { batches: [nextBatch], replicas: [nextReplica] },
      pagination: undefined,
    });
  expect(poll({ ...batch }, { ...replica })).toBe(store);
  for (const patch of [
    { display_name: "重命名" },
    { status: "FAILED" },
    { progress: { ...batch.progress, progress_percent: 60 } },
    { tasks: [generationTask({ result_asset_id: "new-asset" })] },
    { credits: { charged_credits: 8, refunded_credits: 8 } },
  ])
    expect(poll({ ...batch, ...patch })).not.toBe(store);
  for (const patch of [
    { projectId: null },
    { canRegenerate: true },
    { quantity: 2 },
    { batchId: "new-batch" },
    { deliverableCount: 1 },
  ])
    expect(poll(batch, { ...replica, ...patch })).not.toBe(store);
});

it("首屏先展示批次，历史按时间混排，下一轮只前插新任务", () => {
  const batch = batchPage.items[0];
  const oral = oralFixture({
    id: "oral-one",
    title: "口播",
    type: "数字人口播",
    status: "running",
    submitted: "2027-01-01",
  });
  const store = taskStore({ batches: [batch], oral: [oral] });
  expect(selectTasks(store.taskFacts).map((row) => row.id)).toEqual([
    batch.id,
    "oral-one",
  ]);
  const history = live.mergeTaskHistory(store, {
    oral: { items: [], loaded: 1, total: 1 },
  });
  expect(selectTasks(history.taskFacts).map((row) => row.id)).toEqual([
    "oral-one",
    batch.id,
  ]);
  const page = {
    taskFacts: { batches: [{ ...batch, id: "new" }, batch], oral: [oral] },
    pagination: undefined,
  };
  const merged = live.mergeTaskPoll(history, history, page);
  const displayed = { ...history, tasks: selectTasks(history.taskFacts) };
  expect(live.mergeTaskPoll(displayed, history, page)).toEqual(merged);
  // 等待列表响应时加载了历史页，沿用最新混排顺序。
  const beforeHistory = { ...store, tasks: selectTasks(store.taskFacts) };
  expect(live.mergeTaskPoll(beforeHistory, history, page)).toEqual(
    live.mergeTaskPoll(store, history, page),
  );
  expect(selectTasks(merged.taskFacts).map((row) => row.id)).toEqual([
    "new",
    "oral-one",
    batch.id,
  ]);
  const next = live.mergeTaskPoll(merged, merged, {
    ...page,
    taskFacts: {
      batches: [{ ...batch, id: "newer" }, ...page.taskFacts.batches],
    },
  });
  expect(selectTasks(next.taskFacts).map((row) => row.id)).toEqual([
    "newer",
    "new",
    "oral-one",
    batch.id,
  ]);
});

it("同批详情覆盖旧交付，主任务单边刷新不回退，新批次列表接管交付", () => {
  const batch = batchPage.items[0];
  const replica = replicaFixture({
    id: "replica",
    title: "复刻",
    type: "视频复刻",
    status: "running",
    submitted: batch.created_at,
    batchId: batch.id,
  });
  const store = { taskFacts: { replicas: [replica] } } as StudioStore;
  const detail = generationBatch(
    [generationTask({ result_asset_id: "detail" })],
    { id: batch.id },
  );
  const updated = live.updateGenerationBatch(store, batch.id, detail);
  const next = live.mergeTaskPoll(updated, updated, {
    taskFacts: { replicas: [{ ...replica, status: "DELIVERED" }] },
    pagination: undefined,
  });
  expect(selectTasks(next.taskFacts)[0].resultId).toBe("detail");
  const listed = live.mergeTaskPoll(next, next, {
    taskFacts: {
      batches: [
        { ...batch, tasks: [generationTask({ result_asset_id: "listed" })] },
      ],
      replicas: [replica],
    },
    pagination: undefined,
  });
  expect(selectTasks(listed.taskFacts)[0].resultId).toBe("listed");
  expect(listed.taskFacts?.replicas?.[0].delivery).toBeUndefined();
});

it("同批详情只保存一次，面板刷新和替换后采用新的交付与退款", () => {
  const batch = batchPage.items[0];
  const replica = replicaFixture({
    id: "r",
    title: "复刻",
    type: "视频复刻",
    status: "running",
    submitted: batch.created_at,
    batchId: batch.id,
  });
  const detail = generationBatch([generationTask({ result_asset_id: "old" })], {
    id: batch.id,
  });
  const store = { taskFacts: { replicas: [replica] } } as StudioStore;
  const next = live.updateTaskDetail(store, {
    kind: "generation_batch",
    row: detail,
  });
  expect(next.taskFacts?.details).toHaveLength(1);
  expect(next.taskFacts?.replicas?.[0].delivery).toBeUndefined();
  const fresh = {
    ...batch,
    replica_pipeline_id: "r",
    credits: { charged_credits: 4, refunded_credits: 2 },
    tasks: [generationTask({ result_asset_id: "new" })],
  };
  for (const mode of ["refresh", "replace"] as const) {
    const latest = live.mergeGenerationPage(
      next,
      { batches: [fresh], nextCursor: null, total: 1 },
      mode,
    );
    expect(latest.taskFacts?.details).toEqual([]);
    expect(selectTasks(latest.taskFacts)[0]).toMatchObject({
      resultId: "new",
      credits: { refunded: 2 },
    });
  }
});

it("详情来源和首帧留在复刻主行，连续相同轮询复用原引用", () => {
  const row = replicaFixture({
    id: "r",
    title: "复刻",
    type: "视频复刻",
    status: "running",
    submitted: "2026-01-01",
  });
  const replicas = [{ ...row, id: "r1" }, row];
  const store = { taskFacts: { replicas } } as StudioStore;
  const detail = live.updateTaskDetail(store, {
    kind: "replica_pipeline",
    row: {
      ...row,
      sourceFrameAssetId: "frame",
      stageDetail: { sourceAssetId: "source" },
    },
  });
  const page = { taskFacts: { replicas }, pagination: undefined };
  const merged = live.mergeTaskPoll(detail, detail, page);
  expect(live.mergeTaskPoll(merged, merged, page)).toBe(merged);
  expect(selectTasks(merged.taskFacts)[1]).toMatchObject({
    sourceFrameAssetId: "frame",
    sourceAssetId: "source",
  });
});

it("正在读取的旧复刻详情不能覆盖新名称，精简交付归入已有批次", () => {
  const batch = batchPage.items[0];
  const row = replicaFixture({
    id: "r",
    title: "旧名",
    type: "视频复刻",
    status: "running",
    submitted: batch.created_at,
    batchId: batch.id,
  });
  const before = taskStore({ batches: [batch], replicas: [row] });
  const current = {
    ...before,
    taskFacts: { ...before.taskFacts, replicas: [{ ...row, title: "新名" }] },
  };
  const delivery = {
    id: batch.id,
    progress: batch.progress,
    quantity: 1,
    tasks: [generationTask({ result_asset_id: "new" })],
  };
  const next = live.updateTaskDetail(
    current,
    { kind: "replica_pipeline", row: { ...row, delivery } },
    before.taskFacts,
  );
  expect(selectTasks(next.taskFacts)[0]).toMatchObject({
    title: "新名",
    resultId: "new",
  });
  expect(next.taskFacts?.replicas?.[0].delivery).toBeUndefined();
  expect(next.taskFacts?.batches?.[0].tasks).toBe(batch.tasks);
});

it("非首屏详情删除后，迟到的列表和补刷都不能恢复它", () => {
  const row = generationBatch([generationTask()]);
  const detail = { kind: "generation_batch" as const, row };
  const start = live.updateTaskDetail({} as StudioStore, detail);
  const removed = live.updateGenerationBatch(start, row.id, null);
  for (const page of [
    { batches: [{ ...batchPage.items[0], id: row.id }] },
    {},
  ]) {
    const next = live.mergeTaskPoll(
      start,
      removed,
      { taskFacts: page, pagination: undefined },
      [detail],
    );
    expect(selectTasks(next.taskFacts)).toEqual([]);
  }
});

it("复刻详情补刷成功后清除失联标志，保留同批交付", () => {
  const replica = replicaFixture({
    id: "replica",
    title: "复刻",
    type: "视频复刻",
    status: "running",
    submitted: "2026-01-01",
  });
  const store = {
    taskFacts: { replicas: [{ ...replica, syncUnavailable: true }] },
  } as StudioStore;
  const next = live.updateTaskDetail(store, {
    kind: "replica_pipeline",
    row: replica,
  });
  expect(selectTasks(next.taskFacts)[0].syncUnavailable).toBeFalsy();
});

it("复刻翻页换批次时清除旧交付，口播重复沿用先到的记录", () => {
  const replica = replicaFixture({
    id: "r",
    title: "复刻",
    type: "视频复刻",
    status: "completed",
    submitted: "2026-01-01",
    batchId: "left",
  });
  const oral = oralFixture({
    id: "oral-o",
    title: "口播",
    type: "数字人口播",
    status: "running",
    submitted: "2026-01-01",
  });
  const store = {
    taskFacts: {
      replicas: [
        {
          ...replica,
          delivery: generationBatch([generationTask()], { id: "left" }),
        },
      ],
      oral: [oral],
    },
  } as unknown as StudioStore;
  const next = live.mergeTaskHistory(store, {
    replica: {
      items: [{ ...replica, batchId: "right", status: "ENQUEUED" }],
      total: 2,
      nextCursor: null,
    },
  });
  const history = live.mergeTaskHistory(next, {
    oral: { items: [{ ...oral, title: "重复" }], total: 2, loaded: 2 },
  });
  const tasks = selectTasks(history.taskFacts);
  const updated = tasks.find((row) => row.id === "r");
  expect(updated).toMatchObject({ batchId: "right", status: "queued" });
  expect(updated?.credits).toBeUndefined();
  expect(updated?.resultId).toBeUndefined();
  expect(tasks.find((row) => row.id === "oral-o")?.title).toBe("口播");
});

it("复刻列表失败时跳过复刻补刷，其他类型仍按原规则处理", async () => {
  api.fetchReplicaPipeline.mockClear();
  const task: StudioTask = {
    id: "r",
    title: "复刻",
    type: "视频复刻",
    status: "running",
    backendKind: "replica_pipeline",
    submitted: "2026-01-01",
  };
  await refreshStaleTasks([task], [], true);
  expect(api.fetchReplicaPipeline).not.toHaveBeenCalled();
});

function view(store: StudioStore) {
  return {
    ...store,
    tasks: selectTasks(store.taskFacts),
    generationBatches: store.taskFacts?.batches,
  };
}

async function loadData(...args: Parameters<typeof loadStudioData>) {
  return view(await loadStudioData(...args));
}

async function loadDetail(...args: Parameters<typeof loadStudioTaskDetail>) {
  return live.detailTask(await loadStudioTaskDetail(...args));
}

async function reloadTaskRows(current: CurrentUser) {
  return selectTasks((await reloadTasks(current)).taskFacts);
}

function poll(previous: StudioTask[], incoming: StudioTask[]) {
  const store = { taskFacts: taskFactsFixture(previous) } as StudioStore;
  return selectTasks(
    live.mergeTaskPoll(store, store, {
      taskFacts: taskFactsFixture(incoming),
      pagination: {
        generationTasks: { nextCursor: null, total: 0 },
        replicaTasks: { nextCursor: null, total: 0 },
        oralTasks: { loaded: 0, total: 0 },
      },
    }).taskFacts,
  );
}

function refreshDetails(previous: StudioTask[], details: TaskDetail[]) {
  const store = { taskFacts: taskFactsFixture(previous) } as StudioStore;
  const tasks = selectTasks(
    details.reduce(
      (current, detail) => live.updateTaskDetail(current, detail),
      store,
    ).taskFacts,
  );
  return details.map((detail) =>
    tasks.find((task) => task.backendId === detail.row.id),
  );
}

const user: CurrentUser = {
  id: "user-1",
  username: "owner",
  display_name: "业主",
  role: "customer",
};

const project: Project = {
  id: "project-1",
  owner_user_id: "user-1",
  name: "三层新中式乡墅",
  status: "READY",
  reference_asset_id: "source-video-1",
  reference_upload_status: "READY",
  analysis_status: "READY",
};

const person: SimpleLibraryEntry = {
  identity_id: "person-1",
  persona_id: "persona-1",
  version_number: 1,
  display_name: "张工",
  role: "乡墅设计师",
  service_scope: "乡墅设计",
  target_audience: "准备建房家庭",
  expression_style: "专业直白",
  owner_user_id: "user-1",
  status: "PUBLISHED",
  contact_sheet_asset_id: "sheet-1",
  generation_source: "image_provider",
  model: "gpt-image-2",
  scene_look_count: 0,
  views: [
    { view_type: "FRONT_FACE", asset_id: "face-1" },
    { view_type: "FRONT_FULL", asset_id: "full-1" },
  ],
};

describe("任务详情按稳定对象类型读取", () => {
  it("普通生成按 batch id、口播按 oral task id 加载且不串型", async () => {
    api.getGenerationBatch.mockResolvedValue({
      id: "batch-deep",
      project_id: "project-1",
      project_name: "联调项目名称",
      prompt_version_id: "prompt-1",
      status: "SUCCEEDED",
      quantity: 1,
      stale: false,
      display_name: null,
      creation_kind: "independent",
      progress: {
        total_count: 1,
        terminal_count: 1,
        progress_percent: 100,
        counts: { succeeded: 1 },
      },
      tasks: [
        {
          id: "generation-task-1",
          status: "SUCCEEDED",
          archive_status: "ARCHIVED",
          quality_status: "PASSED",
          quality_issue_codes: [],
          result_asset_id: "result-1",
          direct_result_available: false,
          stage: "COMPLETED",
          provider: "metaso",
          model: "h3",
          provider_task_id_tail: null,
          attempt: 1,
          archive_retry_count: 0,
          estimated_cost: null,
          actual_cost: null,
          error_code: null,
          error_message_redacted: null,
          submitted_at: "2026-09-08T00:00:00Z",
          started_at: null,
          completed_at: "2026-09-08T00:01:00Z",
          duration_seconds: 8,
          retry_of_task_id: null,
          superseded_by_task_id: null,
          superseded_at: null,
          retry_reason: null,
          retry_requested_at: null,
          available_actions: [],
          prompt_snapshot: null,
        },
      ],
    } satisfies GenerationBatch);
    api.getOralTask.mockResolvedValue({
      id: "oral-deep",
      status: "SUCCEEDED",
      title: "深页口播",
      mode: "AUDIO",
      identity_id: "person-1",
      avatar_id: "avatar-1",
      voice_id: null,
      script_text: null,
      audio_asset_id: "audio-1",
      result_asset_id: "oral-result",
      duration_sec: 30,
      estimated_cost_fen: 100,
      created_at: "2026-09-08T00:00:00Z",
      updated_at: "2026-09-08T00:01:00Z",
    } satisfies OralTaskRecord);
    api.fetchReplicaPipeline.mockResolvedValue({
      id: "pipeline-deep",
      projectId: "project-1",
      platform: "wechat_channels",
      videoId: "video-1",
      status: "DELIVERED",
      stage: "delivered",
      createdAt: "2026-09-08T00:00:00Z",
      updatedAt: "2026-09-08T00:01:00Z",
      awaitingSince: null,
      title: "一家四口参观双层乡墅",
      sourceTitle: "一家四口参观双层乡墅",
      batchId: "batch-deep",
      stageDetail: { sourceAssetId: "source-deep" },
      coverUrl: "/media/deep-cover.jpg",
      sourceFrameAssetId: "source-opening-deep",
      feeSummary: {
        settledCredits: 8,
        reservedCredits: 3,
        newCredits: 0,
      },
      progress: { step: 5, total: 5, label: "已交付" },
    });

    await expect(
      loadDetail("generation_batch", "batch-deep"),
    ).resolves.toMatchObject({
      id: "batch-deep",
      backendKind: "generation_batch",
      backendId: "batch-deep",
      title: "联调项目名称",
      type: "视频生成",
    });
    await expect(loadDetail("oral_task", "oral-deep")).resolves.toMatchObject({
      id: "oral-oral-deep",
      backendKind: "oral_task",
      backendId: "oral-deep",
      type: "数字人口播",
    });
    await expect(
      loadDetail("replica_pipeline", "pipeline-deep"),
    ).resolves.toMatchObject({
      id: "pipeline-deep",
      backendKind: "replica_pipeline",
      backendId: "pipeline-deep",
      batchId: "batch-deep",
      title: "一家四口参观双层乡墅",
      status: "completed",
      sourceAssetId: "source-deep",
      sourceFrameAssetId: "source-opening-deep",
      poster: "/media/deep-cover.jpg",
      feeSummary: {
        settledCredits: 8,
        reservedCredits: 3,
        newCredits: 0,
      },
      deliverableCount: 1,
      resultId: "result-1",
    });
    expect(api.getGenerationBatch).toHaveBeenCalledWith("batch-deep");
    expect(api.getGenerationBatch).toHaveBeenCalledTimes(2);
    expect(api.getOralTask).toHaveBeenCalledWith("oral-deep");
  });
});

const batchPage = {
  next_cursor: null,
  items: [
    {
      id: "batch-1",
      project_id: "project-1",
      project_name: "三层新中式乡墅",
      created_by_user_id: "user-1",
      created_by_display_name: "业主",
      prompt_version_id: "prompt-1",
      status: "RUNNING",
      quantity: 2,
      created_at: "2026-09-05T09:30:00+08:00",
      updated_at: "2026-09-05T09:31:00+08:00",
      display_name: "庭院镜头生成",
      creation_kind: "replica",
      progress: {
        total_count: 2,
        terminal_count: 0,
        progress_percent: 37,
        counts: { RUNNING: 2 },
      },
      total_estimated_cost: null,
      total_actual_cost: null,
      needs_attention_count: 0,
      has_results: false,
      tasks: [],
    },
  ],
} as GenerationBatchListPage;

function generationTask(
  overrides: Partial<GenerationTask> = {},
): GenerationTask {
  return {
    id: "generation-task-1",
    status: "SUCCEEDED",
    archive_status: "ARCHIVED",
    quality_status: "PASSED",
    quality_issue_codes: [],
    result_asset_id: "result-1",
    direct_result_available: false,
    stage: "COMPLETED",
    provider: "minimax",
    model: "h3",
    provider_task_id_tail: "task-1",
    attempt: 1,
    archive_retry_count: 0,
    estimated_cost: null,
    actual_cost: null,
    error_code: null,
    error_message_redacted: null,
    submitted_at: "2026-09-05T09:30:00+08:00",
    started_at: "2026-09-05T09:30:10+08:00",
    completed_at: "2026-09-05T09:31:00+08:00",
    duration_seconds: 8,
    retry_of_task_id: null,
    superseded_by_task_id: null,
    superseded_at: null,
    retry_reason: null,
    retry_requested_at: null,
    available_actions: [],
    prompt_snapshot: null,
    ...overrides,
  };
}

function generationBatch(
  tasks: GenerationTask[],
  overrides: Partial<GenerationBatch> = {},
): GenerationBatch {
  return {
    id: "batch-1",
    project_id: "project-1",
    prompt_version_id: "prompt-1",
    status: "SUCCEEDED",
    quantity: tasks.length,
    stale: false,
    creation_kind: "replica",
    progress: {
      total_count: tasks.length,
      terminal_count: tasks.length,
      progress_percent: 100,
      counts: { succeeded: tasks.length },
    },
    tasks,
    ...overrides,
  };
}

const studioTask: StudioTask = {
  id: "batch-1",
  batchId: "batch-1",
  projectId: "project-1",
  title: "庭院镜头生成",
  type: "视频生成",
  status: "completed",
  submitted: "2026-09-05T09:30:00+08:00",
};

describe("真实 Studio 只读适配器", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    api.listProjects.mockResolvedValue([project]);
    api.listSimpleCharacterLibrary.mockResolvedValue([person]);
    api.listSimpleCharacterLibraryPage.mockImplementation(async (filters) => {
      const items = await api.listSimpleCharacterLibrary();
      const limit = filters?.limit ?? items.length;
      return {
        items: items.slice(0, limit),
        next_cursor: items.length > limit ? "people-next" : null,
        total: items.length,
      };
    });
    api.listCharacterSceneLooksPage.mockImplementation(async () => {
      const items = await api.listCharacterSceneLooks();
      return { items, total: items.length, limit: 12, offset: 0 };
    });
    api.listOralTasksPage.mockImplementation(async () => {
      const items = await api.listOralTasks();
      return { items, total: items.length, limit: 20, offset: 0 };
    });
    api.listOralAvatars.mockResolvedValue([]);
    api.listOralVoices.mockResolvedValue([]);
    api.listViralVideos.mockImplementation((platform: string) =>
      Promise.resolve({
        platform,
        sort: "hot",
        categories: [],
        items: [],
        fetchedAt: null,
      }),
    );
    api.listGenerationBatches.mockResolvedValue(batchPage);
    api.listMaterials.mockResolvedValue({
      items: [],
      page: 1,
      page_size: 60,
      total: 0,
    });
    api.getAssetDownloadUrl.mockResolvedValue({ url: "https://signed/source" });
    api.getCachedCharacterAssetUrl.mockResolvedValue({
      url: "https://signed/character",
    });
    api.getLatestProjectAnalysis.mockResolvedValue({ id: "analysis-1" });
    api.createGenerationResultPreviewUrl.mockResolvedValue(
      "https://signed/result",
    );
    api.createGenerationTaskPreviewUrl.mockResolvedValue(
      "https://signed/direct",
    );
    api.readAnalysisPayload.mockReturnValue({
      summary: "预算拆解",
      duration_seconds: 42,
      original_script: "分析得到的原始口播。",
      shots: [],
    });
    api.getLatestScriptVersion.mockResolvedValue({
      stale: false,
      stale_reasons: [],
      version: {
        id: "script-version-3",
        project_id: "project-1",
        asset_id: null,
        kind: "script",
        version_number: 3,
        payload: { full_text: "已经保存的二创终稿。" },
        created_by_user_id: "user-1",
        created_at: "2026-09-05T09:00:00+08:00",
      },
    });
  });

  it("兼容没有编辑标记的旧云端草稿，保留已有 Prompt 与文案", async () => {
    api.getStudioDraft.mockResolvedValue({
      draft_kind: "copy",
      payload: {
        id: "legacy-draft",
        projectId: "project-1",
        selectedShotId: "shot-1",
        prompt: "升级前保存的 Prompt",
        script: {
          id: "legacy-script",
          title: "升级前作品名",
          original: "升级前 ASR 原文",
          text: "升级前文案",
          version: 2,
          confirmed: false,
        },
        referenceIds: [],
        resolution: "768P",
        ratio: "16:9",
        duration: 8,
        count: 1,
        frameConfirmed: false,
        style: "standard",
        subtitles: false,
        quoteRevision: 3,
      },
      script_confirmed: false,
      revision: 4,
      updated_at: "2026-09-07T10:00:00+08:00",
    });

    const restored = await loadCloudDraft();

    expect(restored?.draft).toMatchObject({
      prompt: "升级前保存的 Prompt",
      promptEdited: true,
      scriptEdited: true,
      script: {
        title: "升级前作品名",
        original: "升级前 ASR 原文",
        text: "升级前文案",
      },
    });
  });

  it("把升级前存在 prompt 里的参考生视频六段式搬进 referencePrompt", async () => {
    const sixSection = [
      "subject_definitions: <Subject 1> 主讲人。",
      "summary: 一句话概述。",
      "retention_analysis: 保留镜头推进。",
      "detailed_description: [Shot 1] At 00:00.000 开场。",
      "overall_soundscape: 自然环境音。",
      "non_diegetic_music: 无。",
    ].join("\n");
    // 老草稿的 payload 里根本没有 referencePrompt 这个键，这里要照着旧形态造。
    const legacyPayload: Record<string, unknown> = { ...createDraft() };
    delete legacyPayload.referencePrompt;
    api.getStudioDraft.mockResolvedValue({
      draft_kind: "copy",
      payload: {
        ...legacyPayload,
        prompt: sixSection,
        promptEdited: true,
        referenceIds: ["ref-1"],
      },
      script_confirmed: false,
      revision: 6,
      updated_at: "2026-09-07T10:00:00+08:00",
    });

    const restored = await loadCloudDraft();

    expect(restored?.draft.referencePrompt).toBe(sixSection);
    expect(restored?.draft.prompt).toBe("");
    expect(restored?.draft.promptEdited).toBe(false);
  });

  it("文/图模式的集成描述留在原栏，不会被搬进参考栏", async () => {
    api.getStudioDraft.mockResolvedValue({
      draft_kind: "copy",
      payload: {
        ...createDraft(),
        prompt: "integrated_multimodal_description: [Shot 1] 开场推近。",
        promptEdited: true,
      },
      script_confirmed: false,
      revision: 6,
      updated_at: "2026-09-07T10:00:00+08:00",
    });

    const restored = await loadCloudDraft();

    expect(restored?.draft.prompt).toBe(
      "integrated_multimodal_description: [Shot 1] 开场推近。",
    );
    expect(restored?.draft.referencePrompt ?? "").toBe("");
    expect(restored?.draft.promptEdited).toBe(true);
  });

  it.each([1, 5000, 5001, 0, 1.5])(
    "恢复云端自定义字数 %s 时校验范围",
    async (wordCount) => {
      api.getStudioDraft.mockResolvedValue({
        draft_kind: "copy",
        payload: {
          ...createDraft(),
          rewriteLength: "custom",
          rewriteWordCount: wordCount,
        },
        script_confirmed: false,
        revision: 5,
        updated_at: "2026-09-07T10:00:00+08:00",
      });
      const restored = await loadCloudDraft();
      expect(restored?.draft.rewriteLength).toBe("custom");
      expect(restored?.draft.rewriteWordCount).toBe(
        wordCount === 1 || wordCount === 5000 ? wordCount : undefined,
      );
    },
  );

  it("把云端草稿的更新时间一并带回：恢复提示要按它判定新旧", async () => {
    api.getStudioDraft.mockResolvedValue({
      draft_kind: "copy",
      payload: createDraft(),
      script_confirmed: false,
      revision: 5,
      updated_at: "2026-09-07T10:00:00+08:00",
    });

    const restored = await loadCloudDraft();

    expect(restored?.updatedAt).toBe("2026-09-07T10:00:00+08:00");
  });

  it("放弃云端草稿调用 DELETE，返回墓碑版本号", async () => {
    api.deleteStudioDraft.mockResolvedValue({ deleted: true, revision: 7 });

    await expect(discardCloudDraft()).resolves.toBe(7);

    expect(api.deleteStudioDraft).toHaveBeenCalledWith("copy");
  });

  it("草稿已不存在（404）视为放弃成功（版本号 0），不打断调用方", async () => {
    api.deleteStudioDraft.mockRejectedValue(
      Object.assign(new Error("not found"), { status: 404 }),
    );

    await expect(discardCloudDraft()).resolves.toBe(0);
  });

  it("放弃失败（非 404）把错误抛给调用方提示", async () => {
    api.deleteStudioDraft.mockRejectedValue(
      Object.assign(new Error("boom"), { status: 500 }),
    );

    await expect(discardCloudDraft()).rejects.toThrow("boom");
  });

  it.each(["audio", "text"] as const)(
    "云端草稿恢复将%s口播模式归一为文案驱动",
    async (driverMode) => {
      api.getStudioDraft.mockResolvedValue({
        draft_kind: "copy",
        payload: { ...createDraft(), driverMode, audioId: "saved-audio" },
        script_confirmed: false,
        revision: 1,
        updated_at: "2026-10-12T00:00:00Z",
      });
      expect((await loadCloudDraft())?.draft).toMatchObject({
        driverMode: "text",
        audioId: "saved-audio",
      });
    },
  );

  it("恢复旧模板草稿时迁移到当前真实可用的标准口播", async () => {
    api.getStudioDraft.mockResolvedValue({
      draft_kind: "copy",
      payload: {
        ...createDraft(),
        style: "template",
        subtitles: true,
      },
      script_confirmed: false,
      revision: 5,
      updated_at: "2026-09-07T10:00:00+08:00",
    });

    const restored = await loadCloudDraft();

    expect(restored?.draft.style).toBe("standard");
    expect(restored?.draft.subtitles).toBe(true);
  });

  it("恢复云端草稿时批量解析其中的素材引用", async () => {
    const material = {
      id: "asset:image-1",
      owner_user_id: "user-1",
      asset_id: "image-1",
      generation_task_id: null,
      project_id: null,
      person_id: null,
      title: "云端首帧.png",
      group: "我的上传",
      media_type: "image",
      source: "upload",
      status: "ready",
      delivery: "stored",
      content_type: "image/png",
      size_bytes: 128,
      duration_seconds: null,
      created_at: "2026-09-06 10:00:00",
      hidden: false,
      saved: true,
      composite: false,
      allowed_uses: ["first_frame", "tail_frame", "reference"],
      allowed_actions: ["preview", "download", "rename", "hide"],
      tags: [],
    } satisfies MaterialItem;
    api.resolveMaterials.mockResolvedValue({
      items: [material],
      unavailable_ids: ["asset:missing-audio"],
    });
    const draft = createDraft();
    draft.firstFrameId = "image-1";
    draft.tailFrameId = "image-1";
    draft.audioId = "missing-audio";
    draft.referenceIds = ["image-1"];

    const result = await loadDraftMaterials(draft);

    expect(api.resolveMaterials).toHaveBeenCalledWith([
      "asset:image-1",
      "asset:missing-audio",
    ]);
    expect(result.assets).toEqual([
      expect.objectContaining({
        id: "image-1",
        materialId: "asset:image-1",
        name: "云端首帧.png",
        kind: "image",
        saved: true,
        url: "https://signed/source",
      }),
    ]);
    expect(result.unavailableIds).toEqual(["missing-audio"]);
  });

  it("详情取已替换后的新成片，不取旧片或同批另一条", async () => {
    api.getGenerationBatch.mockResolvedValue(
      generationBatch([
        generationTask({
          id: "old",
          result_asset_id: "archived-old",
          superseded_by_task_id: "new",
        }),
        generationTask({
          id: "direct",
          result_asset_id: null,
          direct_result_available: true,
        }),
        generationTask({
          id: "new",
          result_asset_id: "archived-new",
        }),
      ]),
    );
    expect(await loadDetail("generation_batch", "batch-1")).toMatchObject({
      resultId: "archived-new",
    });
    expect(await loadTaskPreview(studioTask)).toMatchObject({
      id: "archived-new",
    });
  });

  it("详情优先归档资产以保持轮询后的预览和素材引用一致", async () => {
    api.getGenerationBatch.mockResolvedValue(
      generationBatch([
        generationTask({ id: "archived-first", result_asset_id: "asset-1" }),
        generationTask({
          id: "direct-second",
          result_asset_id: null,
          direct_result_available: true,
          archive_status: "NOT_ARCHIVED",
        }),
      ]),
    );

    const asset = await loadTaskPreview(studioTask);

    expect(api.getGenerationBatch).toHaveBeenCalledWith("batch-1");
    expect(api.createGenerationResultPreviewUrl).toHaveBeenCalledWith(
      "asset-1",
    );
    expect(api.createGenerationTaskPreviewUrl).not.toHaveBeenCalled();
    expect(asset).toEqual({
      id: "asset-1",
      name: "庭院镜头生成 · 首个可用结果",
      kind: "video",
      url: "https://signed/result",
      group: "任务结果",
      source: "任务中心",
      saved: true,
    });
  });

  it.each([true, false])(
    "30秒任务在已有归档=%s时都返回校验后的新资产",
    async (saved) => {
      api.getGenerationBatch.mockResolvedValue(
        generationBatch([
          generationTask({
            id: "task-30",
            result_asset_id: saved ? "legacy-asset" : null,
            direct_result_available: !saved,
            archive_status: saved ? "ARCHIVED" : "DIRECT",
            prompt_snapshot: { output_duration_seconds: 30 },
          }),
        ]),
      );
      api.archiveGenerationTask.mockResolvedValue(
        generationTask({ result_asset_id: "strict-asset" }),
      );
      const asset = await loadTaskPreview(studioTask);
      expect(api.archiveGenerationTask).toHaveBeenCalledExactlyOnceWith(
        "task-30",
      );
      expect(
        api.createGenerationResultPreviewUrl,
      ).toHaveBeenCalledExactlyOnceWith("strict-asset");
      expect(api.createGenerationTaskPreviewUrl).not.toHaveBeenCalled();
      expect(asset).toMatchObject({
        id: "strict-asset",
        saved: true,
        url: "https://signed/result",
      });
      expect(api.createGenerationBatch).not.toHaveBeenCalled();
    },
  );

  it("旧30秒归档修复失败时不签发旧资产地址", async () => {
    api.getGenerationBatch.mockResolvedValue(
      generationBatch([
        generationTask({
          result_asset_id: "legacy-asset",
          prompt_snapshot: { output_duration_seconds: 30 },
        }),
      ]),
    );
    api.archiveGenerationTask.mockRejectedValue(new Error("归档校验失败"));
    await expect(loadTaskPreview(studioTask)).rejects.toThrow("归档校验失败");
    expect(api.createGenerationResultPreviewUrl).not.toHaveBeenCalled();
    expect(api.createGenerationTaskPreviewUrl).not.toHaveBeenCalled();
  });

  it("30秒归档未返回资产时明确失败且不回退直链", async () => {
    api.getGenerationBatch.mockResolvedValue(
      generationBatch([
        generationTask({
          result_asset_id: "legacy-asset",
          prompt_snapshot: { output_duration_seconds: 30 },
        }),
      ]),
    );
    api.archiveGenerationTask.mockResolvedValue(
      generationTask({ result_asset_id: null }),
    );
    await expect(loadTaskPreview(studioTask)).rejects.toThrow(
      "交付校验尚未完成",
    );
    expect(api.createGenerationResultPreviewUrl).not.toHaveBeenCalled();
    expect(api.createGenerationTaskPreviewUrl).not.toHaveBeenCalled();
  });

  it("没有直出结果时使用首个成功归档资产", async () => {
    api.getGenerationBatch.mockResolvedValue(
      generationBatch([
        generationTask({ status: "FAILED", result_asset_id: "failed-asset" }),
        generationTask({ id: "archived-ok", result_asset_id: "asset-ok" }),
      ]),
    );

    const asset = await loadTaskPreview(studioTask);

    expect(api.createGenerationResultPreviewUrl).toHaveBeenCalledWith(
      "asset-ok",
    );
    expect(api.createGenerationTaskPreviewUrl).not.toHaveBeenCalled();
    expect(asset).toMatchObject({
      id: "asset-ok",
      url: "https://signed/result",
      saved: true,
      source: "任务中心",
    });
  });

  it("无批次或批次无成功结果时返回空且不签发预览", async () => {
    await expect(
      loadTaskPreview({ ...studioTask, batchId: undefined }),
    ).resolves.toBeUndefined();
    expect(api.getGenerationBatch).not.toHaveBeenCalled();

    api.getGenerationBatch.mockResolvedValue(
      generationBatch([
        generationTask({
          status: "FAILED",
          result_asset_id: null,
          direct_result_available: false,
        }),
      ]),
    );
    await expect(loadTaskPreview(studioTask)).resolves.toBeUndefined();
    expect(api.createGenerationResultPreviewUrl).not.toHaveBeenCalled();
    expect(api.createGenerationTaskPreviewUrl).not.toHaveBeenCalled();
  });

  it("口播成片预览和下载都直接签发 result_asset_id", async () => {
    const oralResult: StudioTask = {
      id: "oral-visible",
      backendKind: "oral_task",
      backendId: "oral-backend",
      backendStatus: "SUCCEEDED",
      title: "张工口播",
      type: "数字人口播",
      status: "completed",
      submitted: "2026-09-06T09:00:00Z",
      resultId: "oral-result-asset",
    };
    api.getAssetDownloadUrl.mockResolvedValue({
      url: "https://signed/oral-result",
    });
    await expect(loadTaskPreview(oralResult)).resolves.toMatchObject({
      id: "oral-result-asset",
      url: "https://signed/oral-result",
    });
    await downloadStudioTaskResult(oralResult);

    expect(api.getAssetDownloadUrl).toHaveBeenCalledWith("oral-result-asset");
    expect(api.downloadMaterialAsset).toHaveBeenCalledWith(
      "oral-result-asset",
      "张工口播.mp4",
    );
    expect(api.getGenerationBatch).not.toHaveBeenCalled();
  });

  it("批次或签名请求失败时向上抛出以便界面明确重试", async () => {
    api.getGenerationBatch.mockRejectedValueOnce(new Error("batch timeout"));
    await expect(loadTaskPreview(studioTask)).rejects.toThrow("batch timeout");

    api.getGenerationBatch.mockResolvedValue(
      generationBatch([generationTask()]),
    );
    api.createGenerationResultPreviewUrl.mockRejectedValueOnce(
      new Error("sign timeout"),
    );
    await expect(loadTaskPreview(studioTask)).rejects.toThrow("sign timeout");
  });

  it("从真实分析与非过期脚本版本创建全新项目草稿", async () => {
    const result = await loadProjectDraft(project);

    expect(result.draft).toMatchObject({
      projectId: "project-1",
      sourceId: "source-video-1",
      script: {
        id: "script-version-3",
        title: "三层新中式乡墅",
        original: "分析得到的原始口播。",
        text: "已经保存的二创终稿。",
        version: 3,
        confirmed: false,
      },
    });
    expect(result.draft.id).toMatch(/^draft-/);
    expect(result.errors).toEqual([]);
  });

  it.each(["最新分镜确认的原文", ""])(
    "项目草稿优先最新分镜原文，包括显式空串：%j",
    async (original) => {
      api.getLatestProjectShotCards.mockResolvedValue({
        id: "reviewed-card",
        payload: {
          source_analysis_version_id: "analysis-1",
          original_script: original,
        },
      });
      const result = await loadProjectDraft(project);
      expect(result.draft.script.original).toBe(original);
      expect(result.draft.script.text).toBe("已经保存的二创终稿。");
      expect(result.errors).toEqual([]);
    },
  );

  it.each(["旧卡原文", ""])(
    "旧来源镜头卡原文不覆盖新分析：%j",
    async (original) => {
      api.getLatestProjectShotCards.mockResolvedValue({
        id: "old-card",
        payload: {
          source_analysis_version_id: "analysis-old",
          original_script: original,
        },
      });
      const result = await loadProjectDraft(project);
      expect(result.draft.script.original).toBe("分析得到的原始口播。");
    },
  );

  it("没有保存版本时只把分析原文带入未确认的本地草稿", async () => {
    api.getLatestScriptVersion.mockResolvedValue({
      stale: false,
      stale_reasons: [],
      version: null,
    });

    const result = await loadProjectDraft(project);

    expect(result.draft.script).toMatchObject({
      title: "三层新中式乡墅",
      original: "分析得到的原始口播。",
      text: "",
      resultKind: "extracted",
      version: 1,
      confirmed: false,
    });
    expect(result.draft.script.id).toMatch(/^script-/);
  });

  it("分析未就绪时不请求无意义端点，脚本失败只返回新草稿和明确错误", async () => {
    api.getLatestScriptVersion.mockRejectedValue(new Error("script 404"));

    const result = await loadProjectDraft({
      ...project,
      analysis_status: "PENDING",
    });

    expect(api.getLatestProjectAnalysis).not.toHaveBeenCalled();
    expect(result.draft).toMatchObject({
      projectId: "project-1",
      sourceId: "source-video-1",
      script: { original: "", text: "", confirmed: false },
    });
    expect(result.errors).toEqual(["读取项目已保存文案失败：script 404"]);
  });

  it("过期或字段不明的脚本版本不作为终稿恢复", async () => {
    api.getLatestScriptVersion.mockResolvedValue({
      stale: true,
      stale_reasons: ["shot cards changed"],
      version: {
        id: "stale-script",
        version_number: 9,
        payload: { text: "不能猜成 full_text" },
      },
    });

    const result = await loadProjectDraft(project);

    expect(result.draft.script.id).toMatch(/^script-/);
    expect(result.draft.script).toMatchObject({
      original: "分析得到的原始口播。",
      text: "",
      resultKind: "extracted",
      version: 1,
      confirmed: false,
    });
  });

  it("首屏批次与复刻同时失败才重试这组，口播单独恢复并保留各自游标", async () => {
    api.listGenerationBatches
      .mockRejectedValueOnce(new Error("批次超时"))
      .mockResolvedValue({
        ...batchPage,
        next_cursor: "batch-next",
        total: 21,
      });
    api.listReplicaPipelines
      .mockRejectedValueOnce(new Error("复刻超时"))
      .mockRejectedValueOnce(new Error("复刻仍不可用"));
    api.listOralTasksPage
      .mockRejectedValueOnce(new Error("口播超时"))
      .mockResolvedValue({ items: [], total: 23 });
    const data = await loadData(user, { includeViral: false });
    expect(data.tasks.map((task) => task.id)).toEqual(["batch-1"]);
    expect(data.generationBatches).toEqual(batchPage.items);
    expect(data.errors).toEqual(["读取复刻任务失败：复刻仍不可用"]);
    expect(data.pagination).toMatchObject({
      generationTasks: { nextCursor: "batch-next", total: 21 },
      replicaTasks: { nextCursor: null, total: 0 },
      oralTasks: { loaded: 0, total: 23 },
    });
    expect(api.listGenerationBatches).toHaveBeenCalledTimes(2);
    expect(api.listReplicaPipelines).toHaveBeenCalledTimes(2);
    expect(api.listOralTasksPage).toHaveBeenCalledTimes(2);
  });

  it("迟到轮询保留已改名和隐藏的批次，同时接收其他批次的部分交付和退款", async () => {
    const first = batchPage.items[0];
    const other = { ...first, id: "other" };
    const removed = { ...first, id: "removed" };
    api.listGenerationBatches.mockResolvedValue({
      items: [first, removed, other],
      next_cursor: "next",
      total: 24,
    });
    const start = await loadData(user, { includeViral: false });
    const renamed = live.updateGenerationBatch(start, first.id, {
      display_name: "本地改名",
    });
    const current = live.updateGenerationBatch(renamed, removed.id, null);
    const partial = generationBatch([generationTask()], {
      status: "COMPLETED_WITH_FAILURES",
      credits: { charged_credits: 6, refunded_credits: 2 },
    });
    api.listGenerationBatches.mockResolvedValue({
      items: [first, removed, { ...other, ...partial, id: other.id }],
      next_cursor: null,
    });
    const fresh = await reloadTasks(user);
    const merged = view(live.mergeTaskPoll(start, current, fresh));
    expect(merged.generationBatches?.map((row) => row.id)).toEqual([
      first.id,
      other.id,
    ]);
    expect(merged.tasks.map((row) => row.id)).toEqual([first.id, other.id]);
    expect(merged.tasks[0].title).toBe("本地改名");
    expect(merged.tasks[1]).toMatchObject({
      status: "partial",
      deliverableCount: 1,
      resultId: "result-1",
      credits: { charged: 6, refunded: 2 },
    });
    expect(merged.pagination?.generationTasks).toEqual({
      nextCursor: "next",
      total: 24,
    });
    expect(api.listGenerationBatches).toHaveBeenCalledTimes(2);
    expect(api.listReplicaPipelines).toHaveBeenCalledTimes(2);
    expect(api.listOralTasksPage).toHaveBeenCalledTimes(2);
  });

  it("复刻换绑后仍可查旧批次，旧批详情回写不能污染新批次", async () => {
    const pipeline = {
      id: "pipe-1",
      projectId: project.id,
      platform: "douyin",
      videoId: "video-1",
      title: "原视频",
      sourceTitle: "原视频",
      status: "GENERATING",
      stage: "generating",
      createdAt: "2026-09-05T09:30:00+08:00",
      updatedAt: "2026-09-05T09:31:00+08:00",
      batchId: "batch-1",
      progress: { step: 4, total: 5, label: "成片生成中" },
    };
    const linked = {
      ...batchPage.items[0],
      replica_pipeline_id: pipeline.id,
      credits: { charged_credits: 6, refunded_credits: 2 },
      tasks: [generationTask()],
    };
    api.listReplicaPipelines.mockResolvedValue({
      items: [pipeline],
      nextCursor: null,
      total: 1,
    });
    api.listGenerationBatches.mockResolvedValueOnce({ items: [linked] });
    const start = await loadData(user, { includeViral: false });
    expect(start.tasks[0]).toMatchObject({
      id: pipeline.id,
      resultId: "result-1",
      credits: { charged: 6, refunded: 2 },
    });
    api.listReplicaPipelines.mockResolvedValue({
      items: [{ ...pipeline, batchId: "batch-2" }],
      nextCursor: null,
      total: 1,
    });
    api.listGenerationBatches.mockResolvedValue({ items: [] });
    const fresh = await reloadTasks(user);
    const merged = live.mergeTaskPoll(start, start, fresh);
    const updated = view(
      live.updateGenerationBatch(
        merged,
        linked.id,
        generationBatch([generationTask({ result_asset_id: "late-result" })]),
      ),
    );
    expect(updated.generationBatches?.[0].tasks[0].result_asset_id).toBe(
      "late-result",
    );
    expect(updated.tasks).toHaveLength(1);
    expect(updated.tasks[0]).toMatchObject({
      id: pipeline.id,
      batchId: "batch-2",
      status: "running",
    });
    expect(updated.tasks[0].credits).toBeUndefined();
    expect(updated.tasks[0].resultId).toBeUndefined();
    expect(api.getGenerationBatch).not.toHaveBeenCalled();
  });

  it("启动切片瞬时失败自动重试一次（P0-6）", async () => {
    api.getStudioStats
      .mockRejectedValueOnce(new Error("瞬时超时"))
      .mockResolvedValue(null);
    const data = await loadData(user);
    expect(api.getStudioStats).toHaveBeenCalledTimes(2);
    expect(data.errors).toEqual([]);
  });

  it("启动保留工作台统计，不再请求客户看板的 7/30 天聚合", async () => {
    const stats = {
      today_completed: 2,
      running: 1,
      queued: 3,
      needs_attention: 0,
      total_completed: 8,
    };
    api.getStudioStats.mockResolvedValue(stats);

    const data = await loadData(user);

    expect(api.getStudioStats).toHaveBeenCalledOnce();
    expect(data.stats).toEqual(stats);
    expect(api.getStudioAnalytics).not.toHaveBeenCalled();
    expect(data).not.toHaveProperty("analytics7");
    expect(data).not.toHaveProperty("analytics30");
  });

  it("映射项目、单张五视图合成图和真实批次进度", async () => {
    const data = await loadData(user);

    expect(api.listGenerationBatches).toHaveBeenCalledWith({
      limit: 20,
    });
    expect(data.projects).toEqual([project]);
    expect(data.people).toHaveLength(1);
    expect(data.people[0]?.sheetId).toBe("sheet-1");
    expect(data.assets.filter((asset) => asset.composite)).toEqual([
      expect.objectContaining({
        id: "sheet-1",
        url: "https://signed/character",
      }),
    ]);
    expect(data.tasks).toEqual([
      expect.objectContaining({
        id: "batch-1",
        batchId: "batch-1",
        progress: 37,
        status: "running",
        title: "庭院镜头生成",
        type: "视频复刻",
      }),
    ]);
    expect(data.stats).toBeNull();
    expect(data.errors).toEqual([]);
  });

  it("四类历史使用独立分页范围并保留服务端 total", async () => {
    const people = Array.from({ length: 9 }, (_, index) => ({
      ...person,
      identity_id: `person-${index + 1}`,
      display_name: `人物${index + 1}`,
    }));
    const generationItems = Array.from({ length: 21 }, (_, index) => ({
      ...batchPage.items[0],
      id: `batch-${index + 1}`,
      created_at: `2026-09-${String(30 - index).padStart(2, "0")}T09:30:00+08:00`,
    }));
    const oralItems: OralTaskRecord[] = Array.from(
      { length: 21 },
      (_, index) => ({
        id: `oral-${index + 1}`,
        status: "SUCCEEDED",
        title: `口播${index + 1}`,
        mode: "TTS",
        identity_id: "person-1",
        avatar_id: "avatar-1",
        voice_id: "voice-1",
        script_text: "测试口播",
        audio_asset_id: null,
        result_asset_id: `oral-result-${index + 1}`,
        duration_sec: 8,
        estimated_cost_fen: 8,
        created_at: `2026-08-${String(30 - index).padStart(2, "0")}T09:30:00+08:00`,
        updated_at: "2026-09-01T09:30:00+08:00",
      }),
    );
    const scenes: SimpleSceneLook[] = Array.from(
      { length: 13 },
      (_, index) => ({
        identity_id: "person-1",
        persona_id: `scene-${index + 1}`,
        character_version_id: `scene-version-${index + 1}`,
        scene_name: `场景${index + 1}`,
        scene_description: "庭院",
        costume_description: "工装",
        contact_sheet_asset_id: `scene-sheet-${index + 1}`,
        generation_source: "image_provider",
        views: [
          {
            view_type: "FRONT_FACE",
            asset_id: `scene-asset-${index + 1}`,
          },
        ],
        published_at: "2026-09-01T09:30:00+08:00",
      }),
    );
    api.listSimpleCharacterLibraryPage
      .mockResolvedValueOnce({
        items: people.slice(0, 8),
        next_cursor: "people-next",
        total: 9,
      })
      .mockResolvedValueOnce({
        items: people.slice(8),
        next_cursor: null,
        total: 9,
      });
    api.listGenerationBatches
      .mockResolvedValueOnce({
        ...batchPage,
        items: generationItems.slice(0, 20),
        next_cursor: "batch-next",
        total: 21,
      })
      .mockResolvedValueOnce({
        ...batchPage,
        items: generationItems.slice(20),
        next_cursor: null,
        total: 21,
      });
    api.listOralTasksPage
      .mockResolvedValueOnce({
        items: oralItems.slice(0, 20),
        total: 21,
        limit: 20,
        offset: 0,
      })
      .mockResolvedValueOnce({
        items: oralItems.slice(20),
        total: 21,
        limit: 20,
        offset: 20,
      });
    api.listCharacterSceneLooksPage
      .mockResolvedValueOnce({
        items: scenes.slice(0, 12),
        total: 13,
        limit: 12,
        offset: 0,
      })
      .mockResolvedValueOnce({
        items: scenes.slice(12),
        total: 13,
        limit: 12,
        offset: 12,
      });

    const data = await loadData(user);
    expect(data.pagination).toEqual({
      people: { nextCursor: "people-next", total: 9 },
      scenes: {},
      generationTasks: { nextCursor: "batch-next", total: 21 },
      replicaTasks: { nextCursor: null, total: 0 },
      oralTasks: { loaded: 20, total: 21 },
    });

    const nextPeople = await loadMorePeople("people-next");
    expect(nextPeople).toMatchObject({
      people: [expect.objectContaining({ id: "person-9" })],
      nextCursor: null,
      total: 9,
    });
    const firstScenes = await loadPersonAssets("person-1");
    const lastScenes = await loadPersonAssets("person-1", 12);
    expect(
      new Set(
        [...firstScenes.assets, ...lastScenes.assets].map((asset) => asset.id),
      ),
    ).toHaveLength(13);
    expect(api.listCharacterSceneLooksPage).toHaveBeenCalledWith("person-1", {
      limit: 12,
      offset: 12,
    });
    const lastGeneration = await loadMoreGenerationTasks("batch-next");
    expect(lastGeneration.batches).toHaveLength(1);
    expect(api.listGenerationBatches).toHaveBeenLastCalledWith({
      limit: 20,
      cursor: "batch-next",
    });
    await expect(loadMoreOralTasks(20)).resolves.toMatchObject({
      items: [expect.objectContaining({ id: "oral-21" })],
      loaded: 21,
      total: 21,
    });
  });

  it("一个爆款平台失败时保留其他两平台首页精选并上报错误", async () => {
    api.listViralVideos.mockImplementation((platform: string) => {
      if (platform === "wechat_channels") {
        return Promise.reject(new Error("channels timeout"));
      }
      return Promise.resolve({
        platform,
        sort: "hot",
        categories: ["建房预算"],
        fetchedAt: "2026-09-06T10:00:00Z",
        items: [
          {
            platform,
            videoId: `${platform}-1`,
            homepageFeatured: true,
            pushedAt: "2026-11-16T10:00:00Z",
            availability: "available",
            category: "建房预算",
            title: "预算拆解",
            author: "张工",
            authorAvatar: null,
            verified: false,
            coverUrl: null,
            durationMs: 30_000,
            likes: 100,
            comments: 10,
            shares: 5,
            collects: 8,
            publishedAt: null,
            publishedDisplay: null,
            likeDisplay: null,
            tags: [],
            hasPlayableAudio: true,
            playUrl: null,
          },
        ],
      });
    });

    const data = await loadData(user);

    expect(data.videos).toEqual([]);
    expect(data.homepageVideos?.map((video) => video.nativeId)).toEqual([
      "douyin-1",
      "xiaohongshu-1",
    ]);
    for (const platform of ["douyin", "wechat_channels", "xiaohongshu"]) {
      expect(api.listViralVideos).toHaveBeenCalledWith(platform, "hot", {
        featuredOnly: true,
      });
    }
    expect(data.errors).toContain("读取视频号爆款失败：channels timeout");
  });

  it("核心工作台数据可不等待慢爆款请求", async () => {
    api.listViralVideos.mockReturnValue(new Promise(() => {}));

    const data = await loadData(user, { includeViral: false });

    expect(data.projects).toEqual([project]);
    expect(data.videos).toEqual([]);
    expect(data.homepageVideos).toEqual([]);
    expect(api.listViralVideos).not.toHaveBeenCalled();
  });

  it("把真实声音和分身按人物绑定并加载可预览素材", async () => {
    api.listOralAvatars.mockResolvedValue([
      {
        id: "avatar-1",
        identity_id: "person-1",
        title: "张工照片分身",
        status: "READY",
        submission_state: "SUBMITTED",
        source_kind: "IMAGE",
        source_asset_id: "scene-asset-1",
        error_message: null,
        created_at: "2026-09-06T10:00:00Z",
        updated_at: "2026-09-06T10:03:00Z",
      },
    ] as OralAvatarRecord[]);
    api.listOralVoices.mockResolvedValue([
      {
        id: "voice-1",
        identity_id: "person-1",
        title: "张工本人音色",
        status: "READY",
        submission_state: "SUBMITTED",
        source_asset_id: "voice-source-1",
        demo_asset_id: null,
        confirmed: 1,
        error_message: null,
        created_at: "2026-09-06T10:00:00Z",
        updated_at: "2026-09-06T10:02:00Z",
      },
    ] as OralVoiceRecord[]);

    const data = await loadData(user);

    expect(api.listOralAvatars).toHaveBeenCalledWith("person-1");
    expect(api.listOralVoices).toHaveBeenCalledWith("person-1");
    expect(data.people[0]?.avatars).toEqual([
      expect.objectContaining({
        id: "avatar-1",
        imageId: "scene-asset-1",
        origin: "照片制作",
        ready: true,
        status: "READY",
      }),
    ]);
    expect(data.people[0]?.voices).toEqual([
      expect.objectContaining({
        id: "voice-1",
        confirmed: false,
        status: "READY",
        url: undefined,
      }),
    ]);
    expect(data.assets).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          id: "scene-asset-1",
          kind: "image",
          personId: "person-1",
        }),
        expect.objectContaining({
          id: "voice-source-1",
          kind: "audio",
          personId: "person-1",
        }),
      ]),
    );
  });

  it("部分成功的批次显示为部分完成并带出可交付条数，不冒充已完成也不整批判失败", async () => {
    api.listGenerationBatches.mockResolvedValue({
      ...batchPage,
      items: [
        {
          ...batchPage.items[0],
          status: "COMPLETED_WITH_FAILURES",
          needs_attention_count: 0,
          has_results: true,
          progress: {
            total_count: 2,
            terminal_count: 2,
            progress_percent: 100,
            counts: { succeeded: 1, failed: 1, needs_attention: 0 },
          },
          tasks: [
            {
              id: "task-1",
              status: "SUCCEEDED",
              archive_status: "ARCHIVED",
              quality_status: "PASSED",
              quality_issue_codes: [],
              result_asset_id: "result-1",
              direct_result_available: true,
              stage: "COMPLETED",
              provider: "minimax",
              model: "h3",
              provider_task_id_tail: "task-1",
              attempt: 1,
              archive_retry_count: 0,
              estimated_cost: null,
              actual_cost: null,
              error_code: null,
              error_message_redacted: null,
              submitted_at: "2026-09-05T09:30:00+08:00",
              started_at: "2026-09-05T09:30:10+08:00",
              completed_at: "2026-09-05T09:31:00+08:00",
              duration_seconds: 8,
              retry_of_task_id: null,
              superseded_by_task_id: null,
              superseded_at: null,
              retry_reason: null,
              retry_requested_at: null,
              available_actions: [],
            },
          ],
        },
      ],
    } satisfies GenerationBatchListPage);

    const data = await loadData(user);

    expect(data.tasks).toEqual([
      expect.objectContaining({
        id: "batch-1",
        status: "partial",
        deliverableCount: 1,
        progress: 100,
        resultId: "result-1",
      }),
    ]);
  });

  it("局部API失败时保留其他真实数据并记录明确错误", async () => {
    api.listProjects.mockRejectedValue(new Error("project timeout"));
    api.listGenerationBatches.mockRejectedValue(new Error("batch timeout"));

    const data = await loadData(user);

    expect(data.projects).toEqual([]);
    expect(data.people).toHaveLength(1);
    expect(data.tasks).toEqual([]);
    expect(data.errors).toEqual([
      "读取项目失败：project timeout",
      "读取任务失败：batch timeout",
    ]);
  });

  it("所有主列表失败时返回可识别空态，不回退审核夹具", async () => {
    api.listProjects.mockRejectedValue(new Error("projects unavailable"));
    api.listSimpleCharacterLibrary.mockRejectedValue(
      new Error("people unavailable"),
    );
    api.listGenerationBatches.mockRejectedValue(new Error("tasks unavailable"));

    const data = await loadData(user);

    expect(data).toMatchObject({
      projects: [],
      people: [],
      assets: [],
      tasks: [],
      videos: [],
      loading: false,
    });
    expect(data.errors).toHaveLength(3);
  });

  it("限制首页数量及签名预览请求，避免无界N+1", async () => {
    api.listProjects.mockResolvedValue(
      Array.from({ length: 30 }, (_, index) => ({
        ...project,
        id: `project-${index}`,
        name: `项目${index}`,
        reference_asset_id: `source-${index}`,
      })),
    );
    api.listSimpleCharacterLibrary.mockResolvedValue(
      Array.from({ length: 20 }, (_, index) => ({
        ...person,
        identity_id: `person-${index}`,
        display_name: `人物${index}`,
        contact_sheet_asset_id: `sheet-${index}`,
        views: [{ view_type: "FRONT_FACE", asset_id: `face-${index}` }],
      })),
    );

    const data = await loadData(user);

    expect(data.projects).toHaveLength(24);
    expect(data.people).toHaveLength(8);
    expect(api.getAssetDownloadUrl).toHaveBeenCalledTimes(8);
    expect(api.getCachedCharacterAssetUrl).toHaveBeenCalledTimes(16);
  });

  it("启动只读取60条素材元数据且不逐条签名", async () => {
    api.listMaterials.mockResolvedValue({
      items: Array.from(
        { length: 60 },
        (_, index) =>
          ({
            id: `asset:material-${index}`,
            owner_user_id: "user-1",
            asset_id: `material-${index}`,
            generation_task_id: null,
            project_id: null,
            person_id: null,
            title: `素材${index}.png`,
            group: "我的上传",
            media_type: "image",
            source: "upload",
            status: "ready",
            delivery: "stored",
            content_type: "image/png",
            size_bytes: 1024,
            duration_seconds: null,
            created_at: "2026-09-08T10:00:00+08:00",
            hidden: false,
            saved: true,
            composite: false,
            allowed_uses: ["reference"],
            allowed_actions: ["preview"],
            tags: [],
          }) satisfies MaterialItem,
      ),
      page: 1,
      page_size: 60,
      total: 60,
    });

    const data = await loadData(user);

    expect(data.materials).toHaveLength(60);
    // R2V 参考支持图片/视频/音频混合，启动不再限定 mediaType，一次拉全部类型。
    expect(api.listMaterials).toHaveBeenCalledWith({
      pageSize: 60,
    });
    expect(api.getAssetDownloadUrl).toHaveBeenCalledOnce();
    expect(api.getAssetDownloadUrl).toHaveBeenCalledWith("source-video-1");
  });

  it("每套场景显示合成图，创作入口保留独立人像参考", async () => {
    const scene: SimpleSceneLook = {
      identity_id: "person-1",
      persona_id: "persona-scene-1",
      character_version_id: "version-scene-1",
      scene_name: "设计室讲解",
      scene_description: "乡墅方案桌前讲解",
      costume_description: "深色西装",
      contact_sheet_asset_id: "scene-sheet-1",
      generation_source: "image_provider",
      views: [
        { view_type: "LEFT_SIDE", asset_id: "scene-left" },
        { view_type: "FRONT_FACE", asset_id: "scene-front" },
        { view_type: "FRONT_FULL", asset_id: "scene-full" },
      ],
    };
    api.listCharacterSceneLooks.mockResolvedValue([scene]);
    api.getCachedCharacterAssetUrl.mockResolvedValue({
      url: "https://signed/scene-front",
    });

    const result = await loadPersonAssets("person-1");

    expect(api.getCachedCharacterAssetUrl).toHaveBeenCalledTimes(2);
    expect(api.getCachedCharacterAssetUrl).toHaveBeenCalledWith("scene-front");
    expect(result.assets).toEqual([
      expect.objectContaining({
        id: "scene-front",
        name: "设计室讲解",
        composite: false,
        contactSheetId: "scene-sheet-1",
        contactSheetUrl: "https://signed/scene-front",
        personId: "person-1",
        url: "https://signed/scene-front",
      }),
    ]);
    expect(result.errors).toEqual([]);
  });

  it("场景形象照不静默截断人物已生成的造型", async () => {
    api.listCharacterSceneLooks.mockResolvedValue(
      Array.from({ length: 13 }, (_, index) => ({
        identity_id: "person-1",
        persona_id: `persona-scene-${index}`,
        character_version_id: `version-scene-${index}`,
        scene_name: `场景${index}`,
        scene_description: "乡墅讲解",
        costume_description: "商务休闲",
        contact_sheet_asset_id: `scene-sheet-${index}`,
        generation_source: "image_provider",
        views: [{ view_type: "FRONT_FACE", asset_id: `scene-front-${index}` }],
      })),
    );

    const result = await loadPersonAssets("person-1");

    expect(result.assets).toHaveLength(13);
  });

  it("场景预览签名失败仍保留资产身份并报告错误", async () => {
    api.listCharacterSceneLooks.mockResolvedValue([
      {
        identity_id: "person-1",
        persona_id: "persona-1",
        character_version_id: "version-1",
        scene_name: "庭院讲解",
        scene_description: "庭院",
        costume_description: "西装",
        contact_sheet_asset_id: "scene-sheet",
        generation_source: "image_provider",
        views: [{ view_type: "FRONT_FACE", asset_id: "scene-front" }],
      } satisfies SimpleSceneLook,
    ]);
    api.getCachedCharacterAssetUrl.mockRejectedValue(new Error("sign failed"));

    const result = await loadPersonAssets("person-1");

    expect(result.assets).toEqual([
      expect.objectContaining({ id: "scene-front", url: undefined }),
    ]);
    expect(result.errors).toEqual([
      "读取场景合成图“庭院讲解”失败：sign failed",
      "读取场景图片“庭院讲解”失败：sign failed",
    ]);
  });
});

describe("批次类型映射与取消", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    api.listProjects.mockResolvedValue([]);
    api.listSimpleCharacterLibrary.mockResolvedValue([]);
    api.listOralTasks.mockResolvedValue([]);
    api.listSimpleCharacterLibraryPage.mockImplementation(async (filters) => {
      const items = await api.listSimpleCharacterLibrary();
      const limit = filters?.limit ?? items.length;
      return {
        items: items.slice(0, limit),
        next_cursor: items.length > limit ? "people-next" : null,
        total: items.length,
      };
    });
    api.listOralTasksPage.mockImplementation(async () => {
      const items = await api.listOralTasks();
      return { items, total: items.length, limit: 20, offset: 0 };
    });
    api.listGenerationBatches.mockResolvedValue(batchPage);
    api.getStudioStats.mockResolvedValue(null);
  });

  it("类型按 creation_kind 映射，未知通道回退视频生成", async () => {
    api.listGenerationBatches.mockResolvedValue({
      next_cursor: null,
      items: [
        { ...batchPage.items[0], creation_kind: "replica" },
        {
          ...batchPage.items[0],
          id: "batch-future",
          display_name: "未知通道批次",
          creation_kind: "future_kind",
        },
      ],
    });

    const data = await loadData(user);

    expect(data.tasks.map((task) => task.type)).toEqual([
      "视频复刻",
      "视频生成",
    ]);
  });

  it("取消排队批次调用服务端取消接口", async () => {
    api.cancelGenerationBatch.mockResolvedValue(undefined);
    await cancelStudioTask({
      id: "batch-1",
      batchId: "batch-1",
      title: "排队批次",
      type: "视频复刻",
      status: "queued",
      submitted: "2026-09-06T09:32:00",
    });
    expect(api.cancelGenerationBatch).toHaveBeenCalledWith("batch-1");
  });

  it("任务标识明确区分生成批次与口播任务", async () => {
    api.listOralTasks.mockResolvedValue([
      {
        id: "oral-1",
        status: "QUEUED",
        title: "张工口播",
        mode: "TTS",
        identity_id: "person-1",
        avatar_id: "avatar-1",
        voice_id: "voice-1",
        script_text: "正文",
        audio_asset_id: null,
        result_asset_id: null,
        duration_sec: null,
        estimated_cost_fen: 100,
        created_at: "2026-09-06T09:00:00Z",
        updated_at: "2026-09-06T09:00:00Z",
      },
    ] satisfies OralTaskRecord[]);

    const tasks = await reloadTaskRows(user);

    expect(tasks).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          backendKind: "generation_batch",
          backendId: "batch-1",
        }),
        expect.objectContaining({
          backendKind: "oral_task",
          backendId: "oral-1",
          scriptText: "正文",
        }),
      ]),
    );
  });

  it("把批次的实扣与退回积分映射到任务上，旧服务端缺字段时保持 undefined", async () => {
    api.listGenerationBatches.mockResolvedValue({
      ...batchPage,
      items: [
        {
          ...batchPage.items[0],
          id: "batch-with-credits",
          credits: { charged_credits: 6, refunded_credits: 2 },
        },
        { ...batchPage.items[0], id: "batch-legacy" },
      ],
    });
    api.listOralTasks.mockResolvedValue([]);

    const tasks = await reloadTaskRows(user);

    expect(
      tasks.find((task) => task.id === "batch-with-credits")?.credits,
    ).toEqual({
      charged: 6,
      refunded: 2,
    });
    expect(
      tasks.find((task) => task.id === "batch-legacy")?.credits,
    ).toBeUndefined();
  });

  it("轮询时某类任务失败仍保留另一类", async () => {
    api.listGenerationBatches.mockRejectedValue(new Error("generation down"));
    api.listOralTasks.mockResolvedValue([
      {
        id: "oral-keep",
        status: "RUNNING",
        title: "保留口播",
        mode: "AUDIO",
        identity_id: "person-1",
        avatar_id: "avatar-1",
        voice_id: null,
        script_text: null,
        audio_asset_id: "audio-1",
        result_asset_id: null,
        duration_sec: null,
        estimated_cost_fen: 100,
        created_at: "2026-09-06T09:00:00Z",
        updated_at: "2026-09-06T09:01:00Z",
      },
    ] satisfies OralTaskRecord[]);

    await expect(reloadTaskRows(user)).resolves.toEqual([
      expect.objectContaining({
        backendKind: "oral_task",
        backendId: "oral-keep",
      }),
    ]);
  });

  it.each([
    ["SUBMITTING", "queued", undefined],
    ["RUNNING", "running", undefined],
    ["ARCHIVING", "running", undefined],
    ["SUBMISSION_UNCERTAIN", "uncertain", undefined],
    ["ARCHIVE_FAILED", "uncertain", undefined],
  ] as const)(
    "映射口播新状态 %s",
    async (backendStatus, status, retryAction) => {
      api.listGenerationBatches.mockResolvedValue({ ...batchPage, items: [] });
      api.listOralTasks.mockResolvedValue([
        {
          id: `oral-${backendStatus}`,
          status: backendStatus,
          title: backendStatus,
          mode: "TTS",
          identity_id: "person-1",
          avatar_id: "avatar-1",
          voice_id: "voice-1",
          script_text: "正文",
          audio_asset_id: null,
          result_asset_id: null,
          duration_sec: null,
          estimated_cost_fen: 100,
          created_at: "2026-09-06T09:00:00Z",
          updated_at: "2026-09-06T09:01:00Z",
        },
      ] as OralTaskRecord[]);

      const [task] = await reloadTaskRows(user);

      expect(task).toEqual(
        expect.objectContaining({ status, backendStatus, retryAction }),
      );
    },
  );

  it("只在后端明确允许时映射口播归档重试", async () => {
    api.listGenerationBatches.mockResolvedValue({ ...batchPage, items: [] });
    api.listOralTasks.mockResolvedValue([
      {
        id: "oral-archive-retry",
        status: "ARCHIVE_FAILED",
        title: "归档失败",
        mode: "TTS",
        identity_id: "person-1",
        avatar_id: "avatar-1",
        voice_id: "voice-1",
        script_text: "正文",
        audio_asset_id: null,
        result_asset_id: null,
        duration_sec: null,
        estimated_cost_fen: 100,
        available_actions: ["archive_retry"],
        created_at: "2026-09-06T09:00:00Z",
        updated_at: "2026-09-06T09:01:00Z",
      },
    ] as OralTaskRecord[]);

    const [task] = await reloadTaskRows(user);

    expect(task.retryAction).toBe("archive-retry");
  });

  it("口播取消和归档重试按 backendKind/backendId 分派", async () => {
    const queuedOral: StudioTask = {
      id: "display-id-without-prefix",
      backendKind: "oral_task",
      backendId: "oral-real-id",
      backendStatus: "QUEUED",
      title: "排队口播",
      type: "数字人口播",
      status: "queued",
      submitted: "2026-09-06T09:00:00Z",
    };
    api.cancelOralTask.mockResolvedValue({
      id: "oral-real-id",
      status: "CANCELLED",
      billing_status: "RELEASED",
    });

    await expect(cancelStudioTask(queuedOral)).resolves.toEqual({
      billingStatus: "RELEASED",
    });
    expect(api.cancelOralTask).toHaveBeenCalledWith("oral-real-id");
    expect(api.cancelGenerationBatch).not.toHaveBeenCalled();

    await retryStudioTask({ ...queuedOral, retryAction: "archive-retry" });
    expect(api.retryOralTaskArchive).toHaveBeenCalledWith("oral-real-id");
  });

  it("任务移除按类型分派：口播走隐藏接口，批次走原接口", async () => {
    const oralTask = {
      id: "oral-9",
      backendId: "oral-9",
      backendKind: "oral_task",
      backendStatus: "SUCCEEDED",
      title: "张工口播",
      type: "数字人口播",
      status: "completed",
      submitted: "2026-09-06T09:00:00Z",
    } as StudioTask;
    await removeStudioGenerationTask(oralTask);
    expect(api.deleteOralTask).toHaveBeenCalledWith("oral-9");
    expect(api.deleteGenerationBatch).not.toHaveBeenCalled();

    const batchTask = {
      id: "batch-9",
      backendId: "batch-9",
      batchId: "batch-9",
      backendKind: "generation_batch",
      title: "庭院成片",
      type: "视频生成",
      status: "completed",
      submitted: "2026-09-06T09:00:00Z",
    } as StudioTask;
    await removeStudioGenerationTask(batchTask);
    expect(api.deleteGenerationBatch).toHaveBeenCalledWith("batch-9");
    expect(api.deleteOralTask).toHaveBeenCalledTimes(1);

    const unsupported = {
      id: "legacy-1",
      title: "旧任务",
      type: "视频复刻",
      status: "completed",
      submitted: "2026-09-06T09:00:00Z",
    } as StudioTask;
    await expect(removeStudioGenerationTask(unsupported)).rejects.toThrow(
      "当前任务类型不支持从列表移除。",
    );
  });
});

describe("runReplicaGeneration（复刻一键管线）", () => {
  beforeEach(() => vi.clearAllMocks());

  const baseInput = {
    promptText: "编辑后的提示词",
    finalPromptVersionId: "final-preview",
    scriptVersionId: "script-confirmed",
    originalScriptText: "原片口播稿",
    shotCardVersionId: "scv-1",
    firstFrameAssetId: "ff-1",
    outputDurationSeconds: 8,
    resolution: "768P" as const,
    ratio: "16:9" as const,
    quantity: 1,
    idempotencyKey: "replica-idempotency-1",
  };

  function mockHappyPath() {
    api.createScriptVersion.mockResolvedValue({
      id: "script-1",
      payload: { shot_card_version_id: "scv-1" },
    });
    api.compileGenerationPrompt.mockResolvedValue({
      id: "prompt-compiled",
      payload: { prompt_text: "编译产物提示词" },
    });
    api.reviseGenerationPrompt.mockResolvedValue({
      id: "prompt-revised",
      payload: { prompt_text: "编辑后的提示词" },
    });
    api.lockGenerationPrompt.mockResolvedValue({
      id: "prompt-revised",
      payload: { prompt_text: "编辑后的提示词" },
    });
    api.createGenerationBatch.mockResolvedValue({ id: "batch-r1" });
  }

  it.each([undefined, "客户确认的新口播終稿"])(
    "直接提交当前提示词，确认文案=%s",
    async (confirmedScriptText) => {
      mockHappyPath();
      const batch = await live.runReplicaGeneration("project-1", {
        ...baseInput,
        confirmedScriptText,
      });
      expect(batch.id).toBe("batch-r1");
      expect(api.createScriptVersion).not.toHaveBeenCalled();
      expect(api.compileGenerationPrompt).not.toHaveBeenCalled();
      expect(api.reviseGenerationPrompt).not.toHaveBeenCalled();
      expect(api.lockGenerationPrompt).not.toHaveBeenCalled();
      expect(api.createGenerationBatch).toHaveBeenCalledWith(
        "project-1",
        expect.objectContaining({
          prompt_text: "编辑后的提示词",
          prompt_context: expect.objectContaining({
            shot_card_version_id: "scv-1",
          }),
          idempotency_key: baseInput.idempotencyKey,
        }),
      );
    },
  );

  it("建批响应不确定时复用已冻结的完整请求", async () => {
    api.createGenerationBatch
      .mockRejectedValueOnce(new Error("提交结果未知"))
      .mockResolvedValueOnce({ id: "batch-replayed" });
    await expect(
      live.runReplicaGeneration("project-1", baseInput),
    ).rejects.toThrow("提交结果未知");
    await expect(
      live.runReplicaGeneration("project-1", {
        ...baseInput,
        idempotencyKey: "new-click",
      }),
    ).resolves.toEqual({ id: "batch-replayed" });
    expect(api.createGenerationBatch.mock.calls[1]).toEqual(
      api.createGenerationBatch.mock.calls[0],
    );
    expect(api.compileGenerationPrompt).not.toHaveBeenCalled();
  });

  it("空白提示词不回退成编译稿，页面已变化时停止提交", async () => {
    await expect(
      live.runReplicaGeneration("project-1", {
        ...baseInput,
        promptText: "  ",
      }),
    ).rejects.toThrow();
    await expect(
      live.runReplicaGeneration("project-1", {
        ...baseInput,
        isCurrent: () => false,
      }),
    ).rejects.toThrow();
    expect(api.createGenerationBatch).not.toHaveBeenCalled();
  });
});

describe("工坊终稿与项目分镜脚本的状态边界", () => {
  beforeEach(() => vi.clearAllMocks());

  it("项目尚无分镜时返回不适用，不把终稿确认描述成同步失败", async () => {
    api.getLatestProjectShotCards.mockResolvedValue(null);

    await expect(
      publishScriptVersion("project-without-shots", "纯口播终稿"),
    ).resolves.toBe("not-applicable");
    expect(api.createScriptVersion).not.toHaveBeenCalled();
  });

  it("有分镜时发布项目脚本，接口异常时返回失败", async () => {
    api.getLatestProjectShotCards.mockResolvedValue({ id: "shots-v1" });
    api.createScriptVersion.mockResolvedValue({ id: "script-v1" });
    await expect(publishScriptVersion("project-1", "已映射终稿")).resolves.toBe(
      "published",
    );
    expect(api.createScriptVersion).toHaveBeenCalledWith("project-1", {
      source: "custom",
      text: "已映射终稿",
      shot_card_version_id: "shots-v1",
    });

    api.getLatestProjectShotCards.mockRejectedValueOnce(new Error("network"));
    await expect(publishScriptVersion("project-1", "重试终稿")).resolves.toBe(
      "failed",
    );
  });
});

describe("保存文案元数据", () => {
  beforeEach(() => vi.clearAllMocks());

  it("读取和保存保留人物、来源项目与来源种类", async () => {
    api.listStudioSavedScripts.mockResolvedValue([
      {
        script_id: "saved-1",
        title: "稿件",
        original: "原文",
        text: "新稿",
        version: 3,
        ip_id: "person-b",
        source_project_id: "project-b",
        source_kind: "viral",
      },
    ]);
    const [script] = await live.loadSavedScriptList();
    expect(script).toMatchObject({
      ipId: "person-b",
      sourceProjectId: "project-b",
      sourceKind: "viral",
      confirmed: false,
    });
    await live.persistSavedScript(script, "project-b", "person-current");
    expect(api.saveStudioSavedScript).toHaveBeenCalledWith(
      expect.objectContaining({
        ip_id: "person-current",
        source_project_id: "project-b",
        source_kind: "viral",
      }),
    );
  });
});

describe("提取文案任务绑定", () => {
  beforeEach(() => vi.clearAllMocks());
  it("按提交的任务 ID 轮询并返回任务标识，不读取其他 latest 任务", async () => {
    vi.useFakeTimers();
    try {
      const accepted = {
        id: "audio-owned",
        status: "RUNNING",
        project_id: "original",
        source_asset_id: "original-asset",
      };
      api.createScriptFromAudioTask.mockResolvedValue(accepted);
      api.getScriptFromAudioTask.mockResolvedValue({
        id: "audio-owned",
        status: "SUCCEEDED",
        result: { text: "本次转写" },
      });
      const onAccepted = vi.fn();
      const result = live.extractScriptFromUpload(
        "project-a",
        "asset-a",
        false,
        onAccepted,
      );
      await Promise.resolve();
      expect(onAccepted).toHaveBeenCalledExactlyOnceWith(accepted);
      expect(api.getScriptFromAudioTask).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(2000);
      await expect(result).resolves.toEqual({
        text: "本次转写",
        taskId: "audio-owned",
        reused: false,
      });
      expect(api.getScriptFromAudioTask).toHaveBeenCalledWith("audio-owned");
      expect(api.getLatestScriptFromAudioTask).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });
  it("爆款任务成功时正文随任务直出，不再等待 claim 交付", async () => {
    vi.useFakeTimers();
    try {
      api.createScriptFromAudioTask.mockResolvedValue({ id: "audio-gated" });
      api.getScriptFromAudioTask.mockResolvedValue({
        id: "audio-gated",
        status: "SUCCEEDED",
        result: {
          text: "爆款视频的转写正文",
          duration_sec: 12.5,
          language: "zh",
        },
      });
      const result = live.awaitScriptFromAudioTask("audio-gated");
      await vi.advanceTimersByTimeAsync(2000);
      await expect(result).resolves.toEqual({
        text: "爆款视频的转写正文",
        taskId: "audio-gated",
        reused: false,
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it("latest 恢复映射保留来源资产与任务结果", async () => {
    api.getLatestScriptFromAudioTask.mockResolvedValue({
      id: "audio-viral",
      status: "SUCCEEDED",
      result: { text: "恢复直出的正文" },
      source_asset_id: "asset-a",
    });
    await expect(live.loadLatestScriptFromUpload("project-a")).resolves.toEqual(
      {
        id: "audio-viral",
        status: "SUCCEEDED",
        result: { text: "恢复直出的正文" },
        errorMessage: undefined,
        sourceAssetId: "asset-a",
      },
    );
  });
  it("提供只读 latest 恢复合同，保留来源资产与错误", async () => {
    api.getLatestScriptFromAudioTask.mockResolvedValue({
      id: "audio-a",
      status: "FAILED",
      result: null,
      error_message: "音轨错误",
      source_asset_id: "asset-a",
    });
    await expect(live.loadLatestScriptFromUpload("project-a")).resolves.toEqual(
      {
        id: "audio-a",
        status: "FAILED",
        result: null,
        errorMessage: "音轨错误",
        sourceAssetId: "asset-a",
      },
    );
  });
});

describe("buildReplicaPromptText（拆解 Prompt 文本）", () => {
  it("逐镜头拼接时间/景别/动作/台词并附原口播稿", async () => {
    const { buildReplicaPromptText } = await import("./state");
    const text = buildReplicaPromptText(
      [
        {
          shot_id: "s1",
          start_time: 0,
          end_time: 8,
          shot_type: "中景",
          composition: "",
          camera_motion: "推进",
          subject: "院落",
          action: "缓推",
          scene: "庭院",
          spoken_text: "采光设计",
          transition: "切镜",
        },
      ],
      "原片口播",
    );
    expect(text).toContain("【镜头 1】0.0s–8.0s");
    expect(text).toContain("景别/构图：中景");
    expect(text).toContain("动作：缓推");
    expect(text).toContain("台词：采光设计");
    expect(text).toContain("【原片口播稿】");
    expect(text).toContain("原片口播");
  });
});

describe("studioAssetFromMaterial（素材映射数值时长）", () => {
  const baseMaterial = {
    id: "asset:video-1",
    owner_user_id: "user-1",
    asset_id: "video-1",
    generation_task_id: null,
    project_id: null,
    person_id: null,
    title: "参考视频.mp4",
    group: "参考素材",
    media_type: "video",
    source: "upload",
    status: "ready",
    delivery: "stored",
    content_type: "video/mp4",
    size_bytes: 2048,
    duration_seconds: 12.4,
    created_at: "2026-09-06 10:00:00",
    hidden: false,
    saved: true,
    composite: false,
    allowed_uses: ["reference"],
    allowed_actions: ["preview", "download"],
    tags: [],
  } satisfies MaterialItem;

  it("把 duration_seconds 映射为数值 durationSeconds 供选取路径 ≤15s 比较", () => {
    const asset = live.studioAssetFromMaterial(baseMaterial);
    expect(asset.durationSeconds).toBe(12.4);
    expect(asset.duration).toBe("00:12");
  });

  it("恢复草稿按原回执顺序保留签名失败项、任务预览与无地址项", async () => {
    const draft = createDraft();
    draft.referenceIds = ["asset:video-1", "task", "unavailable"];
    api.resolveMaterials.mockResolvedValueOnce({
      items: [
        baseMaterial,
        {
          ...baseMaterial,
          id: "asset:task",
          asset_id: null,
          generation_task_id: "task",
        },
        { ...baseMaterial, id: "asset:empty", asset_id: null },
      ],
      unavailable_ids: ["asset:unavailable"],
    });
    api.getAssetDownloadUrl.mockRejectedValueOnce(new Error("签名失败"));
    api.createGenerationTaskPreviewUrl.mockResolvedValueOnce("/preview/task");
    const restored = await loadDraftMaterials(draft);
    expect(restored.assets.map(({ id, url }) => [id, url])).toEqual([
      ["video-1", undefined],
      ["asset:task", "/preview/task"],
      ["asset:empty", undefined],
    ]);
    expect(restored.unavailableIds).toEqual(["unavailable"]);
    api.getAssetDownloadUrl.mockClear();
  });

  it("时长缺失时 durationSeconds 为 undefined（未知时长按放行处理）", () => {
    const asset = live.studioAssetFromMaterial({
      ...baseMaterial,
      duration_seconds: null,
    });
    expect(asset.durationSeconds).toBeUndefined();
  });
});

describe("声音克隆输入格式", () => {
  it.each([
    "mp3",
    "M4A",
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
  ])("支持 %s 声音样本", (extension) => {
    expect(
      live.validateOralAudioFile(
        new File(["sample"], `sample.${extension}`),
        "voice_clone",
      ),
    ).toBeUndefined();
  });

  it("不放宽完整口播格式或允许未知文件", () => {
    expect(
      live.validateOralAudioFile(new File(["sample"], "sample.wav")),
    ).toContain("MP3");
    expect(
      live.validateOralAudioFile(
        new File(["sample"], "sample.exe"),
        "voice_clone",
      ),
    ).toBeTruthy();
    expect(
      live.validateOralAudioFile(new File([], "sample.wav"), "voice_clone"),
    ).toContain("不能为空");
  });

  it("完整口播音频超过 100MB 时按文档上限拦截", () => {
    const oversized = new File(["sample"], "sample.mp3");
    Object.defineProperty(oversized, "size", { value: 100 * 1024 * 1024 + 1 });
    expect(live.validateOralAudioFile(oversized, "oral_audio")).toContain(
      "100 MB",
    );

    const withinLimit = new File(["sample"], "sample.mp3");
    Object.defineProperty(withinLimit, "size", { value: 100 * 1024 * 1024 });
    expect(
      live.validateOralAudioFile(withinLimit, "oral_audio"),
    ).toBeUndefined();
  });
});

describe("音频元数据读取", () => {
  it("浏览器不返回元数据时有界结束并释放临时 URL", async () => {
    vi.useFakeTimers();
    const audio = document.createElement("audio");
    const create = vi.spyOn(document, "createElement").mockReturnValue(audio);
    const createUrl = vi
      .spyOn(URL, "createObjectURL")
      .mockReturnValue("blob:voice-sample");
    const revokeUrl = vi
      .spyOn(URL, "revokeObjectURL")
      .mockImplementation(() => {});
    try {
      const pending = live.readAudioDuration(
        new File(["sample"], "sample.wma"),
      );
      const rejection = expect(pending).rejects.toThrow("超时");
      await vi.advanceTimersByTimeAsync(10_000);
      await rejection;
      expect(revokeUrl).toHaveBeenCalledWith("blob:voice-sample");
      expect(audio.getAttribute("src")).toBeNull();
    } finally {
      create.mockRestore();
      createUrl.mockRestore();
      revokeUrl.mockRestore();
      vi.useRealTimers();
    }
  });
});

describe("单个克隆声音状态", () => {
  it("只为就绪声音解析试听资产，不重新加载人物或源素材", async () => {
    const record: OralVoiceRecord = {
      id: "voice-1",
      identity_id: "person-1",
      title: "本人音色",
      status: "READY",
      submission_state: "SUBMITTED",
      source_asset_id: "source-wma",
      demo_asset_id: "demo-mp3",
      confirmed: true,
      error_message: null,
      language: "zh_cantonese",
      speech_rate: 1.2,
      volume: 1,
      pitch: 0.9,
      created_at: "",
      updated_at: "",
    };
    api.getAssetDownloadUrl.mockResolvedValue({ url: "/demo.mp3" });
    const result = await live.loadStudioVoice(record);
    expect(result).toMatchObject({
      id: "voice-1",
      name: "本人音色",
      status: "READY",
      confirmed: true,
      url: "/demo.mp3",
      language: "zh_cantonese",
      speechRate: 1.2,
      volume: 1,
      pitch: 0.9,
    });
    expect(api.getAssetDownloadUrl).toHaveBeenCalledExactlyOnceWith("demo-mp3");
    expect(api.listOralVoices).not.toHaveBeenCalled();
    expect(api.listSimpleCharacterLibraryPage).not.toHaveBeenCalled();
  });
});

describe("素材按内容哈希去重命中时的复用", () => {
  const reusedIntent = {
    material_id: "asset:reused-video",
    asset_id: "reused-video",
    storage_key: null,
    method: "",
    url: "",
    headers: {},
    expires_at: "",
    upload_required: false,
    reused_from_asset_id: "video-1",
  } satisfies MaterialUploadIntent;

  const reusedMaterial = {
    id: "asset:reused-video",
    owner_user_id: "user-1",
    asset_id: "reused-video",
    generation_task_id: null,
    project_id: null,
    person_id: null,
    title: "参考画面.png",
    group: "参考素材",
    media_type: "video",
    source: "upload",
    status: "ready",
    delivery: "stored",
    content_type: "video/mp4",
    size_bytes: 2048,
    duration_seconds: 12,
    created_at: "2026-09-18 10:00:00",
    hidden: false,
    saved: true,
    composite: false,
    allowed_uses: ["reference"],
    allowed_actions: ["preview", "download"],
    tags: [],
  } satisfies MaterialItem;

  beforeEach(() => {
    vi.resetAllMocks();
    api.createMaterialUploadIntent.mockResolvedValue(reusedIntent);
    api.putMaterial.mockResolvedValue(reusedMaterial);
    api.completeMaterialUpload.mockResolvedValue(reusedMaterial);
    api.getAssetDownloadUrl.mockResolvedValue({ url: "/signed/reused.mp4" });
  });

  it("视频上传不发起字节传输，直接返回已登记素材", async () => {
    const file = new File(["same-bytes"], "reference.mp4", {
      type: "video/mp4",
    });
    const onProgress = vi.fn();

    const asset = await live.uploadStudioMaterial(
      file,
      { group: "参考素材" },
      onProgress,
    );

    expect(api.uploadMaterial).not.toHaveBeenCalled();
    expect(api.completeMaterialUpload).not.toHaveBeenCalled();
    expect(api.putMaterial).toHaveBeenCalledExactlyOnceWith(
      reusedIntent,
      file,
      onProgress,
      undefined,
    );
    expect(asset).toMatchObject({
      id: "reused-video",
      materialId: "asset:reused-video",
      name: "参考画面.png",
    });
    expect(asset.url).toBe("/signed/reused.mp4");
  });

  it("参考音频上传不发起字节传输，直接返回已登记素材", async () => {
    const file = new File(["same-bytes"], "reference.mp3", {
      type: "audio/mpeg",
    });
    const onProgress = vi.fn();

    const asset = await live.uploadStudioMaterial(
      file,
      { group: "参考素材", audioPurpose: "reference", durationSeconds: 12 },
      onProgress,
    );

    expect(api.uploadMaterial).not.toHaveBeenCalled();
    expect(api.completeMaterialUpload).not.toHaveBeenCalled();
    expect(api.putMaterial).toHaveBeenCalledExactlyOnceWith(
      reusedIntent,
      file,
      onProgress,
      undefined,
    );
    expect(asset).toMatchObject({
      id: "reused-video",
      materialId: "asset:reused-video",
    });
    expect(asset.url).toBe("/signed/reused.mp4");
  });

  it.each([
    ["oral_audio", "完整口播音频"],
    ["voice_clone", "声音克隆样本"],
  ] as const)(
    "上传 %s 保留用途、时长与取消信号，签名失败仍返回素材",
    async (purpose, group) => {
      const file = new File(["sample"], "sample.mp3");
      const signal = new AbortController().signal;
      const progress = vi.fn();
      api.getAssetDownloadUrl.mockRejectedValueOnce(new Error("签名失败"));
      const asset = await live.uploadStudioMaterial(
        file,
        { group, audioPurpose: purpose, durationSeconds: 12 },
        progress,
        signal,
      );
      expect(api.createMaterialUploadIntent).toHaveBeenCalledExactlyOnceWith(
        file,
        {
          title: file.name,
          audioPurpose: purpose,
          durationSeconds: 12,
          group,
        },
      );
      expect(api.putMaterial).toHaveBeenCalledExactlyOnceWith(
        reusedIntent,
        file,
        progress,
        signal,
      );
      expect(asset.id).toBe("reused-video");
      expect(asset.url).toBeUndefined();
    },
  );
});

describe("爆款视频封面地址", () => {
  const item = {
    platform: "douyin",
    videoId: "v1",
    homepageFeatured: true,
    pushedAt: "2026-11-16T12:00:00Z",
    availability: "available",
    isFavorite: true,
    category: "民宿",
    title: "标题",
    author: "作者",
    authorAvatar: null,
    verified: false,
    coverUrl: "/api/viral/covers/douyin/v1",
    durationMs: 15_000,
    likes: 1,
    comments: null,
    shares: null,
    collects: null,
    publishedAt: null,
    publishedDisplay: null,
    likeDisplay: null,
    tags: [],
    hasPlayableAudio: false,
    playUrl: null,
  } as ViralVideoItem;

  // 封面经服务端转存后签发站内相对路径（viral_media.CoverEnricher.stable_url）。
  // 桌面端页面 origin 不是 API origin，不绝对化就是一排空白封面框。
  it("站内封面按 API 地址绝对化", () => {
    vi.stubEnv("VITE_API_BASE_URL", "https://studio.example.com/backend");
    expect(live.studioVideoFromViral(item).poster).toBe(
      "https://studio.example.com/backend/api/viral/covers/douyin/v1",
    );
  });

  it("源站绝对地址与缺封面时原样保留", () => {
    expect(
      live.studioVideoFromViral({
        ...item,
        coverUrl: "https://cdn.example/a.jpg",
      }).poster,
    ).toBe("https://cdn.example/a.jpg");
    expect(live.studioVideoFromViral({ ...item, coverUrl: null }).poster).toBe(
      "",
    );
  });

  it("保留首页精选置顶顺序", () => {
    expect(
      live.studioVideoFromViral({ ...item, homepageRank: 3 }),
    ).toMatchObject({ homepageRank: 3 });
    expect(
      live.studioVideoFromViral({ ...item, homepageRank: null }),
    ).toMatchObject({ homepageRank: null });
  });

  it("指标缺失及采集时效直接投影，不伪造为零", () => {
    expect(
      live.studioVideoFromViral({
        ...item,
        likes: null,
        comments: null,
        statisticsUpdatedAt: "2026-10-12T08:00:00Z",
        statisticsCheckedAt: "2026-10-12T09:00:00Z",
        statisticsStatus: "partial",
        statisticsSource: "platform",
      }),
    ).toMatchObject({
      likes: null,
      comments: null,
      statisticsUpdatedAt: "2026-10-12T08:00:00Z",
      statisticsCheckedAt: "2026-10-12T09:00:00Z",
      statisticsStatus: "partial",
      statisticsSource: "platform",
    });
  });

  it("只请求抖音、视频号与小红书首页精选并保留各自发布与置顶信息", async () => {
    api.listViralVideos.mockReset();
    api.listViralVideos.mockImplementation(async (platform: string) => ({
      platform,
      sort: "hot",
      categories: [],
      fetchedAt: null,
      items: [
        {
          ...item,
          platform,
          videoId: `${platform}-1`,
          homepageRank: platform === "douyin" ? 2 : 1,
        },
      ],
    }));

    await expect(live.loadViralVideos()).resolves.toMatchObject({
      videos: [
        {
          platformKey: "douyin",
          homepageRank: 2,
          homepageFeatured: true,
          pushedAt: item.pushedAt,
          availability: "available",
          isFavorite: true,
        },
        {
          platformKey: "wechat_channels",
          homepageRank: 1,
          homepageFeatured: true,
          pushedAt: item.pushedAt,
          availability: "available",
          isFavorite: true,
        },
        {
          platformKey: "xiaohongshu",
          homepageRank: 1,
          homepageFeatured: true,
          pushedAt: item.pushedAt,
          availability: "available",
          isFavorite: true,
        },
      ],
      errors: [],
    });
    expect(api.listViralVideos).toHaveBeenCalledTimes(3);
    for (const platform of ["douyin", "wechat_channels", "xiaohongshu"]) {
      expect(api.listViralVideos).toHaveBeenCalledWith(platform, "hot", {
        featuredOnly: true,
      });
    }
  });
  it("各平台独立记录实际收到响应的时刻，慢平台不重置早返回平台的排期时钟", async () => {
    const startedAt = Date.parse("2026-11-17T12:00:00Z");
    vi.useFakeTimers({ now: startedAt, toFake: ["Date"] });
    try {
      const replies = new Map<string, (value: unknown) => void>();
      api.listViralVideos.mockReset().mockImplementation(
        (platform: string) =>
          new Promise((resolve) => {
            replies.set(platform, resolve);
          }),
      );
      const loading = live.loadViralVideos();
      for (const [platform, elapsed] of [
        ["douyin", 0],
        ["wechat_channels", 3_000],
        ["xiaohongshu", 5_000],
      ] as const) {
        vi.setSystemTime(startedAt + elapsed);
        replies.get(platform)?.({
          platform,
          items: [],
          serverTime: new Date(startedAt - 3_600_000 + elapsed).toISOString(),
          nextChangeAt: new Date(
            startedAt - 3_600_000 + elapsed + 2_000,
          ).toISOString(),
        });
        await Promise.resolve();
      }
      const result = await loading;
      expect(result.timing).toEqual([
        {
          platformKey: "douyin",
          receivedAt: startedAt,
          serverTime: "2026-11-17T11:00:00.000Z",
          nextChangeAt: "2026-11-17T11:00:02.000Z",
        },
        {
          platformKey: "wechat_channels",
          receivedAt: startedAt + 3_000,
          serverTime: "2026-11-17T11:00:03.000Z",
          nextChangeAt: "2026-11-17T11:00:05.000Z",
        },
        {
          platformKey: "xiaohongshu",
          receivedAt: startedAt + 5_000,
          serverTime: "2026-11-17T11:00:05.000Z",
          nextChangeAt: "2026-11-17T11:00:07.000Z",
        },
      ]);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("uploadWorkbenchSourceVideo 失败清理", () => {
  const file = new File(["bytes"], "断线素材.mp4", { type: "video/mp4" });

  beforeEach(() => {
    vi.resetAllMocks();
  });

  /** 预置「项目已建、上传在途」的上传链路 mock。 */
  function mockUploadStart(projectId: string, assetId: string) {
    api.createProject.mockResolvedValue({ id: projectId, name: "断线素材" });
    api.createVideoUploadIntent.mockResolvedValue({
      asset_id: assetId,
      project_id: projectId,
      method: "PUT",
      url: "https://upload.example/put",
      headers: {},
      expires_at: null,
    });
    api.deleteProject.mockResolvedValue(undefined);
  }

  it("已取消的上传不创建项目", async () => {
    const controller = new AbortController();
    controller.abort();
    await expect(
      live.uploadWorkbenchSourceVideo(file, () => {}, controller.signal),
    ).rejects.toMatchObject({ name: "AbortError" });
    expect(api.createProject).not.toHaveBeenCalled();
  });

  it("建项目期间换账号后不继续申请意图或以新身份删除旧项目", async () => {
    const controller = new AbortController();
    api.capturePromptSession.mockReturnValue(() => !controller.signal.aborted);
    api.createProject.mockImplementation(async () => {
      controller.abort();
      return { id: "p-previous", name: "旧账号来源" };
    });
    await expect(
      live.uploadWorkbenchSourceVideo(file, () => {}, controller.signal),
    ).rejects.toMatchObject({ name: "AbortError" });
    expect(api.createVideoUploadIntent).not.toHaveBeenCalled();
    expect(api.deleteProject).not.toHaveBeenCalled();
  });

  it("取得上传意图后换账号不再上传文件", async () => {
    const controller = new AbortController();
    api.capturePromptSession.mockReturnValue(() => !controller.signal.aborted);
    mockUploadStart("p-previous", "a-previous");
    api.createVideoUploadIntent.mockImplementation(async () => {
      controller.abort();
      return { asset_id: "a-previous", method: "PUT", url: "/upload" };
    });
    await expect(
      live.uploadWorkbenchSourceVideo(file, () => {}, controller.signal),
    ).rejects.toMatchObject({ name: "AbortError" });
    expect(api.uploadReferenceVideo).not.toHaveBeenCalled();
    expect(api.deleteProject).not.toHaveBeenCalled();
  });

  it("上传完成时换账号不再提交旧素材完成请求", async () => {
    const controller = new AbortController();
    api.capturePromptSession.mockReturnValue(() => !controller.signal.aborted);
    mockUploadStart("p-previous", "a-previous");
    api.uploadReferenceVideo.mockImplementation(async () => controller.abort());
    await expect(
      live.uploadWorkbenchSourceVideo(file, () => {}, controller.signal),
    ).rejects.toMatchObject({ name: "AbortError" });
    expect(api.completeVideoUpload).not.toHaveBeenCalled();
    expect(api.deleteProject).not.toHaveBeenCalled();
  });

  it("素材完成回执迟到且账号已切换时不再读取预览地址", async () => {
    const controller = new AbortController();
    api.capturePromptSession.mockReturnValue(() => !controller.signal.aborted);
    mockUploadStart("p-previous", "a-previous");
    api.uploadReferenceVideo.mockResolvedValue(undefined);
    api.completeVideoUpload.mockImplementation(async () => {
      controller.abort();
      return { asset_id: "a-previous" };
    });
    await expect(
      live.uploadWorkbenchSourceVideo(file, () => {}, controller.signal),
    ).rejects.toMatchObject({ name: "AbortError" });
    expect(api.getAssetDownloadUrl).not.toHaveBeenCalled();
    expect(api.deleteProject).not.toHaveBeenCalled();
  });

  it("同账号离开页面中止上传时仍清理空项目", async () => {
    const controller = new AbortController();
    mockUploadStart("p-orphan", "a-orphan");
    api.uploadReferenceVideo.mockImplementation(async () => controller.abort());
    await expect(
      live.uploadWorkbenchSourceVideo(file, () => {}, controller.signal),
    ).rejects.toMatchObject({ name: "AbortError" });
    expect(api.completeVideoUpload).not.toHaveBeenCalled();
    expect(api.deleteProject).toHaveBeenCalledExactlyOnceWith("p-orphan");
  });

  it("账号变化后迟到的上传失败不借新身份清理旧项目", async () => {
    mockUploadStart("p-previous", "a-previous");
    let current = true;
    api.capturePromptSession.mockReturnValue(() => current);
    api.uploadReferenceVideo.mockImplementation(async () => {
      current = false;
      throw new Error("上传断线");
    });
    await expect(
      live.uploadWorkbenchSourceVideo(file, () => {}),
    ).rejects.toThrow("上传断线");
    expect(api.deleteProject).not.toHaveBeenCalled();
  });

  it("上传失败时删除刚创建的项目，不留孤儿项目", async () => {
    mockUploadStart("p-orphan", "a-orphan");
    api.uploadReferenceVideo.mockRejectedValue(new Error("网络中断"));

    await expect(
      live.uploadWorkbenchSourceVideo(file, () => {}),
    ).rejects.toThrow("网络中断");

    expect(api.deleteProject).toHaveBeenCalledExactlyOnceWith("p-orphan");
  });

  it("清理失败不掩盖原始上传错误", async () => {
    mockUploadStart("p-orphan", "a-orphan");
    api.uploadReferenceVideo.mockRejectedValue(new Error("网络中断"));
    api.deleteProject.mockRejectedValue(new Error("删除项目失败"));

    await expect(
      live.uploadWorkbenchSourceVideo(file, () => {}),
    ).rejects.toThrow("网络中断");
  });

  it("上传成功时保留项目，不做多余清理", async () => {
    mockUploadStart("p-ok", "a-ok");
    api.uploadReferenceVideo.mockResolvedValue(undefined);
    api.completeVideoUpload.mockResolvedValue({
      asset_id: "a-ok",
      project_id: "p-ok",
      status: "READY",
      analysis_task_id: null,
      analysis_task_status: null,
    });
    api.getAssetDownloadUrl.mockResolvedValue({ url: "/signed/a-ok.mp4" });

    const result = await live.uploadWorkbenchSourceVideo(file, () => {});

    expect(result.projectId).toBe("p-ok");
    expect(api.deleteProject).not.toHaveBeenCalled();
  });

  it("只上传抽出的音轨时不把它伪装成复刻参考视频（FIX-05）", async () => {
    const audio = new File(["bytes"], "长视频.m4a", { type: "audio/mp4" });
    mockUploadStart("p-audio", "a-audio");
    api.uploadReferenceVideo.mockResolvedValue(undefined);
    api.completeVideoUpload.mockResolvedValue({
      asset_id: "a-audio",
      project_id: "p-audio",
      status: "uploaded",
      analysis_task_id: null,
      analysis_task_status: null,
    });
    api.getAssetDownloadUrl.mockResolvedValue({ url: "/signed/a-audio.m4a" });

    const result = await live.uploadWorkbenchSourceVideo(
      audio,
      () => {},
      undefined,
      "script",
    );

    expect(result.project).toMatchObject({ script_source_asset_id: "a-audio" });
    expect(result.project?.reference_asset_id ?? null).toBeNull();
    expect(result.asset).toMatchObject({ id: "a-audio", kind: "audio" });
  });

  it("命中去重复用时沿用意图回执里自动排队的拆解任务（FIX-08）", async () => {
    api.createProject.mockResolvedValue({ id: "p-dedup", name: "断线素材" });
    api.createVideoUploadIntent.mockResolvedValue({
      asset_id: "a-dedup",
      project_id: "p-dedup",
      method: null,
      url: null,
      headers: {},
      expires_at: null,
      upload_required: false,
      analysis_task_id: "analysis-dedup",
      analysis_task_status: "PENDING",
    });
    api.getAssetDownloadUrl.mockResolvedValue({ url: "/signed/a-dedup.mp4" });
    api.resolveMaterials.mockResolvedValue({
      items: [{ asset_id: "a-dedup", duration_seconds: 30.001 }],
      unavailable_ids: [],
    });

    const result = await live.uploadWorkbenchSourceVideo(file, () => {});

    expect(api.uploadReferenceVideo).not.toHaveBeenCalled();
    expect(api.completeVideoUpload).not.toHaveBeenCalled();
    expect(api.resolveMaterials).toHaveBeenCalledWith(["asset:a-dedup"]);
    expect(result).toMatchObject({
      assetId: "a-dedup",
      durationSeconds: 30.001,
      analysisTaskId: "analysis-dedup",
      analysisTaskStatus: "PENDING",
    });
  });
});
