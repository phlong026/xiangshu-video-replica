import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  attachCustomerTaskReferences,
  clearCustomerTaskReferenceCache,
} from "./customerTaskReferences";

describe("客户失败任务编号", () => {
  beforeEach(() => {
    clearCustomerTaskReferenceCache();
  });

  it.each([
    ["/api/generation-batches/batch", "VIDEO", "error_message_redacted"],
    ["/api/first-frame-tasks/frame", "FIRST_FRAME_IMAGE", "error_message"],
    [
      "/api/simple-characters/task-status/person",
      "CHARACTER_SHEET_IMAGE",
      "error_message",
    ],
    ["/api/oral/tasks/oral", "ORAL_VIDEO", "error_message"],
  ])("%s 只显示服务端唯一8位编号", async (path, family, field) => {
    const read = vi.fn().mockResolvedValue({ short_ref: "12AB34CD" });
    const result = (await attachCustomerTaskReferences(
      path,
      { id: "synthetic-task-id", status: "FAILED", [field]: "合成失败提示" },
      read,
      (_message, fallback) => fallback,
    )) as Record<string, unknown>;
    expect(read).toHaveBeenCalledWith(family, "synthetic-task-id");
    expect(result[field]).toBe(
      "本次任务未完成，请核对任务状态后重试。 错误编号：12AB34CD",
    );
    expect(result[field]).not.toContain("synthetic-task-id");
  });
  it("列表仅处理失败任务，同会话复用缓存，清理后重新查询", async () => {
    const read = vi.fn().mockResolvedValue({ short_ref: "12AB34CD" });
    const payload = {
      items: [
        {
          tasks: [
            {
              id: "failed",
              status: "FAILED",
              error_message_redacted: "合成失败",
            },
            { id: "success", status: "SUCCEEDED" },
            {
              id: "failed",
              status: "FAILED",
              error_message_redacted: "合成失败",
            },
          ],
        },
      ],
    };
    const result = await attachCustomerTaskReferences(
      "/api/generation-batches",
      payload,
      read,
      String,
    );
    expect(read).toHaveBeenCalledTimes(1);
    expect(JSON.stringify(result)).toContain("错误编号：12AB34CD");
    await attachCustomerTaskReferences(
      "/api/generation-batches",
      payload,
      read,
      String,
    );
    expect(read).toHaveBeenCalledTimes(1);
    clearCustomerTaskReferenceCache();
    await attachCustomerTaskReferences(
      "/api/generation-batches",
      payload,
      read,
      String,
    );
    expect(read).toHaveBeenCalledTimes(2);
    expect(JSON.stringify(payload)).not.toContain("错误编号");
  });
  it("无效编号或读取失败时保留完整定位号，不能编造短号", async () => {
    const result = await attachCustomerTaskReferences(
      "/api/oral/tasks/task",
      { id: "full-task-reference", status: "UNKNOWN" },
      vi.fn().mockResolvedValue({ short_ref: "not-unique" }),
      String,
    );
    expect(JSON.stringify(result)).toContain("任务编号：full-task-reference");
    expect(JSON.stringify(result)).not.toContain("错误编号");
  });
  it("编排任务的失败说明挂在 failure.message 上，编号追加在同一字段", async () => {
    const read = vi.fn().mockResolvedValue({ short_ref: "9F8D1022" });
    const result = (await attachCustomerTaskReferences(
      "/api/viral/replica-pipelines/rplc-1",
      {
        id: "rplc-1",
        status: "FAILED",
        failure: { code: "STORYBOARD_REVIEW_REQUIRED", message: "分镜待确认" },
      },
      read,
      (message, fallback) =>
        typeof message === "string" && message ? message : fallback,
    )) as { failure: { message: string }; error_message?: string };
    expect(read).toHaveBeenCalledWith("REPLICA_PIPELINE", "rplc-1");
    expect(result.failure.message).toBe("分镜待确认 错误编号：9F8D1022");
    expect(result.error_message).toBeUndefined();
  });
  it("编排任务成功后不请求编号", async () => {
    const read = vi.fn();
    const result = await attachCustomerTaskReferences(
      "/api/viral/replica-pipelines/rplc-2",
      { id: "rplc-2", status: "DELIVERED" },
      read,
      String,
    );
    expect(read).not.toHaveBeenCalled();
    expect(result).toEqual({ id: "rplc-2", status: "DELIVERED" });
  });
  it("编排任务携带有效内联 shortRef 时不再请求编号接口", async () => {
    const read = vi.fn();
    const result = (await attachCustomerTaskReferences(
      "/api/viral/replica-pipelines",
      {
        items: [
          {
            id: "rplc-inline",
            status: "FAILED",
            shortRef: "CAFE1234",
            failure: { code: "FIRST_FRAME_FAILED", message: "首帧生成失败" },
          },
        ],
      },
      read,
      (message, fallback) =>
        typeof message === "string" && message ? message : fallback,
    )) as { items: { failure: { message: string } }[] };
    expect(read).not.toHaveBeenCalled();
    expect(result.items[0].failure.message).toBe(
      "首帧生成失败 错误编号：CAFE1234",
    );
  });
});

it("批次复用已授权的错误编号，旧服务和无效编号逐项回退", async () => {
  const read = vi.fn().mockResolvedValue({ short_ref: "AAAA1111" });
  const tasks = [
    { id: "inline", status: "FAILED", short_ref: "0123ABCD" },
    {
      id: "archive",
      status: "SUCCEEDED",
      archive_status: "ARCHIVE_FAILED",
      short_ref: "FEED1234",
    },
    { id: "invalid", status: "UNKNOWN", short_ref: "not-an-id" },
    { id: "old", status: "SUBMISSION_UNCERTAIN" },
    { id: "success", status: "SUCCEEDED" },
  ];
  const result = (await attachCustomerTaskReferences(
    "/api/generation-batches",
    { items: [{ tasks }] },
    read,
    () => "提示",
  )) as { items: { tasks: { error_message?: string }[] }[] };
  expect(result.items[0].tasks.map((t) => t.error_message)).toEqual([
    "提示 错误编号：0123ABCD",
    "提示 错误编号：FEED1234",
    "提示 错误编号：AAAA1111",
    "提示 错误编号：AAAA1111",
    undefined,
  ]);
  expect(read.mock.calls).toEqual([
    ["VIDEO", "invalid"],
    ["VIDEO", "old"],
  ]);
});
