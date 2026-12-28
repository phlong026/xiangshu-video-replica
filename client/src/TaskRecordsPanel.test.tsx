import {
  act,
  fireEvent,
  render as renderWithUI,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { type ReactElement, StrictMode, useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as api from "./api";
import { StudioContext } from "./studio/context";
import { createReviewData, reviewUser } from "./studio/fixtures";
import * as live from "./studio/live";
import { StudioWorkspace } from "./studio/StudioWorkspace";
import { createState } from "./studio/state";
import type { StudioContextValue, StudioStore } from "./studio/types";
import { TaskRecordsPanel } from "./TaskRecordsPanel";
import { measureStudio } from "./test/measureStudio";
import { oralFixture, replicaFixture } from "./test/studioTaskFacts";

vi.mock("./api", async () => {
  const actual = await vi.importActual<typeof import("./api")>("./api");
  return {
    ...actual,
    createGenerationResultPreviewUrl: vi.fn(),
    createGenerationTaskPreviewUrl: vi.fn(),
    downloadGenerationResult: vi.fn(),
    downloadGenerationTaskResult: vi.fn(),
    openVideoDownloadFolder: vi.fn(),
    getGenerationBatch: vi.fn(),
    getLatestGenerationReconcileOperation: vi.fn(),
    listGenerationBatches: vi.fn(),
    getRegenerationQuote: vi.fn(),
    regenerateGenerationBatch: vi.fn(),
    regenerateGenerationTask: vi.fn(),
    renameGenerationBatch: vi.fn(),
    deleteGenerationBatch: vi.fn(),
    retryGenerationTask: vi.fn(),
    confirmGenerationTaskNotCharged: vi.fn(),
    reconcileUncertainTask: vi.fn(),
    waitForGenerationReconcileOperation: vi.fn(),
  };
});

function TestWorkspace({ children }: { children: ReactElement }) {
  const { tasks: _tasks, ...fixture } = createReviewData();
  const [store, updateData] = useState<StudioStore>(() => ({
    ...fixture,
    loading: false,
  }));
  const data = {
    ...store,
    tasks: live.selectTasks(store.taskFacts),
    generationBatches: store.taskFacts?.batches,
  };
  return (
    <StudioContext.Provider
      value={{ data, updateData } as unknown as StudioContextValue}
    >
      {children}
    </StudioContext.Provider>
  );
}

function render(panel: ReactElement<{ currentUserId?: string }>) {
  function wrap(element: typeof panel) {
    return (
      <TestWorkspace key={element.props.currentUserId}>{element}</TestWorkspace>
    );
  }
  const view = renderWithUI(wrap(panel));
  return {
    ...view,
    rerender: (element: typeof panel) => view.rerender(wrap(element)),
  };
}

function task(overrides: Partial<api.GenerationTask> = {}): api.GenerationTask {
  return {
    id: "task-ok",
    status: "SUCCEEDED",
    archive_status: "ARCHIVED",
    quality_status: "AUDIO_OK",
    quality_issue_codes: [],
    result_asset_id: "asset-ok",
    direct_result_available: false,
    stage: "COMPLETED",
    provider: "fake_h3",
    model: "MiniMax-H3",
    provider_task_id_tail: "34567890",
    attempt: 1,
    archive_retry_count: 0,
    estimated_cost: 1.25,
    actual_cost: 1.5,
    error_code: null,
    error_message_redacted: null,
    submitted_at: "2026-08-16 10:00:00",
    started_at: "2026-08-16 10:00:01",
    completed_at: "2026-08-16 10:00:06",
    duration_seconds: 5,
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

function batch(
  overrides: Partial<api.GenerationBatch> = {},
): api.GenerationBatch {
  return {
    id: "batch-1",
    project_id: "project-1",
    prompt_version_id: "prompt-1",
    status: "NEEDS_ATTENTION",
    quantity: 2,
    stale: false,
    creation_kind: "replica",
    progress: {
      total_count: 2,
      terminal_count: 2,
      progress_percent: 100,
      counts: {
        pending: 0,
        submitting: 0,
        queued: 0,
        running: 0,
        archiving: 0,
        succeeded: 2,
        failed: 0,
        cancelled: 0,
        needs_attention: 1,
      },
    },
    tasks: [
      task(),
      task({
        id: "task-audio-failed",
        quality_status: "AUDIO_QUALITY_FAILED",
        quality_issue_codes: ["AUDIO_QUALITY_FAILED"],
        result_asset_id: "asset-audio-failed",
        stage: "QUALITY_FAILED",
      }),
    ],
    ...overrides,
  };
}

function listItem(
  overrides: Partial<api.GenerationBatchListItem> = {},
): api.GenerationBatchListItem {
  const detail = batch();
  return {
    id: detail.id,
    project_id: detail.project_id,
    project_name: "夏日咖啡馆口播复刻",
    created_by_user_id: "employee_1",
    created_by_display_name: "林夏",
    prompt_version_id: detail.prompt_version_id,
    status: detail.status,
    quantity: detail.quantity,
    creation_kind: detail.creation_kind,
    created_at: "2026-08-16 10:00:00",
    updated_at: "2026-08-16 10:00:06",
    progress: detail.progress,
    total_estimated_cost: 2.5,
    total_actual_cost: 3,
    needs_attention_count: 1,
    has_results: true,
    tasks: detail.tasks.map(
      ({ prompt_snapshot: _promptSnapshot, ...item }) => item,
    ),
    ...overrides,
  };
}

function reconcileOperation(
  overrides: Partial<api.GenerationReconcileOperation> = {},
): api.GenerationReconcileOperation {
  return {
    id: "reconcile-operation-1",
    task_id: "task-reconcile",
    status: "PENDING",
    attempt: 0,
    error_code: null,
    error_message: null,
    retryable: false,
    created_at: "2026-08-16 10:00:00",
    updated_at: "2026-08-16 10:00:00",
    started_at: null,
    completed_at: null,
    ...overrides,
  };
}

// 任务页默认落点是生成结果舞台；运维能力的既有用例统一先切到运维视图。
async function switchToOpsView() {
  fireEvent.click(await screen.findByRole("button", { name: "运维详情" }));
}

describe("TaskRecordsPanel", () => {
  it("displays historical batch timestamps in Beijing time", async () => {
    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="customer"
      />,
    );
    expect(await screen.findByText(/2026\/8\/16 18:00:00/)).toBeInTheDocument();
  });
  it("preserves an unconfirmed download warning without claiming failure or hiding preview", async () => {
    vi.mocked(api.downloadGenerationResult).mockRejectedValueOnce(
      new api.VideoDownloadUnconfirmedError(),
    );
    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="customer"
      />,
    );
    const video = await screen.findByLabelText("结果预览 task-ok");
    fireEvent.click(screen.getByRole("button", { name: "下载 MP4" }));
    expect(
      await screen.findByText(
        "尚未确认保存结果，请先检查所选文件夹，避免重复下载。",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/下载失败/)).not.toBeInTheDocument();
    expect(screen.getByLabelText("结果预览 task-ok")).toBe(video);
  });

  it("hides customer-only empty operations and manual batch lookup", async () => {
    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="customer"
      />,
    );
    await screen.findByLabelText("结果预览 task-ok");
    expect(
      screen.queryByRole("button", { name: "运维详情" }),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/兼容查询/)).not.toBeInTheDocument();
  });

  it("keeps settlement delivery errors visible while allowing an available direct video", async () => {
    const delivered = task({
      status: "SUCCEEDED",
      archive_status: "ARCHIVE_FAILED",
      direct_result_available: true,
      result_asset_id: null,
      stage: "ARCHIVE_FAILED",
      error_code: "SETTLEMENT_FAILED",
      error_message_redacted: "费用结算失败，请联系管理员。",
      available_actions: ["RETRY"],
    });
    vi.mocked(api.getGenerationBatch).mockResolvedValue(
      batch({ quantity: 1, tasks: [delivered] }),
    );
    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="customer"
      />,
    );
    await screen.findByLabelText("结果预览 task-ok");
    expect(screen.getByRole("button", { name: "下载 MP4" })).toBeEnabled();
    expect(screen.getAllByText("需要处理").length).toBeGreaterThan(0);
    await switchToOpsView();
    expect(
      screen.getByText("费用结算失败，请联系管理员。"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "下载 MP4 task-ok" }),
    ).toBeEnabled();
  });
  it("waits for saving, prevents duplicate download, and exposes the saved path", async () => {
    let finish!: (value: {
      status: "saved";
      path: string;
      downloadId: string;
    }) => void;
    vi.mocked(api.downloadGenerationResult).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="customer"
      />,
    );
    await screen.findByLabelText("结果预览 task-ok");
    const button = screen.getByRole("button", { name: "下载 MP4" });
    fireEvent.click(button);
    fireEvent.click(button);
    expect(button).toBeDisabled();
    expect(api.downloadGenerationResult).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("下载成功")).not.toBeInTheDocument();
    await act(async () =>
      finish({
        status: "saved",
        path: "C:\\Videos\\result.mp4",
        downloadId: "download-1",
      }),
    );
    expect(await screen.findByText("下载成功")).toBeInTheDocument();
    expect(screen.getByText("C:\\Videos\\result.mp4")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "打开文件夹" }));
    expect(api.openVideoDownloadFolder).toHaveBeenCalledWith("download-1");
  });

  it.each([
    ["cancelled", "已取消下载"],
    ["started", "已交给浏览器下载，请查看浏览器下载列表。"],
  ] as const)(
    "reports %s without claiming a saved local file",
    async (status, message) => {
      vi.mocked(api.downloadGenerationResult).mockResolvedValue({ status });
      render(
        <TaskRecordsPanel
          handoffBatch={null}
          onHandoffConsumed={vi.fn()}
          userRole="customer"
        />,
      );
      const video = await screen.findByLabelText("结果预览 task-ok");
      fireEvent.click(screen.getByRole("button", { name: "下载 MP4" }));
      expect(await screen.findByText(message)).toBeInTheDocument();
      expect(screen.queryByText("下载成功")).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "打开文件夹" }),
      ).not.toBeInTheDocument();
      expect(screen.getByLabelText("结果预览 task-ok")).toBe(video);
      expect(screen.getByRole("button", { name: "下载 MP4" })).toBeEnabled();
    },
  );

  it("retains the saved path when opening the folder fails and shows it in task operations", async () => {
    vi.mocked(api.getGenerationBatch).mockResolvedValue(
      batch({ tasks: [task({ available_actions: ["REGENERATE"] })] }),
    );
    vi.mocked(api.downloadGenerationResult).mockResolvedValue({
      status: "saved",
      path: "C:\\Videos\\saved.mp4",
      downloadId: "download-2",
    });
    vi.mocked(api.openVideoDownloadFolder).mockRejectedValue(
      new Error("native denied https://private.example/?token=secret"),
    );
    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="customer"
      />,
    );
    await screen.findByLabelText("结果预览 task-ok");
    await switchToOpsView();
    fireEvent.click(screen.getByRole("button", { name: "下载 MP4 task-ok" }));
    expect(await screen.findByText("下载成功")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "打开文件夹" }));
    expect(
      await screen.findByText("无法打开文件夹，请按上方路径查看视频。"),
    ).toBeInTheDocument();
    expect(screen.getByText("C:\\Videos\\saved.mp4")).toBeInTheDocument();
    expect(
      screen.queryByText(/secret|private\.example/),
    ).not.toBeInTheDocument();
    expect(screen.getByLabelText("结果预览 task-ok")).toBeInTheDocument();
  });

  it("isolates a late download completion from a different selected batch", async () => {
    let finish: ((result: api.VideoDownloadResult) => void) | undefined;
    vi.mocked(api.downloadGenerationResult).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    vi.mocked(api.listGenerationBatches).mockResolvedValue({
      items: [
        listItem(),
        listItem({ id: "batch-2", project_name: "第二个项目" }),
      ],
      next_cursor: null,
    });
    vi.mocked(api.getGenerationBatch).mockImplementation(async (id) =>
      batch({ id }),
    );
    render(
      <TaskRecordsPanel
        currentUserId="user-a"
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="customer"
      />,
    );
    await screen.findByLabelText("结果预览 task-ok");
    fireEvent.click(screen.getByRole("button", { name: "下载 MP4" }));
    fireEvent.click(screen.getByRole("button", { name: "打开批次 batch-2" }));
    await screen.findByRole("heading", { name: "第二个项目" });
    await act(async () =>
      finish?.({
        status: "saved",
        path: "C:\\Private\\first.mp4",
        downloadId: "first-download",
      }),
    );
    expect(
      screen.queryByText("C:\\Private\\first.mp4"),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("下载成功")).not.toBeInTheDocument();
  });

  it("does not expose a late saved path after the signed-in account changes", async () => {
    let finish: ((result: api.VideoDownloadResult) => void) | undefined;
    vi.mocked(api.downloadGenerationResult).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    const props = {
      handoffBatch: null,
      onHandoffConsumed: vi.fn(),
      userRole: "customer" as const,
    };
    const { rerender } = render(
      <TaskRecordsPanel {...props} currentUserId="user-a" />,
    );
    await screen.findByLabelText("结果预览 task-ok");
    fireEvent.click(screen.getByRole("button", { name: "下载 MP4" }));
    rerender(<TaskRecordsPanel {...props} currentUserId="user-b" />);
    await act(async () =>
      finish?.({
        status: "saved",
        path: "C:\\Private\\account-a.mp4",
        downloadId: "account-a-download",
      }),
    );
    expect(
      screen.queryByText("C:\\Private\\account-a.mp4"),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("下载成功")).not.toBeInTheDocument();
  });
  beforeEach(() => {
    Object.defineProperty(navigator, "locks", {
      configurable: true,
      value: {
        request: (_name: string, callback: () => unknown) =>
          Promise.resolve().then(callback),
      },
    });
    window.localStorage.clear();
    vi.mocked(api.listGenerationBatches).mockResolvedValue({
      items: [listItem()],
      next_cursor: null,
    });
    vi.mocked(api.getGenerationBatch).mockResolvedValue(batch());
    // 预签名 URL 直连播放：无限模式避免舞台自动签发耗尽 mock 后循环。
    vi.mocked(api.createGenerationResultPreviewUrl).mockImplementation(
      async (assetId) => `https://stage-preview/${assetId}`,
    );
    vi.mocked(api.createGenerationTaskPreviewUrl).mockImplementation(
      async (taskId) => `https://provider-preview/${taskId}`,
    );
    vi.mocked(api.downloadGenerationResult).mockResolvedValue({
      status: "started",
    });
    vi.mocked(api.downloadGenerationTaskResult).mockResolvedValue({
      status: "started",
    });
    vi.mocked(api.openVideoDownloadFolder).mockResolvedValue();
    vi.mocked(api.retryGenerationTask).mockImplementation(async (_taskId) =>
      task(),
    );
    vi.mocked(api.confirmGenerationTaskNotCharged).mockImplementation(
      async (_taskId) => task(),
    );
    vi.mocked(api.reconcileUncertainTask).mockImplementation(async (_taskId) =>
      reconcileOperation({ task_id: _taskId }),
    );
    vi.mocked(api.getLatestGenerationReconcileOperation).mockResolvedValue(
      null,
    );
    vi.mocked(api.waitForGenerationReconcileOperation).mockImplementation(
      async (operationId) =>
        reconcileOperation({
          id: operationId,
          status: "SUCCEEDED",
          completed_at: "2026-08-16 10:00:05",
        }),
    );
    vi.mocked(api.getRegenerationQuote).mockResolvedValue({
      quote_token: "q-first",
      quote_expires_at: Math.floor(Date.now() / 1000) + 300,
      max_credits: 24,
      estimated_credits: 24,
      resolution: "768P",
      duration_seconds: 6,
      quantity: 2,
      unit_price_fen_per_second: 1,
      estimated_seconds: 12,
      estimated_price_fen: 12,
    });
    vi.mocked(api.regenerateGenerationBatch).mockImplementation(
      async (_batchId) => batch({ id: "batch-regenerated" }),
    );
    vi.mocked(api.regenerateGenerationTask).mockImplementation(
      async (_taskId) => batch({ id: "batch-task-regenerated", quantity: 1 }),
    );
    vi.mocked(api.renameGenerationBatch).mockImplementation(
      async (_batchId, displayName) => batch({ display_name: displayName }),
    );
    vi.mocked(api.deleteGenerationBatch).mockResolvedValue();
  });

  afterEach(() => {
    vi.resetAllMocks();
    vi.restoreAllMocks();
    vi.useRealTimers();
    window.localStorage.clear();
  });

  it("关联批次占位行更新结果和退款，复刻主任务保留阶段", async () => {
    const old = batch().progress;
    const item = listItem({
      replica_pipeline_id: "pipeline-1",
      tasks: [],
      has_results: false,
      progress: { ...old, counts: { ...old.counts, succeeded: 0 } },
    });
    vi.mocked(api.listGenerationBatches).mockResolvedValue({
      items: [item],
      next_cursor: null,
    });
    const page = await live.loadMoreGenerationTasks();
    const placeholder = live.selectTasks({ batches: page.batches })[0];
    const detail = batch({
      credits: { charged_credits: 2, refunded_credits: 1 },
    });
    const initial = {
      ...createReviewData(),
      taskFacts: { batches: [item], replicaUnavailable: true },
    };
    const updated = live.updateGenerationBatch(initial, item.id, detail);
    expect(live.selectTasks(updated.taskFacts)[0]).toMatchObject({
      id: "pipeline-1",
      syncUnavailable: true,
      deliverableCount: 2,
      credits: { charged: 2, refunded: 1 },
    });
    const primary = {
      ...placeholder,
      deliverableCount: 0,
      progressTotal: 5,
      progressStep: 2,
      status: "running" as const,
    };
    const delivered = live.updateGenerationBatch(
      {
        ...initial,
        taskFacts: {
          ...initial.taskFacts,
          replicas: [replicaFixture(primary)],
        },
      },
      item.id,
      detail,
    );
    expect(live.selectTasks(delivered.taskFacts)[0]).toMatchObject({
      status: "running",
      progressStep: 2,
      progressTotal: 5,
      deliverableCount: 2,
      resultId: "asset-ok",
      credits: { charged: 2, refunded: 1 },
    });
    const replaced = live.updateGenerationBatch(
      delivered,
      item.id,
      batch({ tasks: [task({ result_asset_id: "new-asset" })] }),
    );
    expect(live.selectTasks(replaced.taskFacts)[0]).toMatchObject({
      id: "pipeline-1",
      progressStep: 2,
      resultId: "new-asset",
      credits: { charged: 2, refunded: 1 },
    });
  });

  it("无缓存直接交接时只读取一次历史首屏", async () => {
    render(
      <TaskRecordsPanel
        handoffBatch={batch({ id: "batch-2" })}
        onHandoffConsumed={vi.fn()}
        userRole="customer"
      />,
    );
    await screen.findByRole("button", { name: "打开批次 batch-1" });
    expect(api.listGenerationBatches).toHaveBeenCalledTimes(1);
    expect(api.getGenerationBatch).not.toHaveBeenCalled();
  });

  it("首次历史请求进行中收到交接，旧首屏落地后补读缺失批次", async () => {
    let finish!: (value: api.GenerationBatchListPage) => void;
    vi.mocked(api.listGenerationBatches)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finish = resolve;
          }),
      )
      .mockResolvedValueOnce({
        items: [listItem({ id: "batch-2" })],
        next_cursor: null,
      });
    const props = { userRole: "customer" as const, onHandoffConsumed: vi.fn() };
    const { rerender } = render(
      <TaskRecordsPanel {...props} handoffBatch={null} />,
    );
    rerender(
      <TaskRecordsPanel {...props} handoffBatch={batch({ id: "batch-2" })} />,
    );
    await act(async () => finish({ items: [listItem()], next_cursor: null }));
    expect(
      await screen.findByRole("button", { name: "打开批次 batch-2" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "打开批次 batch-1" }),
    ).toBeInTheDocument();
    expect(api.listGenerationBatches).toHaveBeenCalledTimes(2);
  });

  it("StrictMode 重挂载仍读取缺失的历史首屏", async () => {
    renderWithUI(
      <StrictMode>
        <TestWorkspace>
          <TaskRecordsPanel
            handoffBatch={null}
            onHandoffConsumed={vi.fn()}
            userRole="customer"
          />
        </TestWorkspace>
      </StrictMode>,
    );
    expect(
      await screen.findByRole("button", { name: "打开批次 batch-1" }),
    ).toBeInTheDocument();
  });

  it("慢轮询保留改名和删除，仍刷新其他批次、口播和复刻", async () => {
    vi.mocked(api.listGenerationBatches).mockResolvedValue({
      items: [
        listItem(),
        listItem({ id: "removed" }),
        listItem({ id: "other" }),
      ],
      next_cursor: "next",
    });
    const page = await live.loadMoreGenerationTasks();
    const oral = {
      ...live.selectTasks({ batches: page.batches })[0],
      id: "oral-oral",
      backendId: "oral",
      backendKind: "oral_task" as const,
      batchId: undefined,
    };
    const replica = {
      ...live.selectTasks({ batches: page.batches })[0],
      id: "replica",
      backendKind: "replica_pipeline" as const,
      batchId: "different",
      progressTotal: 5,
    };
    const start = {
      ...createReviewData(),
      taskFacts: {
        batches: page.batches,
        oral: [oralFixture(oral)],
        replicas: [replicaFixture(replica)],
        order: ["batch-1", "removed", "other", "oral-oral", "replica"],
      },
      pagination: { generationTasks: { nextCursor: "next", total: 4 } },
    };
    const renamed = live.updateGenerationBatch(start, "batch-1", {
      display_name: "新名称",
    });
    const current = live.updateGenerationBatch(renamed, "removed", null);
    const fresh = {
      taskFacts: {
        batches: page.batches.map((row) => ({
          ...row,
          status: "SUCCEEDED",
          display_name: "轮询返回",
          progress: { ...row.progress, counts: { succeeded: 2 } },
          needs_attention_count: 0,
        })),
        oral: [{ ...oralFixture(oral), status: "SUCCEEDED" as const }],
        replicas: [{ ...replicaFixture(replica), status: "DELIVERED" }],
        replicaUnavailable: false,
      },
      pagination: {
        generationTasks: { nextCursor: null, total: 3 },
        replicaTasks: { nextCursor: null, total: 1 },
        oralTasks: { loaded: 1, total: 1 },
      },
      errors: [],
    };
    const merged = live.mergeTaskPoll(start, current, fresh);
    expect(merged.taskFacts?.batches?.map((row) => row.display_name)).toEqual([
      "新名称",
      "轮询返回",
    ]);
    expect(live.selectTasks(merged.taskFacts).map((row) => row.id)).toEqual([
      "batch-1",
      "other",
      "oral-oral",
      "replica",
    ]);
    expect(live.selectTasks(merged.taskFacts)[0].title).toBe("新名称");
    expect(
      live
        .selectTasks(merged.taskFacts)
        .slice(1)
        .map((row) => row.status),
    ).toEqual(["completed", "completed", "completed"]);
    expect(merged.pagination?.generationTasks?.nextCursor).toBe("next");
  });

  it("历史首屏恢复后沿用轮询游标，详情回写不改变批次顺序", async () => {
    const timer = vi.spyOn(window, "setInterval");
    const initial = createReviewData();
    vi.spyOn(live, "loadStudioData").mockResolvedValue({
      ...initial,
      taskFacts: {},
      pagination: { generationTasks: { nextCursor: null, total: 0 } },
    });
    const first = listItem();
    const second = listItem({ id: "batch-2" });
    const result = {
      errors: [],
      taskFacts: {
        batches: [first, second],
        replicas: [],
        oral: [],
        replicaUnavailable: false,
      },
      pagination: {
        generationTasks: { nextCursor: "third", total: 3 },
        replicaTasks: { nextCursor: null, total: 0 },
        oralTasks: { loaded: 0, total: 0 },
      },
    };
    const reload = vi.spyOn(live, "reloadTasks").mockResolvedValue(result);
    renderWithUI(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createState("tasks")}
      />,
    );
    const open = await screen.findByRole("button", { name: "历史任务与下载" });
    const poll = timer.mock.calls.find(
      ([, delay]) => delay === 20_000,
    )?.[0] as () => void;
    await act(async () => poll());
    let finish!: (value: typeof result) => void;
    reload.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    await act(async () => poll());
    fireEvent.click(open);
    await screen.findByLabelText("结果预览 task-ok");
    await act(async () =>
      finish({
        ...result,
        taskFacts: {
          ...result.taskFacts,
          batches: [
            { ...first, display_name: "旧轮询名称" },
            {
              ...second,
              display_name: "第二批已更新",
              updated_at: "2026-08-16 10:01:00",
            },
          ],
        },
      }),
    );
    expect(
      screen.getByRole("button", { name: "打开批次 batch-1" }),
    ).toHaveTextContent("夏日咖啡馆口播复刻");
    expect(
      screen.getByRole("button", { name: "打开批次 batch-2" }),
    ).toHaveTextContent("第二批已更新");
    expect(
      screen
        .getAllByRole("button", { name: /^打开批次/ })
        .map((button) => button.getAttribute("aria-label")),
    ).toEqual(["打开批次 batch-1", "打开批次 batch-2"]);
    expect(
      screen.getByRole("button", { name: "加载更多任务记录" }),
    ).toBeInTheDocument();
  });

  it("工作台收到首屏缺失的新批次时只补列表，继续展示交接详情", async () => {
    vi.spyOn(live, "loadTaskPreview").mockResolvedValue(undefined);
    const latest = batch({ tasks: [task({ id: "latest" })] });
    vi.mocked(api.getGenerationBatch).mockResolvedValue(latest);
    const initial = createReviewData();
    const row = {
      ...initial.tasks[0],
      id: latest.id,
      batchId: latest.id,
      status: "uncertain" as const,
    };
    vi.spyOn(live, "loadStudioData").mockResolvedValue({
      ...initial,
      taskFacts: {
        batches: Array.from({ length: 40 }, (_, index) =>
          listItem({ id: `old-${index}` }),
        ),
        details: [batch({ status: "NEEDS_ATTENTION" })],
      },
      pagination: {
        generationTasks: { nextCursor: "next-after-40", total: 41 },
      },
    });
    const { tasks: _tasks, ...entities } = initial;
    vi.spyOn(live, "loadStudioEntities").mockResolvedValue(entities);
    renderWithUI(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={{ ...createState("task-detail"), selectedTaskId: row.id }}
      />,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "核对任务状态" }),
    );
    expect(
      await screen.findByRole("button", { name: "打开批次 batch-1" }),
    ).toBeInTheDocument();
    expect(await screen.findByLabelText("结果预览 latest")).toBeInTheDocument();
    expect(api.listGenerationBatches).toHaveBeenCalledTimes(1);
    expect(api.getGenerationBatch).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "加载更多任务记录" }));
    expect(
      await screen.findByRole("button", { name: "打开批次 old-38" }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "加载更多任务记录" }));
    expect(
      await screen.findByRole("button", { name: "打开批次 old-39" }),
    ).toBeInTheDocument();
    expect(api.listGenerationBatches).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "加载更多任务记录" }));
    expect(api.listGenerationBatches).toHaveBeenLastCalledWith({
      limit: 20,
      cursor: "next-after-40",
    });
  });

  it("详情返回 404 后，翻页更新列表不自动重启已停止的批次", async () => {
    vi.mocked(api.getGenerationBatch).mockRejectedValue({ status: 404 });
    vi.mocked(api.listGenerationBatches).mockResolvedValueOnce({
      items: [listItem()],
      next_cursor: "next",
    });
    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="customer"
      />,
    );
    expect(await screen.findByText(/该任务记录不存在/)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "打开批次 batch-1" }),
    ).toBeNull();
    vi.mocked(api.listGenerationBatches).mockResolvedValueOnce({
      items: [listItem({ id: "batch-2" })],
      next_cursor: null,
    });
    fireEvent.click(screen.getByRole("button", { name: "加载更多任务记录" }));
    await screen.findByRole("button", { name: "打开批次 batch-2" });
    expect(api.getGenerationBatch).toHaveBeenCalledTimes(1);
  });

  it("工作台从任务详情交接一份最新详情，保留批次列表和手动刷新", async () => {
    const wallet = vi.spyOn(api, "getWallet").mockResolvedValue({
      available_credits: 21,
      reserved_credits: 0,
      internal_unit_price_fen: 100,
      min_recharge_fen: 100,
      recharge_step_fen: 100,
    });
    vi.spyOn(live, "loadTaskPreview").mockResolvedValue(undefined);
    const latest = batch({ tasks: [task({ id: "latest" })] });
    vi.mocked(api.getGenerationBatch).mockResolvedValue(latest);
    const initial = createReviewData();
    const row = {
      ...initial.tasks[0],
      id: latest.id,
      batchId: latest.id,
      status: "uncertain" as const,
    };
    const load = vi.spyOn(live, "loadStudioData").mockResolvedValue({
      ...initial,
      taskFacts: { batches: [listItem({ status: "NEEDS_ATTENTION" })] },
      loading: false,
    });
    const { tasks: _tasks, ...entities } = initial;
    const loadEntities = vi
      .spyOn(live, "loadStudioEntities")
      .mockResolvedValue(entities);
    renderWithUI(
      <StudioWorkspace
        currentUser={{ ...reviewUser, role: "employee" }}
        initialState={{ ...createState("task-detail"), selectedTaskId: row.id }}
      />,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "核对任务状态" }),
    );
    expect(await screen.findByLabelText("结果预览 latest")).toHaveAttribute(
      "src",
      "https://stage-preview/asset-ok",
    );
    // 预览可先于交接后的实体和钱包刷新显示。
    await waitFor(() => {
      expect(loadEntities).toHaveBeenCalledTimes(1);
      expect(wallet).toHaveBeenCalledTimes(2);
    });
    expect(api.getGenerationBatch).toHaveBeenCalledTimes(1);
    expect(load).toHaveBeenCalledTimes(1);
    expect(api.listGenerationBatches).not.toHaveBeenCalled();
    expect(
      screen.getByRole("button", { name: "打开批次 batch-1" }),
    ).toHaveTextContent("夏日咖啡馆口播复刻");
    vi.mocked(api.getGenerationBatch).mockResolvedValue(
      batch({ tasks: [task({ id: "refreshed" })] }),
    );
    fireEvent.click(screen.getByRole("button", { name: "刷新" }));
    expect(
      await screen.findByLabelText("结果预览 refreshed"),
    ).toBeInTheDocument();
    expect(api.getGenerationBatch).toHaveBeenCalledTimes(2);
  });

  it("工作台历史复用已加载批次，翻页期间改名、删除后旧响应不能回写", async () => {
    const first = listItem();
    const second = listItem({ id: "batch-2", project_name: "第二批" });
    vi.mocked(api.listGenerationBatches).mockResolvedValue({
      items: [first],
      next_cursor: "next",
      total: 2,
    });
    const page = await live.loadMoreGenerationTasks();
    vi.mocked(api.listGenerationBatches).mockClear();
    vi.mocked(api.getGenerationBatch).mockImplementation(async (id) =>
      batch({ id }),
    );
    const initial = {
      ...createReviewData(),
      taskFacts: { batches: page.batches },
      pagination: {
        generationTasks: { nextCursor: page.nextCursor, total: page.total },
      },
    };
    const load = vi.spyOn(live, "loadStudioData").mockResolvedValue(initial);
    renderWithUI(
      <StudioWorkspace
        currentUser={reviewUser}
        initialState={createState("publishing")}
      />,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: /^(选择|更换)(发布)?成片$/ }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "历史任务与下载" }),
    );
    const card = await screen.findByRole("button", {
      name: "打开批次 batch-1",
    });
    expect(card).toHaveTextContent("夏日咖啡馆口播复刻");
    expect(api.listGenerationBatches).not.toHaveBeenCalled();
    expect(api.getGenerationBatch).toHaveBeenCalledTimes(1);
    let finish!: (page: api.GenerationBatchListPage) => void;
    const more = () => {
      vi.mocked(api.listGenerationBatches).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finish = resolve;
          }),
      );
      fireEvent.click(screen.getByRole("button", { name: "加载更多任务记录" }));
    };
    more();
    fireEvent.click(
      within(card.closest("li") as HTMLElement).getByRole("button", {
        name: "重命名",
      }),
    );
    fireEvent.change(screen.getByLabelText("修改批次名称"), {
      target: { value: "新名称" },
    });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));
    await screen.findByRole("button", { name: "删除批次 新名称" });
    await act(async () =>
      finish({ items: [first, second], next_cursor: null }),
    );
    expect(
      screen.getByRole("button", { name: "打开批次 batch-1" }),
    ).toHaveTextContent("新名称");
    more();
    vi.spyOn(window, "confirm").mockReturnValue(true);
    fireEvent.click(screen.getByRole("button", { name: "删除批次 新名称" }));
    await screen.findByRole("heading", { name: "还没有任务记录" });
    await act(async () =>
      finish({ items: [first, second], next_cursor: null }),
    );
    expect(
      screen.queryByRole("button", { name: "打开批次 batch-1" }),
    ).toBeNull();
    vi.mocked(api.listGenerationBatches).mockResolvedValue({
      items: [second],
      next_cursor: null,
    });
    fireEvent.click(screen.getByRole("button", { name: "加载更多任务记录" }));
    await screen.findByRole("button", { name: "打开批次 batch-2" });
    expect(api.listGenerationBatches).toHaveBeenLastCalledWith({
      limit: 20,
      cursor: "next",
    });
    load.mockResolvedValue({ ...initial, taskFacts: { batches: [] } });
    fireEvent.click(screen.getByRole("button", { name: "返回新工作台" }));
    await screen.findByRole("button", { name: "历史任务与下载" });
    expect(load).toHaveBeenCalledTimes(2);
  });

  it("历史面板基准：切换批次后只显示本批次的成片", async () => {
    const ids = ["batch-1", "batch-2"];
    vi.mocked(api.listGenerationBatches).mockResolvedValue({
      items: ids.map((id) => listItem({ id })),
      next_cursor: null,
    });
    vi.mocked(api.getGenerationBatch).mockImplementation(async (id) =>
      batch({ id, tasks: [task({ id, result_asset_id: `asset-${id}` })] }),
    );
    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="customer"
      />,
    );
    await screen.findByLabelText("结果预览 batch-1");
    const buttons = ids.map((id) =>
      screen.getByRole("button", { name: `打开批次 ${id}` }),
    );
    await measureStudio(
      "panel-switch",
      async (index) => {
        const selected = (index + 1) % 2;
        const id = ids[selected];
        await act(async () => buttons[selected].click());
        expect(screen.getByLabelText(`结果预览 ${id}`)).toHaveAttribute(
          "src",
          `https://stage-preview/asset-${id}`,
        );
        expect(
          screen.queryByLabelText(`结果预览 ${ids[1 - selected]}`),
        ).toBeNull();
      },
      () => ({
        details: vi.mocked(api.getGenerationBatch).mock.calls.length,
        previews: vi.mocked(api.createGenerationResultPreviewUrl).mock.calls
          .length,
        lists: vi.mocked(api.listGenerationBatches).mock.calls.length,
      }),
    );
  });

  it("历史面板基准：从详情交接指定批次，手动刷新后更新成片", async () => {
    const id = "batch-selected";
    const selected = batch({ id, tasks: [task({ id: "selected" })] });
    vi.mocked(api.getGenerationBatch).mockResolvedValue(selected);
    const onHandoffConsumed = vi.fn();
    let view: ReturnType<typeof render> | undefined;
    await measureStudio(
      "panel-handoff",
      async () => {
        view?.unmount();
        const handoffBatch = await api.getGenerationBatch(id);
        view = render(
          <TaskRecordsPanel
            handoffBatch={handoffBatch}
            onHandoffConsumed={onHandoffConsumed}
            userRole="customer"
          />,
        );
        await act(async () => {});
        expect(screen.getByLabelText("结果预览 selected")).toHaveAttribute(
          "src",
          "https://stage-preview/asset-ok",
        );
        expect(screen.queryByLabelText("结果预览 task-ok")).toBeNull();
      },
      () => ({
        details: vi.mocked(api.getGenerationBatch).mock.calls.length,
        previews: vi.mocked(api.createGenerationResultPreviewUrl).mock.calls
          .length,
        lists: vi.mocked(api.listGenerationBatches).mock.calls.length,
        consumed: onHandoffConsumed.mock.calls.length,
      }),
    );
    expect(onHandoffConsumed).toHaveBeenCalled();
    vi.mocked(api.getGenerationBatch).mockResolvedValue(
      batch({ id, tasks: [task({ id: "new-result" })] }),
    );
    fireEvent.click(screen.getByRole("button", { name: "刷新" }));
    expect(
      await screen.findByLabelText("结果预览 new-result"),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("结果预览 selected")).toBeNull();
  });

  it("opens the newest batch on the result stage with automatic streaming preview", async () => {
    let previewCount = 0;
    vi.mocked(api.createGenerationResultPreviewUrl).mockReset();
    vi.mocked(api.createGenerationResultPreviewUrl).mockImplementation(
      async () => `https://stage-preview-${++previewCount}`,
    );

    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );

    expect(await screen.findByText("夏日咖啡馆口播复刻")).toBeInTheDocument();
    expect(api.listGenerationBatches).toHaveBeenCalledWith({ limit: 20 });
    await waitFor(() =>
      expect(api.getGenerationBatch).toHaveBeenCalledWith("batch-1"),
    );

    // 默认落点是生成结果舞台：完成态任务自动签发在线播放地址并直接播放。
    const video = await screen.findByLabelText("结果预览 task-ok");
    expect(video).toHaveAttribute("src", "https://stage-preview-1");
    expect(video).toHaveAttribute("preload", "auto");
    expect(screen.queryByText(/质检/)).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "查看结果 2：task-audio-failed" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "结果信息" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/MiniMax/i)).not.toBeInTheDocument();
    expect(
      screen.getByText("生成通道 / 费用").nextElementSibling,
    ).toHaveTextContent("¥1.50");
    expect(screen.getByText("技术详情").closest("details")).not.toHaveAttribute(
      "open",
    );

    // 切换任务操作后不再展示质检，保留刷新预览与下载能力。
    fireEvent.click(screen.getByRole("button", { name: "运维详情" }));
    expect(
      await screen.findByRole("button", { name: "刷新预览 task-ok" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/质检/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "刷新预览 task-ok" }));
    // 舞台卸载后旧 video 节点不再更新，改在运维视图内重新查询。
    const refreshedVideo = await screen.findByLabelText("结果预览 task-ok");
    await waitFor(() =>
      expect(refreshedVideo).toHaveAttribute("src", "https://stage-preview-2"),
    );
    fireEvent.click(screen.getByRole("button", { name: "下载 MP4 task-ok" }));

    await waitFor(() =>
      expect(api.downloadGenerationResult).toHaveBeenCalledWith(
        "asset-ok",
        "task-ok.mp4",
      ),
    );
  });

  it("restores only the current user's last batch", async () => {
    window.localStorage.setItem("generation.batchId:user-a", "batch-user-a");
    window.localStorage.setItem("generation.batchId:user-b", "batch-user-b");
    vi.mocked(api.getGenerationBatch).mockImplementation(async (batchId) =>
      batch({ id: batchId }),
    );

    render(
      <TaskRecordsPanel
        currentUserId="user-a"
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );

    await waitFor(() =>
      expect(api.getGenerationBatch).toHaveBeenCalledWith("batch-user-a"),
    );
    expect(api.getGenerationBatch).not.toHaveBeenCalledWith("batch-user-b");
  });

  it("downloads a direct visual-review result and retries download without regenerating", async () => {
    const direct = task({
      available_actions: ["REGENERATE"],
      archive_status: "DIRECT",
      result_asset_id: null,
      direct_result_available: true,
      quality_status: "VISUAL_QUALITY_FAILED",
      quality_issue_codes: ["VIDEO_IDENTITY_DRIFT"],
      stage: "QUALITY_FAILED",
    });
    vi.mocked(api.getGenerationBatch).mockResolvedValue(
      batch({ tasks: [direct] }),
    );
    vi.mocked(api.downloadGenerationTaskResult).mockRejectedValueOnce(
      new Error("expired URL"),
    );
    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="customer"
      />,
    );
    const video = await screen.findByLabelText("结果预览 task-ok");
    fireEvent.click(screen.getByRole("button", { name: "下载 MP4" }));
    expect(
      await screen.findByText("下载失败，请检查网络和保存位置后重试。"),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("结果预览 task-ok")).toBe(video);
    fireEvent.click(screen.getByRole("button", { name: "下载 MP4" }));
    await waitFor(() =>
      expect(api.downloadGenerationTaskResult).toHaveBeenCalledTimes(2),
    );
    expect(api.downloadGenerationTaskResult).toHaveBeenLastCalledWith(
      "task-ok",
      "task-ok.mp4",
    );
    expect(api.downloadGenerationResult).not.toHaveBeenCalled();
    expect(api.regenerateGenerationTask).not.toHaveBeenCalled();
    expect(api.regenerateGenerationBatch).not.toHaveBeenCalled();
    await switchToOpsView();
    expect(screen.queryByText(/质检/)).not.toBeInTheDocument();
    expect(screen.getByText("task-ok").closest("li")).not.toHaveTextContent(
      "需要处理",
    );
    expect(screen.queryByText("质检待完成")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "下载 MP4 task-ok" }));
    await waitFor(() =>
      expect(api.downloadGenerationTaskResult).toHaveBeenCalledTimes(3),
    );
  });

  it.each([
    ["AUDIO_VALIDATION_UNAVAILABLE", "音频质检暂不可用"],
    ["VISUAL_VALIDATION_UNAVAILABLE", "画面质检暂不可用"],
  ])(
    "keeps %s advisory without marking a completed result as needing attention",
    async (code, label) => {
      const direct = task({
        available_actions: ["REGENERATE"],
        archive_status: "DIRECT",
        result_asset_id: null,
        direct_result_available: true,
        quality_status: "PENDING",
        quality_issue_codes: [code],
      });
      const completed = batch({
        status: "SUCCEEDED",
        quantity: 1,
        tasks: [direct],
        progress: {
          ...batch().progress,
          total_count: 1,
          terminal_count: 1,
          counts: {
            ...batch().progress.counts,
            succeeded: 1,
            needs_attention: 0,
          },
        },
      });
      vi.mocked(api.getGenerationBatch).mockResolvedValue(completed);
      vi.mocked(api.listGenerationBatches).mockResolvedValue({
        items: [
          listItem({
            status: completed.status,
            quantity: completed.quantity,
            tasks: completed.tasks,
            progress: completed.progress,
            needs_attention_count: 0,
          }),
        ],
        next_cursor: null,
      });
      render(
        <TaskRecordsPanel
          handoffBatch={null}
          onHandoffConsumed={vi.fn()}
          userRole="customer"
        />,
      );
      await screen.findByLabelText("结果预览 task-ok");
      expect(screen.queryByText(label)).not.toBeInTheDocument();
      expect(screen.queryByText(/需(?:要)?处理/)).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "下载 MP4" }));
      await waitFor(() =>
        expect(api.downloadGenerationTaskResult).toHaveBeenCalledWith(
          "task-ok",
          "task-ok.mp4",
        ),
      );
      await switchToOpsView();
      expect(screen.queryByText(label)).not.toBeInTheDocument();
      expect(screen.queryByText(/需(?:要)?处理/)).not.toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "下载 MP4 task-ok" }),
      ).toBeEnabled();
      expect(api.regenerateGenerationTask).not.toHaveBeenCalled();
      expect(api.regenerateGenerationBatch).not.toHaveBeenCalled();
    },
  );

  it("does not offer a failed archive record as a playable or downloadable result", async () => {
    vi.mocked(api.getGenerationBatch).mockResolvedValue(
      batch({
        tasks: [
          task({
            status: "FAILED",
            archive_status: "ARCHIVE_FAILED",
            stage: "ARCHIVE_FAILED",
          }),
        ],
        progress: {
          ...batch().progress,
          total_count: 1,
          terminal_count: 1,
          counts: {
            ...batch().progress.counts,
            succeeded: 0,
            failed: 1,
            needs_attention: 1,
          },
        },
      }),
    );
    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="customer"
      />,
    );
    await screen.findByRole("heading", { name: "结果信息" });
    expect(
      screen.queryByRole("button", { name: "下载 MP4" }),
    ).not.toBeInTheDocument();
    expect(api.createGenerationResultPreviewUrl).not.toHaveBeenCalled();
    await switchToOpsView();
    expect(screen.queryByText("结果已归档")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "下载 MP4 task-ok" }),
    ).not.toBeInTheDocument();
    expect(screen.getByText("任务已结束 1 / 1")).toBeInTheDocument();
  });

  it.each([false, true])(
    "replaces direct preview after the same task is archived (old signing delayed=%s)",
    async (delayed) => {
      const direct = batch({
        status: "SUCCEEDED",
        quantity: 1,
        tasks: [
          task({
            archive_status: "DIRECT",
            result_asset_id: null,
            direct_result_available: true,
          }),
        ],
      });
      const archived = batch({
        ...direct,
        tasks: [task({ result_asset_id: "normalized-asset" })],
      });
      let finishOld!: (url: string) => void;
      const pendingOld = new Promise<string>((resolve) => {
        finishOld = resolve;
      });
      vi.mocked(api.getGenerationBatch).mockResolvedValue(direct);
      vi.mocked(api.createGenerationTaskPreviewUrl).mockReturnValue(
        delayed
          ? pendingOld
          : Promise.resolve("https://provider-preview/old-direct"),
      );
      render(
        <TaskRecordsPanel
          handoffBatch={null}
          onHandoffConsumed={vi.fn()}
          userRole="customer"
        />,
      );
      await waitFor(() =>
        expect(api.createGenerationTaskPreviewUrl).toHaveBeenCalledWith(
          "task-ok",
        ),
      );
      if (!delayed)
        expect(
          await screen.findByLabelText("结果预览 task-ok"),
        ).toHaveAttribute("src", "https://provider-preview/old-direct");
      vi.mocked(api.getGenerationBatch).mockResolvedValue(archived);
      fireEvent.click(screen.getByRole("button", { name: "刷新" }));
      await waitFor(() =>
        expect(api.getGenerationBatch).toHaveBeenCalledTimes(2),
      );
      if (delayed)
        await act(async () => {
          finishOld("https://provider-preview/old-direct");
        });
      await waitFor(() =>
        expect(screen.getByLabelText("结果预览 task-ok")).toHaveAttribute(
          "src",
          "https://stage-preview/normalized-asset",
        ),
      );
      expect(api.createGenerationResultPreviewUrl).toHaveBeenCalledWith(
        "normalized-asset",
      );
    },
  );

  it("synchronizes list progress without remounting video or flashing during background polls", async () => {
    vi.useFakeTimers();
    const running = batch({
      status: "RUNNING",
      quantity: 1,
      tasks: [
        task({
          status: "ARCHIVING",
          stage: "ARCHIVING",
          archive_status: "ARCHIVING",
          result_asset_id: null,
          direct_result_available: true,
          quality_status: "PENDING",
        }),
      ],
      progress: {
        ...batch().progress,
        total_count: 1,
        terminal_count: 0,
        progress_percent: 0,
        counts: {
          ...batch().progress.counts,
          succeeded: 0,
          archiving: 1,
          needs_attention: 0,
        },
      },
    });
    const completed = batch({
      status: "SUCCEEDED",
      quantity: 1,
      tasks: [
        task({
          archive_status: "DIRECT",
          result_asset_id: null,
          direct_result_available: true,
        }),
      ],
      progress: {
        ...batch().progress,
        total_count: 1,
        terminal_count: 1,
        counts: {
          ...batch().progress.counts,
          succeeded: 1,
          needs_attention: 0,
        },
      },
    });
    vi.mocked(api.listGenerationBatches).mockResolvedValue({
      items: [listItem({ status: "QUEUED", progress: running.progress })],
      next_cursor: null,
    });
    let completePoll: (value: api.GenerationBatch) => void = () => undefined;
    const pendingPoll = new Promise<api.GenerationBatch>((resolve) => {
      completePoll = resolve;
    });
    vi.mocked(api.getGenerationBatch)
      .mockResolvedValue(completed)
      .mockResolvedValueOnce(running)
      .mockReturnValueOnce(pendingPoll);
    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="customer"
      />,
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    const video = screen.getByLabelText("结果预览 task-ok") as HTMLVideoElement;
    video.currentTime = 3;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });
    expect(screen.queryByText("正在刷新任务记录")).not.toBeInTheDocument();
    await act(async () => {
      completePoll(completed);
      await pendingPoll;
    });
    const card = screen.getByRole("button", { name: "打开批次 batch-1" });
    expect(card).not.toHaveTextContent("排队中");
    expect(card).toHaveTextContent("已完成");
    expect(card).not.toHaveTextContent("需处理 1");
    expect(screen.getByLabelText("结果预览 task-ok")).toBe(video);
    expect(video.currentTime).toBe(3);
    expect(api.createGenerationTaskPreviewUrl).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole("button", { name: "刷新" }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(card).not.toHaveTextContent("排队中");
    expect(card).toHaveTextContent("已完成");
  });

  it.each(["刷新", "打开批次 batch-1"])(
    "refreshes terminal details through %s without replacing the player",
    async (buttonName) => {
      render(
        <TaskRecordsPanel
          handoffBatch={null}
          onHandoffConsumed={vi.fn()}
          userRole="employee"
        />,
      );
      const video = (await screen.findByLabelText(
        "结果预览 task-ok",
      )) as HTMLVideoElement;
      video.currentTime = 4;
      const updated = batch({
        status: "SUCCEEDED",
        tasks: [task()],
        progress: {
          ...batch().progress,
          counts: { ...batch().progress.counts, needs_attention: 0 },
        },
      });
      vi.mocked(api.getGenerationBatch).mockResolvedValue(updated);
      fireEvent.click(screen.getByRole("button", { name: buttonName }));
      await waitFor(() =>
        expect(api.getGenerationBatch).toHaveBeenCalledTimes(2),
      );
      expect(
        screen.getByRole("button", { name: "打开批次 batch-1" }),
      ).toHaveTextContent("已完成");
      expect(screen.getByLabelText("结果预览 task-ok")).toBe(video);
      expect(video.currentTime).toBe(4);
      expect(api.createGenerationResultPreviewUrl).toHaveBeenCalledTimes(1);
    },
  );

  it("keeps direct-result download unavailable to an auditor", async () => {
    vi.mocked(api.getGenerationBatch).mockResolvedValue(
      batch({
        tasks: [
          task({
            archive_status: "DIRECT",
            result_asset_id: null,
            direct_result_available: true,
          }),
        ],
      }),
    );
    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="auditor"
      />,
    );
    await screen.findByRole("heading", { name: "结果信息" });
    expect(
      screen.queryByRole("button", { name: "下载 MP4" }),
    ).not.toBeInTheDocument();
    expect(api.downloadGenerationTaskResult).not.toHaveBeenCalled();
    expect(api.createGenerationTaskPreviewUrl).not.toHaveBeenCalled();
  });

  it("keeps polling after repeated network failures and recovers automatically", async () => {
    vi.useFakeTimers();
    window.localStorage.setItem("generation.batchId", "batch-1");
    vi.mocked(api.getGenerationBatch).mockReset();
    for (let attempt = 0; attempt < 6; attempt += 1) {
      vi.mocked(api.getGenerationBatch).mockRejectedValueOnce(
        new Error("temporary network failure"),
      );
    }
    vi.mocked(api.getGenerationBatch).mockResolvedValueOnce(
      batch({ tasks: [task({ result_asset_id: null })] }),
    );

    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(100_000);
    });

    expect(api.getGenerationBatch).toHaveBeenCalledTimes(7);
    expect(screen.queryByText(/网络连接失败/)).not.toBeInTheDocument();
  });

  it("lets the user refresh immediately after a network failure", async () => {
    window.localStorage.setItem("generation.batchId", "batch-1");
    vi.mocked(api.getGenerationBatch)
      .mockRejectedValueOnce(new Error("temporary network failure"))
      .mockResolvedValueOnce(
        batch({ tasks: [task({ result_asset_id: null })] }),
      );

    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );

    fireEvent.click(await screen.findByRole("button", { name: "立即刷新" }));
    await waitFor(() =>
      expect(api.getGenerationBatch).toHaveBeenCalledTimes(2),
    );
    expect(screen.queryByText(/网络连接失败/)).not.toBeInTheDocument();
  });

  it("plays only through a signed archive preview and ignores provider internals", async () => {
    vi.mocked(api.getGenerationBatch).mockResolvedValue(
      batch({
        tasks: [
          task({
            provider: "metaso",
          }),
          task({
            id: "task-audio-failed",
            result_asset_id: "asset-audio-failed",
          }),
        ],
      }),
    );

    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );

    const video = await screen.findByLabelText("结果预览 task-ok");
    expect(video).toHaveAttribute("src", "https://stage-preview/asset-ok");
    expect(api.createGenerationResultPreviewUrl).toHaveBeenCalledWith(
      "asset-ok",
    );
  });

  it.each([25, 30])(
    "已归档%s秒任务使用正确的预览和下载入口",
    async (seconds) => {
      vi.mocked(api.getGenerationBatch).mockResolvedValue(
        batch({
          tasks: [
            task({
              result_asset_id: "legacy-asset",
              prompt_snapshot: { output_duration_seconds: seconds },
            }),
          ],
        }),
      );
      vi.mocked(api.createGenerationTaskPreviewUrl).mockResolvedValue(
        "https://verified/strict-30.mp4",
      );
      render(
        <TaskRecordsPanel
          handoffBatch={null}
          onHandoffConsumed={vi.fn()}
          userRole="customer"
        />,
      );
      const video = await screen.findByLabelText("结果预览 task-ok");
      fireEvent.click(screen.getByRole("button", { name: "下载 MP4" }));
      if (seconds === 30) {
        expect(video).toHaveAttribute("src", "https://verified/strict-30.mp4");
        expect(api.createGenerationTaskPreviewUrl).toHaveBeenCalledWith(
          "task-ok",
        );
        expect(api.createGenerationResultPreviewUrl).not.toHaveBeenCalled();
        await waitFor(() =>
          expect(api.downloadGenerationTaskResult).toHaveBeenCalledWith(
            "task-ok",
            "task-ok.mp4",
          ),
        );
        expect(api.downloadGenerationResult).not.toHaveBeenCalled();
      } else {
        expect(video).toHaveAttribute(
          "src",
          "https://stage-preview/legacy-asset",
        );
        expect(api.createGenerationTaskPreviewUrl).not.toHaveBeenCalled();
        await waitFor(() =>
          expect(api.downloadGenerationResult).toHaveBeenCalledWith(
            "legacy-asset",
            "task-ok.mp4",
          ),
        );
        expect(api.downloadGenerationTaskResult).not.toHaveBeenCalled();
      }
      expect(api.regenerateGenerationTask).not.toHaveBeenCalled();
      expect(api.regenerateGenerationBatch).not.toHaveBeenCalled();
    },
  );

  it("旧30秒归档校验失败时不回退原资产播放", async () => {
    vi.mocked(api.getGenerationBatch).mockResolvedValue(
      batch({
        tasks: [
          task({
            result_asset_id: "legacy-asset",
            prompt_snapshot: { output_duration_seconds: 30 },
          }),
        ],
      }),
    );
    vi.mocked(api.createGenerationTaskPreviewUrl).mockRejectedValue(
      new Error("校验失败"),
    );
    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="customer"
      />,
    );
    expect(
      await screen.findByText("预览链接获取失败，请重试。"),
    ).toBeInTheDocument();
    expect(api.createGenerationResultPreviewUrl).not.toHaveBeenCalled();
    expect(screen.queryByLabelText("结果预览 task-ok")).not.toBeInTheDocument();
  });

  it("shows a provider result while the task is preparing playback", async () => {
    vi.mocked(api.getGenerationBatch).mockResolvedValue(
      batch({
        tasks: [
          task({
            status: "ARCHIVING",
            archive_status: "ARCHIVING",
            stage: "ARCHIVING",
            result_asset_id: null,
            direct_result_available: true,
          }),
        ],
      }),
    );

    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );

    const video = await screen.findByLabelText("结果预览 task-ok");
    expect(video).toHaveAttribute("src", "https://provider-preview/task-ok");
    expect(api.createGenerationTaskPreviewUrl).toHaveBeenCalledWith("task-ok");
    expect(api.createGenerationResultPreviewUrl).not.toHaveBeenCalled();
  });

  it("lets the user renew an expired archive preview", async () => {
    vi.mocked(api.getGenerationBatch).mockResolvedValue(
      batch({
        tasks: [
          task({
            provider: "metaso",
          }),
          task({ id: "task-audio-failed" }),
        ],
      }),
    );

    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );

    const video = await screen.findByLabelText("结果预览 task-ok");
    expect(video).toHaveAttribute("src", "https://stage-preview/asset-ok");

    // 归档预览本身过期时，不保留 0:00 / 0:00 黑屏，改为给出恢复动作。
    fireEvent.error(video);
    expect(await screen.findByText("暂时无法播放")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "重新获取播放地址" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "下载原文件" }),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "重新获取播放地址" }));
    await waitFor(() =>
      expect(api.createGenerationResultPreviewUrl).toHaveBeenCalledTimes(2),
    );
  });

  it("tolerates a streaming preview response that finishes after the panel unmounts", async () => {
    let resolvePreview: (url: string) => void = () => undefined;
    const pendingPreview = new Promise<string>((resolve) => {
      resolvePreview = resolve;
    });
    vi.mocked(api.createGenerationResultPreviewUrl).mockReset();
    vi.mocked(api.createGenerationResultPreviewUrl).mockReturnValue(
      pendingPreview,
    );

    const { unmount } = render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );
    await waitFor(() =>
      expect(api.createGenerationResultPreviewUrl).toHaveBeenCalledWith(
        "asset-ok",
      ),
    );

    // 预签名 URL 由服务端管理过期，卸载后晚到的响应只是被丢弃。
    unmount();
    await act(async () => {
      resolvePreview("https://late-stage-preview");
      await pendingPreview;
    });
  });

  it("appends cursor pages without duplicating an existing batch", async () => {
    vi.mocked(api.listGenerationBatches)
      .mockResolvedValueOnce({ items: [listItem()], next_cursor: "cursor-2" })
      .mockResolvedValueOnce({
        items: [
          listItem(),
          listItem({
            id: "batch-2",
            project_id: "project-2",
            project_name: "庭院改造复刻",
          }),
        ],
        next_cursor: null,
      });

    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );

    fireEvent.click(
      await screen.findByRole("button", { name: "加载更多任务记录" }),
    );

    await waitFor(() =>
      expect(api.listGenerationBatches).toHaveBeenNthCalledWith(2, {
        limit: 20,
        cursor: "cursor-2",
      }),
    );
    expect(
      screen.getAllByRole("button", { name: "打开批次 batch-1" }),
    ).toHaveLength(1);
    expect(
      screen.getByRole("button", { name: "打开批次 batch-2" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "加载更多任务记录" }),
    ).not.toBeInTheDocument();
  });

  it("renames a batch inline from the history list", async () => {
    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );

    expect(await screen.findByText("夏日咖啡馆口播复刻")).toBeInTheDocument();

    // 取消编辑不触发请求，回到正常卡片。
    fireEvent.click(screen.getByRole("button", { name: "重命名" }));
    expect(screen.getByLabelText("修改批次名称")).toHaveValue(
      "夏日咖啡馆口播复刻",
    );
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(screen.queryByLabelText("修改批次名称")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "重命名" }));
    fireEvent.change(screen.getByLabelText("修改批次名称"), {
      target: { value: "爆款 v2 批次" },
    });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));

    await waitFor(() =>
      expect(api.renameGenerationBatch).toHaveBeenCalledWith(
        "batch-1",
        "爆款 v2 批次",
      ),
    );
    // 列表卡优先显示 display_name，改名后立刻生效。
    expect(await screen.findAllByText("爆款 v2 批次")).toHaveLength(2);
    expect(screen.queryByText("夏日咖啡馆口播复刻")).toBeNull();
  });

  it("deletes a batch after explicit confirmation and switches selection", async () => {
    const confirmSpy = vi.spyOn(window, "confirm");
    vi.mocked(api.listGenerationBatches).mockResolvedValue({
      items: [
        listItem(),
        listItem({
          id: "batch-2",
          project_id: "project-2",
          project_name: "庭院改造复刻",
          needs_attention_count: 0,
        }),
      ],
      next_cursor: null,
    });

    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );

    expect(await screen.findByText("夏日咖啡馆口播复刻")).toBeInTheDocument();

    const deleteButton = screen.getByRole("button", {
      name: "删除批次 夏日咖啡馆口播复刻",
    });

    // 删除仅影响账号列表，后台生成、费用与进行中任务都保留。
    confirmSpy.mockReturnValueOnce(false);
    fireEvent.click(deleteButton);
    expect(confirmSpy).toHaveBeenCalledWith(
      expect.stringContaining("仅从本账号任务列表移除"),
    );
    expect(confirmSpy.mock.calls[0]?.[0]).toContain("后台生成和费用记录保留");
    expect(confirmSpy.mock.calls[0]?.[0]).toContain("不会取消正在进行的任务");
    expect(api.deleteGenerationBatch).not.toHaveBeenCalled();

    confirmSpy.mockReturnValueOnce(true);
    fireEvent.click(deleteButton);

    await waitFor(() =>
      expect(api.deleteGenerationBatch).toHaveBeenCalledWith("batch-1"),
    );
    await waitFor(() =>
      expect(screen.queryByText("夏日咖啡馆口播复刻")).toBeNull(),
    );
    // 删除的是当前选中批次：自动切换到剩余首个批次。
    await waitFor(() =>
      expect(api.getGenerationBatch).toHaveBeenCalledWith("batch-2"),
    );
    expect(screen.getByText("庭院改造复刻")).toBeInTheDocument();
    vi.mocked(api.listGenerationBatches).mockResolvedValue({
      items: [listItem({ id: "batch-2", project_name: "庭院改造复刻" })],
      next_cursor: null,
    });
    fireEvent.click(screen.getByRole("button", { name: "刷新" }));
    await waitFor(() =>
      expect(api.listGenerationBatches).toHaveBeenCalledTimes(2),
    );
    expect(
      screen.queryByRole("button", { name: "打开批次 batch-1" }),
    ).not.toBeInTheDocument();
    // 等待新批次的舞台自动签发走完，避免异步链泄漏进下一个用例。
    await waitFor(() =>
      expect(api.createGenerationResultPreviewUrl).toHaveBeenCalledWith(
        "asset-ok",
      ),
    );
  });

  it("ignores an old account's late delete response after the account changes", async () => {
    let finishDelete: (() => void) | undefined;
    vi.mocked(api.deleteGenerationBatch).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishDelete = resolve;
        }),
    );
    vi.spyOn(window, "confirm").mockReturnValue(true);
    const props = {
      handoffBatch: null,
      onHandoffConsumed: vi.fn(),
      userRole: "customer" as const,
    };
    const { rerender } = render(
      <TaskRecordsPanel {...props} currentUserId="user-a" />,
    );
    fireEvent.click(
      await screen.findByRole("button", {
        name: "删除批次 夏日咖啡馆口播复刻",
      }),
    );
    vi.mocked(api.listGenerationBatches).mockResolvedValue({
      items: [listItem({ id: "user-b-batch", project_name: "乙账号项目" })],
      next_cursor: null,
    });
    rerender(<TaskRecordsPanel {...props} currentUserId="user-b" />);
    await screen.findByRole("button", { name: "打开批次 user-b-batch" });
    await act(async () => finishDelete?.());
    expect(
      screen.getByRole("button", { name: "打开批次 user-b-batch" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("还没有任务记录")).not.toBeInTheDocument();
    expect(api.deleteGenerationBatch).toHaveBeenCalledTimes(1);
  });

  it("removes the last running record without cancelling it or restoring an older list response", async () => {
    vi.spyOn(window, "confirm").mockReturnValue(true);
    const running = batch({
      quantity: 1,
      status: "RUNNING",
      tasks: [
        task({
          status: "RUNNING",
          stage: "RUNNING",
          result_asset_id: null,
          archive_status: "PENDING",
        }),
      ],
    });
    vi.mocked(api.getGenerationBatch).mockResolvedValue(running);
    vi.mocked(api.listGenerationBatches).mockResolvedValueOnce({
      items: [listItem({ status: "RUNNING", tasks: running.tasks })],
      next_cursor: null,
    });
    let finishHistory:
      | ((page: api.GenerationBatchListPage) => void)
      | undefined;
    vi.mocked(api.listGenerationBatches).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishHistory = resolve;
        }),
    );
    render(
      <TaskRecordsPanel
        currentUserId="user-a"
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="customer"
      />,
    );
    const remove = await screen.findByRole("button", {
      name: "删除批次 夏日咖啡馆口播复刻",
    });
    fireEvent.click(screen.getByRole("button", { name: "刷新" }));
    fireEvent.click(remove);
    await screen.findByRole("heading", { name: "还没有任务记录" });
    await act(async () =>
      finishHistory?.({ items: [listItem()], next_cursor: null }),
    );
    expect(
      screen.queryByRole("button", { name: "打开批次 batch-1" }),
    ).not.toBeInTheDocument();
    expect(window.localStorage.getItem("generation.batchId:user-a")).toBeNull();
    expect(api.deleteGenerationBatch).toHaveBeenCalledWith("batch-1");
    expect(api.regenerateGenerationBatch).not.toHaveBeenCalled();
    expect(api.retryGenerationTask).not.toHaveBeenCalled();
    expect(api.reconcileUncertainTask).not.toHaveBeenCalled();
  });

  it("keeps result metadata readable for auditors without preview, download, or reconcile actions", async () => {
    vi.mocked(api.getGenerationBatch).mockResolvedValue(
      batch({
        tasks: [
          task({
            status: "SUBMISSION_UNCERTAIN",
            stage: "SUBMISSION_UNCERTAIN",
            available_actions: ["RECONCILE"],
          }),
        ],
      }),
    );

    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="auditor"
      />,
    );

    expect(
      await screen.findByText("审计只读，不可预览或下载结果"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /预览/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /下载 MP4/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /对账/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /安全重试|重试归档|确认未计费/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /付费重新生成|整批付费再次生成/ }),
    ).not.toBeInTheDocument();
    // 审计身份同样看不到批次卡的重命名/删除操作。
    expect(
      screen.queryByRole("button", { name: "重命名" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "删除批次 夏日咖啡馆口播复刻" }),
    ).not.toBeInTheDocument();
    expect(api.createGenerationResultPreviewUrl).not.toHaveBeenCalled();
  });

  async function openBatchQuote() {
    await switchToOpsView();
    fireEvent.change(screen.getByLabelText("整批重生成原因"), {
      target: { value: "再次生成" },
    });
    fireEvent.click(
      screen.getByRole("checkbox", { name: "确认新建 2 个付费任务" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "整批付费再次生成" }));
  }

  it.each(["unmount", "account"])(
    "等待持久化锁期间 %s 后不提交旧账号付费请求",
    async (change) => {
      let release: (() => void) | undefined;
      Object.defineProperty(navigator, "locks", {
        configurable: true,
        value: {
          request: (_name: string, callback: () => unknown) =>
            new Promise<void>((resolve) => {
              release = () => {
                callback();
                resolve();
              };
            }),
        },
      });
      const view = render(
        <TaskRecordsPanel
          currentUserId="quote-user"
          handoffBatch={null}
          onHandoffConsumed={vi.fn()}
          userRole="employee"
        />,
      );
      await openBatchQuote();
      fireEvent.click(
        await screen.findByRole("button", { name: "确认报价并生成" }),
      );
      const dialog = screen.getByRole("dialog", { name: "确认重新生成报价" });
      const cancel = new Event("cancel", { bubbles: true, cancelable: true });
      fireEvent(dialog, cancel);
      expect(cancel.defaultPrevented).toBe(true);
      expect(screen.getByRole("button", { name: "取消" })).toBeDisabled();
      if (change === "unmount") view.unmount();
      else
        view.rerender(
          <TaskRecordsPanel
            currentUserId="different-user"
            handoffBatch={null}
            onHandoffConsumed={vi.fn()}
            userRole="employee"
          />,
        );
      await act(async () => {
        release?.();
      });
      expect(api.regenerateGenerationBatch).not.toHaveBeenCalled();
    },
  );

  it("无法持久保存请求时阻止收费并明确提示", async () => {
    render(
      <TaskRecordsPanel
        currentUserId="quote-user"
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );
    await openBatchQuote();
    const confirm = await screen.findByRole("button", {
      name: "确认报价并生成",
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("quota");
    });
    fireEvent.click(confirm);
    expect(
      await screen.findByText(/无法安全保存或读取原生成请求/),
    ).toBeInTheDocument();
    expect(api.regenerateGenerationBatch).not.toHaveBeenCalled();
  });

  it("连续确认只发送一次收费请求", async () => {
    vi.mocked(api.regenerateGenerationBatch).mockImplementation(
      () => new Promise(() => {}),
    );
    render(
      <TaskRecordsPanel
        currentUserId="quote-user"
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );
    await openBatchQuote();
    const confirm = await screen.findByRole("button", {
      name: "确认报价并生成",
    });
    fireEvent.click(confirm);
    fireEvent.click(confirm);
    await waitFor(() =>
      expect(api.regenerateGenerationBatch).toHaveBeenCalledTimes(1),
    );
  });

  it("取消报价不会新增付费任务", async () => {
    render(
      <TaskRecordsPanel
        currentUserId="quote-user"
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );
    await openBatchQuote();
    expect(await screen.findByText(/最多预留 24 积分/)).toBeInTheDocument();
    // 报价文案与「取消」按钮不在同一次渲染里出现：高负载下同步 getByRole 会偶发
    // 找不到按钮（门禁曾因此红过一次），这里等它出现再点。
    fireEvent.click(await screen.findByRole("button", { name: "取消" }));
    expect(api.regenerateGenerationBatch).not.toHaveBeenCalled();
  });

  it("失效报价不能提交新的付费请求", async () => {
    vi.mocked(api.getRegenerationQuote).mockResolvedValue({
      quote_token: "expired",
      quote_expires_at: 1,
      max_credits: 24,
      estimated_credits: 24,
      resolution: "768P",
      duration_seconds: 6,
      quantity: 2,
      unit_price_fen_per_second: 1,
      estimated_seconds: 12,
      estimated_price_fen: 12,
    });
    render(
      <TaskRecordsPanel
        currentUserId="quote-user"
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );
    await openBatchQuote();
    expect(
      await screen.findByText("报价已失效，请重新获取并确认。"),
    ).toBeInTheDocument();
    expect(api.regenerateGenerationBatch).not.toHaveBeenCalled();
  });

  it("切账号后迟到报价不能打开确认或收费", async () => {
    let resolveQuote!: (value: api.GenerationPriceQuote) => void;
    vi.mocked(api.getRegenerationQuote).mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveQuote = resolve;
        }),
    );
    const view = render(
      <TaskRecordsPanel
        currentUserId="alice"
        handoffBatch={batch()}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );
    await openBatchQuote();
    view.rerender(
      <TaskRecordsPanel
        currentUserId="bob"
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );
    await act(async () =>
      resolveQuote({
        quote_token: "q-alice",
        quote_expires_at: Math.floor(Date.now() / 1000) + 300,
        max_credits: 24,
        estimated_credits: 24,
        resolution: "768P",
        duration_seconds: 6,
        quantity: 2,
        unit_price_fen_per_second: 1,
        estimated_seconds: 12,
        estimated_price_fen: 12,
      }),
    );
    expect(
      screen.queryByRole("dialog", { name: "确认重新生成报价" }),
    ).not.toBeInTheDocument();
    expect(api.regenerateGenerationBatch).not.toHaveBeenCalled();
  });

  it("requires an explicit reason and payment confirmation before regenerating a frozen batch", async () => {
    vi.mocked(api.getGenerationBatch).mockImplementation(async (batchId) =>
      batchId === "batch-regenerated"
        ? batch({
            id: "batch-regenerated",
            source_batch_id: "batch-1",
            generation_reason: "再生成一批备选",
          })
        : batch(),
    );
    vi.mocked(api.regenerateGenerationBatch).mockResolvedValue(
      batch({
        id: "batch-regenerated",
        source_batch_id: "batch-1",
        generation_reason: "再生成一批备选",
      }),
    );

    render(
      <TaskRecordsPanel
        currentUserId="quote-user"
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );
    await switchToOpsView();

    const regenerate = await screen.findByRole("button", {
      name: "整批付费再次生成",
    });
    expect(regenerate).toBeDisabled();
    fireEvent.change(screen.getByLabelText("整批重生成原因"), {
      target: { value: "再生成一批备选" },
    });
    fireEvent.click(
      screen.getByRole("checkbox", { name: "确认新建 2 个付费任务" }),
    );
    fireEvent.click(regenerate);
    expect(api.regenerateGenerationBatch).not.toHaveBeenCalled();
    fireEvent.click(
      await screen.findByRole("button", { name: "确认报价并生成" }),
    );

    await waitFor(() =>
      expect(api.regenerateGenerationBatch).toHaveBeenCalledWith("batch-1", {
        idempotency_key: expect.any(String),
        estimated_cost_snapshot: 2.5,
        generation_reason: "再生成一批备选",
        quote_token: "q-first",
        max_credits: 24,
      }),
    );
    expect(await screen.findByText("来源批次 batch-1")).toBeInTheDocument();
  });

  it("刷新后仍用原付费请求核对未知响应，修改原因不生成新 key", async () => {
    vi.mocked(api.getGenerationBatch).mockResolvedValue(
      batch({
        quantity: 1,
        progress: {
          total_count: 1,
          terminal_count: 1,
          progress_percent: 100,
          counts: {
            pending: 0,
            submitting: 0,
            queued: 0,
            running: 0,
            archiving: 0,
            succeeded: 1,
            failed: 0,
            cancelled: 0,
            needs_attention: 1,
          },
        },
        tasks: [
          task({
            id: "task-paid-regenerate",
            quality_status: "AUDIO_QUALITY_FAILED",
            quality_issue_codes: ["AUDIO_QUALITY_FAILED"],
            available_actions: ["REGENERATE"],
          }),
        ],
      }),
    );
    vi.mocked(api.regenerateGenerationTask)
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValueOnce(
        batch({
          id: "batch-task-regenerated",
          quantity: 1,
          source_batch_id: "batch-1",
          source_task_id: "task-paid-regenerate",
        }),
      );

    const view = render(
      <TaskRecordsPanel
        currentUserId="quote-user"
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );
    await switchToOpsView();

    const regenerate = await screen.findByRole("button", {
      name: "付费重新生成 task-paid-regenerate",
    });
    fireEvent.change(
      screen.getByLabelText("重新生成原因 task-paid-regenerate"),
      { target: { value: "音频质检失败后重新生成" } },
    );
    fireEvent.click(
      screen.getByRole("checkbox", {
        name: "确认为任务 task-paid-regenerate 新增一次付费生成",
      }),
    );
    fireEvent.click(regenerate);
    fireEvent.click(
      await screen.findByRole("button", { name: "确认报价并生成" }),
    );
    expect(
      await screen.findByText(
        "付费重新生成结果未确认，已保留原报价与请求，请重试核对，勿另建任务。",
      ),
    ).toBeInTheDocument();
    view.unmount();
    render(
      <TaskRecordsPanel
        currentUserId="quote-user"
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );
    await switchToOpsView();
    const restoredButton = await screen.findByRole("button", {
      name: "付费重新生成 task-paid-regenerate",
    });
    fireEvent.change(
      screen.getByLabelText("重新生成原因 task-paid-regenerate"),
      {
        target: { value: "刷新换原因仍只能核对原请求" },
      },
    );
    fireEvent.click(
      screen.getByRole("checkbox", {
        name: "确认为任务 task-paid-regenerate 新增一次付费生成",
      }),
    );
    fireEvent.click(restoredButton);
    fireEvent.click(
      await screen.findByRole("button", { name: "重试核对原请求" }),
    );

    await waitFor(() =>
      expect(api.regenerateGenerationTask).toHaveBeenCalledTimes(2),
    );
    const firstRequest = vi.mocked(api.regenerateGenerationTask).mock
      .calls[0][1];
    const replayRequest = vi.mocked(api.regenerateGenerationTask).mock
      .calls[1][1];
    expect(replayRequest).toEqual(firstRequest);
    expect(api.getRegenerationQuote).toHaveBeenCalledTimes(1);
    expect(firstRequest).toEqual({
      idempotency_key: expect.any(String),
      estimated_cost_snapshot: 1.25,
      generation_reason: "音频质检失败后重新生成",
      quote_token: "q-first",
      max_credits: 24,
    });
  });

  it("keeps superseded quality failures visible as history without active attention", async () => {
    vi.mocked(api.getGenerationBatch).mockResolvedValue(
      batch({
        status: "COMPLETED_WITH_FAILURES",
        quantity: 1,
        progress: {
          total_count: 1,
          terminal_count: 1,
          progress_percent: 100,
          counts: {
            pending: 0,
            submitting: 0,
            queued: 0,
            running: 0,
            archiving: 0,
            succeeded: 1,
            failed: 0,
            cancelled: 0,
            needs_attention: 0,
          },
          historical_counts: {
            archive_failed: 0,
            audio_quality_failed: 1,
            failed: 0,
            superseded: 1,
          },
        },
        tasks: [
          task({
            id: "historical-audio-failure",
            quality_status: "AUDIO_QUALITY_FAILED",
            quality_issue_codes: ["AUDIO_QUALITY_FAILED"],
            superseded_by_task_id: "task-replacement",
            superseded_at: "2026-08-16 11:00:00",
            available_actions: [],
          }),
        ],
      }),
    );

    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );
    await switchToOpsView();

    expect(
      screen.queryByText(/历史事实：失败 0 · 归档失败 0 · 音频质检失败 1/),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText(/已由任务 task-replacement 替代/),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: "付费重新生成 historical-audio-failure",
      }),
    ).not.toBeInTheDocument();
  });

  it("does not describe pending quality checks as passed", async () => {
    vi.mocked(api.getGenerationBatch).mockResolvedValue(
      batch({
        tasks: [
          task({
            id: "task-pending-quality",
            quality_status: "PENDING",
            result_asset_id: null,
            stage: "RUNNING",
            status: "RUNNING",
          }),
        ],
      }),
    );

    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );
    await switchToOpsView();

    expect(screen.queryByText(/质检|检查结果尚未返回/)).not.toBeInTheDocument();
    expect(
      screen.queryByText("音频正常，结果可进入人工确认。"),
    ).not.toBeInTheDocument();
  });

  it("does not write a completed reconcile response into a newly selected batch", async () => {
    let finishReconcile:
      | ((value: api.GenerationReconcileOperation) => void)
      | undefined;
    vi.mocked(api.reconcileUncertainTask).mockReturnValue(
      new Promise((resolve) => {
        finishReconcile = resolve;
      }),
    );
    vi.mocked(api.listGenerationBatches).mockResolvedValue({
      items: [
        listItem({
          tasks: [
            task({
              id: "task-a",
              status: "SUBMISSION_UNCERTAIN",
              stage: "SUBMISSION_UNCERTAIN",
              available_actions: ["RECONCILE"],
            }),
          ],
        }),
        listItem({
          id: "batch-2",
          project_id: "project-2",
          project_name: "庭院改造复刻",
          tasks: [task({ id: "task-b" })],
        }),
      ],
      next_cursor: null,
    });
    vi.mocked(api.getGenerationBatch).mockImplementation(async (batchId) =>
      batchId === "batch-2"
        ? batch({ id: "batch-2", tasks: [task({ id: "task-b" })] })
        : batch({
            tasks: [
              task({
                id: "task-a",
                status: "SUBMISSION_UNCERTAIN",
                stage: "SUBMISSION_UNCERTAIN",
                available_actions: ["RECONCILE"],
              }),
            ],
          }),
    );

    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );
    await switchToOpsView();

    fireEvent.click(await screen.findByRole("button", { name: "对账 task-a" }));
    fireEvent.click(screen.getByRole("button", { name: "打开批次 batch-2" }));
    expect(await screen.findByText("task-b")).toBeInTheDocument();

    await act(async () => {
      finishReconcile?.(
        reconcileOperation({
          id: "reconcile-task-a",
          task_id: "task-a",
        }),
      );
      await Promise.resolve();
    });

    expect(api.reconcileUncertainTask).toHaveBeenCalledWith(
      "task-a",
      expect.objectContaining({ idempotency_key: expect.any(String) }),
    );
    expect(screen.getByText("task-b")).toBeInTheDocument();
    expect(screen.queryByText("task-a")).not.toBeInTheDocument();
  });

  it("releases the reconcile action after durable enqueue while the worker continues", async () => {
    const uncertainBatch = batch({
      tasks: [
        task({
          id: "task-background-reconcile",
          status: "SUBMISSION_UNCERTAIN",
          stage: "SUBMISSION_UNCERTAIN",
          available_actions: ["RECONCILE"],
        }),
      ],
    });
    vi.mocked(api.listGenerationBatches).mockResolvedValue({
      items: [listItem({ tasks: uncertainBatch.tasks })],
      next_cursor: null,
    });
    vi.mocked(api.getGenerationBatch).mockResolvedValue(uncertainBatch);
    vi.mocked(api.reconcileUncertainTask).mockResolvedValue(
      reconcileOperation({
        id: "background-reconcile-operation",
        task_id: "task-background-reconcile",
      }),
    );
    vi.mocked(api.waitForGenerationReconcileOperation).mockReturnValue(
      new Promise(() => undefined),
    );

    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );
    await switchToOpsView();
    fireEvent.click(
      await screen.findByRole("button", {
        name: "对账 task-background-reconcile",
      }),
    );

    await waitFor(() =>
      expect(api.waitForGenerationReconcileOperation).toHaveBeenCalledWith(
        "background-reconcile-operation",
      ),
    );
    expect(
      screen.getByRole("button", { name: "对账 task-background-reconcile" }),
    ).toBeEnabled();
    expect(
      screen.getByText("任务已进入后台对账，可离开本页继续其他操作。"),
    ).toBeInTheDocument();
  });

  it("重新进入任务页时恢复未完成的后台对账", async () => {
    const uncertainBatch = batch({
      tasks: [
        task({
          id: "task-reconcile-recovery",
          status: "SUBMISSION_UNCERTAIN",
          stage: "SUBMISSION_UNCERTAIN",
          available_actions: ["RECONCILE"],
        }),
      ],
    });
    vi.mocked(api.listGenerationBatches).mockResolvedValue({
      items: [listItem({ tasks: uncertainBatch.tasks })],
      next_cursor: null,
    });
    vi.mocked(api.getGenerationBatch).mockResolvedValue(uncertainBatch);
    vi.mocked(api.getLatestGenerationReconcileOperation).mockResolvedValue(
      reconcileOperation({
        id: "recovered-reconcile-operation",
        task_id: "task-reconcile-recovery",
        status: "RUNNING",
      }),
    );
    vi.mocked(api.waitForGenerationReconcileOperation).mockResolvedValue(
      reconcileOperation({
        id: "recovered-reconcile-operation",
        task_id: "task-reconcile-recovery",
        status: "SUCCEEDED",
      }),
    );

    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );

    await waitFor(() =>
      expect(api.getLatestGenerationReconcileOperation).toHaveBeenCalledWith(
        "task-reconcile-recovery",
      ),
    );
    await waitFor(() =>
      expect(api.waitForGenerationReconcileOperation).toHaveBeenCalledWith(
        "recovered-reconcile-operation",
      ),
    );
    await waitFor(() =>
      expect(api.getGenerationBatch).toHaveBeenCalledTimes(2),
    );
  });

  it("restarts polling after a safe retry requeues a terminal task", async () => {
    const failed = batch({
      status: "COMPLETED_WITH_FAILURES",
      quantity: 1,
      progress: {
        total_count: 1,
        terminal_count: 1,
        progress_percent: 100,
        counts: {
          pending: 0,
          submitting: 0,
          queued: 0,
          running: 0,
          archiving: 0,
          succeeded: 0,
          failed: 1,
          cancelled: 0,
          needs_attention: 0,
        },
      },
      tasks: [
        task({
          id: "task-retry-poll",
          status: "FAILED",
          stage: "FAILED",
          archive_status: "PENDING",
          quality_status: "PENDING",
          result_asset_id: null,
          available_actions: ["RETRY"],
        }),
      ],
    });
    const requeued = batch({
      status: "QUEUED",
      quantity: 1,
      progress: {
        total_count: 1,
        terminal_count: 0,
        progress_percent: 0,
        counts: {
          pending: 1,
          submitting: 0,
          queued: 0,
          running: 0,
          archiving: 0,
          succeeded: 0,
          failed: 0,
          cancelled: 0,
          needs_attention: 0,
        },
      },
      tasks: [
        task({
          id: "task-retry-poll",
          status: "PENDING",
          stage: "PENDING",
          archive_status: "PENDING",
          quality_status: "PENDING",
          result_asset_id: null,
        }),
      ],
    });
    const completed = batch({
      status: "SUCCEEDED",
      quantity: 1,
      progress: {
        total_count: 1,
        terminal_count: 1,
        progress_percent: 100,
        counts: {
          pending: 0,
          submitting: 0,
          queued: 0,
          running: 0,
          archiving: 0,
          succeeded: 1,
          failed: 0,
          cancelled: 0,
          needs_attention: 0,
        },
      },
      tasks: [task({ id: "task-retry-poll", stage: "COMPLETED" })],
    });
    vi.mocked(api.getGenerationBatch)
      .mockResolvedValueOnce(failed)
      .mockResolvedValueOnce(requeued)
      .mockResolvedValueOnce(completed);
    vi.mocked(api.retryGenerationTask).mockResolvedValue(requeued.tasks[0]);

    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );
    await switchToOpsView();

    const retry = await screen.findByRole("button", {
      name: "安全重试 task-retry-poll",
    });
    fireEvent.change(screen.getByLabelText("处理原因 task-retry-poll"), {
      target: { value: "本地签名服务已恢复" },
    });
    fireEvent.click(retry);

    await waitFor(() =>
      expect(api.getGenerationBatch).toHaveBeenCalledTimes(3),
    );
    expect(await screen.findByText("阶段：已完成")).toBeInTheDocument();
  });

  it("restarts polling after an admin confirms an uncertain task was not charged", async () => {
    const uncertain = batch({
      status: "NEEDS_ATTENTION",
      quantity: 1,
      progress: {
        total_count: 1,
        terminal_count: 0,
        progress_percent: 0,
        counts: {
          pending: 0,
          submitting: 0,
          queued: 0,
          running: 0,
          archiving: 0,
          succeeded: 0,
          failed: 0,
          cancelled: 0,
          needs_attention: 1,
        },
      },
      tasks: [
        task({
          id: "task-confirm-poll",
          status: "SUBMISSION_UNCERTAIN",
          stage: "SUBMISSION_UNCERTAIN",
          archive_status: "PENDING",
          quality_status: "PENDING",
          result_asset_id: null,
          available_actions: ["CONFIRM_NOT_CHARGED"],
        }),
      ],
    });
    const requeued = batch({
      status: "QUEUED",
      quantity: 1,
      progress: {
        total_count: 1,
        terminal_count: 0,
        progress_percent: 0,
        counts: {
          pending: 1,
          submitting: 0,
          queued: 0,
          running: 0,
          archiving: 0,
          succeeded: 0,
          failed: 0,
          cancelled: 0,
          needs_attention: 0,
        },
      },
      tasks: [
        task({
          id: "task-confirm-poll",
          status: "PENDING",
          stage: "PENDING",
          archive_status: "PENDING",
          quality_status: "PENDING",
          result_asset_id: null,
        }),
      ],
    });
    const completed = batch({
      status: "SUCCEEDED",
      quantity: 1,
      progress: {
        total_count: 1,
        terminal_count: 1,
        progress_percent: 100,
        counts: {
          pending: 0,
          submitting: 0,
          queued: 0,
          running: 0,
          archiving: 0,
          succeeded: 1,
          failed: 0,
          cancelled: 0,
          needs_attention: 0,
        },
      },
      tasks: [task({ id: "task-confirm-poll", stage: "COMPLETED" })],
    });
    vi.mocked(api.getGenerationBatch)
      .mockResolvedValueOnce(uncertain)
      .mockResolvedValueOnce(requeued)
      .mockResolvedValueOnce(completed);
    vi.mocked(api.confirmGenerationTaskNotCharged).mockResolvedValue(
      requeued.tasks[0],
    );

    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="admin"
      />,
    );
    await switchToOpsView();

    const confirm = await screen.findByRole("button", {
      name: "确认未计费 task-confirm-poll",
    });
    fireEvent.change(screen.getByLabelText("处理原因 task-confirm-poll"), {
      target: { value: "账单已确认未计费" },
    });
    fireEvent.click(confirm);

    await waitFor(() =>
      expect(api.getGenerationBatch).toHaveBeenCalledTimes(3),
    );
    expect(await screen.findByText("阶段：已完成")).toBeInTheDocument();
  });

  it("offers only server-approved retry, reconcile, and admin confirmation actions", async () => {
    vi.mocked(api.getGenerationBatch).mockResolvedValue(
      batch({
        quantity: 3,
        progress: {
          total_count: 3,
          terminal_count: 1,
          progress_percent: 33,
          counts: {
            pending: 0,
            submitting: 0,
            queued: 0,
            running: 0,
            archiving: 0,
            succeeded: 0,
            failed: 0,
            cancelled: 0,
            needs_attention: 3,
          },
        },
        tasks: [
          task({
            id: "task-archive",
            archive_status: "ARCHIVE_FAILED",
            stage: "ARCHIVE_FAILED",
            result_asset_id: null,
            available_actions: ["RETRY"],
          }),
          task({
            id: "task-reconcile",
            status: "SUBMISSION_UNCERTAIN",
            stage: "SUBMISSION_UNCERTAIN",
            result_asset_id: null,
            available_actions: ["RECONCILE"],
          }),
          task({
            id: "task-confirm",
            status: "SUBMISSION_UNCERTAIN",
            stage: "SUBMISSION_UNCERTAIN",
            result_asset_id: null,
            available_actions: ["CONFIRM_NOT_CHARGED"],
          }),
        ],
      }),
    );

    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="admin"
      />,
    );
    await switchToOpsView();

    const retryButton = await screen.findByRole("button", {
      name: "重试归档 task-archive",
    });
    expect(retryButton).toBeDisabled();
    fireEvent.change(screen.getByLabelText("处理原因 task-archive"), {
      target: { value: "对象存储已恢复" },
    });
    fireEvent.click(retryButton);
    await waitFor(() =>
      expect(api.retryGenerationTask).toHaveBeenCalledWith(
        "task-archive",
        expect.objectContaining({
          idempotency_key: expect.any(String),
          retry_reason: "对象存储已恢复",
        }),
      ),
    );

    fireEvent.click(
      screen.getByRole("button", { name: "对账 task-reconcile" }),
    );
    await waitFor(() =>
      expect(api.reconcileUncertainTask).toHaveBeenCalledWith(
        "task-reconcile",
        expect.objectContaining({ idempotency_key: expect.any(String) }),
      ),
    );

    const confirmButton = screen.getByRole("button", {
      name: "确认未计费 task-confirm",
    });
    expect(confirmButton).toBeDisabled();
    fireEvent.change(screen.getByLabelText("处理原因 task-confirm"), {
      target: { value: "供应商账单已核对" },
    });
    fireEvent.click(confirmButton);
    await waitFor(() =>
      expect(api.confirmGenerationTaskNotCharged).toHaveBeenCalledWith(
        "task-confirm",
        expect.objectContaining({
          idempotency_key: expect.any(String),
          reason: "供应商账单已核对",
        }),
      ),
    );
  });

  it("renders the ops detail with an overview bar, fact table, and collapsed controls", async () => {
    vi.mocked(api.getGenerationBatch).mockResolvedValue(
      batch({
        status: "SUCCEEDED",
        quantity: 1,
        progress: {
          total_count: 1,
          terminal_count: 1,
          progress_percent: 100,
          counts: {
            pending: 0,
            submitting: 0,
            queued: 0,
            running: 0,
            archiving: 0,
            succeeded: 1,
            failed: 0,
            cancelled: 0,
            needs_attention: 0,
          },
        },
        tasks: [
          task({
            id: "task-ops-layout",
            prompt_snapshot: {
              status: "LOCKED",
              resolution: "1080x1920",
              output_duration_seconds: 15,
            },
            available_actions: ["RECONCILE", "REGENERATE"],
          }),
        ],
      }),
    );

    render(
      <TaskRecordsPanel
        handoffBatch={null}
        onHandoffConsumed={vi.fn()}
        userRole="employee"
      />,
    );
    await switchToOpsView();

    // 概览条：状态徽章、进度百分比与完成计数同层呈现。
    expect(await screen.findByText("100%")).toBeInTheDocument();
    expect(screen.getByText("任务已结束 1 / 1")).toBeInTheDocument();
    expect(screen.getByText("成功 1")).toBeInTheDocument();

    // 左栏事实表：快照解析出的分辨率与成片时长与模型、费用并列。
    expect(screen.getByText("生成能力")).toBeInTheDocument();
    expect(screen.getByText("1080x1920")).toBeInTheDocument();
    expect(screen.getByText("成片时长")).toBeInTheDocument();
    expect(screen.getByText("15 秒")).toBeInTheDocument();
    expect(screen.getByText("提交时间")).toBeInTheDocument();
    expect(screen.getByText("2026/8/16 18:00:00")).toBeInTheDocument();

    // 右栏操作区默认收起，展开后呈现对账与付费重生成入口。
    const resolutionControls = screen
      .getByText("处理此任务", { selector: "summary" })
      .closest("details");
    expect(resolutionControls).not.toHaveAttribute("open");
    const paidRegeneration = screen
      .getByText("付费重新生成", { selector: "summary" })
      .closest("details");
    expect(paidRegeneration).not.toHaveAttribute("open");

    fireEvent.click(screen.getByText("处理此任务", { selector: "summary" }));
    expect(
      screen.getByRole("button", { name: "对账 task-ops-layout" }),
    ).toBeInTheDocument();
  });
});
