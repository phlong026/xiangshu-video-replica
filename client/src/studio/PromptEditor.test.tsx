import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type {
  GenerationVersion,
  GenerationVersionState,
  PromptOptimizeResult,
} from "../api";
import type { OpeningShotWindow } from "../openingFrame";
import { isOpeningFrame } from "../openingFrame";
import {
  DEFAULT_OPENING_ACTION,
  type FinalReplicaSnapshot,
  PromptEditor,
  ReplicaFinalPromptControls,
  replicaInputKey,
} from "./PromptEditor";
import {
  constrainReferenceVideoPrompt,
  hasRef2vaStructure,
  REFERENCE_VIDEO_VISUAL_ONLY_RULE,
} from "./referencePrompt";
import { readAppliedOptimization } from "./usePromptOptimization";

const api = vi.hoisted(() => ({
  create: vi.fn(),
  get: vi.fn(),
  session: vi.fn(() => true),
  compile: vi.fn(),
  script: vi.fn(),
  latestPrompt: vi.fn<() => Promise<GenerationVersionState>>(async () => ({
    version: null,
    stale: false,
    stale_reasons: [],
  })),
}));
vi.mock("../api", () => ({
  createPromptOptimization: api.create,
  getPromptOptimization: api.get,
  capturePromptSession: () => api.session,
  customerVisibleErrorMessage: (_error: unknown, fallback: string) => fallback,
  getLatestGenerationPrompt: api.latestPrompt,
  getLatestProjectShotCards: vi.fn(async () => ({ id: "shots" })),
  createScriptVersion: api.script,
  compileGenerationPrompt: api.compile,
}));
function Harness({
  scope = "user:project",
  rows,
  optimizationActionLabel,
  onPurposeChange,
  onOptimizationBusyChange,
  route = "text_image",
  runSignal,
}: {
  scope?: string;
  rows?: number;
  optimizationActionLabel?: string;
  onPurposeChange?: (assetId: string, purpose: string) => void;
  onOptimizationBusyChange?: (busy: boolean) => void;
  route?: "text_image" | "reference" | "replica";
  runSignal?: number;
}) {
  const [text, setText] = useState("原始提示词");
  return (
    <PromptEditor
      value={text}
      onChange={setText}
      scope={scope}
      context={{ route, duration_seconds: 8 }}
      rows={rows}
      optimizationActionLabel={optimizationActionLabel}
      assetNames={{ "asset-audio": "设计师音色样本.mp3" }}
      onPurposeChange={onPurposeChange}
      onOptimizationBusyChange={onOptimizationBusyChange}
      runSignal={runSignal}
    />
  );
}
const success: PromptOptimizeResult = {
  task_id: "task",
  status: "SUCCEEDED",
  mode: "T2VA",
  editor_revision: 0,
  context_hash: "hash",
  formatter_version: "v1",
  result: { prompt_text: "优化结果", warnings: [], validation_status: "valid" },
};
const REF2VA_PROMPT = [
  "subject_definitions: <Subject 1> 主讲人；<Picture 1> 外观参考。",
  "summary: 一句话概述。",
  "retention_analysis: 保留镜头推进与节奏。",
  "detailed_description: [Shot 1] At 00:00.000 开场。",
  "overall_soundscape: 自然环境音。",
  "non_diegetic_music: 无。",
].join("\n");
const ASSUMPTIONS = [{ code: "ASSUMED_DURATION", message: "按 12 秒生成" }];
const REFERENCE_PLAN = [
  {
    asset_id: "asset-audio",
    alias: "@2",
    label: "<Audio 1>",
    role: "reference",
    kind: "audio",
    purpose: "音色参考",
  },
  // 图片用途留空：服务端不替用户定用途，正文里的角色由模型看图判断。
  {
    asset_id: "asset-picture",
    alias: "@1",
    label: "<Picture 1>",
    role: "reference",
    kind: "picture",
    purpose: "unspecified",
  },
];
const NEEDS_CONFIRMATION = [
  {
    code: "AUDIO_PURPOSE_INFERRED",
    message: "音频@2未填写用途，已按「音色参考」生成；",
    alias: "@2",
    label: "<Audio 1>",
    purpose: "音色参考",
  },
  {
    code: "REFERENCE_PURPOSE_UNDECLARED",
    message: "参考图片@1未填写用途，系统按画面内容判断，请核对。",
    alias: "@1",
    label: "<Picture 1>",
  },
];
function ref2vaResult(promptText: string) {
  return {
    prompt_text: promptText,
    warnings: ASSUMPTIONS,
    validation_status: "valid",
    assumptions: ASSUMPTIONS,
    reference_plan: REFERENCE_PLAN,
    needs_confirmation: NEEDS_CONFIRMATION,
  };
}
const reviewSuccess: PromptOptimizeResult = {
  ...success,
  mode: "Ref2VA",
  result: ref2vaResult(REF2VA_PROMPT),
};
const SECOND_PROMPT = `${REF2VA_PROMPT}\n[Shot 2] At 00:04.000 收尾。`;
const regeneratedResult: PromptOptimizeResult = {
  ...reviewSuccess,
  result: ref2vaResult(SECOND_PROMPT),
};

it("doubles the requested prompt editing rows", () => {
  const view = render(<Harness />);
  expect(screen.getByLabelText("提示词")).toHaveAttribute("rows", "16");

  view.rerender(<Harness rows={5} />);
  expect(screen.getByLabelText("提示词")).toHaveAttribute("rows", "10");
});

function FinalHarness({
  script = "新文案",
  frame = "frame",
  duration = 4,
  sourceDuration = 4,
  sourceFrameTimestamp = 0,
  firstShotWindow,
  restoreEnabled = true,
  initialText = "",
  initialSnapshot = null,
  onPrepared,
}: {
  script?: string;
  frame?: string;
  duration?: number;
  sourceDuration?: number;
  sourceFrameTimestamp?: number;
  firstShotWindow?: OpeningShotWindow | null;
  restoreEnabled?: boolean;
  initialText?: string;
  initialSnapshot?: FinalReplicaSnapshot | null;
  onPrepared?: (snapshot: FinalReplicaSnapshot | null) => void;
}) {
  const [text, setText] = useState(initialText);
  const [snapshot, setSnapshot] = useState(initialSnapshot);
  return (
    <>
      <ReplicaFinalPromptControls
        sourceDuration={sourceDuration}
        sourceFrameTimestamp={sourceFrameTimestamp}
        firstShotWindow={firstShotWindow}
        restoreEnabled={restoreEnabled}
        input={{
          projectId: "project",
          scriptText: script,
          firstFrameAssetId: frame,
          duration,
          resolution: "768P",
          ratio: "adaptive",
          shotCardVersionId: "shots",
        }}
        value={text}
        onChange={setText}
        snapshot={snapshot}
        onPrepared={(next) => {
          setSnapshot(next);
          onPrepared?.(next);
        }}
      />
      <textarea
        aria-label="最终正文"
        value={text}
        onChange={(e) => setText(e.target.value)}
      />
    </>
  );
}

it("keeps adopted optimization provenance scoped to the account and exact text", async () => {
  api.create.mockResolvedValue(success);
  render(<Harness scope="receipt-user:receipt-project" />);
  fireEvent.click(screen.getByRole("button", { name: "AI 优化提示词" }));
  await waitFor(() =>
    expect(screen.getByLabelText("提示词")).toHaveValue("优化结果"),
  );
  expect(
    readAppliedOptimization("receipt-user:receipt-project", "优化结果"),
  ).toEqual({
    source: "ai",
    optimization_task_id: "task",
    context_hash: "hash",
  });
  expect(
    readAppliedOptimization("other-user:receipt-project", "优化结果"),
  ).toEqual({});
  expect(
    readAppliedOptimization("receipt-user:receipt-project", "人工修改"),
  ).toEqual({});
});

describe("最终提示词后置", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.script.mockResolvedValue({ id: "script-final" });
    api.compile.mockResolvedValue({
      id: "final",
      payload: { prompt_text: "最终稿" },
    });
    api.latestPrompt.mockResolvedValue({
      version: null,
      stale: false,
      stale_reasons: [],
    });
  });
  it("审核示例不读取真实历史终稿", async () => {
    render(<FinalHarness restoreEnabled={false} />);
    await Promise.resolve();
    expect(api.latestPrompt).not.toHaveBeenCalled();
  });
  function legacyFinalHistory() {
    const input = {
      projectId: "project",
      scriptText: "新文案",
      firstFrameAssetId: "frame",
      duration: 4,
      resolution: "768P" as const,
      ratio: "adaptive" as const,
      shotCardVersionId: "shots",
    };
    const snapshot = {
      inputKey: replicaInputKey(input),
      versionId: "saved-final",
      scriptVersionId: "saved-script",
      shotCardVersionId: "shots",
    } satisfies FinalReplicaSnapshot;
    const version = {
      id: snapshot.versionId,
      project_id: input.projectId,
      asset_id: null,
      kind: "prompt",
      version_number: 1,
      created_by_user_id: "owner",
      created_at: "2026-11-20T00:00:00Z",
      payload: {
        final_composition: true,
        prompt_text: "服务端保存的正文",
        confirmed_script_text: input.scriptText,
        first_frame_asset_id: input.firstFrameAssetId,
        output_duration_seconds: input.duration,
        resolution: input.resolution,
        ratio: input.ratio,
        shot_card_version_id: snapshot.shotCardVersionId,
        script_version_id: snapshot.scriptVersionId,
        timeline_policy: "scale_confirmed",
        opening_action: "保存时先看向镜头，再自然起步。",
      },
    } satisfies GenerationVersion;
    return { snapshot, version };
  }

  it("旧指纹快照从相同版本补齐压缩和开场，保留草稿版本及正文", async () => {
    const { snapshot, version } = legacyFinalHistory();
    api.latestPrompt.mockResolvedValue({
      version,
      stale: false,
      stale_reasons: [],
    });
    const onPrepared = vi.fn();
    render(
      <FinalHarness
        initialSnapshot={snapshot}
        initialText="草稿中继续编辑的正文"
        sourceDuration={8}
        sourceFrameTimestamp={1.6}
        onPrepared={onPrepared}
      />,
    );

    await waitFor(() =>
      expect(screen.getByLabelText("将 8.0 秒内容压缩到 4 秒")).toBeChecked(),
    );
    expect(screen.getByLabelText("开场衔接")).toHaveValue(
      version.payload.opening_action,
    );
    expect(screen.getByLabelText("最终正文")).toHaveValue(
      "草稿中继续编辑的正文",
    );
    expect(screen.getByText(/已就绪/)).toBeInTheDocument();
    expect(onPrepared).not.toHaveBeenCalled();
    expect(api.compile).not.toHaveBeenCalled();
  });

  it("旧指纹快照不从另一终稿版本借用选择", async () => {
    const { snapshot, version } = legacyFinalHistory();
    api.latestPrompt.mockResolvedValue({
      version: { ...version, id: "newer-final" },
      stale: false,
      stale_reasons: [],
    });
    const onPrepared = vi.fn();
    render(
      <FinalHarness
        initialSnapshot={snapshot}
        initialText="草稿中继续编辑的正文"
        sourceDuration={8}
        sourceFrameTimestamp={1.6}
        onPrepared={onPrepared}
      />,
    );
    await act(() => Promise.resolve());

    expect(screen.getByLabelText("将 8.0 秒内容压缩到 4 秒")).not.toBeChecked();
    expect(screen.getByLabelText("开场衔接")).toHaveValue(
      DEFAULT_OPENING_ACTION,
    );
    expect(screen.getByLabelText("最终正文")).toHaveValue(
      "草稿中继续编辑的正文",
    );
    expect(screen.getByText(/已就绪/)).toBeInTheDocument();
    expect(onPrepared).not.toHaveBeenCalled();
  });

  it.each(["opening", "scale", "text"])(
    "旧指纹快照的迟到历史不覆盖用户编辑 %s",
    async (choice) => {
      const { snapshot, version } = legacyFinalHistory();
      let resolveHistory: ((value: GenerationVersionState) => void) | undefined;
      api.latestPrompt.mockReturnValue(
        new Promise<GenerationVersionState>((resolve) => {
          resolveHistory = resolve;
        }),
      );
      const onPrepared = vi.fn();
      render(
        <FinalHarness
          initialSnapshot={snapshot}
          initialText="草稿正文"
          sourceDuration={8}
          sourceFrameTimestamp={1.6}
          onPrepared={onPrepared}
        />,
      );
      await act(() => Promise.resolve());
      if (choice === "opening") {
        fireEvent.change(screen.getByLabelText("开场衔接"), {
          target: { value: "用户刚改为先转身再起步。" },
        });
      } else if (choice === "scale") {
        fireEvent.click(screen.getByLabelText("将 8.0 秒内容压缩到 4 秒"));
      }
      fireEvent.change(screen.getByLabelText("最终正文"), {
        target: { value: "用户正在编辑的正文" },
      });
      await act(async () => {
        resolveHistory?.({
          version: {
            ...version,
            payload: { ...version.payload, timeline_policy: "preserve" },
          },
          stale: false,
          stale_reasons: [],
        });
      });

      expect(screen.getByLabelText("开场衔接")).toHaveValue(
        choice === "opening"
          ? "用户刚改为先转身再起步。"
          : choice === "text"
            ? version.payload.opening_action
            : DEFAULT_OPENING_ACTION,
      );
      expect(
        (screen.getByLabelText("将 8.0 秒内容压缩到 4 秒") as HTMLInputElement)
          .checked,
      ).toBe(choice === "scale");
      expect(screen.getByLabelText("最终正文")).toHaveValue(
        "用户正在编辑的正文",
      );
      if (choice === "text") {
        expect(screen.getByText(/已就绪/)).toBeInTheDocument();
        expect(onPrepared).not.toHaveBeenCalled();
      } else {
        expect(screen.getByText(/待合成/)).toBeInTheDocument();
        expect(onPrepared).toHaveBeenCalledExactlyOnceWith(null);
      }
    },
  );

  it.each([
    { sourceFrameTimestamp: 1.6, historyOutcome: "failure" },
    { sourceFrameTimestamp: -1, historyOutcome: "failure" },
    { sourceFrameTimestamp: 1.6, historyOutcome: "late-before-edit" },
    { sourceFrameTimestamp: 1.6, historyOutcome: "late-after-edit" },
  ])(
    "已保存终稿在时间戳 $sourceFrameTimestamp 重挂，历史 $historyOutcome 不覆盖选择",
    async ({ sourceFrameTimestamp, historyOutcome }) => {
      let resolveHistory: ((value: GenerationVersionState) => void) | undefined;
      if (historyOutcome === "failure") {
        api.latestPrompt.mockRejectedValue(new Error("历史服务暂不可用"));
      } else {
        api.latestPrompt.mockReturnValue(
          new Promise<GenerationVersionState>((resolve) => {
            resolveHistory = resolve;
          }),
        );
      }
      const onPrepared = vi.fn();
      const input = {
        projectId: "project",
        scriptText: "新文案",
        firstFrameAssetId: "frame",
        duration: 4,
        resolution: "768P" as const,
        ratio: "adaptive" as const,
        shotCardVersionId: "shots",
      };
      const openingAction = "人物先抬头，再沿画面方向自然起步。";
      const snapshot = {
        inputKey: replicaInputKey(input),
        versionId: "saved-final",
        scriptVersionId: "saved-script",
        shotCardVersionId: "shots",
        promptVersion: {
          id: "saved-final",
          project_id: "project",
          asset_id: null,
          kind: "prompt",
          version_number: 1,
          created_by_user_id: "owner",
          created_at: "2026-11-20T00:00:00Z",
          payload: {
            final_composition: true,
            prompt_text: "已保存的最终正文",
            confirmed_script_text: input.scriptText,
            first_frame_asset_id: input.firstFrameAssetId,
            output_duration_seconds: input.duration,
            resolution: input.resolution,
            ratio: input.ratio,
            shot_card_version_id: input.shotCardVersionId,
            script_version_id: "saved-script",
            timeline_policy: "preserve",
            opening_action: openingAction,
          },
        },
      } satisfies FinalReplicaSnapshot;
      const finishHistory = async () => {
        await act(async () => {
          resolveHistory?.({
            stale: false,
            stale_reasons: [],
            version: {
              ...snapshot.promptVersion,
              id: "other-history-final",
              payload: {
                ...snapshot.promptVersion.payload,
                opening_action: "历史记录里的其他开场动作。",
              },
            },
          });
        });
      };
      render(
        <FinalHarness
          initialText="已保存的最终正文"
          initialSnapshot={snapshot}
          sourceFrameTimestamp={sourceFrameTimestamp}
          onPrepared={onPrepared}
        />,
      );
      // 有效草稿可以跳过历史查询；若发起查询，其失败同样不能使草稿失效。
      await act(() => Promise.resolve());
      if (historyOutcome === "late-before-edit") await finishHistory();

      // 父组件会将 onPrepared(null) 写回草稿；初始化不能抹掉已保存的快照。
      expect(onPrepared).not.toHaveBeenCalledWith(null);
      expect(screen.getByText(/已就绪/)).toBeInTheDocument();
      expect(screen.getByLabelText("最终正文")).toHaveValue("已保存的最终正文");
      expect(screen.getByLabelText("开场衔接")).toHaveValue(openingAction);

      fireEvent.change(screen.getByLabelText("开场衔接"), {
        target: { value: "人物先转身，再继续讲解。" },
      });
      if (historyOutcome === "late-after-edit") await finishHistory();
      expect(onPrepared).toHaveBeenLastCalledWith(null);
      expect(screen.getByText(/待合成/)).toBeInTheDocument();
      expect(screen.getByLabelText("开场衔接")).toHaveValue(
        "人物先转身，再继续讲解。",
      );
      expect(screen.getByLabelText("最终正文")).toHaveValue("已保存的最终正文");
      expect(api.compile).not.toHaveBeenCalled();

      fireEvent.click(screen.getByRole("button", { name: "合成最终提示词" }));
      fireEvent.click(
        await screen.findByRole("button", { name: "采用这份最终稿" }),
      );
      expect(api.compile).toHaveBeenCalledWith(
        "project",
        expect.objectContaining({ opening_action: "人物先转身，再继续讲解。" }),
      );
      expect(screen.getByText(/已就绪/)).toBeInTheDocument();
      expect(screen.getByLabelText("最终正文")).toHaveValue("最终稿");
    },
  );
  it("云端快照晚于控件到达时恢复其选择，在途历史不能覆盖", async () => {
    let resolveHistory: ((value: GenerationVersionState) => void) | undefined;
    api.latestPrompt.mockReturnValue(
      new Promise<GenerationVersionState>((resolve) => {
        resolveHistory = resolve;
      }),
    );
    const input = {
      projectId: "project",
      scriptText: "新文案",
      firstFrameAssetId: "frame",
      duration: 4,
      resolution: "768P" as const,
      ratio: "adaptive" as const,
      shotCardVersionId: "shots",
    };
    const snapshot = {
      inputKey: replicaInputKey(input),
      versionId: "saved-final",
      scriptVersionId: "saved-script",
      shotCardVersionId: "shots",
      promptVersion: {
        id: "saved-final",
        project_id: "project",
        asset_id: null,
        kind: "prompt",
        version_number: 1,
        created_by_user_id: "owner",
        created_at: "2026-11-20T00:00:00Z",
        payload: {
          final_composition: true,
          confirmed_script_text: "新文案",
          first_frame_asset_id: "frame",
          output_duration_seconds: 4,
          resolution: "768P",
          ratio: "adaptive",
          shot_card_version_id: "shots",
          script_version_id: "saved-script",
          opening_action: "云端保存的开场动作。",
          timeline_policy: "scale_confirmed",
        },
      },
    } satisfies FinalReplicaSnapshot;
    const onPrepared = vi.fn();
    const props = {
      input,
      value: "云端正文",
      sourceDuration: 8,
      sourceFrameTimestamp: 1.6,
      onPrepared,
      onChange: vi.fn(),
    };
    const view = render(
      <ReplicaFinalPromptControls {...props} snapshot={null} />,
    );
    await waitFor(() => expect(api.latestPrompt).toHaveBeenCalled());
    view.rerender(
      <ReplicaFinalPromptControls {...props} snapshot={snapshot} />,
    );
    expect(screen.getByLabelText("开场衔接")).toHaveValue(
      "云端保存的开场动作。",
    );
    expect(screen.getByLabelText("将 8.0 秒内容压缩到 4 秒")).toBeChecked();

    await act(async () => {
      resolveHistory?.({
        stale: false,
        stale_reasons: [],
        version: {
          ...snapshot.promptVersion,
          id: "other-history-final",
          payload: {
            ...snapshot.promptVersion.payload,
            opening_action: "迟到历史动作。",
          },
        },
      });
    });
    expect(onPrepared).not.toHaveBeenCalled();
    expect(screen.getByLabelText("开场衔接")).toHaveValue(
      "云端保存的开场动作。",
    );
    expect(screen.getByText(/已就绪/)).toBeInTheDocument();
  });

  it("确认文案和首帧后才合成；改变时长使旧稿失效且保留编辑", async () => {
    const view = render(<FinalHarness frame="" />);
    fireEvent.click(screen.getByLabelText("采用这份文案"));
    expect(
      screen.getByRole("button", { name: "合成最终提示词" }),
    ).toBeDisabled();
    view.rerender(<FinalHarness />);
    fireEvent.click(screen.getByLabelText("采用这份文案"));
    fireEvent.click(screen.getByRole("button", { name: "合成最终提示词" }));
    await waitFor(() =>
      expect(screen.getByLabelText("最终正文")).toHaveValue("最终稿"),
    );
    expect(api.script).toHaveBeenCalledWith("project", {
      source: "custom",
      text: "新文案",
      shot_card_version_id: "shots",
    });
    fireEvent.change(screen.getByLabelText("最终正文"), {
      target: { value: "人工编辑" },
    });
    view.rerender(<FinalHarness duration={15} />);
    expect(screen.getByText(/待合成/)).toBeInTheDocument();
    expect(screen.getByLabelText("最终正文")).toHaveValue("人工编辑");
    expect(api.compile).toHaveBeenCalledOnce();
  });
  it("明确无口播会保存空脚本，不把说明文字当作台词", async () => {
    render(<FinalHarness script="" />);
    fireEvent.click(screen.getByLabelText("本视频无口播"));
    fireEvent.click(screen.getByRole("button", { name: "合成最终提示词" }));
    await waitFor(() => expect(api.compile).toHaveBeenCalledOnce());
    expect(api.script).toHaveBeenCalledWith("project", {
      source: "no_narration",
      text: "",
      shot_card_version_id: "shots",
    });
  });
  it("口播字数不再是门禁：15 秒下的短文案与长文案都放行", () => {
    const { unmount } = render(
      <FinalHarness duration={15} script={"短文案"} />,
    );

    const checklist = screen.getByRole("region", { name: "生成前检查" });
    expect(checklist).not.toHaveTextContent("口播字数");
    expect(checklist).not.toHaveTextContent("60–90");
    expect(
      screen.getByRole("button", { name: "合成最终提示词" }),
    ).toBeEnabled();
    unmount();

    render(<FinalHarness duration={15} script={"字".repeat(200)} />);
    expect(
      screen.getByRole("region", { name: "生成前检查" }),
    ).not.toHaveTextContent("口播字数");
    expect(
      screen.getByRole("button", { name: "合成最终提示词" }),
    ).toBeEnabled();
  });
  it("口播尚未确认时只提醒，不阻止合成最终提示词", async () => {
    render(<FinalHarness />);

    const checklist = screen.getByRole("region", { name: "生成前检查" });
    expect(checklist).toHaveTextContent("可继续 · 1 项建议");
    const compose = screen.getByRole("button", { name: "合成最终提示词" });
    expect(compose).toBeEnabled();

    fireEvent.click(compose);
    await waitFor(() => expect(api.compile).toHaveBeenCalledOnce());
  });
  it("重新合成失败时回滚原有终稿，不弄丢已就绪的稿子", async () => {
    // 回归：compose() 入口先 onPrepared(null) 再发起请求，失败后不回滚，
    // 用户手里原本「已就绪」的终稿被一次失败的重新合成抹掉，只能重来。
    api.compile
      .mockResolvedValueOnce({
        id: "final",
        payload: { prompt_text: "第一稿" },
      })
      .mockRejectedValueOnce(new Error("合成服务暂不可用"));
    render(<FinalHarness />);
    fireEvent.click(screen.getByLabelText("采用这份文案"));
    fireEvent.click(screen.getByRole("button", { name: "合成最终提示词" }));
    await waitFor(() =>
      expect(screen.getByLabelText("最终正文")).toHaveValue("第一稿"),
    );
    expect(screen.getByText(/已就绪/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "重新合成" }));
    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent("合成服务暂不可用"),
    );

    // 失败的这次没有产出新稿：原来的终稿必须回滚成「已就绪」，
    // 按钮也要回到「重新合成」，而不是把用户打回「待合成」。
    expect(screen.getByText(/已就绪/)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "重新合成" }),
    ).toBeInTheDocument();
  });
  it("迟到合成只作为候选展示，不能覆盖等待期间的人工修改", async () => {
    let finish: ((value: unknown) => void) | undefined;
    api.compile.mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    render(<FinalHarness />);
    fireEvent.click(screen.getByLabelText("采用这份文案"));
    fireEvent.click(screen.getByRole("button", { name: "合成最终提示词" }));
    await waitFor(() => expect(api.compile).toHaveBeenCalledOnce());
    fireEvent.change(screen.getByLabelText("最终正文"), {
      target: { value: "继续编辑" },
    });
    await act(async () => {
      finish?.({ id: "final", payload: { prompt_text: "迟到新稿" } });
    });
    expect(screen.getByLabelText("最终正文")).toHaveValue("继续编辑");
    fireEvent.click(screen.getByRole("button", { name: "采用这份最终稿" }));
    expect(screen.getByLabelText("最终正文")).toHaveValue("迟到新稿");
  });
  it("只在时长压缩时要求确认，中段帧才直接显示开场衔接", () => {
    const view = render(
      <FinalHarness sourceDuration={8} sourceFrameTimestamp={0} />,
    );
    fireEvent.click(screen.getByLabelText("采用这份文案"));
    expect(
      screen.getByLabelText("将 8.0 秒内容压缩到 4 秒"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "合成最终提示词" }),
    ).toBeDisabled();
    expect(screen.queryByLabelText("开场衔接")).toBeNull();

    view.rerender(
      <FinalHarness sourceDuration={4} sourceFrameTimestamp={1.6} />,
    );
    expect(screen.queryByLabelText(/压缩/)).toBeNull();
    expect(screen.getByLabelText("开场衔接")).toBeInTheDocument();
  });

  // 服务端把「未知时间戳」(-1) 与「后段帧」(超过开场容差) 一起判为必须填开场衔接。前端曾把
  // 未知当成 0（视频开头），于是该必填时输入框折叠进高级设置，用户点合成必然撞 409
  // 却看不到修正入口。草稿里的时间戳没有恢复路径，未知是常态而非边缘情况。
  it("时间戳未知时按服务端口径要求开场衔接，不折叠进高级设置", () => {
    render(<FinalHarness sourceFrameTimestamp={-1} />);
    expect(screen.getByLabelText("开场衔接")).toHaveAttribute(
      "placeholder",
      expect.stringContaining("自然衔接到原视频"),
    );
  });

  // 后段画面的开场衔接由服务端强制要求，给空框等于让用户从零写一句话才能合成；
  // 默认值必须「填好但不锁死」：用户改了就不再覆盖，切回开场画面要能撤回默认值。
  it("后段画面默认填入开场衔接，用户改写后不再覆盖", () => {
    const view = render(<FinalHarness sourceFrameTimestamp={1.6} />);
    expect(screen.getByLabelText("开场衔接")).toHaveValue(
      DEFAULT_OPENING_ACTION,
    );

    fireEvent.change(screen.getByLabelText("开场衔接"), {
      target: { value: "我自己写的衔接：人物先抬头再起步" },
    });
    view.rerender(<FinalHarness sourceFrameTimestamp={3.4} />);
    expect(screen.getByLabelText("开场衔接")).toHaveValue(
      "我自己写的衔接：人物先抬头再起步",
    );
  });

  it("开场画面不填默认值，切到后段画面才补上，切回时撤回", () => {
    const view = render(<FinalHarness sourceFrameTimestamp={0} />);
    expect(screen.getByLabelText("开场衔接（可选）")).toHaveValue("");

    view.rerender(<FinalHarness sourceFrameTimestamp={2.5} />);
    expect(screen.getByLabelText("开场衔接")).toHaveValue(
      DEFAULT_OPENING_ACTION,
    );

    view.rerender(<FinalHarness sourceFrameTimestamp={0} />);
    expect(screen.getByLabelText("开场衔接（可选）")).toHaveValue("");
  });

  // 开场容差放宽到 1.5 秒，与服务端一致：0.5 秒的画面仍算开场，不要求开场衔接。
  it("开场 1.5 秒内的画面不要求开场衔接", () => {
    const view = render(<FinalHarness sourceFrameTimestamp={0.5} />);
    expect(screen.getByLabelText("开场衔接（可选）")).toHaveValue("");

    view.rerender(<FinalHarness sourceFrameTimestamp={1.6} />);
    expect(screen.getByLabelText("开场衔接")).toHaveValue(
      DEFAULT_OPENING_ACTION,
    );
  });

  it.each([
    [0, true],
    [0.5, true],
    [1, true],
    [1.5, true],
    [1.6, false],
    [-1, false],
    [undefined, false],
  ])("开场帧判定：%s 秒 → %s", (timestamp, expected) => {
    expect(isOpeningFrame(timestamp)).toBe(expected);
  });

  // 第一镜头不足 1 秒时，1 秒内却已到第二镜头的画面在服务端合成时要求开场衔接。
  // 页面把第一镜头时间窗交给最后一步，按同一规则提前显示输入框，不让客户点了合成才被拦。
  it("容差内但不在第一镜头的画面直接显示开场衔接", () => {
    render(
      <FinalHarness
        sourceFrameTimestamp={0.8}
        firstShotWindow={{ start_time: 0, end_time: 0.5 }}
      />,
    );
    expect(screen.getByLabelText("开场衔接")).toHaveValue(
      DEFAULT_OPENING_ACTION,
    );
    expect(screen.queryByLabelText("开场衔接（可选）")).toBeNull();
  });

  it("拿到第一镜头时间窗后，片头黑场之后的画面仍按开场画面处理", () => {
    render(
      <FinalHarness
        sourceFrameTimestamp={0.8}
        firstShotWindow={{ start_time: 0.6, end_time: 3 }}
      />,
    );
    expect(screen.getByLabelText("开场衔接（可选）")).toHaveValue("");
  });

  it("第一镜头时间窗读不出时只看开场容差", () => {
    render(<FinalHarness sourceFrameTimestamp={0.8} firstShotWindow={null} />);
    expect(screen.getByLabelText("开场衔接（可选）")).toHaveValue("");
  });

  it("执行前逐项显示缺失原因，并在补齐前不调用服务端", () => {
    render(<FinalHarness frame="" sourceFrameTimestamp={-1} />);

    const checklist = screen.getByRole("region", { name: "生成前检查" });
    expect(checklist).toHaveTextContent("首帧选择");
    expect(checklist).toHaveTextContent("请先完成首帧置换并选定图片");
    expect(checklist).toHaveTextContent("口播文案");
    expect(checklist).toHaveTextContent("请在口播文案区域点击“确认”");
    // 后段画面会自动补默认开场衔接，这一项不再阻塞合成。
    expect(checklist).toHaveTextContent("开场衔接已完成");
    expect(checklist).not.toHaveTextContent("首帧时间点未知");
    expect(
      screen.getByRole("button", { name: "合成最终提示词" }),
    ).toBeDisabled();
    expect(api.script).not.toHaveBeenCalled();
    expect(api.compile).not.toHaveBeenCalled();
  });

  it("服务端判定缺开场衔接时，把输入框显示出来而不是只报错", async () => {
    api.compile.mockRejectedValue(
      Object.assign(new Error("首帧不是视频开头，请在「开场衔接」里写明。"), {
        status: 409,
        code: "FIRST_FRAME_ALIGNMENT_REQUIRED",
      }),
    );
    render(<FinalHarness sourceFrameTimestamp={0} />);
    expect(screen.queryByLabelText("开场衔接")).toBeNull();

    fireEvent.click(screen.getByLabelText("采用这份文案"));
    fireEvent.click(screen.getByRole("button", { name: "合成最终提示词" }));

    await waitFor(() =>
      expect(screen.getByLabelText("开场衔接")).toBeInTheDocument(),
    );
    // 服务端给的具体原因要原样透出，不能被通用 409 文案盖掉。
    expect(screen.getByRole("status")).toHaveTextContent("首帧不是视频开头");
  });

  // 前端按分镜算源时长（未加载时为 0），服务端优先用拆解记录的 duration_seconds。
  // 两者分叉时压缩勾选框整个不渲染，用户既撞 409 又无处勾选。
  it("服务端判定需要压缩确认时，把勾选框显示出来", async () => {
    api.compile.mockRejectedValue(
      Object.assign(new Error("源视频长于目标时长，请勾选压缩确认。"), {
        status: 409,
        code: "TIMELINE_CONFIRMATION_REQUIRED",
      }),
    );
    render(<FinalHarness sourceDuration={0} sourceFrameTimestamp={0} />);
    fireEvent.click(screen.getByLabelText("采用这份文案"));
    expect(screen.queryByLabelText(/压缩/)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "合成最终提示词" }));

    await waitFor(() =>
      expect(screen.getByLabelText(/压缩/)).toBeInTheDocument(),
    );
  });
});

describe("PromptEditor", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.clearAllMocks();
    api.session.mockReturnValue(true);
  });
  it("优化回填可撤销，继续手改后不能撤销覆盖新输入", async () => {
    api.create.mockResolvedValue(success);
    render(<Harness />);
    fireEvent.click(screen.getByRole("button", { name: "AI 优化提示词" }));
    await waitFor(() =>
      expect(screen.getByLabelText("提示词")).toHaveValue("优化结果"),
    );
    fireEvent.click(screen.getByRole("button", { name: "撤销" }));
    expect(screen.getByLabelText("提示词")).toHaveValue("原始提示词");
    fireEvent.click(screen.getByRole("button", { name: "AI 优化提示词" }));
    await waitFor(() =>
      expect(screen.getByLabelText("提示词")).toHaveValue("优化结果"),
    );
    fireEvent.change(screen.getByLabelText("提示词"), {
      target: { value: "继续手改" },
    });
    expect(screen.queryByRole("button", { name: "撤销" })).toBeNull();
  });
  it("转换导入模板时立即展示进度，按钮仍保留统一的可访问名称", async () => {
    api.create.mockReturnValue(new Promise(() => {}));
    render(<Harness optimizationActionLabel="按当前素材 AI 转换" />);

    const button = screen.getByRole("button", { name: "AI 优化提示词" });
    expect(button).toHaveTextContent("按当前素材 AI 转换");
    fireEvent.click(button);

    expect(await screen.findByRole("status")).toHaveTextContent(
      "正在提交优化任务",
    );
    expect(button).toHaveTextContent("正在优化");
  });
  it("迟到结果不覆盖等待期间的编辑，可主动应用", async () => {
    let finish: ((value: PromptOptimizeResult) => void) | undefined;
    api.create.mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    render(<Harness />);
    fireEvent.click(screen.getByRole("button", { name: "AI 优化提示词" }));
    fireEvent.change(screen.getByLabelText("提示词"), {
      target: { value: "新输入" },
    });
    await act(async () => finish?.(success));
    expect(screen.getByLabelText("提示词")).toHaveValue("新输入");
    fireEvent.click(screen.getByRole("button", { name: "应用此结果" }));
    expect(screen.getByLabelText("提示词")).toHaveValue("优化结果");
  });
  it.each(["project", "session"])("%s 变化后旧结果不回填", async (kind) => {
    let finish: ((value: PromptOptimizeResult) => void) | undefined;
    api.create.mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const view = render(<Harness />);
    fireEvent.click(screen.getByRole("button", { name: "AI 优化提示词" }));
    if (kind === "project") view.rerender(<Harness scope="other" />);
    else api.session.mockReturnValue(false);
    await act(async () => finish?.(success));
    expect(screen.getByLabelText("提示词")).toHaveValue("原始提示词");
    expect(screen.queryByRole("button", { name: "应用此结果" })).toBeNull();
  });
  it("失败保留原文，空白和超限时禁用按钮", async () => {
    api.create.mockRejectedValue(new Error("failed"));
    render(<Harness />);
    fireEvent.click(screen.getByRole("button", { name: "AI 优化提示词" }));
    await screen.findByText("优化失败，原文已保留。");
    expect(screen.getByLabelText("提示词")).toHaveValue("原始提示词");
    fireEvent.change(screen.getByLabelText("提示词"), {
      target: { value: " " },
    });
    expect(
      screen.getByRole("button", { name: "AI 优化提示词" }),
    ).toBeDisabled();
    fireEvent.change(screen.getByLabelText("提示词"), {
      target: { value: "🎥".repeat(7000) },
    });
    expect(screen.getByRole("button", { name: "AI 优化提示词" })).toBeEnabled();
  });
  it("网络结果未知后重试沿用原请求，刷新后查询原任务", async () => {
    api.create
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValueOnce(success);
    const view = render(<Harness />);
    fireEvent.click(screen.getByRole("button", { name: "AI 优化提示词" }));
    await screen.findByText("优化失败，原文已保留。");
    const input = api.create.mock.calls[0][0];
    view.unmount();
    render(<Harness />);
    fireEvent.click(screen.getByRole("button", { name: "AI 优化提示词" }));
    await waitFor(() =>
      expect(screen.getByLabelText("提示词")).toHaveValue("优化结果"),
    );
    expect(api.create.mock.calls[1][0]).toEqual(input);
  });
});

describe("参考生视频生成后核对区", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.clearAllMocks();
    api.session.mockReturnValue(true);
    api.create.mockResolvedValue(reviewSuccess);
  });
  async function generate(props: Parameters<typeof Harness>[0] = {}) {
    const view = render(
      <Harness scope="ref-review:project" route="reference" {...props} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "AI 优化提示词" }));
    const review = await screen.findByRole("region", { name: "生成结果核对" });
    return { view, review };
  }

  it("落进正文的是补过排除规则的六段式，核对区摊开素材对齐与假设清单", async () => {
    const { review } = await generate({ onPurposeChange: vi.fn() });

    // 参考流先补客户端排除规则再落正文：结果既要过结构自检，也要带上两条硬规则。
    const textarea = screen.getByLabelText("提示词") as HTMLTextAreaElement;
    expect(textarea.value).toContain(REFERENCE_VIDEO_VISUAL_ONLY_RULE);
    expect(hasRef2vaStructure(textarea.value)).toBe(true);
    expect(review).toHaveTextContent(
      "✓ 结构自检通过 · 六段齐全 · 标签已绑定 · 1 个镜头",
    );
    expect(review).toHaveTextContent("素材对齐（2）");
    expect(review).toHaveTextContent("@2 → <Audio 1>");
    expect(review).toHaveTextContent("设计师音色样本.mp3");
    expect(review).toHaveTextContent(
      /用途「音色参考」.*系统未分析音轨，待你确认/,
    );
    expect(review).toHaveTextContent("@1 → <Picture 1>");
    expect(review).toHaveTextContent(/用途未填 · 系统按画面内容判断/);
    expect(review).not.toHaveTextContent("用途「unspecified」");
    expect(review).toHaveTextContent("假设清单（1）");
    expect(review).toHaveTextContent("按 12 秒生成");
    expect(review).toHaveTextContent("音频用途待确认");
    expect(screen.getByRole("button", { name: "音色参考" })).toHaveClass(
      "is-on",
    );
    for (const term of ["节奏参考", "环境音参考", "不用它的声音"])
      expect(screen.getByRole("button", { name: term })).toBeInTheDocument();
  });

  it("改选音频用途写回草稿，正文与核对区都不动", async () => {
    const onPurposeChange = vi.fn();
    await generate({ onPurposeChange });
    const textarea = screen.getByLabelText("提示词") as HTMLTextAreaElement;
    const generated = textarea.value;

    fireEvent.click(screen.getByRole("button", { name: "节奏参考" }));
    expect(onPurposeChange).toHaveBeenCalledWith("asset-audio", "节奏参考");
    expect(textarea.value).toBe(generated);
    expect(
      screen.getByRole("region", { name: "生成结果核对" }),
    ).toBeInTheDocument();
  });

  it("重新生成直接再发一次任务，撤销连上一版核对区一起还原", async () => {
    api.create
      .mockResolvedValueOnce(reviewSuccess)
      .mockResolvedValueOnce(regeneratedResult);
    await generate();
    const first = constrainReferenceVideoPrompt(REF2VA_PROMPT);
    expect(screen.getByLabelText("提示词")).toHaveValue(first);

    fireEvent.click(
      screen.getByRole("button", { name: "重新生成（覆盖，可撤销）" }),
    );
    await waitFor(() => expect(api.create).toHaveBeenCalledTimes(2));
    expect(api.create.mock.calls[1][0]).toMatchObject({ route: "reference" });
    expect(screen.getByLabelText("提示词")).toHaveValue(
      constrainReferenceVideoPrompt(SECOND_PROMPT),
    );

    // 撤销回到上一版正文时，核对区也要跟着回来：否则同一段机器生成的稿子
    // 会被「结构自检」说成用户手写或从提示词库导入的。
    fireEvent.click(screen.getByRole("button", { name: "撤销" }));
    expect(screen.getByLabelText("提示词")).toHaveValue(first);
    expect(
      screen.getByRole("region", { name: "生成结果核对" }),
    ).toBeInTheDocument();
  });

  it("手写的六段式提示词显示结构自检", () => {
    render(<Harness scope="ref-plain:project" route="reference" />);
    fireEvent.change(screen.getByLabelText("提示词"), {
      target: { value: REF2VA_PROMPT },
    });
    expect(screen.queryByText("六段式（H3 Ref2VA）")).not.toBeInTheDocument();
    expect(screen.getByRole("region", { name: "结构自检" })).toHaveTextContent(
      "✓ 已识别为六段式",
    );
    expect(screen.queryByRole("region", { name: "生成结果核对" })).toBeNull();
  });

  it("生成期间把忙碌态报给父组件，结束后复位", async () => {
    let release: ((value: PromptOptimizeResult) => void) | undefined;
    api.create.mockReturnValue(
      new Promise((resolve) => {
        release = resolve;
      }),
    );
    const onOptimizationBusyChange = vi.fn();
    render(
      <Harness
        scope="ref-busy:project"
        route="reference"
        onOptimizationBusyChange={onOptimizationBusyChange}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "AI 优化提示词" }));
    await waitFor(() =>
      expect(onOptimizationBusyChange).toHaveBeenLastCalledWith(true),
    );

    await act(async () => release?.(reviewSuccess));
    await waitFor(() =>
      expect(onOptimizationBusyChange).toHaveBeenLastCalledWith(false),
    );
  });

  it("父组件递增信号时直接发起生成，供素材变化后的直达入口复用", async () => {
    const view = render(
      <Harness scope="ref-signal:project" route="reference" runSignal={0} />,
    );
    expect(api.create).not.toHaveBeenCalled();

    view.rerender(
      <Harness scope="ref-signal:project" route="reference" runSignal={1} />,
    );
    await waitFor(() => expect(api.create).toHaveBeenCalledOnce());
  });
});
