import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AdminReplicaPipelines } from "../api.admin";
import { ReplicaPipelinesPage } from "./ReplicaPipelinesPage";

const listPipelines = vi.fn();

vi.mock("../api.admin", () => ({
  listAdminReplicaPipelines: (options: unknown) => listPipelines(options),
}));

function pipelinePage(
  overrides: Partial<AdminReplicaPipelines> = {},
): AdminReplicaPipelines {
  return {
    items: [
      {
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
      },
    ],
    total: 1,
    limit: 50,
    offset: 0,
    statusCounts: { FAILED: 1 },
    ...overrides,
  };
}

describe("ReplicaPipelinesPage", () => {
  beforeEach(() => listPipelines.mockReset());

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
