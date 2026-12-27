import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { useState } from "react";
import { beforeEach, expect, it, vi } from "vitest";
import { measureStudio } from "../test/measureStudio";
import { createDraft, patchStudioDraft } from "./state";
import type { StudioDraft } from "./types";

const mocks = vi.hoisted(() => ({
  rewrite: vi.fn(),
  wait: vi.fn(),
  optimize: vi.fn(),
  latest: vi.fn(),
  task: vi.fn(),
  useStudio: vi.fn(),
}));
vi.mock("./context", () => ({ useStudio: mocks.useStudio }));
vi.mock("../api", async (original) => ({
  ...(await original<Record<string, unknown>>()),
  rewriteProjectScript: mocks.rewrite,
  waitForScriptRewriteTask: mocks.wait,
  getLatestScriptRewriteTask: mocks.latest,
  getScriptRewriteTask: mocks.task,
  createPromptOptimization: mocks.optimize,
  capturePromptSession: () => () => true,
}));

import { ReplicaNarration } from "./ReplicaPreparation";

function Harness({
  initial,
  accountId = "u1",
  referenceAssetId = "a1",
}: {
  initial?: Partial<StudioDraft>;
  accountId?: string;
  /** 项目当前的复刻参考视频；null 表示这是提取文案项目（只有音轨来源）。 */
  referenceAssetId?: string | null;
} = {}) {
  const [draft, setDraft] = useState({
    ...createDraft(),
    projectId: "p1",
    sourceAssetId: "a1",
    replicaSourcePrompt: "原始动作与旧台词",
    script: { ...createDraft().script, text: "当前口播" },
    ...initial,
  });
  mocks.useStudio.mockReturnValue({
    state: { draft },
    user: { id: accountId, role: "customer" },
    review: false,
    patchDraft: (patch: Partial<StudioDraft>) =>
      setDraft((old) => patchStudioDraft(old, patch) as typeof draft),
  });
  return (
    <>
      <ReplicaNarration referenceAssetId={referenceAssetId ?? undefined} />
      <button
        type="button"
        onClick={() =>
          setDraft(
            (old) => patchStudioDraft(old, { projectId: "p2" }) as typeof draft,
          )
        }
      >
        换项目
      </button>
    </>
  );
}
beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  sessionStorage.clear();
  mocks.latest.mockResolvedValue(null);
  mocks.task.mockResolvedValue(null);
  mocks.rewrite.mockResolvedValue({ id: "rw1", status: "RUNNING" });
  mocks.wait.mockResolvedValue({
    id: "rw1",
    status: "SUCCEEDED",
    result: { rewritten_text: "AI 新口播" },
  });
});
it("在口播文案区域确认，编辑后须重新确认", () => {
  render(<Harness />);
  const panel = screen
    .getByLabelText("口播文案")
    .closest(".creation-replica-narration");
  const confirm = screen.getByRole("button", { name: /^确认$/ });
  expect(panel).toContainElement(confirm);
  fireEvent.click(confirm);
  expect(screen.getByRole("button", { name: "已确认" })).toBeDisabled();
  fireEvent.change(screen.getByLabelText("口播文案"), {
    target: { value: "编辑后新文案" },
  });
  expect(screen.getByRole("button", { name: /^确认$/ })).toBeEnabled();
});
it("文案为空时确认按钮提示「确认无口播」", () => {
  render(
    <Harness initial={{ script: { ...createDraft().script, text: "" } }} />,
  );
  const confirm = screen.getByRole("button", { name: "确认无口播" });
  expect(confirm).toBeEnabled();
  fireEvent.click(confirm);
  expect(screen.getByRole("button", { name: "已确认" })).toBeDisabled();
  // 填入文案后回到常规口径：这是带内容的口播确认。
  fireEvent.change(screen.getByLabelText("口播文案"), {
    target: { value: "重新口播" },
  });
  expect(screen.getByRole("button", { name: /^确认$/ })).toBeEnabled();
});
it("改写基准：复刻提交沿用原文空格，等待一次并清理本页记录", async () => {
  const otherPage = "studio:pending-copy:u1";
  sessionStorage.setItem(otherPage, "其他页面的恢复记录");
  mocks.rewrite.mockResolvedValue({ id: "rw1", status: "SUCCEEDED" });
  mocks.wait.mockResolvedValue({
    id: "rw1",
    status: "SUCCEEDED",
    result: { rewritten_text: "  AI 新稿  " },
  });
  render(<Harness />);
  const button = screen.getByRole("button", { name: "AI 改写" });
  const editor = screen.getByLabelText("口播文案");
  await measureStudio(
    "replica",
    async () => {
      await act(async () => fireEvent.click(button));
      expect(editor).toHaveValue("  AI 新稿  ");
      expect(button).toBeEnabled();
      expect(
        sessionStorage.getItem("studio:pending-replica-rewrite:u1"),
      ).toBeNull();
    },
    () => ({
      requests: mocks.rewrite.mock.calls.length,
      waits: mocks.wait.mock.calls.length,
      latest: mocks.latest.mock.calls.length,
      byId: mocks.task.mock.calls.length,
    }),
  );
  expect(mocks.latest).toHaveBeenCalledOnce();
  expect(mocks.wait).toHaveBeenCalledTimes(mocks.rewrite.mock.calls.length);
  expect(sessionStorage.getItem(otherPage)).toBe("其他页面的恢复记录");
});

it("复刻等待期间正文 A→B→A 仍禁止旧回执覆盖", async () => {
  let finish!: (value: unknown) => void;
  mocks.wait.mockReturnValueOnce(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  render(<Harness />);
  await act(async () =>
    fireEvent.click(screen.getByRole("button", { name: "AI 改写" })),
  );
  const editor = screen.getByLabelText("口播文案");
  fireEvent.change(editor, { target: { value: "人工编辑" } });
  fireEvent.change(editor, { target: { value: "当前口播" } });
  await act(async () =>
    finish({
      id: "rw1",
      status: "SUCCEEDED",
      result: { rewritten_text: "过期结果" },
    }),
  );
  expect(editor).toHaveValue("当前口播");
  expect(screen.getByText(/迟到的改写结果未覆盖/)).toBeVisible();
  expect(
    sessionStorage.getItem("studio:pending-replica-rewrite:u1"),
  ).toBeNull();
});

it("会话存储不可写时，用内存键重试，明确失败后换键", async () => {
  const storage = vi
    .spyOn(Storage.prototype, "setItem")
    .mockImplementation(() => {
      throw new Error("会话存储不可写");
    });
  try {
    mocks.rewrite
      .mockRejectedValueOnce({ retryable: true })
      .mockRejectedValueOnce({ status: 422 });
    render(<Harness />);
    const button = screen.getByRole("button", { name: "AI 改写" });
    for (let i = 0; i < 3; i++) await act(async () => fireEvent.click(button));
    const [first, retry, next] = mocks.rewrite.mock.calls;
    expect(retry[4]).toBe(first[4]);
    expect(next[4]).not.toBe(first[4]);
    expect(mocks.wait).toHaveBeenCalledOnce();
  } finally {
    storage.mockRestore();
  }
});

it.each([402, 422])(
  "复刻提交明确失败 %i 时清除恢复记录，再次提交使用新键",
  async (status) => {
    mocks.rewrite.mockRejectedValueOnce({ status, message: "未受理" });
    render(<Harness />);
    const button = screen.getByRole("button", { name: "AI 改写" });
    await act(async () => fireEvent.click(button));
    expect(
      sessionStorage.getItem("studio:pending-replica-rewrite:u1"),
    ).toBeNull();
    await act(async () => fireEvent.click(button));
    expect(mocks.rewrite.mock.calls[1][4]).not.toBe(
      mocks.rewrite.mock.calls[0][4],
    );
    expect(mocks.wait).toHaveBeenCalledOnce();
  },
);

it("AI 改写覆盖唯一文案框并支持撤销", async () => {
  render(<Harness />);
  // ⑦ 口播文案框改为内容自适应高度，起始 3 行（原固定 10 行）。
  expect(screen.getByLabelText("口播文案")).toHaveAttribute("rows", "3");
  fireEvent.click(screen.getByRole("button", { name: "AI 改写" }));
  await waitFor(() =>
    expect(screen.getByLabelText("口播文案")).toHaveValue("AI 新口播"),
  );
  fireEvent.click(screen.getByRole("button", { name: "撤销上次改写" }));
  expect(screen.getByLabelText("口播文案")).toHaveValue("当前口播");
});
it.each(["edit", "project"])(
  "迟到改写不覆盖用户编辑或其他项目：%s",
  async (kind) => {
    let finish!: (result: unknown) => void;
    mocks.wait.mockImplementation(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    render(<Harness />);
    fireEvent.click(screen.getByRole("button", { name: "AI 改写" }));
    await waitFor(() => expect(mocks.wait).toHaveBeenCalled());
    if (kind === "edit")
      fireEvent.change(screen.getByLabelText("口播文案"), {
        target: { value: "手工新稿" },
      });
    else fireEvent.click(screen.getByRole("button", { name: "换项目" }));
    await act(async () =>
      finish({
        id: "rw1",
        status: "SUCCEEDED",
        result: { rewritten_text: "迟到稿" },
      }),
    );
    expect(screen.getByLabelText("口播文案")).toHaveValue(
      kind === "edit" ? "手工新稿" : "",
    );
  },
);
it("准备内容变更后拦截生成，只有显式双素材交接可解除", () => {
  const draft = { ...createDraft(), projectId: "p", sourceAssetId: "s" };
  const prepared = patchStudioDraft(draft, { replicaSourcePrompt: "拆解" });
  expect(prepared.replicaPreparationPending).toBe(true);
  const handedOff = patchStudioDraft(prepared, {
    replicaPreparationPending: false,
    firstFrameId: "frame",
    frameConfirmed: true,
  });
  expect(handedOff.replicaPreparationPending).toBe(false);
  const edited = patchStudioDraft(handedOff, {
    script: { ...handedOff.script, text: "新文案" },
  });
  expect(edited.replicaPreparationPending).toBe(true);
  expect(
    patchStudioDraft(edited, { projectId: "other" }).replicaPreparationPending,
  ).toBeUndefined();
});
it("重进页面恢复已完成的改写且不重复提交", async () => {
  // S7：改写任务已成功但结果未回填（离开/刷新丢会话），重进后应恢复结果，
  // 且不得再发起新任务（否则重复扣费）。
  sessionStorage.setItem(
    "studio:pending-replica-rewrite:u1",
    JSON.stringify({
      resultText: "当前口播",
      requestKey: "key-1",
      startedAt: 1,
      taskId: "rw9",
    }),
  );
  mocks.task.mockResolvedValue({
    id: "rw9",
    project_id: "p1",
    identity_id: null,
    source_asset_id: "a1",
    source_text: "当前口播",
    status: "SUCCEEDED",
    result: { rewritten_text: "  恢复的新口播  " },
  });
  render(<Harness />);
  await waitFor(() =>
    expect(screen.getByLabelText("口播文案")).toHaveValue("恢复的新口播"),
  );
  expect(mocks.rewrite).not.toHaveBeenCalled();
  expect(mocks.wait).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "撤销上次改写" }));
  expect(screen.getByLabelText("口播文案")).toHaveValue("当前口播");
});
it.each([
  ["FAILED", "FAILED", false],
  ["SUBMISSION_UNCERTAIN", "SCRIPT_REWRITE_SUBMISSION_UNCERTAIN", true],
] as const)(
  "复刻恢复 %s 时按受理状态清理本账号记录",
  async (status, error_code, keep) => {
    const key = "studio:pending-replica-rewrite:u1";
    const record = JSON.stringify({
      resultText: "当前口播",
      requestKey: "key-1",
      startedAt: 1,
      taskId: "rw9",
    });
    sessionStorage.setItem(key, record);
    const other = render(<Harness accountId="u2" />);
    await waitFor(() => expect(mocks.latest).toHaveBeenCalledOnce());
    expect(mocks.task).not.toHaveBeenCalled();
    other.unmount();
    mocks.task.mockResolvedValue({
      id: "rw9",
      project_id: "p1",
      identity_id: null,
      source_asset_id: "a1",
      source_text: "当前口播",
      status,
      error_code,
      error_message: "暂时无法改写",
      retryable: false,
    });
    render(<Harness />);
    await screen.findByText("暂时无法改写");
    expect(sessionStorage.getItem(key)).toBe(keep ? record : null);
    expect(screen.getByLabelText("口播文案")).toHaveValue("当前口播");
    expect(mocks.rewrite).not.toHaveBeenCalled();
    expect(mocks.wait).not.toHaveBeenCalled();
  },
);
it("重进页面恢复运行中的改写并自动回填", async () => {
  mocks.latest.mockResolvedValue({
    id: "rw10",
    project_id: "p1",
    identity_id: null,
    source_asset_id: "a1",
    source_text: "当前口播",
    status: "RUNNING",
  });
  let finish!: (result: unknown) => void;
  mocks.wait.mockImplementation(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  render(<Harness />);
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "AI 改写中…" })).toBeDisabled(),
  );
  expect(mocks.rewrite).not.toHaveBeenCalled();
  await act(async () =>
    finish({
      id: "rw10",
      status: "SUCCEEDED",
      result: { rewritten_text: "恢复完成的稿" },
    }),
  );
  expect(screen.getByLabelText("口播文案")).toHaveValue("恢复完成的稿");
});
it("来源不匹配的历史任务不会回填", async () => {
  mocks.latest.mockResolvedValue({
    id: "rw11",
    project_id: "p1",
    identity_id: null,
    source_asset_id: "other-asset",
    source_text: "当前口播",
    status: "SUCCEEDED",
    result: { rewritten_text: "不应出现" },
  });
  render(<Harness />);
  await waitFor(() =>
    expect(mocks.latest).toHaveBeenCalledWith("p1", null, "a1"),
  );
  expect(screen.getByLabelText("口播文案")).toHaveValue("当前口播");
});
it("结果已在正文时不重复应用", async () => {
  const script = {
    ...createDraft().script,
    text: "已应用的改写稿",
    resultKind: "rewritten" as const,
    rewriteTaskId: "rw12",
  };
  sessionStorage.setItem(
    "studio:pending-replica-rewrite:u1",
    JSON.stringify({
      resultText: "原口播",
      requestKey: "key-2",
      startedAt: 1,
      taskId: "rw12",
    }),
  );
  mocks.task.mockResolvedValue({
    id: "rw12",
    project_id: "p1",
    identity_id: null,
    source_asset_id: "a1",
    source_text: "原口播",
    status: "SUCCEEDED",
    result: { rewritten_text: "已应用的改写稿" },
  });
  render(<Harness initial={{ script }} />);
  await waitFor(() => expect(mocks.task).toHaveBeenCalledWith("rw12"));
  expect(screen.getByLabelText("口播文案")).toHaveValue("已应用的改写稿");
  expect(screen.queryByRole("button", { name: "撤销上次改写" })).toBeNull();
});
it("恢复等待期间用户编辑后结果不覆盖当前文案", async () => {
  mocks.latest.mockResolvedValue({
    id: "rw13",
    project_id: "p1",
    identity_id: null,
    source_asset_id: "a1",
    source_text: "当前口播",
    status: "RUNNING",
  });
  let finish!: (result: unknown) => void;
  mocks.wait.mockImplementation(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  render(<Harness />);
  await waitFor(() => expect(mocks.wait).toHaveBeenCalledWith("rw13"));
  fireEvent.change(screen.getByLabelText("口播文案"), {
    target: { value: "手工新稿" },
  });
  await act(async () =>
    finish({
      id: "rw13",
      status: "SUCCEEDED",
      result: { rewritten_text: "恢复稿" },
    }),
  );
  expect(screen.getByLabelText("口播文案")).toHaveValue("手工新稿");
});
it.each(["accepted", "succeeded", "permanent", "retryable", "same-key"])(
  "上次离页后的迟到回执不能夺走新任务的恢复记录 %s",
  async (stage) => {
    let finish!: (value: unknown) => void;
    const delayed = new Promise((resolve) => {
      finish = resolve;
    });
    const task = (id: string) => ({ id, status: "RUNNING" });
    mocks.rewrite
      .mockReturnValueOnce(
        stage === "accepted" ? delayed : Promise.resolve(task("old")),
      )
      .mockResolvedValueOnce(task("new"));
    mocks.wait.mockImplementation((id: string) =>
      id === "old" && stage !== "accepted" ? delayed : new Promise(() => {}),
    );
    const submit = async () => {
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "AI 改写" }));
      });
    };
    const first = render(<Harness />);
    await submit();
    first.unmount();
    const sameKey = stage === "same-key";
    const text = sameKey ? "当前口播" : "新口播";
    const initial = {
      projectId: sameKey ? "p2" : "p1",
      script: { ...createDraft().script, text },
    };
    const second = render(<Harness initial={initial} />);
    await submit();
    const [a, b] = mocks.rewrite.mock.calls;
    expect(a[4] === b[4]).toBe(sameKey);
    const storage = "studio:pending-replica-rewrite:u1";
    const record = sessionStorage.getItem(storage);
    expect(JSON.parse(record ?? "null")).toMatchObject({ taskId: "new" });
    await act(async () => {
      if (stage === "accepted") finish(task("old"));
      else if (stage === "succeeded")
        finish({ status: "SUCCEEDED", result: { rewritten_text: "旧稿结果" } });
      else finish(Promise.reject({ retryable: stage === "retryable" }));
    });
    expect(sessionStorage.getItem(storage)).toBe(record);
    expect(screen.getByLabelText("口播文案")).toHaveValue(text);
    second.unmount();
    mocks.task.mockClear();
    render(<Harness initial={initial} />);
    await waitFor(() => expect(mocks.task).toHaveBeenCalledWith("new"));
    expect(mocks.rewrite).toHaveBeenCalledTimes(2);
  },
);

it("重进后重新提交复用未完成任务的幂等键", async () => {
  // S7：script.id 重进即重赋，指纹必变；pending 里的 requestKey 与正文一致
  // 时必须复用，服务端才能把重复提交归并到同一任务而非新建（重复扣费）。
  sessionStorage.setItem(
    "studio:pending-replica-rewrite:u1",
    JSON.stringify({
      resultText: "当前口播",
      requestKey: "reused-key",
      startedAt: 1,
    }),
  );
  render(<Harness />);
  await waitFor(() => expect(mocks.latest).toHaveBeenCalled());
  fireEvent.click(screen.getByRole("button", { name: "AI 改写" }));
  await waitFor(() => expect(mocks.rewrite).toHaveBeenCalled());
  expect(mocks.rewrite).toHaveBeenCalledWith(
    "p1",
    "当前口播",
    undefined,
    "a1",
    "reused-key",
  );
});
// 提取文案项目只有音轨来源（reference_audio），服务端只接受复刻参考视频：拿音轨当
// 来源提交会被判成「来源素材不存在」，恢复查询也会 404 而静默失效。这类项目就按
// 纯文本改写提交。
it("音轨来源项目不带来源 ID 提交，恢复查询也不拿音轨当来源", async () => {
  render(
    <Harness
      referenceAssetId={null}
      initial={{ sourceId: "audio-asset-1", sourceAssetId: "audio-asset-1" }}
    />,
  );
  await waitFor(() =>
    expect(mocks.latest).toHaveBeenCalledWith("p1", null, null),
  );
  fireEvent.click(screen.getByRole("button", { name: "AI 改写" }));
  await waitFor(() =>
    expect(mocks.rewrite).toHaveBeenCalledWith(
      "p1",
      "当前口播",
      undefined,
      undefined,
      expect.any(String),
    ),
  );
});
it("可重试的失败保留幂等键供重试", async () => {
  mocks.wait.mockRejectedValue(
    Object.assign(new Error("上游超时"), { retryable: true }),
  );
  render(<Harness />);
  fireEvent.click(screen.getByRole("button", { name: "AI 改写" }));
  await waitFor(() => expect(mocks.wait).toHaveBeenCalledWith("rw1"));
  await waitFor(() => expect(screen.getByText("上游超时")).toBeInTheDocument());
  const stored = JSON.parse(
    sessionStorage.getItem("studio:pending-replica-rewrite:u1") ?? "null",
  );
  expect(stored?.taskId).toBe("rw1");
});
