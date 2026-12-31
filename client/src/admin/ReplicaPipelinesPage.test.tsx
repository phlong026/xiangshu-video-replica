import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type {
  AdminReplicaPipelineItem,
  AdminReplicaPipelines,
} from "../api.admin";
import { ReplicaPipelinesPage } from "./ReplicaPipelinesPage";

const listPipelines = vi.fn();

vi.mock("../api.admin", () => ({
  listAdminReplicaPipelines: (options: unknown) => listPipelines(options),
}));

const baseItem: AdminReplicaPipelineItem = {
  id: "rplc-1",
  title: "失败的一键复刻",
  status: "FAILED",
  stage: "first_frame:failed",
  ownerUserId: "u-1",
  ownerUsername: "alice",
  ownerDisplayName: "客户甲",
  projectId: "p-1",
  platform: "wechat_channels",
  videoId: "v-1",
  failureCode: "FIRST_FRAME_OPENING_UNVERIFIED",
  failureMessage: "请标明人物。",
  retryable: false,
  stageRetryNo: 0,
  attempt: 3,
  suspended: false,
  createdAt: "2026-12-01T00:00:00+00:00",
  updatedAt: "2026-12-01T01:00:00+00:00",
  finishedAt: "2026-12-01T01:00:00+00:00",
};

function pipelinePage(
  overrides: Partial<AdminReplicaPipelines> = {},
): AdminReplicaPipelines {
  return {
    items: [baseItem],
    total: 1,
    limit: 50,
    offset: 0,
    statusCounts: { FAILED: 1 },
    ...overrides,
  };
}

describe("ReplicaPipelinesPage", () => {
  beforeEach(() => listPipelines.mockReset());

  it("首帧列显示预算消耗与等选图时长，轮到客户操作的状态标黄", async () => {
    // 2026-12-30：一条复刻连做 5 张首帧后等客户选图三个多小时，列表上只看得到「准备首帧」。
    const since = new Date(Date.now() - 3 * 3_600_000).toISOString();
    const framing = {
      ...baseItem,
      status: "FIRST_FRAMING",
      stage: "first_frame",
      failureCode: null,
      failureMessage: null,
    };
    listPipelines.mockResolvedValueOnce(
      pipelinePage({
        total: 2,
        statusCounts: { FIRST_FRAMING: 2 },
        items: [
          {
            ...framing,
            id: "rplc-waiting",
            title: "等客户选首帧的复刻",
            needsAction: "first_frame_choice",
            firstFrame: {
              paidCandidateTasks: 3,
              freeCandidateTasks: 2,
              structuralRejections: 2,
              autoRetryStopped: "STRUCTURAL_QUALITY_FAILURE",
              awaitingChoiceSince: since,
            },
          },
          {
            ...framing,
            id: "rplc-running",
            title: "还在出图的复刻",
            needsAction: null,
            firstFrame: {
              paidCandidateTasks: 1,
              freeCandidateTasks: 0,
              structuralRejections: 0,
              autoRetryStopped: null,
              awaitingChoiceSince: null,
            },
          },
        ],
      }),
    );
    render(<ReplicaPipelinesPage />);

    expect(await screen.findByText("等客户选首帧的复刻")).toBeInTheDocument();
    expect(screen.getByText("待客户选首帧")).toBeInTheDocument();
    expect(
      screen.getByText("付费 3 · 平台 2 · 连续结构性否决 2 张 · 已停自动重试"),
    ).toBeInTheDocument();
    // 三小时前起算；测试环境的时钟是冻结的，整除与否取决于执行耗时。
    expect(
      screen.getByText(/^等客户选图 [23] 小时 \d+ 分$/),
    ).toBeInTheDocument();
    const waitingRow = screen.getByText("等客户选首帧的复刻").closest("tr");
    expect(waitingRow?.querySelector(".status-badge--warn")).not.toBeNull();
    // 还没轮到客户：只报已用的张数，不说在等谁。
    expect(screen.getByText("付费 1 · 平台 0")).toBeInTheDocument();
    expect(
      within(screen.getByRole("table")).getAllByText(/^等客户选图/),
    ).toHaveLength(1);
  });

  it("展示复刻任务与失败原因，并按状态与关键词重新查询", async () => {
    listPipelines.mockResolvedValueOnce(pipelinePage());
    render(<ReplicaPipelinesPage />);

    expect(await screen.findByText("失败的一键复刻")).toBeInTheDocument();
    expect(screen.getByText("客户甲")).toBeInTheDocument();
    expect(
      screen.getByText("FIRST_FRAME_OPENING_UNVERIFIED"),
    ).toBeInTheDocument();
    expect(screen.getByText("请标明人物。")).toBeInTheDocument();
    expect(screen.getByText("共 1 条")).toBeInTheDocument();

    listPipelines.mockResolvedValueOnce(pipelinePage({ items: [], total: 0 }));
    fireEvent.change(screen.getByLabelText(/状态/), {
      target: { value: "FAILED" },
    });
    await waitFor(() =>
      expect(listPipelines).toHaveBeenLastCalledWith(
        expect.objectContaining({ status: "FAILED", offset: 0 }),
      ),
    );

    listPipelines.mockResolvedValueOnce(pipelinePage());
    fireEvent.change(screen.getByLabelText(/关键词/), {
      target: { value: " alice " },
    });
    fireEvent.click(screen.getByRole("button", { name: "搜索" }));
    await waitFor(() =>
      expect(listPipelines).toHaveBeenLastCalledWith(
        expect.objectContaining({ q: "alice", offset: 0 }),
      ),
    );
  });

  it("分页翻页保持筛选条件", async () => {
    listPipelines.mockResolvedValueOnce(pipelinePage({ total: 60 }));
    render(<ReplicaPipelinesPage />);

    const next = await screen.findByRole("button", { name: "下一页" });
    expect(screen.getByRole("button", { name: "上一页" })).toBeDisabled();

    listPipelines.mockResolvedValueOnce(
      pipelinePage({ total: 60, offset: 50, items: [] }),
    );
    fireEvent.click(next);
    await waitFor(() =>
      expect(listPipelines).toHaveBeenLastCalledWith(
        expect.objectContaining({ offset: 50 }),
      ),
    );
    expect(
      await screen.findByText("没有符合条件的复刻任务。"),
    ).toBeInTheDocument();
  });
});
